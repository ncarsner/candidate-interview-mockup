"""Delegated authentication via OAuth 2.0 / OpenID Connect (Authlib).

One callback URL per provider serves both audiences; the purpose ("admin" or "candidate") is kept server-side in the session, never in the URL, so it can't be tampered with and there is no open-redirect surface.
"""

from authlib.integrations.flask_client import OAuth
from flask import Blueprint, abort, current_app, flash, redirect, render_template, session, url_for

from .db import audit, cursor
from .security import limiter, login_session

oauth = OAuth()
bp = Blueprint("auth", __name__, url_prefix="/auth")

PROVIDER_LABELS = {"google": "Google", "github": "GitHub"}


def init_oauth(app):
    oauth.init_app(app)
    cfg = app.config
    if cfg.get("GOOGLE_CLIENT_ID"):
        oauth.register(
            "google",
            client_id=cfg["GOOGLE_CLIENT_ID"],
            client_secret=cfg["GOOGLE_CLIENT_SECRET"],
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256"},
        )
    if cfg.get("GITHUB_CLIENT_ID"):
        oauth.register(
            "github",
            client_id=cfg["GITHUB_CLIENT_ID"],
            client_secret=cfg["GITHUB_CLIENT_SECRET"],
            access_token_url="https://github.com/login/oauth/access_token",  # noqa: S106 - a URL, not a secret
            authorize_url="https://github.com/login/oauth/authorize",
            api_base_url="https://api.github.com/",
            client_kwargs={"scope": "read:user user:email"},
        )
    if cfg.get("OIDC_CLIENT_ID") and cfg.get("OIDC_DISCOVERY_URL"):
        oauth.register(
            "oidc",
            client_id=cfg["OIDC_CLIENT_ID"],
            client_secret=cfg["OIDC_CLIENT_SECRET"],
            server_metadata_url=cfg["OIDC_DISCOVERY_URL"],
            client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256"},
        )


def enabled_providers(purpose):
    allowed = current_app.config["ADMIN_PROVIDERS" if purpose == "admin" else "CANDIDATE_PROVIDERS"]
    providers = []
    for name in allowed:
        if oauth.create_client(name) is not None:
            label = PROVIDER_LABELS.get(name) or current_app.config["OIDC_DISPLAY_NAME"]
            providers.append((name, label))
    return providers


def _fetch_identity(name, client):
    """Return a normalized identity dict, or None if the provider didn't vouch for an email."""
    token = client.authorize_access_token()
    if name == "github":
        user = client.get("user", token=token).json()
        emails = client.get("user/emails", token=token).json()
        primary = next((e for e in emails if e.get("primary") and e.get("verified")), None)
        if not primary:
            return None
        return {
            "provider": "github",
            "subject": str(user["id"]),
            "email": primary["email"].strip().lower(),
            "name": user.get("name") or user.get("login") or "",
        }
    # OIDC providers: Authlib validates the ID token signature, issuer, audience and nonce.
    info = token.get("userinfo") or {}
    if not info.get("email") or info.get("email_verified") is not True:
        return None
    return {
        "provider": name,
        "subject": str(info["sub"]),
        "email": info["email"].strip().lower(),
        "name": info.get("name", ""),
    }


@bp.route("/<purpose>/<provider>/login")
@limiter.limit("20 per minute")
def login(purpose, provider):
    if purpose not in ("admin", "candidate"):
        abort(404)
    if provider not in dict(enabled_providers(purpose)):
        abort(404)
    if purpose == "candidate" and not session.get("pending_invite_id"):
        flash("Open your invitation link first.", "error")
        return redirect(url_for("main.index"))
    session["oauth_purpose"] = purpose
    redirect_uri = url_for("auth.callback", provider=provider, _external=True)
    return oauth.create_client(provider).authorize_redirect(redirect_uri)


@bp.route("/<provider>/callback")
@limiter.limit("20 per minute")
def callback(provider):
    client = oauth.create_client(provider)
    purpose = session.get("oauth_purpose")
    if client is None or purpose not in ("admin", "candidate"):
        abort(400)
    try:
        identity = _fetch_identity(provider, client)
    except Exception:
        current_app.logger.warning("OAuth callback failed for %s", provider, exc_info=True)
        identity = None
    if identity is None:
        flash("Sign-in failed or your account has no verified email address.", "error")
        return redirect(url_for("admin.login" if purpose == "admin" else "candidate.invite"))
    if purpose == "admin":
        return _finish_admin(identity)
    return _finish_candidate(identity)


def is_admin_email(email):
    cfg = current_app.config
    if email in cfg["ADMIN_EMAILS"]:
        return True
    if email.rsplit("@", 1)[-1] in cfg["ADMIN_EMAIL_DOMAINS"]:
        return True
    with cursor() as cur:
        cur.execute("SELECT 1 FROM admins WHERE email = %s", (email,))
        return cur.fetchone() is not None


def _finish_admin(identity):
    if not is_admin_email(identity["email"]):
        with cursor() as cur:
            audit(cur, identity["email"], "admin_login_denied", detail={"provider": identity["provider"]})
        session.clear()
        return render_template(
            "error.html", title="Not authorized", message="This account is not an administrator."
        ), 403
    login_session(admin_email=identity["email"], admin_name=identity["name"])
    with cursor() as cur:
        audit(cur, identity["email"], "admin_login", detail={"provider": identity["provider"]})
    return redirect(url_for("admin.dashboard"))


def mask_email(email):
    local, _, domain = email.partition("@")
    return f"{local[:1]}{'*' * max(len(local) - 1, 2)}@{domain}"


def _finish_candidate(identity):
    invite_id = session.get("pending_invite_id")
    with cursor() as cur:
        cur.execute(
            "SELECT id, email, identity_provider, identity_subject FROM invites "
            "WHERE id = %s AND revoked_at IS NULL AND expires_at > now()",
            (invite_id,),
        )
        invite = cur.fetchone()
        if invite is None:
            session.clear()
            return render_template(
                "error.html", title="Invitation unavailable", message="This invitation has expired or was withdrawn."
            ), 410
        if identity["email"] != invite["email"]:
            audit(
                cur,
                identity["email"],
                "candidate_email_mismatch",
                detail={"invite_id": invite["id"], "provider": identity["provider"]},
            )
            flash(f"Please sign in with the account for {mask_email(invite['email'])}.", "error")
            return redirect(url_for("candidate.invite"))
        bound = (invite["identity_provider"], invite["identity_subject"])
        if bound[0] and bound != (identity["provider"], identity["subject"]):
            audit(cur, identity["email"], "candidate_identity_mismatch", detail={"invite_id": invite["id"]})
            flash("Please sign in with the same account you used before.", "error")
            return redirect(url_for("candidate.invite"))
        if not bound[0]:
            cur.execute(
                "UPDATE invites SET identity_provider = %s, identity_subject = %s "
                "WHERE id = %s AND identity_provider IS NULL",
                (identity["provider"], identity["subject"], invite["id"]),
            )
            if cur.rowcount != 1:  # lost a race with another account binding first
                flash("Please sign in with the same account you used before.", "error")
                return redirect(url_for("candidate.invite"))
        audit(cur, identity["email"], "candidate_login", detail={"invite_id": invite["id"]})
    login_session(
        candidate_invite_id=invite["id"],
        candidate_subject=f"{identity['provider']}:{identity['subject']}",
        candidate_email=identity["email"],
    )
    return redirect(url_for("candidate.overview"))


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("main.index"))
