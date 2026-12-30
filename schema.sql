-- Screening exam schema. Idempotent: safe to run on every deploy (`flask init-db`).
-- Conventions (Flask Vibe): raw SQL via psycopg2, %s placeholders only, no ORM.

CREATE TABLE IF NOT EXISTS admins (
    id          SERIAL PRIMARY KEY,
    email       TEXT NOT NULL UNIQUE CHECK (email = lower(email)),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS roles (
    id          SERIAL PRIMARY KEY,
    slug        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT ''
);

-- payload:    what the candidate is allowed to see (options, matching items).
-- answer_key: never rendered to candidates (correct option ids, pairs, rubric).
CREATE TABLE IF NOT EXISTS questions (
    id                  SERIAL PRIMARY KEY,
    external_id         TEXT NOT NULL UNIQUE,
    kind                TEXT NOT NULL CHECK (kind IN ('multiple_choice', 'short_answer', 'matching')),
    prompt              TEXT NOT NULL,
    category            TEXT NOT NULL DEFAULT 'General',
    level               TEXT NOT NULL DEFAULT 'Any',
    points              NUMERIC(6,2) NOT NULL DEFAULT 1 CHECK (points > 0),
    time_limit_seconds  INTEGER CHECK (time_limit_seconds IS NULL OR time_limit_seconds BETWEEN 10 AND 7200),
    payload             JSONB NOT NULL,
    answer_key          JSONB NOT NULL,
    active              BOOLEAN NOT NULL DEFAULT TRUE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS question_roles (
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    role_id     INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    PRIMARY KEY (question_id, role_id)
);

-- An exam is a recipe: draw `question_count` random active questions tagged with `role_id`, optionally filtered by level/category/kind.
CREATE TABLE IF NOT EXISTS exams (
    id                       SERIAL PRIMARY KEY,
    title                    TEXT NOT NULL,
    role_id                  INTEGER NOT NULL REFERENCES roles(id),
    instructions             TEXT NOT NULL DEFAULT '',
    question_count           INTEGER NOT NULL CHECK (question_count BETWEEN 1 AND 200),
    time_limit_minutes       INTEGER NOT NULL CHECK (time_limit_minutes BETWEEN 1 AND 600),
    default_question_seconds INTEGER CHECK (default_question_seconds IS NULL OR default_question_seconds BETWEEN 10 AND 7200),
    levels                   TEXT[] NOT NULL DEFAULT '{}',
    categories               TEXT[] NOT NULL DEFAULT '{}',
    kinds                    TEXT[] NOT NULL DEFAULT '{}',
    active                   BOOLEAN NOT NULL DEFAULT TRUE,
    created_by               TEXT NOT NULL,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Only a SHA-256 hash of the invite token is stored; the raw link is shown once.
CREATE TABLE IF NOT EXISTS invites (
    id                SERIAL PRIMARY KEY,
    exam_id           INTEGER NOT NULL REFERENCES exams(id),
    email             TEXT NOT NULL CHECK (email = lower(email)),
    candidate_name    TEXT NOT NULL DEFAULT '',
    token_hash        BYTEA NOT NULL UNIQUE,
    expires_at        TIMESTAMPTZ NOT NULL,
    created_by        TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at        TIMESTAMPTZ,
    emailed_at        TIMESTAMPTZ,
    -- Bound on first verified sign-in; later sign-ins must match.
    identity_provider TEXT,
    identity_subject  TEXT
);
CREATE INDEX IF NOT EXISTS invites_exam_idx ON invites (exam_id);

CREATE TABLE IF NOT EXISTS attempts (
    id            SERIAL PRIMARY KEY,
    invite_id     INTEGER NOT NULL UNIQUE REFERENCES invites(id),
    exam_id       INTEGER NOT NULL REFERENCES exams(id),
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    deadline_at   TIMESTAMPTZ NOT NULL,
    submitted_at  TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'in_progress'
                  CHECK (status IN ('in_progress', 'submitted', 'expired')),
    max_score     NUMERIC(8,2) NOT NULL DEFAULT 0,
    reviewed_by   TEXT,
    reviewed_at   TIMESTAMPTZ
);

-- presentation: per-attempt shuffled order with random opaque ids, mapped back to real option ids server-side so page source never reveals the key.
-- kind/prompt/payload/answer_key/points are a snapshot taken when the question is drawn, so later edits to the bank never change what a candidate saw or how they were graded.
CREATE TABLE IF NOT EXISTS attempt_questions (
    attempt_id     INTEGER NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    position       INTEGER NOT NULL,
    question_id    INTEGER NOT NULL REFERENCES questions(id),
    kind           TEXT NOT NULL,
    prompt         TEXT NOT NULL,
    payload        JSONB NOT NULL,
    answer_key     JSONB NOT NULL,
    points         NUMERIC(6,2) NOT NULL,
    time_limit_seconds INTEGER,
    presentation   JSONB NOT NULL,
    served_at      TIMESTAMPTZ,
    deadline_at    TIMESTAMPTZ,
    answered_at    TIMESTAMPTZ,
    timed_out      BOOLEAN NOT NULL DEFAULT FALSE,
    response       JSONB,
    auto_score     NUMERIC(6,2),
    manual_score   NUMERIC(6,2),
    reviewer_note  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (attempt_id, position)
);

CREATE TABLE IF NOT EXISTS audit_events (
    id          BIGSERIAL PRIMARY KEY,
    attempt_id  INTEGER REFERENCES attempts(id) ON DELETE CASCADE,
    actor       TEXT NOT NULL,
    event       TEXT NOT NULL,
    detail      JSONB NOT NULL DEFAULT '{}',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_attempt_idx ON audit_events (attempt_id);

-- Future column additions go below as `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` so this file stays safe to re-run against existing databases.

-- --- Exam blueprints and managed areas ----------------------------------------------

-- An area is a managed assessment area (for example SQL or Stakeholder Engagement). The slug is stable; the name can be edited without breaking blueprints.
CREATE TABLE IF NOT EXISTS areas (
    id    SERIAL PRIMARY KEY,
    slug  TEXT NOT NULL UNIQUE,
    name  TEXT NOT NULL
);

ALTER TABLE questions ADD COLUMN IF NOT EXISTS area_id INTEGER REFERENCES areas(id);

-- Backfill areas from the legacy free-text category column, then require an area on every question. questions.category is kept in sync with the area name for compatibility and is no longer read.
INSERT INTO areas (slug, name)
SELECT DISTINCT ON (s.slug) s.slug, coalesce(nullif(trim(s.category), ''), 'General')
FROM (
    SELECT category, coalesce(nullif(trim(both '-' FROM regexp_replace(lower(category), '[^a-z0-9]+', '-', 'g')), ''), 'general') AS slug
    FROM questions WHERE area_id IS NULL
) s
ORDER BY s.slug, s.category
ON CONFLICT (slug) DO NOTHING;

UPDATE questions q SET area_id = a.id
FROM areas a
WHERE q.area_id IS NULL
  AND a.slug = coalesce(nullif(trim(both '-' FROM regexp_replace(lower(q.category), '[^a-z0-9]+', '-', 'g')), ''), 'general');

ALTER TABLE questions ALTER COLUMN area_id SET NOT NULL;
CREATE INDEX IF NOT EXISTS questions_area_idx ON questions (area_id);

-- A blueprint version is an immutable, ordered list of allocations for one exam. Editing an exam's composition creates a new version; attempts keep the version they were drawn from.
-- ordering: 'grouped' presents allocations in blueprint order (random within each); 'shuffled' randomizes the whole exam.
CREATE TABLE IF NOT EXISTS blueprint_versions (
    id          SERIAL PRIMARY KEY,
    exam_id     INTEGER NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
    version     INTEGER NOT NULL CHECK (version >= 1),
    ordering    TEXT NOT NULL DEFAULT 'grouped' CHECK (ordering IN ('grouped', 'shuffled')),
    created_by  TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (exam_id, version)
);

-- Each allocation draws `count` questions from the exam role's active questions that match every non-empty filter. Empty arrays mean any area, type or level.
CREATE TABLE IF NOT EXISTS blueprint_allocations (
    blueprint_id  INTEGER NOT NULL REFERENCES blueprint_versions(id) ON DELETE CASCADE,
    position      INTEGER NOT NULL CHECK (position >= 1),
    area_ids      INTEGER[] NOT NULL DEFAULT '{}',
    kinds         TEXT[] NOT NULL DEFAULT '{}' CHECK (kinds <@ ARRAY['multiple_choice', 'short_answer', 'matching']),
    levels        TEXT[] NOT NULL DEFAULT '{}',
    count         INTEGER NOT NULL CHECK (count BETWEEN 1 AND 200),
    PRIMARY KEY (blueprint_id, position)
);

-- exams.blueprint_id is the current version. exams.question_count is derived from it; exams.levels, categories and kinds are legacy filters kept only for the migration below.
ALTER TABLE exams ADD COLUMN IF NOT EXISTS blueprint_id INTEGER REFERENCES blueprint_versions(id);
ALTER TABLE attempts ADD COLUMN IF NOT EXISTS blueprint_id INTEGER REFERENCES blueprint_versions(id);
ALTER TABLE attempt_questions ADD COLUMN IF NOT EXISTS area_id INTEGER REFERENCES areas(id);
ALTER TABLE attempt_questions ADD COLUMN IF NOT EXISTS area_name TEXT;
ALTER TABLE attempt_questions ADD COLUMN IF NOT EXISTS allocation INTEGER;

-- Migrate exams created before blueprints into an equivalent single-allocation version 1 that reproduces the legacy draw (role pool, legacy filters, question_count, random order).
INSERT INTO blueprint_versions (exam_id, version, ordering, created_by)
SELECT e.id, 1, 'shuffled', 'migration' FROM exams e WHERE e.blueprint_id IS NULL
ON CONFLICT (exam_id, version) DO NOTHING;

INSERT INTO blueprint_allocations (blueprint_id, position, area_ids, kinds, levels, count)
SELECT b.id, 1,
       coalesce((SELECT array_agg(DISTINCT a.id) FROM areas a, unnest(e.categories) c
                 WHERE a.slug = coalesce(nullif(trim(both '-' FROM regexp_replace(lower(c), '[^a-z0-9]+', '-', 'g')), ''), 'general')), '{}'),
       e.kinds, e.levels, e.question_count
FROM exams e JOIN blueprint_versions b ON b.exam_id = e.id AND b.version = 1
WHERE e.blueprint_id IS NULL
ON CONFLICT (blueprint_id, position) DO NOTHING;

UPDATE exams e SET blueprint_id = b.id
FROM blueprint_versions b
WHERE e.blueprint_id IS NULL AND b.exam_id = e.id AND b.version = 1;

-- Backfill area snapshots on attempts drawn before blueprints, so per-area subtotals cover them too.
UPDATE attempt_questions aq SET area_id = q.area_id, area_name = a.name
FROM questions q JOIN areas a ON a.id = q.area_id
WHERE aq.area_id IS NULL AND q.id = aq.question_id;

-- --- Question images ----------------------------------------------------------------

-- Images are stored once under the SHA-256 of their cleaned bytes and never change, so attempt snapshots that reference them stay valid. Question payloads reference images by hash; candidates only ever see per-attempt opaque tokens.
CREATE TABLE IF NOT EXISTS images (
    sha256      TEXT PRIMARY KEY CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    mime        TEXT NOT NULL CHECK (mime IN ('image/png', 'image/jpeg', 'image/webp')),
    data        BYTEA NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- --- Control questions ------------------------------------------------------------------

-- A control is an attention check, a calibration anchor or an AI-assistance check. Which questions are controls, and the signals of AI-assisted answers (answer_key.ai_signal), stay on the server and are never rendered to candidates.
ALTER TABLE questions ADD COLUMN IF NOT EXISTS control TEXT CHECK (control IN ('attention', 'anchor', 'ai_check'));

-- Control settings belong to a blueprint version. Attention and AI-assistance checks are drawn at one per control_every regular questions (at least one); every anchor in anchor_ids is included in every attempt. No control is placed before control_earliest, which is never below 5.
ALTER TABLE blueprint_versions ADD COLUMN IF NOT EXISTS control_types TEXT[] NOT NULL DEFAULT '{}' CHECK (control_types <@ ARRAY['attention', 'ai_check']);
ALTER TABLE blueprint_versions ADD COLUMN IF NOT EXISTS control_every INTEGER CHECK (control_every IS NULL OR control_every BETWEEN 2 AND 200);
ALTER TABLE blueprint_versions ADD COLUMN IF NOT EXISTS control_earliest INTEGER NOT NULL DEFAULT 5 CHECK (control_earliest BETWEEN 5 AND 200);
ALTER TABLE blueprint_versions ADD COLUMN IF NOT EXISTS anchor_ids INTEGER[] NOT NULL DEFAULT '{}';

-- Snapshot of each attempt question's control type. Unscored controls (attention and AI-assistance checks) are excluded from the attempt's score and maximum.
ALTER TABLE attempt_questions ADD COLUMN IF NOT EXISTS control TEXT;
ALTER TABLE attempt_questions ADD COLUMN IF NOT EXISTS scored BOOLEAN NOT NULL DEFAULT TRUE;
