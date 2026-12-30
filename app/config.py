"""Configuration is read from the environment only. Never commit secrets."""

import os
from datetime import timedelta


def _bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _list(name):
    return [v.strip().lower() for v in os.environ.get(name, "").split(",") if v.strip()]


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY")
    DATABASE_URL = os.environ.get("DATABASE_URL")
    DB_POOL_MAX = int(os.environ.get("DB_POOL_MAX", "10"))

    # Base URL used to build invite links, e.g. https://screening.example.com
    PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")

    # Cookies: secure by default; only disable for local http development.
    SESSION_COOKIE_SECURE = _bool("SESSION_COOKIE_SECURE", True)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"  # Lax is required for the OAuth redirect back.
    SESSION_COOKIE_NAME = "__Host-session" if SESSION_COOKIE_SECURE else "session"
    PERMANENT_SESSION_LIFETIME = timedelta(hours=int(os.environ.get("SESSION_HOURS", "8")))

    WTF_CSRF_TIME_LIMIT = None  # tied to the session instead; exams can run long.

    # Question images (PNG, JPEG, WebP): the largest single image, and the total for one question's prompt and items.
    IMAGE_MAX_BYTES = int(os.environ.get("IMAGE_MAX_BYTES", str(1024 * 1024)))
    IMAGE_MAX_QUESTION_BYTES = int(os.environ.get("IMAGE_MAX_QUESTION_BYTES", str(4 * 1024 * 1024)))
    # Bounds question-bank uploads, answers and editor image uploads (one question's images plus the form).
    MAX_CONTENT_LENGTH = max(2 * 1024 * 1024, IMAGE_MAX_QUESTION_BYTES + 1024 * 1024)

    # Number of reverse proxies in front of the app (for correct client IP/scheme).
    TRUSTED_PROXIES = int(os.environ.get("TRUSTED_PROXIES", "0"))

    # Use redis://host:6379/0 to share limits across workers and hosts.
    RATELIMIT_STORAGE_URI = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")
    RATELIMIT_HEADERS_ENABLED = True
    # If Redis is unreachable, keep serving (an exam in progress matters more).
    RATELIMIT_SWALLOW_ERRORS = _bool("RATELIMIT_SWALLOW_ERRORS", True)

    # Outbound email for invitations. Sending is disabled unless SMTP_HOST is set.
    SMTP_HOST = os.environ.get("SMTP_HOST", "")
    SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
    SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "")
    SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
    # "starttls" (port 587), "ssl" (port 465), or "none" (local relay only).
    SMTP_SECURITY = os.environ.get("SMTP_SECURITY", "starttls").lower()
    SMTP_TIMEOUT = int(os.environ.get("SMTP_TIMEOUT", "15"))
    MAIL_FROM = os.environ.get("MAIL_FROM", "")
    MAIL_REPLY_TO = os.environ.get("MAIL_REPLY_TO", "")
    ORG_NAME = os.environ.get("ORG_NAME", "Our hiring team")

    # Candidate data retention: invites, attempts and answers older than this many days are deleted by `flask purge-candidates`. 0 disables purging.
    RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "0"))

    # Admin access: explicit emails and/or whole domains (e.g. your Workspace).
    ADMIN_EMAILS = _list("ADMIN_EMAILS")
    ADMIN_EMAIL_DOMAINS = _list("ADMIN_EMAIL_DOMAINS")

    # Exam timing.
    INVITE_TTL_DAYS = int(os.environ.get("INVITE_TTL_DAYS", "7"))
    ANSWER_GRACE_SECONDS = int(os.environ.get("ANSWER_GRACE_SECONDS", "5"))
    SHORT_ANSWER_MAX_CHARS = int(os.environ.get("SHORT_ANSWER_MAX_CHARS", "5000"))

    # OAuth / OIDC providers. A provider is enabled when its client id is set.
    GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")
    GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET")
    GITHUB_CLIENT_ID = os.environ.get("GITHUB_CLIENT_ID")
    GITHUB_CLIENT_SECRET = os.environ.get("GITHUB_CLIENT_SECRET")
    OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID")
    OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET")
    OIDC_DISCOVERY_URL = os.environ.get("OIDC_DISCOVERY_URL")
    OIDC_DISPLAY_NAME = os.environ.get("OIDC_DISPLAY_NAME", "Single sign-on")
    # Which providers each audience may use. Admins default to OIDC + Google.
    ADMIN_PROVIDERS = _list("ADMIN_PROVIDERS") or ["oidc", "google"]
    CANDIDATE_PROVIDERS = _list("CANDIDATE_PROVIDERS") or ["google", "github", "oidc"]
