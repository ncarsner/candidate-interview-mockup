# Candidate Screening

A small, security-focused web app for first-round, take-home-style technical screening exams. It follows [Flask Vibe](https://www.flaskvibe.com) conventions: Flask, PostgreSQL through raw parameterized `psycopg2`, Jinja templates, vanilla JS, and no ORM or build step.

- **Role-specific exam blueprints.** Tag questions with roles, a managed assessment area and a level. An exam's blueprint lists allocations (area, optional type, optional level, count), and every attempt draws exactly that many distinct questions per allocation, grouped by allocation or shuffled. The editor checks the pool can fill the blueprint before saving, and changing the blueprint creates a new version while started attempts keep theirs.
- **Question types.** Multiple choice (single or select-all), matching (with distractors), and short answer (graded by a reviewer against a rubric). Prompts, options and matching items can include images, which are stored privately in the database and served only to the candidate answering that question.
- **Control questions.** Attention checks, calibration anchors and AI-assistance checks look like any other question and never appear before question 5. Attention and AI-assistance checks aren't scored and are reported to reviewers as advisory flags. Anchors are scored and reported separately, so results stay comparable across candidates.
- **Timing.** Each exam has an overall limit, and questions can have their own limits. Deadlines are enforced on the server, and questions are shown one at a time with no going back.
- **Easy access, verified identity.** Each candidate gets a single-use link and confirms their identity with Google, GitHub or your OIDC provider, using the invited email address.
- **Hiring team SSO.** Admins sign in through your IdP. Admin access comes from an email or domain allowlist.
- **Invitation email.** Invitations can be sent by SMTP with an optional note. A lost link can be replaced ("Re-send" or "New link"), which disables the old one.
- **Question editor.** Create and edit questions in the browser, or bulk-import JSON. "Preview as candidate" shows a question exactly as candidates see it. Attempts keep a frozen copy of their questions, so later edits never change past results.
- **Review.** Multiple-choice and matching questions are scored automatically. Reviewers grade short answers, can override any score, add notes, see informational integrity signals (tab switches and pastes), and export CSV.
- **Data retention.** Candidate data older than `RETENTION_DAYS` is purged daily, and admins can erase a single candidate on request. Abandoned attempts are closed automatically.

See [SECURITY.md](SECURITY.md) for the threat model. Because this repo is public, **real question banks are never committed**: not their answer keys, and not their prompts, because a published prompt can be researched in advance. Real banks live outside git (by convention in `private/question_bank.json`, which is ignored and blocked by a pre-commit hook) and are imported at runtime. `data/sample_questions.json` is a short demonstration bank whose questions belong only to `sample-*` roles, so they can never be drawn into a real exam.

## Quick start (Docker)

```bash
cp .env.example .env          # fill in SECRET_KEY, POSTGRES_PASSWORD, ADMIN_EMAILS, an OAuth provider
docker compose up -d --build  # applies schema.sql on start
docker compose exec web flask import-questions data/sample_questions.json   # demo bank (sample-* roles)
```

To load the real bank, upload it from **Admin → Questions → Import**, or copy it into the container and import it:

```bash
docker compose cp private/question_bank.json web:/tmp/question_bank.json
docker compose exec web flask import-questions /tmp/question_bank.json
```

A bank that references images by path must be imported with its directory, because image paths are relative to the bank file: `docker compose cp private/. web:/tmp/bank` and then `docker compose exec web flask import-questions /tmp/bank/question_bank.json`. The copy lives in the container's temporary storage only; the images are kept in the database.

Compose runs four services: `web`, `db` (Postgres), `redis` (shared rate-limit counters only) and `maintenance` (the daily retention job). The app listens on `127.0.0.1:8000`. In production, put a TLS-terminating reverse proxy in front of it. With Caddy, `screening.example.com { reverse_proxy 127.0.0.1:8000 }` is enough. Then set `TRUSTED_PROXIES=1` and `PUBLIC_BASE_URL=https://screening.example.com`.

For plain-http local testing, set `SESSION_COOKIE_SECURE=0` and `PUBLIC_BASE_URL=http://localhost:8000`.

### Configure sign-in

Register an OAuth app with each provider you want to use. Its redirect URI is `{PUBLIC_BASE_URL}/auth/<provider>/callback`.

| Provider | Where | Env vars |
|---|---|---|
| Google | Google Cloud Console → Credentials → OAuth client (Web) | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` |
| GitHub | Settings → Developer settings → OAuth Apps | `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` |
| OIDC (Okta, Auth0, Entra ID, Keycloak, ...) | Your IdP | `OIDC_DISCOVERY_URL`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_DISPLAY_NAME` |

`ADMIN_PROVIDERS` (default `oidc,google`) and `CANDIDATE_PROVIDERS` (default `google,github,oidc`) control which buttons each audience sees.

### Configure email (optional)

Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY` (`starttls`/`ssl`), `SMTP_USERNAME`, `SMTP_PASSWORD`, `MAIL_FROM` and `ORG_NAME`. Any transactional provider works (SES, Postmark, SendGrid, Mailgun, Microsoft 365, Google Workspace SMTP relay). Without these settings, the app shows the links so you can send them yourself. Emails are plain text and contain the candidate's personal link, so use a provider that supports TLS.

## Workflow

1. **Add questions.** Use Admin → Questions → New question, import JSON from the same page, or run `flask import-questions bank.json`. The format is in [docs/question-format.md](docs/question-format.md).
2. **Create an exam.** Choose a role, the total time, an optional per-question default, the question order, and the blueprint allocations. Each allocation shows how many active questions match it.
3. **Invite candidates.** Paste `email, Name` lines, and tick "Email each candidate" if SMTP is configured. Each link is also shown to you once. Links expire after `INVITE_TTL_DAYS`, and can be replaced or revoked at any time.
4. **Candidate takes the exam.** They open the link, sign in to verify their email, read the instructions, then start. If they get disconnected, the same link resumes the exam.
5. **Review.** The dashboard lists attempts awaiting review. Grade short answers, adjust scores, mark the review complete, and export CSV. The review page and the CSV include per-area subtotals.
6. **Clean up.** Use "Delete data" on a candidate to honor an erasure request. Everything older than `RETENTION_DAYS` is purged automatically. You can preview a purge with `flask purge-candidates --dry-run`.

## Development

The project uses [uv](https://docs.astral.sh/uv/) for dependencies, [ruff](https://docs.astral.sh/ruff/) for linting and formatting (including its `S` security rules), [ty](https://docs.astral.sh/ty/) for type checking, and pytest for tests. All tool settings live in `pyproject.toml`, and exact versions are pinned in `uv.lock`.

```bash
uv sync                                     # create .venv with runtime + dev dependencies
uv run pre-commit install --install-hooks   # lint/format/type-check on commit, tests on push

# Disposable database for the integration tests (unit tests run without it)
docker run -d --rm --name screening-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=screening_test -p 127.0.0.1:55432:5432 postgres:19-alpine
export TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/screening_test

uv run pytest                       # unit + integration tests
uv run ruff check --fix             # lint (includes security rules)
uv run ruff format                  # format
uv run ty check                     # type check
uv run pre-commit run --all-files   # everything CI's lint job runs
```

- **Dependencies:** `uv add <package>` (runtime) or `uv add --dev <package>`, then commit `pyproject.toml` and `uv.lock` together. Don't edit `uv.lock` by hand. The `uv-lock` pre-commit hook rejects a lock that's out of sync.
- **7-day cooling-off period:**
  - uv never resolves a package file uploaded in the last 7 days (`exclude-newer = "7 days"` in `pyproject.toml`). Dependabot waits the same 7 days before proposing updates for Python packages, GitHub Actions and Docker images.
  - The uv version pinned in the `Dockerfile` and `.pre-commit-config.yaml` must be at least 7 days old too.
  - Container images are pinned by digest (`name:tag@sha256:…`), so builds can't silently pick up a new image. Dependabot proposes new digests after the same 7 days. Tags name the exact release with a plain `-alpine` suffix (for example `redis:8.12.2-alpine`), so the pinned version is visible and Dependabot's pull request titles show real version changes. An Alpine-only rebuild of the same release keeps its tag, so its pull request shows the same version on both sides. The Postgres image in `.github/workflows/ci.yml` must match the one in `docker-compose.yml` by hand, because Dependabot doesn't update workflow service containers.
  - If `uv add` can't find a version that's just been released, wait. For an urgent security fix, add `exclude-newer-package = { <name> = false }` under `[tool.uv]` and remove it after 7 days.
- **Dependency audit:** `uv export --frozen --no-dev --no-hashes --format requirements-txt | uv run pip-audit -r /dev/stdin --disable-pip --no-deps` (CI runs this too).
- **Pre-commit hooks:** besides ruff and ty, the hooks block committing `.env` files and question banks, even with `git add -f`.

- **Configuration:** the app reads configuration only from the process environment and never loads `.env` files on its own, so tests and tools never pick up deployment secrets by accident. Docker Compose passes `.env` to the containers explicitly. To run a command outside Compose against a specific env file, pass it on purpose, for example `uv run --env-file .env.dev flask init-db`. Keep separate env files for local development and deployment.

Other CLI commands, run as `uv run --env-file <file> flask <command>` locally: `init-db`, `add-admin you@example.com`, and `purge-candidates [--days N] [--dry-run]`.

### Layout

```bash
app/
  __init__.py     # app factory, home + /healthz routes, error pages, CLI commands
  config.py       # all settings from environment variables
  db.py           # psycopg2 pool + transaction helper (raw SQL, %s params only), audit log
  security.py     # CSRF, rate limiting, CSP/headers, tokens, sessions, access decorators
  auth.py         # Google / GitHub / OIDC sign-in for admins and candidates
  questions.py    # bank validation, per-attempt shuffling, grading, editor form conversion
  exams.py        # attempt lifecycle, server-side timing, overdue sweeper
  mailer.py       # plain-text invitation email over SMTP
  retention.py    # retention purge and per-candidate erasure
  candidate.py    # invite → verify → exam routes
  admin.py        # question bank, exams, invites, review, export
  templates/      # Jinja pages: admin/, candidate/, shared _question_fields.html
  static/         # css/ and js/ (no inline scripts or styles; the CSP forbids them)
tests/            # pytest: unit tests, plus integration tests when TEST_DATABASE_URL is set
docs/
  question-format.md      # question bank JSON format
data/
  sample_questions.json   # public demonstration bank (sample-* roles only; real banks stay in private/, outside git)
schema.sql        # idempotent schema
wsgi.py           # gunicorn entry point (wsgi:app)
pyproject.toml    # dependencies + ruff, ty and pytest settings
uv.lock           # exact pinned versions (managed by uv)
.pre-commit-config.yaml   # ruff, ty, lockfile and secret/question-bank guards; pytest on push
Dockerfile        # uv build stage → slim non-root runtime image
docker-compose.yml        # web, db, redis, maintenance
```

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) before opening an issue or pull request. Security problems go through the private reporting process in [SECURITY.md](SECURITY.md).

Released under the [MIT License](LICENSE).
