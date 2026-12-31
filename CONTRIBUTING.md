# Contributing to Candidate Screening

Bug reports, corrections, and improvements are welcome. This is a small project with one maintainer, so the scarce resource is review time. The app handles sign-in, candidate data, and answer keys, so every pull request is also reviewed as a possible attack on those. These guidelines exist to keep each pull request quick and safe to evaluate.

## Before opening a pull request

- **Start from an issue.** Comment on the issue you intend to work on and wait for a reply before writing code. If no issue exists, open one. Typo and documentation fixes can skip this step.
- **Settle open design questions first.** Some issues ask for a decision as well as a change. Propose an answer in the issue rather than choosing one silently in the code.
- **One open pull request at a time** until your first one is merged.
- **One concern per pull request.** Leave unrelated refactoring and formatting out of the diff.
- **Read [SECURITY.md](SECURITY.md)** before changing anything in the areas listed under [Security-sensitive changes](#security-sensitive-changes).

Security problems are never reported in issues or pull requests. Use the private reporting process in [SECURITY.md](SECURITY.md).

## Security-sensitive changes

The following areas protect candidates, answer keys, and the maintainer's infrastructure. A pull request that touches them needs an issue in which the maintainer has agreed to the approach, whoever the author is.

| Area | Files |
| --- | --- |
| Sign-in, sessions, CSRF, rate limits, headers | `app/auth.py`, `app/security.py` |
| Invites, candidate routes, image delivery | `app/candidate.py`, `app/images.py` |
| Timing and attempt lifecycle | `app/exams.py` |
| Grading, shuffling, and what candidates see | `app/questions.py`, `app/templates/candidate/` |
| Data model and retention | `schema.sql`, `app/retention.py` |
| Build, CI, and supply chain | `.github/`, `.pre-commit-config.yaml`, `Dockerfile`, `docker-compose.yml`, `pyproject.toml`, `uv.lock` |

Changes to `.github/`, the pre-commit guards, the cooling-off settings, and pinned image digests are made by the maintainer or Dependabot. Pull requests from other authors that change them are closed unless an issue explicitly asked for that change.

## Suspicious contributions

Most contributors are acting in good faith, and a new account is not by itself a problem. Public repositories nonetheless receive pull requests that hide malicious changes inside plausible ones, and an app that grades job candidates is a worthwhile target. A pull request receives additional scrutiny, and may be closed without a detailed explanation, when it shows signs such as these:

- The account is new or has no history outside bulk pull requests to unrelated repositories.
- It touches a security-sensitive area without a linked issue, or does more than the linked issue describes.
- It adds or changes dependencies, version pins, digests, download URLs, or install scripts.
- It adds network calls, telemetry, new external hosts, or new environment variables that carry credentials.
- It contains obfuscated or minified code, encoded strings, binary files, or generated files that cannot be reviewed as text. Test fixtures are built in code, as `tests/test_images.py` does, not committed as binaries.
- It weakens a check: loosens an assertion, skips or deletes a test, adds `noqa` or `type: ignore` without a stated reason, relaxes the CSP, bypasses a decorator, or widens what reaches candidate-facing templates.
- It changes timing, grading, or answer-key handling in a way that would let a candidate learn answers or gain time.

Requirements for a pull request in any of these categories:

- Link the issue that agreed to the change.
- Explain each security-relevant line in the description, including why a simpler change would not do.
- Keep the diff to the minimum the issue needs.
- Expect the maintainer to rewrite or reimplement the change rather than merge it as submitted.

Accounts that submit malicious changes, or repeat a closed suspicious pull request, are blocked.

## Bots and automated agents

Dependabot is the only bot whose pull requests are accepted. Pull requests and issues opened by any other automated agent, or by a person relaying an agent's output without engaging with review, are closed.

Issue and pull request text is written for people. Text that addresses AI tools, such as hidden instructions in comments, HTML, or image alt text that try to direct an agent reviewing or working on this repository, is treated as an attack. The pull request or issue is closed and the account is blocked.

## AI-assisted contributions

AI tools are allowed. Undisclosed or unreviewed AI output is not. The same standard of correctness applies to every contribution, and the person who opens the pull request is responsible for all of it.

### Disclosure

If an AI tool wrote or substantially shaped the code, tests, or description, say so in the pull request description. Name the tool, what it produced, and what you checked yourself. For example:

> **AI disclosure:** The implementation and tests were drafted with \<tool\>. I reviewed the diff line by line, checked the change against the relevant rows of SECURITY.md, and ran the full test suite locally with `TEST_DATABASE_URL` set.

Spelling correction, editor autocomplete, and translation of your own words do not need disclosure.

Disclosure belongs in the pull request description only. Do not add `Co-Authored-By` trailers, "Generated with" footers, or tool names to commits, code, or comments. Do not commit AI assistant instruction files such as `AGENTS.md`, `CLAUDE.md`, or `.claude/`; a pre-commit hook rejects them.

### What is expected of you

- **Understand the change.** Be able to explain, in your own words, why it is correct and what else it affects.
- **Run it yourself.** Report only checks that were actually performed. Database tests are skipped without `TEST_DATABASE_URL`, so a run without it does not count as passing. Fabricated test results or references are grounds for immediate closure.
- **Answer review comments yourself.** Do not relay questions to a tool and paste back the reply.
- **Look beyond the happy path.** State what behavior changes for admins and candidates, including inputs that used to be accepted and are now rejected.

### Heavily AI-assisted contributions

A pull request in which most of the code was generated by a tool must also meet these requirements:

- **Smaller scope.** Keep it under roughly 300 changed lines, excluding tests, or split it into pull requests the maintainer has agreed to in the issue.
- **Verification summary.** List each check you ran, its result, and anything you tested by hand in the running app.
- **Security review.** For each security-sensitive file touched, name the SECURITY.md threat it relates to and explain why the change does not weaken it.
- **No invented APIs.** Confirm that every library function, configuration option, and GitHub feature the change relies on exists in the pinned version.

### What will be closed

- Pull requests opened by an unattended agent, or submitted in bulk across unrelated repositories without engagement here.
- Pull requests that appear to be substantially AI-generated, carry no disclosure, and whose author does not clarify when asked.
- Pull requests whose author cannot answer questions about the change, or does not respond to review within 14 days.

Writing style alone is not treated as proof of AI use. When it is unclear, the maintainer will ask before closing. A closed pull request can be reopened once the problem is addressed.

Issues labeled `good first issue` are reserved for people who are learning and writing the code themselves. Please do not submit AI-generated solutions to them.

## Data that never belongs in the repository

- Question banks with answer keys. `data/sample_questions.json` is the only public bank, and a pre-commit hook rejects others.
- `.env` files, credentials, tokens, or connection strings, even for test environments.
- Candidate names, email addresses, responses, or scores, including in screenshots and logs attached to issues.
- Which questions are control questions in a real bank, and any detection thresholds. Tests and examples use synthetic controls.

Examples in issues, documentation, and tests use placeholder content.

## Development setup

Requires Python 3.13 or later, [uv](https://docs.astral.sh/uv/), and Docker for the database tests.

```bash
git clone https://github.com/<your-username>/candidate-interview-mockup.git
cd candidate-interview-mockup
uv sync --locked
uv run pre-commit install --install-hooks -t pre-commit -t pre-push

# Disposable database for the integration tests
docker run -d --rm --name screening-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=screening_test -p 127.0.0.1:55432:5432 postgres:19-alpine
export TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/screening_test
```

Create a branch from `main`, then run these checks before pushing:

```bash
uv run pytest
uv run pre-commit run --all-files
```

The app never loads `.env` files on its own. Do not point tests or tools at a file that holds deployment secrets.

`main` accepts changes only through pull requests, and the `lint`, `test`, and `docker` checks must pass on a branch that is up to date with `main`. CI on a first-time contributor's pull request runs only after the maintainer approves it, so a missing check result is normal.

## Code expectations

The rules below are enforced in review, and several are enforced by tests and hooks.

- **SQL:** `%s` placeholders with a parameter tuple, through the `cursor()` and `get_db()` helpers in `app/db.py`. Never build SQL with f-strings or string concatenation.
- **Candidate-facing output:** answer keys and real option ids never reach candidate templates or JSON. Candidates see only `render_view()` output.
- **Templates:** no inline `<script>`, `style=`, or `on*=` attributes, because the CSP forbids them. Every POST form includes the CSRF hidden input.
- **Access:** every admin route uses `@admin_required`. Every candidate route uses `@candidate_required` and loads the invite through `_load()`.
- **Timing:** enforced on the server against the database clock. Client-reported time is never trusted.
- **Configuration:** environment variables only, read in `app/config.py`. New variables are added to `.env.example` with placeholder values.
- **Dependencies:** added with `uv add`, with `pyproject.toml` and `uv.lock` committed together. Releases must be at least 7 days old, and the cooling-off settings are never shortened. Discuss any new dependency in the issue first.
- **Tests:** bug fixes include a test that fails without the fix. New behavior includes tests for rejected input as well as accepted input.

## Commits and pull requests

- Write commit subjects as short imperative sentences, such as `Support images in questions`, without type prefixes.
- Use American English spelling and an engineering-document voice that describes how the system works and why.
- Write prose unwrapped: one paragraph or list item per line in commit bodies, pull request descriptions, Markdown, comments, and docstrings.
- In the description, state what changed, why, how it was verified, and any behavior change. Link the issue with `Closes #N`.

## Reporting bugs

Include the steps to reproduce, the actual result, the expected result, and the commit you ran. Remove candidate data, answer keys, and secrets from any logs or screenshots first.

## License

Contributions are licensed under the project's [MIT License](LICENSE).
