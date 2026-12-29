"""Application factory."""

import json
import logging

import click
from flask import Blueprint, Flask, render_template, session
from werkzeug.middleware.proxy_fix import ProxyFix

from . import admin, auth, candidate
from .config import Config
from .db import cursor, init_pool, init_schema
from .exams import expire_overdue
from .questions import ImportErrorList, bank_image_loader, normalize_bank, upsert_bank
from .retention import run_retention
from .security import csrf, limiter, set_security_headers

main = Blueprint("main", __name__)


@main.route("/")
def index():
    return render_template("index.html")


@main.route("/healthz")
def healthz():
    with cursor() as cur:
        cur.execute("SELECT 1")
    return {"ok": True}


def create_app(overrides=None):
    app = Flask(__name__)
    app.config.from_object(Config)
    if overrides:
        app.config.update(overrides)

    if not app.config.get("SECRET_KEY") or len(app.config["SECRET_KEY"]) < 32:
        raise RuntimeError(
            "SECRET_KEY must be set to at least 32 random characters "
            "(python -c 'import secrets; print(secrets.token_hex(32))')."
        )
    if not app.config.get("DATABASE_URL"):
        raise RuntimeError("DATABASE_URL must be set.")
    if app.config["SESSION_COOKIE_SECURE"] is False:
        # __Host- prefix requires Secure; fall back for local http development.
        app.config["SESSION_COOKIE_NAME"] = "session"

    if app.config["TRUSTED_PROXIES"]:
        n = app.config["TRUSTED_PROXIES"]
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=n, x_proto=n, x_host=n)

    logging.basicConfig(level=logging.INFO)
    csrf.init_app(app)
    limiter.init_app(app)
    auth.init_oauth(app)
    init_pool(app)

    app.register_blueprint(main)
    app.register_blueprint(auth.bp)
    app.register_blueprint(candidate.bp)
    app.register_blueprint(admin.bp)
    app.after_request(set_security_headers)

    @app.context_processor
    def inject_user():
        return {"admin_email": session.get("admin_email"), "candidate_email": session.get("candidate_email")}

    for code, title, message in (
        (400, "Bad request", "That request couldn't be processed."),
        (403, "Forbidden", "You don't have access to this page."),
        (404, "Not found", "That page or invitation link doesn't exist or is no longer valid."),
        (409, "Conflict", "That action doesn't apply right now."),
        (410, "Unavailable", "This invitation has expired or was withdrawn."),
        (413, "Too large", "That upload is too large."),
        (429, "Slow down", "Too many requests. Please wait a minute and try again."),
        (500, "Something went wrong", "Please try again shortly."),
    ):
        app.register_error_handler(
            code, lambda e, c=code, t=title, m=message: (render_template("error.html", title=t, message=m), c)
        )

    _register_cli(app)
    return app


def _register_cli(app):
    @app.cli.command("init-db")
    def init_db_command():
        """Create tables (idempotent)."""
        init_schema()
        click.echo("Schema applied.")

    @app.cli.command("import-questions")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False))
    def import_questions_command(path):
        """Import a question bank JSON file (upserts by question id). Image paths are relative to the bank file."""
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        try:
            with cursor() as cur:
                counts = upsert_bank(cur, *normalize_bank(data, load_image=bank_image_loader(path)))
        except ImportErrorList as exc:
            for err in exc.errors:
                click.echo(f"error: {err}", err=True)
            raise SystemExit(1) from exc
        click.echo(f"Imported {counts['questions']} questions, {counts['roles']} roles, {counts['areas']} areas.")

    @app.cli.command("purge-candidates")
    @click.option("--days", type=int, default=None, help="Override RETENTION_DAYS.")
    @click.option("--dry-run", is_flag=True, help="Report what would be deleted without deleting.")
    def purge_candidates_command(days, dry_run):
        """Close abandoned attempts and delete candidate data older than the retention period."""
        days = app.config["RETENTION_DAYS"] if days is None else days
        with cursor() as cur:
            if days <= 0:
                click.echo(f"Retention disabled (RETENTION_DAYS=0); closed {expire_overdue(cur)} overdue attempts.")
                return
            result = run_retention(cur, days, dry_run=dry_run)
        click.echo(", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in result.items()))

    @app.cli.command("add-admin")
    @click.argument("email")
    def add_admin_command(email):
        """Grant admin access to an email address."""
        with cursor() as cur:
            cur.execute("INSERT INTO admins (email) VALUES (%s) ON CONFLICT DO NOTHING", (email.strip().lower(),))
        click.echo(f"{email} is an admin.")
