"""Email invitations, link reissue, question editing, and data retention."""

import re

import pytest

from app import admin as admin_module

from .conftest import login_admin, login_candidate, make_exam, make_invite, must_search


@pytest.fixture
def outbox(app, monkeypatch):
    sent = []
    app.config.update(SMTP_HOST="smtp.test", MAIL_FROM="Hiring <hiring@example.com>", ORG_NAME="Acme")

    def fake_send(messages):
        sent.extend(messages)
        return {
            m["To"].addresses[0].addr_spec: ("SMTPRecipientsRefused" if "bounce" in str(m["To"]) else None)
            for m in messages
        }

    monkeypatch.setattr(admin_module, "send", fake_send)
    yield sent
    app.config.update(SMTP_HOST="", MAIL_FROM="")


def _link_in(msg):
    return must_search(r"https://screening\.test/i/\S+", msg.get_content())


# --- Email ---------------------------------------------------------------------


def test_invites_are_emailed(client, db, outbox):
    exam_id = make_exam(db)
    login_admin(client)
    page = client.post(
        f"/admin/exams/{exam_id}/invites",
        data={
            "candidates": "ada@example.com, Ada\nbounce@example.com",
            "send_email": "on",
            "note": "Good luck!",
        },
    ).get_data(as_text=True)
    assert len(outbox) == 2
    body = outbox[0].get_content()
    assert "Good luck!" in body
    assert "ada@example.com" in body
    assert "Acme" in outbox[0]["Subject"]
    assert _link_in(outbox[0]) in page  # admin can still copy it
    assert "failed (SMTPRecipientsRefused)" in page
    with db() as cur:
        cur.execute("SELECT email, emailed_at IS NOT NULL AS sent FROM invites ORDER BY email")
        assert [(r["email"], r["sent"]) for r in cur.fetchall()] == [
            ("ada@example.com", True),
            ("bounce@example.com", False),
        ]
    # The emailed link works end-to-end.
    assert client.get(_link_in(outbox[0]).replace("https://screening.test", "")).status_code == 302


def test_email_headers_resist_injection(app, client, db, outbox):
    from datetime import datetime

    from app.mailer import invite_message

    # A CR in the pasted list splits the line, so the bogus "Bcc:" line fails validation.
    login_admin(client)
    client.post(
        f"/admin/exams/{make_exam(db)}/invites",
        data={"candidates": "ada@example.com, Ada\rBcc: victim@example.com", "send_email": "on"},
    )
    assert outbox == []
    # And the mailer itself neutralizes control characters in names and titles.
    with app.test_request_context():
        msg = invite_message(
            "ada@example.com",
            "Ada\r\nBcc: victim@example.com",
            "Exam\nX-Evil: 1",
            "https://screening.test/i/x",
            datetime(2030, 1, 1),
        )
    assert msg["Bcc"] is None
    assert msg["X-Evil"] is None
    assert "\n" not in str(msg["To"])
    assert "\r" not in str(msg["To"])


def test_no_email_unless_configured(client, db, monkeypatch):
    monkeypatch.setattr(admin_module, "send", lambda m: pytest.fail("should not send"))
    login_admin(client)
    page = client.post(
        f"/admin/exams/{make_exam(db)}/invites", data={"candidates": "a@example.com", "send_email": "on"}
    ).get_data(as_text=True)
    assert "not sent" in page


# --- Reissue ---------------------------------------------------------------------


def test_reissue_replaces_link(client, db, outbox):
    invite_id, old_token = make_invite(db, make_exam(db))
    login_admin(client)
    client.post(f"/admin/invites/{invite_id}/reissue", data={"send_email": "on"})
    new_link = _link_in(outbox[0])
    assert client.get(f"/i/{old_token}").status_code == 404
    assert client.get(new_link.replace("https://screening.test", "")).status_code == 302


