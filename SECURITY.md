# Security

## Reporting a vulnerability

Please **don't open a public issue** for security problems. Use GitHub's [private vulnerability reporting](../../security/advisories/new) for this repository instead. We aim to acknowledge reports within a few days.

## Threat model and controls

This repository is public, so the design assumes attackers can read all of the code. Nothing secret lives in git.

| Risk | Control |
|---|---|
| Candidates finding answer keys or prompts in advance | Real question banks (prompts and answer keys) are kept in `private/`, imported at runtime, and never committed. The public demonstration bank uses `sample-*` roles only, so its questions cannot appear in a real exam. Questions that were ever public, including in git history, are treated as exposed and retired. `.gitignore` blocks `data/*`, `private/` and `*.bank.json`. Answer keys are stored apart from candidate-visible payloads and are never rendered to candidates. |
| Inferring answers from page source | Options are shuffled for each attempt and relabelled with random opaque ids. Submitted ids are mapped back on the server, and unknown ids are dropped. |
| Shared or forwarded invite links | Each link is bound to the invited email. The candidate must sign in with Google, GitHub or OIDC with a *verified* email that matches. The first verified account is then bound to the invite, and later sign-ins must use that same account. |
| Stolen invite database | Only SHA-256 hashes of 256-bit tokens are stored. Links are shown to the admin exactly once. |
| Token leakage via history or Referer | `/i/<token>` immediately redirects to a token-less URL. `Referrer-Policy: no-referrer` is set on every page. |
| Link enumeration | 256-bit tokens. Unknown, expired and revoked links return identical 404s. `/i/` is rate-limited. |
| Timer tampering | All deadlines use the database clock and are enforced on the server. The browser countdown is only a display. Late answers are discarded, and there is a small grace period for network latency. |
| Replaying or reordering answers | Answers are accepted only for the current question. Questions can't be revisited, and row locks serialize concurrent requests. |
| CSRF | Flask-WTF `CSRFProtect` on every POST. The integrity-signal endpoint uses the `X-CSRFToken` header. |
| XSS | Jinja auto-escaping, a strict CSP (`script-src 'self'`, no inline script or style), and a test that keeps templates free of inline handlers. |
| Clickjacking | `frame-ancestors 'none'` and `X-Frame-Options: DENY`. |
| Session fixation or theft | The session is replaced on every login. Cookies are `__Host-` prefixed, `Secure`, `HttpOnly` and `SameSite=Lax`, and sessions expire after 8 hours. |
| Admin privilege drift | Admin access comes from an allowlist (env and DB) and is re-checked on every request, so removing an admin takes effect immediately. |
| SQL injection | Raw SQL with `%s` parameters only. Ruff's bandit-derived `S` rules run on every commit and in CI. |
| Sensitive data in caches | `Cache-Control: no-store` on all non-static responses. |
| CSV/formula injection | Exported cells that start with `= + - @` are prefixed with `'`. |
| Email header injection | Control characters are stripped from names and titles. Python's `EmailMessage` rejects CR/LF in headers, and lines that don't parse as an email address are rejected before anything is sent. Emails are plain text only. |
| Lost or leaked links | "New link" / "Re-send" rotates the token hash, so the old link stops working immediately. The identity binding is kept. |
| Image leaks or unsafe images | Question images are stored in the database, never under `static/`. Their stored names are content hashes, and descriptive metadata is stripped on upload, so neither a name nor embedded text can reveal an answer. Candidates fetch images only by tokens unique to their attempt, and only while that question is on screen. Only PNG, JPEG and WebP are accepted, identified by their content; SVG is rejected. Image responses carry an exact content type, `nosniff`, a generic file name, `Cache-Control: no-store` and `default-src 'none'`. |
| Identifying control questions | Control questions render with the same markup, timing, shuffling and opaque ids as every other question. Which questions are controls, and the signals that suggest AI assistance, are stored only in private banks and the database and never reach candidate pages. Candidates are told only that the exam includes quality checks. |
| Retroactive grading changes | Each attempt keeps a frozen copy of its questions (prompt, options, answer key, points). Editing or re-importing the bank never changes what a candidate saw or how they were scored. |
| Over-retention of personal data | `RETENTION_DAYS` purges invites, attempts, answers and candidate activity-log entries. The compose `maintenance` service runs this daily. Admins can erase a single candidate at any time. |
| Rate-limit bypass across workers | Counters live in Redis, which compose sets up, so the limits apply to every worker and container. If Redis goes down the app keeps serving instead of failing exams. |
| Vulnerable dependencies | Exact versions are pinned in `uv.lock`. Dependabot (uv ecosystem) raises update PRs, and `pip-audit` runs in CI against the exported lockfile. |
| Container escape impact | Non-root user, read-only filesystem, `no-new-privileges`, and the database isn't exposed to the host. |

## What the integrity signals are (and aren't)

Tab switches, window blur and pastes are recorded in the attempt's activity log for reviewers. They're **informational only**. Nothing is penalized automatically, and candidates are told up front that these events are noted. This isn't proctoring, and it can't stop someone from using a second device.

Control question results (failed attention checks, observed AI-assistance signals) are advisory in the same way. They're shown to reviewers next to the answers and never reject or score down a candidate automatically. Attention and AI-assistance checks are excluded from the score.

## Operator checklist

- Set a random `SECRET_KEY` of at least 32 bytes, and set `PUBLIC_BASE_URL`. Without `PUBLIC_BASE_URL`, invite links are built from the request's Host header.
- Terminate TLS at a reverse proxy, set `TRUSTED_PROXIES=1`, and keep `SESSION_COOKIE_SECURE=1`.
- Outside compose, point `RATELIMIT_STORAGE_URI` at Redis so rate limits are shared.
- Use an SMTP provider with TLS (`SMTP_SECURITY=starttls` or `ssl`), and set up SPF/DKIM for `MAIL_FROM`'s domain so invitations don't land in spam.
- Restrict `ADMIN_PROVIDERS` to your company IdP where possible.
- Back up Postgres, and set `RETENTION_DAYS` to match your hiring-records policy. Backups keep deleted data until they rotate out.
