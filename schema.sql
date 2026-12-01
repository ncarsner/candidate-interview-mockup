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
