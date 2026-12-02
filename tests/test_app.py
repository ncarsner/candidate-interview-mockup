"""Integration tests against a real PostgreSQL (see conftest.py)."""

import re

import pytest

from app import auth
from app.security import hash_token

from .conftest import login_admin, login_candidate, make_exam, make_invite, must_search


def _presentation(db, invite_id, position):
    with db() as cur:
        cur.execute(
            "SELECT aq.presentation, q.answer_key, q.kind FROM attempt_questions aq "
            "JOIN attempts a ON a.id = aq.attempt_id JOIN questions q ON q.id = aq.question_id "
            "WHERE a.invite_id = %s AND aq.position = %s",
            (invite_id, position),
        )
        return cur.fetchone()


def _correct_form(row):
    if row["kind"] == "multiple_choice":
        return {"choice": [t for t, real in row["presentation"]["options"] if real in row["answer_key"]["correct"]]}
    raise AssertionError("only MC used in these tests")


# --- Invitation links & identity --------------------------------------------


def test_unknown_expired_and_revoked_links_look_identical(client, db):
    exam_id = make_exam(db)
    _, expired = make_invite(db, exam_id, token="expired-" + "x" * 30, days=-1)
    revoked_id, revoked = make_invite(db, exam_id, token="revoked-" + "y" * 30)
    with db() as cur:
        cur.execute("UPDATE invites SET revoked_at = now() WHERE id = %s", (revoked_id,))
    for token in ("nope", expired, revoked):
        assert client.get(f"/i/{token}").status_code == 404


def test_invite_link_moves_token_out_of_url(client, db):
    invite_id, token = make_invite(db, make_exam(db))
    resp = client.get(f"/i/{token}")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/invite")
    with client.session_transaction() as s:
        assert s["pending_invite_id"] == invite_id
    assert token not in client.get("/invite").get_data(as_text=True)


def test_raw_token_is_never_stored(client, db):
    _, token = make_invite(db, make_exam(db))
    with db() as cur:
        cur.execute("SELECT token_hash FROM invites")
        assert bytes(cur.fetchone()["token_hash"]) == hash_token(token)


@pytest.fixture
def oauth_as(app, monkeypatch):
    """Simulate a provider callback returning the given identity."""
    app.config["GITHUB_CLIENT_ID"] = "test"
    app.config["GITHUB_CLIENT_SECRET"] = "test"
    if auth.oauth.create_client("github") is None:
        with app.app_context():
            auth.init_oauth(app)

    def run(client, identity, purpose="candidate"):
        monkeypatch.setattr(auth, "_fetch_identity", lambda name, c: identity)
        with client.session_transaction() as s:
            s["oauth_purpose"] = purpose
        return client.get("/auth/github/callback")

    return run


def ident(email="cand@example.com", subject="1"):
    return {"provider": "github", "subject": subject, "email": email, "name": "Cand"}


def test_candidate_must_verify_invited_email(client, db, oauth_as):
    invite_id, token = make_invite(db, make_exam(db))
    client.get(f"/i/{token}")
    resp = oauth_as(client, ident(email="someone-else@example.com"))
    assert resp.headers["Location"].endswith("/invite")
    with client.session_transaction() as s:
        assert "candidate_invite_id" not in s

    resp = oauth_as(client, ident())
    assert resp.headers["Location"].endswith("/exam")
    with client.session_transaction() as s:
        assert s["candidate_invite_id"] == invite_id
        assert "pending_invite_id" not in s


def test_invite_binds_to_first_identity(client, db, oauth_as):
    _, token = make_invite(db, make_exam(db))
    client.get(f"/i/{token}")
    oauth_as(client, ident(subject="1"))
    other = client.application.test_client()
    other.get(f"/i/{token}")
    resp = oauth_as(other, ident(subject="2"))  # same email, different account
    assert resp.headers["Location"].endswith("/invite")


def test_unverified_identity_rejected(client, db, oauth_as):
    _, token = make_invite(db, make_exam(db))
    client.get(f"/i/{token}")
    resp = oauth_as(client, None)
    assert resp.headers["Location"].endswith("/invite")


def test_admin_login_requires_allowlist(client, db, oauth_as):
    assert oauth_as(client, ident(email="rando@example.com"), purpose="admin").status_code == 403
    resp = oauth_as(client, ident(email="boss@example.com"), purpose="admin")
    assert resp.headers["Location"].endswith("/admin/")


# --- Taking the exam -----------------------------------------------------------