def test_reissue_refused_after_submission(client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    with db() as cur:
        cur.execute(
            "INSERT INTO attempts (invite_id, exam_id, deadline_at, status) "
            "SELECT id, exam_id, now(), 'submitted' FROM invites"
        )
    login_admin(client)
    assert client.post(f"/admin/invites/{invite_id}/reissue").status_code == 409


# --- Question editor -------------------------------------------------------------


def test_create_and_edit_question_in_browser(client, db):
    login_admin(client)
    form = {
        "kind": "multiple_choice",
        "external_id": "ui-1",
        "prompt": "Pick B",
        "options": "A\n* B",
        "roles": ["sample-analyst"],
        "area": "sql",
        "points": "2",
    }
    assert client.post("/admin/questions/new", data={**form, "area": "nope"}).status_code == 400
    assert client.post("/admin/questions/new", data=form).status_code == 302
    with db() as cur:
        cur.execute("SELECT id, answer_key, points FROM questions WHERE external_id = 'ui-1'")
        q = cur.fetchone()
    assert q["answer_key"] == {"correct": ["o1"]}
    assert q["points"] == 2
    page = client.get(f"/admin/questions/{q['id']}/edit").get_data(as_text=True)
    assert "* B" in page
    assert '<option value="sql" selected>' in page
    # Duplicate ids and invalid input re-render with errors instead of saving.
    assert client.post("/admin/questions/new", data=form).status_code == 400
    assert client.post(f"/admin/questions/{q['id']}/edit", data={**form, "options": "only one"}).status_code == 400
    preview = client.get(f"/admin/questions/{q['id']}/preview").get_data(as_text=True)
    assert "Pick B" in preview
    assert not re.search(r'value="o\d"', preview)


def test_editing_question_does_not_change_past_attempts(client, db):
    invite_id, _ = make_invite(db, make_exam(db, role="sample-developer", question_count=1, categories=["Web"]))
    login_candidate(client, invite_id)
    client.post("/exam/start")
    page = client.get("/exam/question").get_data(as_text=True)
    with db() as cur:
        cur.execute("SELECT q.id, aq.presentation FROM attempt_questions aq JOIN questions q ON q.id = aq.question_id")
        row = cur.fetchone()
    correct = next(t for t, real in row["presentation"]["options"] if real == "o0")  # "401"
    login_admin(client)
    client.post(
        f"/admin/questions/{row['id']}/edit",
        data={"prompt": "Changed prompt", "options": "* new A\nnew B", "roles": ["sample-developer"], "points": "5"},
    )
    login_candidate(client, invite_id)
    client.post(must_search(r'action="(/exam/question/\d+)"', page, 1), data={"choice": correct})
    with db() as cur:
        cur.execute("SELECT prompt, auto_score, points FROM attempt_questions")
        aq = cur.fetchone()
    assert aq["prompt"].startswith("Which HTTP status")
    assert aq["auto_score"] == 1
    assert aq["points"] == 1


# --- Retention & erasure ---------------------------------------------------------


def _counts(db):
    with db() as cur:
        out = {}
        for t in ("invites", "attempts", "attempt_questions"):
            cur.execute(f"SELECT count(*) AS n FROM {t}")  # nosec B608 - fixed table names
            out[t] = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM audit_events WHERE detail ? 'invite_id' OR attempt_id IS NOT NULL")
        out["candidate_events"] = cur.fetchone()["n"]
        return out


def _finished_attempt(client, db, email):
    invite_id, _ = make_invite(db, make_exam(db, question_count=1), email=email, token="t-" + email * 3)
    login_candidate(client, invite_id, email=email)
    client.post("/exam/start")
    client.get("/exam/question")
    with db() as cur:
        cur.execute(
            "INSERT INTO audit_events (actor, event, detail) VALUES (%s, 'candidate_login', %s)",
            (email, f'{{"invite_id": {invite_id}}}'),
        )
    return invite_id


def test_retention_purges_old_finished_candidates(app, client, db):
    from app.retention import run_retention

    old = _finished_attempt(client, db, "old@example.com")
    _finished_attempt(client, db, "new@example.com")
    with db() as cur:
        # "old" abandoned their exam long ago; the sweeper should expire it, then purge it.
        cur.execute("UPDATE invites SET created_at = now() - interval '400 days' WHERE id = %s", (old,))
        cur.execute(
            "UPDATE attempts SET started_at = now() - interval '400 days', "
            "deadline_at = now() - interval '400 days' WHERE invite_id = %s",
            (old,),
        )
    with app.app_context(), db() as cur:
        assert run_retention(cur, 365, dry_run=True)["would_delete"] == 1
    with app.app_context(), db() as cur:
        result = run_retention(cur, 365)
    assert result == {"expired_attempts": 1, "deleted_invites": 1}
    counts = _counts(db)
    assert counts["invites"] == 1
    assert counts["attempts"] == 1
    with db() as cur:
        cur.execute("SELECT count(*) AS n FROM audit_events WHERE actor = 'old@example.com'")
        assert cur.fetchone()["n"] == 0


def test_running_exam_is_never_purged(app, client, db):
    from app.retention import run_retention

    invite_id = _finished_attempt(client, db, "busy@example.com")
    with db() as cur:
        cur.execute("UPDATE invites SET created_at = now() - interval '400 days'")
    with app.app_context(), db() as cur:
        assert run_retention(cur, 365)["deleted_invites"] == 0
    assert _counts(db)["invites"] == 1
    assert invite_id


def test_admin_can_erase_candidate(client, db):
    invite_id = _finished_attempt(client, db, "erase@example.com")
    login_admin(client)
    # Refused while the exam is running.
    client.post(f"/admin/invites/{invite_id}/delete")
    assert _counts(db)["invites"] == 1
    with db() as cur:
        cur.execute("UPDATE attempts SET status = 'submitted'")
    client.post(f"/admin/invites/{invite_id}/delete")
    assert _counts(db) == {"invites": 0, "attempts": 0, "attempt_questions": 0, "candidate_events": 0}


def test_dashboard_sweeps_abandoned_attempts(client, db):
    invite_id, _ = make_invite(db, make_exam(db))
    login_candidate(client, invite_id)
    client.post("/exam/start")
    with db() as cur:
        cur.execute("UPDATE attempts SET deadline_at = now() - interval '1 hour'")
    login_admin(client)
    client.get("/admin/")
    with db() as cur:
        cur.execute("SELECT status FROM attempts")
        assert cur.fetchone()["status"] == "expired"
