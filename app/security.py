"""Cross-cutting security: CSRF, rate limiting, headers, and access decorators."""

import hashlib
import secrets
from functools import wraps

from flask import abort, g, redirect, request, session, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect

csrf = CSRFProtect()
limiter = Limiter(key_func=get_remote_address, default_limits=["300 per minute"])

# Strict CSP: no inline scripts or styles anywhere. All JS/CSS live in /static.
CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
        "form-action 'self'",
    ]
)


def set_security_headers(response):
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    # no-referrer: invite tokens must never leak to third parties via Referer.
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    if request.is_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    # Authenticated pages (exam content, answers, admin data) must not be cached.
    if not request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def new_token():
    """A high-entropy URL-safe token (256 bits)."""
    return secrets.token_urlsafe(32)


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).digest()


def login_session(**values):
    """Replace the session wholesale on any privilege change (prevents fixation)."""
    session.clear()
    session.permanent = True
    session.update(values)


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        email = session.get("admin_email")
        if not email:
            return redirect(url_for("admin.login"))
        g.admin_email = email
        return view(*args, **kwargs)

    return wrapped


def candidate_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("candidate_invite_id") or not session.get("candidate_subject"):
            abort(403)
        return view(*args, **kwargs)

    return wrapped