def test_full_attempt_scores_and_hides_keys(client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    login_candidate(client, invite_id)
    assert client.post("/exam/start").status_code == 302

    for position in (1, 2, 3):
        page = client.get("/exam/question").get_data(as_text=True)
        assert f"Question {position} of 3" in page
        row = _presentation(db, invite_id, position)
        # Real option ids never reach the browser.
        assert not re.search(r'value="o\d+"', page)
        resp = client.post(f"/exam/question/{position}", data=_correct_form(row))
        assert resp.status_code == 302

    assert client.get("/exam/question").headers["Location"].endswith("/exam/done")
    with db() as cur:
        cur.execute("SELECT status, max_score FROM attempts")
        att = cur.fetchone()
        cur.execute("SELECT sum(auto_score) AS s FROM attempt_questions")
        assert att["status"] == "submitted"
        assert cur.fetchone()["s"] == att["max_score"]


def test_replayed_answer_is_ignored(client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    login_candidate(client, invite_id)
    client.post("/exam/start")
    client.get("/exam/question")
    client.post("/exam/question/1", data={})  # wrong/blank answer
    row = _presentation(db, invite_id, 1)
    client.post("/exam/question/1", data=_correct_form(row))  # try again
    with db() as cur:
        cur.execute("SELECT auto_score FROM attempt_questions WHERE position = 1")
        assert cur.fetchone()["auto_score"] == 0


def test_late_answer_is_discarded(client, db):
    invite_id, _ = make_invite(db, make_exam(db, default_question_seconds=30))
    login_candidate(client, invite_id)
    client.post("/exam/start")
    client.get("/exam/question")
    with db() as cur:
        cur.execute("UPDATE attempt_questions SET deadline_at = now() - interval '1 minute' WHERE position = 1")
    row = _presentation(db, invite_id, 1)
    client.post("/exam/question/1", data=_correct_form(row))
    with db() as cur:
        cur.execute("SELECT timed_out, response, auto_score FROM attempt_questions WHERE position = 1")
        q = cur.fetchone()
    assert q["timed_out"]
    assert q["response"] is None
    assert q["auto_score"] == 0
    assert "Question 2 of 3" in client.get("/exam/question").get_data(as_text=True)


def test_exam_deadline_expires_attempt(client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    login_candidate(client, invite_id)
    client.post("/exam/start")
    with db() as cur:
        cur.execute("UPDATE attempts SET deadline_at = now() - interval '1 minute'")
    assert client.get("/exam/question").headers["Location"].endswith("/exam/done")
    with db() as cur:
        cur.execute("SELECT status FROM attempts")
        assert cur.fetchone()["status"] == "expired"


def test_cannot_restart_or_start_expired_invite(client, db):
    invite_id, _ = make_invite(db, make_exam(db), days=-1)
    login_candidate(client, invite_id)
    client.post("/exam/start")
    with db() as cur:
        cur.execute("SELECT count(*) AS n FROM attempts")
        assert cur.fetchone()["n"] == 0


def test_revoked_invite_kicks_candidate_out(client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    login_candidate(client, invite_id)
    client.post("/exam/start")
    with db() as cur:
        cur.execute("UPDATE invites SET revoked_at = now()")
    assert client.get("/exam/question").status_code == 410


def test_candidate_cannot_reach_admin(client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    login_candidate(client, invite_id)
    assert client.get("/admin/").headers["Location"].endswith("/admin/login")


def test_client_events_are_whitelisted(client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    login_candidate(client, invite_id)
    client.post("/exam/start")
    assert client.post("/exam/event", json={"event": "paste", "position": 1}).status_code == 200
    assert client.post("/exam/event", json={"event": "<script>"}).status_code == 400


# --- Admin ---------------------------------------------------------------------


def test_admin_invites_shown_once_and_hashed(client, db):
    exam_id = make_exam(db)
    login_admin(client)
    resp = client.post(f"/admin/exams/{exam_id}/invites", data={"candidates": "Ada@Example.com, Ada L", "days": "3"})
    page = resp.get_data(as_text=True)
    link = must_search(r'value="(https://screening\.test/i/[^"]+)"', page, 1)
    with db() as cur:
        cur.execute("SELECT email, token_hash FROM invites")
        inv = cur.fetchone()
    assert inv["email"] == "ada@example.com"
    assert bytes(inv["token_hash"]) == hash_token(link.rsplit("/", 1)[1])
    assert link not in client.get(f"/admin/exams/{exam_id}").get_data(as_text=True)


def test_removed_admin_loses_access_immediately(client, db):
    with db() as cur:
        cur.execute("INSERT INTO admins (email) VALUES ('temp@example.com')")
    login_admin(client, "temp@example.com")
    assert client.get("/admin/").status_code == 200
    with db() as cur:
        cur.execute("DELETE FROM admins")
    assert client.get("/admin/").status_code == 302


def test_manual_grading_bounds(client, db):
    invite_id, _ = make_invite(db, make_exam(db, kinds=["short_answer"], question_count=1))
    login_candidate(client, invite_id)
    client.post("/exam/start")
    client.get("/exam/question")
    client.post("/exam/question/1", data={"answer": "my answer"})
    with db() as cur:
        cur.execute("SELECT id FROM attempts")
        attempt_id = cur.fetchone()["id"]
    login_admin(client)
    assert "my answer" in client.get(f"/admin/attempts/{attempt_id}").get_data(as_text=True)
    client.post(f"/admin/attempts/{attempt_id}/grade", data={"score-1": "999"})
    client.post(f"/admin/attempts/{attempt_id}/grade", data={"score-1": "4", "finalize": "on"})
    with db() as cur:
        cur.execute("SELECT manual_score FROM attempt_questions")
        assert cur.fetchone()["manual_score"] == 4
        cur.execute("SELECT reviewed_by FROM attempts")
        assert cur.fetchone()["reviewed_by"] == "boss@example.com"


def test_csv_export_neutralizes_formulas(client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    with db() as cur:
        cur.execute("UPDATE invites SET candidate_name = '=HYPERLINK(\"evil\")'")
    login_candidate(client, invite_id)
    client.post("/exam/start")
    login_admin(client)
    body = client.get("/admin/exams/1/results.csv").get_data(as_text=True)
    assert "'=HYPERLINK" in body


def test_question_import_via_ui(client, db):
    import io

    login_admin(client)
    q = '{"id":"new-1","kind":"short_answer","prompt":"Hi","roles":["sample-analyst"],"area":"%s"}'
    for area in ("no-such-area", "sql"):
        bank = ('{"questions":[' + q % area + "]}").encode()
        resp = client.post(
            "/admin/questions/import",
            data={"bank": (io.BytesIO(bank), "b.json")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        with db() as cur:
            cur.execute("SELECT a.slug FROM questions q JOIN areas a ON a.id = q.area_id WHERE external_id = 'new-1'")
            row = cur.fetchone()
        if area == "sql":
            assert row["slug"] == "sql"
        else:
            assert "unknown areas" in resp.get_data(as_text=True)
            assert row is None


# --- Platform hardening ------------------------------------------------------


def test_security_headers(client):
    resp = client.get("/")
    csp = resp.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


def test_csrf_enforced(app, client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    login_candidate(client, invite_id)
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        assert client.post("/exam/start").status_code == 400
    finally:
        app.config["WTF_CSRF_ENABLED"] = False


def test_templates_have_no_inline_script_or_style():
    from pathlib import Path

    for path in (Path(__file__).resolve().parent.parent / "app" / "templates").rglob("*.html"):
        text = path.read_text()
        for forbidden in ("<script>", " style=", " onclick="):
            assert forbidden not in text, f"{path}: {forbidden}"


def test_every_page_renders(client, db):
    invite_id, token = make_invite(db, make_exam(db, kinds=[]))
    client.get(f"/i/{token}")
    assert client.get("/invite").status_code == 200
    login_candidate(client, invite_id)
    assert client.get("/exam").status_code == 200
    client.post("/exam/start")
    for _ in range(3):
        page = client.get("/exam/question")
        if page.status_code != 200:
            break
        client.post(must_search(r'action="(/exam/question/\d+)"', page.get_data(as_text=True), 1), data={"answer": "x"})
    assert client.get("/exam/done").status_code == 200
    login_admin(client)
    for url in (
        "/admin/",
        "/admin/questions",
        "/admin/questions?kind=matching&role=sample-analyst",
        "/admin/exams/new",
        "/admin/exams/1",
        "/admin/exams/1/edit",
        "/admin/attempts/1",
        "/admin/admins",
        "/admin/login",
        "/",
        "/nope",
        "/admin/questions/new",
        "/admin/questions/new?kind=matching",
        "/admin/questions/new?kind=short_answer",
        "/admin/questions/1/edit",
        "/admin/questions/1/preview",
        "/admin/questions/7/edit",
    ):
        resp = client.get(url, follow_redirects=True)
        assert resp.status_code in (200, 404), url
    resp = client.post(
        "/admin/exams/new", data={"title": "T", "role_id": "1", "a0_count": "500", "time_limit_minutes": "10"}
    )
    assert "count must be 1-200" in resp.get_data(as_text=True)
