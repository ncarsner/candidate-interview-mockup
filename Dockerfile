# syntax=docker/dockerfile:1

# --- Build: resolve the locked environment with uv --------------------------------
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/srv/.venv

WORKDIR /srv
COPY pyproject.toml uv.lock .python-version ./
# --locked: fail rather than silently re-resolve if uv.lock is stale.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

# --- Runtime: just Python, the venv and the app (no uv, no build tools) -------------
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/srv/.venv/bin:$PATH" \
    FLASK_APP=wsgi.py

WORKDIR /srv
COPY --from=build /srv/.venv /srv/.venv
COPY schema.sql wsgi.py ./
COPY app ./app
COPY data/sample_questions.json ./data/sample_questions.json

# Run as an unprivileged user with a read-only code tree.
RUN useradd --system --uid 10001 --no-create-home appuser
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/healthz')"
# Hosting platforms such as Heroku and Render assign the listening port through $PORT; 8000 is the default elsewhere. exec keeps gunicorn as PID 1 so it receives stop signals.
CMD ["sh", "-c", "exec gunicorn wsgi:app --bind 0.0.0.0:${PORT:-8000} --workers 2 --threads 4 --worker-class gthread --access-logfile - --no-control-socket"]
