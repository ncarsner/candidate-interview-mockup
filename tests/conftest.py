"""Test fixtures.

Unit tests run anywhere. Integration tests need a disposable PostgreSQL database:
    docker run -d --rm -e POSTGRES_PASSWORD=test -e POSTGRES_DB=screening_test -p 127.0.0.1:55432:5432 postgres:19-alpine
    export TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/screening_test
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL")
SAMPLE = Path(__file__).resolve().parent.parent / "data" / "sample_questions.json"


@pytest.fixture(scope="session")
def app():
    if not TEST_DB:
        pytest.skip("TEST_DATABASE_URL not set; skipping integration tests")
    from app import create_app
    from app.db import get_db, init_schema

    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "x" * 64,
            "DATABASE_URL": TEST_DB,
            "WTF_CSRF_ENABLED": False,
            "SESSION_COOKIE_SECURE": False,
            "RATELIMIT_ENABLED": False,
            "ADMIN_EMAILS": ["boss@example.com"],
            "ADMIN_EMAIL_DOMAINS": [],
            "PUBLIC_BASE_URL": "https://screening.test",
        }
    )
    with app.app_context():
        with get_db() as conn, conn.cursor() as cur:
            cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        init_schema()
    return app


@pytest.fixture
def db(app):
    from app.db import cursor
    from app.questions import normalize_bank, upsert_bank

    with app.app_context():
        with cursor() as cur:
            cur.execute(
                "TRUNCATE audit_events, attempt_questions, attempts, invites, blueprint_allocations, "
                "blueprint_versions, exams, question_roles, questions, images, areas, roles, admins RESTART IDENTITY CASCADE"
            )
            upsert_bank(cur, *normalize_bank(json.loads(SAMPLE.read_text())))
        yield cursor


@pytest.fixture
def client(app, db):
    return app.test_client()


def make_exam(
    db,
    allocations: list[dict[str, Any]] | None = None,
    ordering="shuffled",
    controls: dict[str, Any] | None = None,
    **overrides,
):
    """Create an exam with blueprint version 1.

    `controls` may set `control_types`, `control_every`, `control_earliest` and `anchors` (question external ids).

    Without `allocations`, the blueprint is one allocation built from the legacy-style `kinds`, `categories` (area names) and `levels` filters and `question_count`. Each allocation is a dict with `count` and optional `areas` (slugs), `kinds` and `levels`.
    """
    exam = {
        "title": "Analyst screen",
        "role": "sample-analyst",
        "question_count": 3,
        "time_limit_minutes": 30,
        "default_question_seconds": None,
        "kinds": ["multiple_choice"],
        "categories": [],
        "levels": [],
    }
    exam.update(overrides)
    with db() as cur:
        if allocations is None:
            cur.execute("SELECT slug FROM areas WHERE name = ANY(%s)", (exam["categories"],))
            allocations = [
                {
                    "areas": [r["slug"] for r in cur.fetchall()],
                    "kinds": exam["kinds"],
                    "levels": exam["levels"],
                    "count": exam["question_count"],
                }
            ]
        cur.execute(
            "INSERT INTO exams (title, role_id, question_count, time_limit_minutes, default_question_seconds, created_by) "
            "SELECT %s, id, %s, %s, %s, 'test' FROM roles WHERE slug = %s RETURNING id",
            (
                exam["title"],
                sum(a["count"] for a in allocations),
                exam["time_limit_minutes"],
                exam["default_question_seconds"],
                exam["role"],
            ),
        )
        exam_id = cur.fetchone()["id"]
        c = controls or {}
        cur.execute(
            "INSERT INTO blueprint_versions (exam_id, version, ordering, control_types, control_every, control_earliest, "
            "anchor_ids, created_by) SELECT %s, 1, %s, %s, %s, %s, "
            "coalesce((SELECT array_agg(id) FROM questions WHERE external_id = ANY(%s)), '{}'), 'test' RETURNING id",
            (
                exam_id,
                ordering,
                c.get("control_types", []),
                c.get("control_every"),
                c.get("control_earliest", 5),
                c.get("anchors", []),
            ),
        )
        blueprint_id = cur.fetchone()["id"]
        for position, a in enumerate(allocations, 1):
            cur.execute(
                "INSERT INTO blueprint_allocations (blueprint_id, position, area_ids, kinds, levels, count) "
                "SELECT %s, %s, coalesce(array_agg(id), '{}'), %s, %s, %s FROM areas WHERE slug = ANY(%s)",
                (blueprint_id, position, a.get("kinds", []), a.get("levels", []), a["count"], a.get("areas", [])),
            )
        cur.execute("UPDATE exams SET blueprint_id = %s WHERE id = %s", (blueprint_id, exam_id))
        return exam_id


def make_invite(db, exam_id, email="cand@example.com", token="tok-" + "a" * 40, days=7):
    from datetime import timedelta

    from app.security import hash_token

    with db() as cur:
        cur.execute(
            "INSERT INTO invites (exam_id, email, candidate_name, token_hash, expires_at, created_by) "
            "VALUES (%s, %s, 'Cand', %s, now() + %s, 'test') RETURNING id",
            (exam_id, email, hash_token(token), timedelta(days=days)),
        )
        return cur.fetchone()["id"], token


def login_candidate(client, invite_id, email="cand@example.com", subject="github:1"):
    with client.session_transaction() as s:
        s.clear()
        s["candidate_invite_id"] = invite_id
        s["candidate_subject"] = subject
        s["candidate_email"] = email


def login_admin(client, email="boss@example.com"):
    with client.session_transaction() as s:
        s.clear()
        s["admin_email"] = email


def must_search(pattern, text, group=0):
    """re.search that fails the test clearly (instead of AttributeError) when nothing matches."""
    import re

    match = re.search(pattern, text)
    assert match is not None, f"pattern {pattern!r} not found"
    return match.group(group)
