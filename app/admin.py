"""Admin area: question bank, exams, invites, review and grading. SSO-only access."""

import csv
import io
import json
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from .auth import enabled_providers, is_admin_email
from .db import audit, cursor
from .exams import available_question_count, expire_overdue
from .mailer import clean, invite_message, mail_enabled, send
from .questions import (
    KINDS,
    ImportErrorList,
    build_presentation,
    normalize_bank,
    question_from_form,
    question_to_form,
    render_view,
    upsert_bank,
)
from .retention import purge_invites
from .security import admin_required, hash_token, new_token

bp = Blueprint("admin", __name__, url_prefix="/admin")

EMAIL_RE = re.compile(r"^[^@\s,;<>]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}$")


def _int(value, lo, hi, default=None):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return n if lo <= n <= hi else default


def _csv_list(value):
    return [v.strip() for v in (value or "").split(",") if v.strip()][:50]


@bp.before_request
def _recheck_admin():
    """Revocations (removed from admins table/env) take effect on the next request."""
    email = session.get("admin_email")
    if email and not is_admin_email(email):
        session.clear()
        return redirect(url_for("admin.login"))
    return None


@bp.route("/login")
def login():
    if session.get("admin_email"):
        return redirect(url_for("admin.dashboard"))
    return render_template("admin/login.html", providers=enabled_providers("admin"))


@bp.route("/")
@admin_required
def dashboard():
    with cursor() as cur:
        expire_overdue(cur, g.admin_email)
        cur.execute(
            "SELECT e.*, r.name AS role_name, "
            "(SELECT count(*) FROM invites i WHERE i.exam_id = e.id) AS invites, "
            "(SELECT count(*) FROM attempts a WHERE a.exam_id = e.id AND a.status <> 'in_progress') AS completed "
            "FROM exams e JOIN roles r ON r.id = e.role_id ORDER BY e.created_at DESC"
        )
        exams = cur.fetchall()
        cur.execute(
            "SELECT a.id, a.status, a.submitted_at, a.reviewed_at, i.email, i.candidate_name, e.title "
            "FROM attempts a JOIN invites i ON i.id = a.invite_id JOIN exams e ON e.id = a.exam_id "
            "WHERE a.status <> 'in_progress' AND a.reviewed_at IS NULL ORDER BY a.submitted_at LIMIT 50"
        )
        to_review = cur.fetchall()
        cur.execute("SELECT count(*) AS n FROM questions WHERE active")
        question_total = cur.fetchone()["n"]
    return render_template("admin/dashboard.html", exams=exams, to_review=to_review, question_total=question_total)


# --- Question bank -----------------------------------------------------------


@bp.route("/questions")
@admin_required
def questions():
    role = request.args.get("role", "")
    kind = request.args.get("kind", "")
    with cursor() as cur:
        cur.execute("SELECT * FROM roles ORDER BY name")
        roles = cur.fetchall()
        cur.execute(
            "SELECT q.id, q.external_id, q.kind, q.prompt, q.category, q.level, q.points, "
            "q.time_limit_seconds, q.active, "
            "array_agg(r.slug ORDER BY r.slug) AS roles FROM questions q "
            "LEFT JOIN question_roles qr ON qr.question_id = q.id LEFT JOIN roles r ON r.id = qr.role_id "
            "WHERE (%s = '' OR q.kind = %s) "
            "GROUP BY q.id HAVING (%s = '' OR %s = ANY(array_agg(r.slug))) "
            "ORDER BY q.category, q.level, q.external_id LIMIT 500",
            (kind, kind, role, role),
        )
        rows = cur.fetchall()
    return render_template("admin/questions.html", questions=rows, roles=roles, kinds=KINDS, role=role, kind=kind)


@bp.route("/questions/import", methods=["POST"])
@admin_required
def import_questions():
    upload = request.files.get("bank")
    if upload is None or not upload.filename:
        flash("Choose a JSON file to import.", "error")
        return redirect(url_for("admin.questions"))
    try:
        data = json.loads(upload.read().decode("utf-8"))
        roles, qs = normalize_bank(data)
        with cursor() as cur:
            counts = upsert_bank(cur, roles, qs)
            audit(cur, g.admin_email, "questions_imported", detail=counts)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        flash(f"Not valid UTF-8 JSON: {exc}", "error")
    except ImportErrorList as exc:
        for err in exc.errors[:25]:
            flash(err, "error")
        if len(exc.errors) > 25:
            flash(f"...and {len(exc.errors) - 25} more problems.", "error")
    else:
        flash(f"Imported {counts['questions']} questions and {counts['roles']} roles.", "ok")
    return redirect(url_for("admin.questions"))


@bp.route("/questions/new", methods=["GET", "POST"])
@bp.route("/questions/<int:qid>/edit", methods=["GET", "POST"])
@admin_required
def edit_question(qid=None):
    with cursor() as cur:
        cur.execute("SELECT * FROM roles ORDER BY name")
        roles = cur.fetchall()
        existing, used = None, 0
        if qid:
            cur.execute("SELECT * FROM questions WHERE id = %s", (qid,))
            existing = cur.fetchone() or abort(404)
            cur.execute(
                "SELECT array_agg(r.slug) AS slugs FROM question_roles qr JOIN roles r ON r.id = qr.role_id "
                "WHERE qr.question_id = %s",
                (qid,),
            )
            existing["roles"] = cur.fetchone()["slugs"] or []
            cur.execute("SELECT count(*) AS n FROM attempt_questions WHERE question_id = %s", (qid,))
            used = cur.fetchone()["n"]

        if request.method == "GET":
            if existing:
                form = {**question_to_form(existing), "roles": existing["roles"]}
            else:
                kind = request.args.get("kind")
                form = {"kind": kind if kind in KINDS else "multiple_choice", "roles": [], "points": "1"}
            return render_template("admin/question_form.html", form=form, roles=roles, kinds=KINDS, qid=qid, used=used)

        kind = existing["kind"] if existing else request.form.get("kind")
        if kind not in KINDS:
            abort(400)
        data = question_from_form(request.form, kind)
        if existing:
            data["id"] = existing["external_id"]  # ids are immutable once created
        else:
            cur.execute("SELECT 1 FROM questions WHERE external_id = %s", (data["id"],))
            if cur.fetchone():
                flash(f"A question with id '{data['id']}' already exists.", "error")
                return _rerender_question(request.form, kind, roles, qid, used)
        try:
            _, questions = normalize_bank({"questions": [data]})
            upsert_bank(cur, [], questions)
        except ImportErrorList as exc:
            for err in exc.errors:
                flash(err.split(": ", 1)[-1], "error")
            return _rerender_question(request.form, kind, roles, qid, used)
        audit(cur, g.admin_email, "question_saved", detail={"external_id": data["id"]})
    flash("Question saved." + (" Past attempts keep the version they were given." if used else ""), "ok")
    return redirect(url_for("admin.questions"))


def _rerender_question(form, kind, roles, qid, used):
    values = {k: form.get(k, "") for k in form}
    values.update(kind=kind, roles=form.getlist("roles"), multiple=form.get("multiple") == "on")
    return render_template("admin/question_form.html", form=values, roles=roles, kinds=KINDS, qid=qid, used=used), 400


@bp.route("/questions/<int:qid>/preview")
@admin_required
def preview_question(qid):
    """Show a question exactly as a candidate would see it (shuffled), without timing."""
    with cursor() as cur:
        cur.execute("SELECT * FROM questions WHERE id = %s", (qid,))
        q = cur.fetchone() or abort(404)
    view = render_view(q["kind"], q["payload"], build_presentation(q["kind"], q["payload"]))
    return render_template("admin/question_preview.html", q=q, view=view)


@bp.route("/questions/<int:qid>/toggle", methods=["POST"])
@admin_required
def toggle_question(qid):
    with cursor() as cur:
        cur.execute(
            "UPDATE questions SET active = NOT active, updated_at = now() WHERE id = %s RETURNING active", (qid,)
        )
        row = cur.fetchone() or abort(404)
        audit(cur, g.admin_email, "question_toggled", detail={"question_id": qid, "active": row["active"]})
    return redirect(request.referrer if _same_origin(request.referrer) else url_for("admin.questions"))


def _same_origin(url):
    return bool(url) and url.startswith(request.host_url)


# --- Exams -------------------------------------------------------------------


def _exam_from_form(form, errors):
    exam = {
        "title": (form.get("title") or "").strip()[:200],
        "role_id": _int(form.get("role_id"), 1, 2**31 - 1),
        "instructions": (form.get("instructions") or "").strip()[:10000],
        "question_count": _int(form.get("question_count"), 1, 200),
        "time_limit_minutes": _int(form.get("time_limit_minutes"), 1, 600),
        "default_question_seconds": _int(form.get("default_question_seconds"), 10, 7200),
        "levels": _csv_list(form.get("levels")),
        "categories": _csv_list(form.get("categories")),
        "kinds": [k for k in form.getlist("kinds") if k in KINDS],
        "active": form.get("active") == "on",
    }
    if not exam["title"]:
        errors.append("Title is required.")
    for field, label in (
        ("role_id", "Role"),
        ("question_count", "Question count (1-200)"),
        ("time_limit_minutes", "Time limit (1-600 minutes)"),
    ):
        if exam[field] is None:
            errors.append(f"{label} is required.")
    if form.get("default_question_seconds") and exam["default_question_seconds"] is None:
        errors.append("Per-question time must be 10-7200 seconds, or blank for none.")
    return exam


@bp.route("/exams/new", methods=["GET", "POST"])
@bp.route("/exams/<int:exam_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_exam(exam_id=None):
    with cursor() as cur:
        cur.execute("SELECT * FROM roles ORDER BY name")
        roles = cur.fetchall()
        exam = None
        if exam_id:
            cur.execute("SELECT * FROM exams WHERE id = %s", (exam_id,))
            exam = cur.fetchone() or abort(404)
        if request.method == "POST":
            errors = []
            data = _exam_from_form(request.form, errors)
            if errors:
                for e in errors:
                    flash(e, "error")
                return render_template("admin/exam_form.html", exam={**(exam or {}), **data}, roles=roles, kinds=KINDS)
            cols = (
                "title",
                "role_id",
                "instructions",
                "question_count",
                "time_limit_minutes",
                "default_question_seconds",
                "levels",
                "categories",
                "kinds",
                "active",
            )
            values = tuple(data[c] for c in cols)
            if exam_id:
                cur.execute(
                    "UPDATE exams SET title=%s, role_id=%s, instructions=%s, question_count=%s, "
                    "time_limit_minutes=%s, default_question_seconds=%s, levels=%s, categories=%s, "
                    "kinds=%s, active=%s WHERE id = %s",
                    (*values, exam_id),
                )
            else:
                cur.execute(
                    "INSERT INTO exams (title, role_id, instructions, question_count, time_limit_minutes, "
                    "default_question_seconds, levels, categories, kinds, active, created_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    (*values, g.admin_email),
                )
                exam_id = cur.fetchone()["id"]
            audit(cur, g.admin_email, "exam_saved", detail={"exam_id": exam_id})
            pool = available_question_count(cur, {**data, "id": exam_id})
            if pool < data["question_count"]:
                flash(f"Only {pool} matching active questions exist; candidates will get {pool}.", "error")
            return redirect(url_for("admin.exam", exam_id=exam_id))
    return render_template("admin/exam_form.html", exam=exam or {"active": True, "kinds": []}, roles=roles, kinds=KINDS)


@bp.route("/exams/<int:exam_id>")
@admin_required
def exam(exam_id):
    with cursor() as cur:
        expire_overdue(cur, g.admin_email)
        cur.execute(
            "SELECT e.*, r.name AS role_name FROM exams e JOIN roles r ON r.id = e.role_id WHERE e.id = %s", (exam_id,)
        )
        exam = cur.fetchone() or abort(404)
        pool = available_question_count(cur, exam)
        cur.execute(
            "SELECT i.id, i.email, i.candidate_name, i.expires_at, i.revoked_at, i.created_at, i.emailed_at, "
            "i.expires_at < now() AS expired, a.id AS attempt_id, a.status, a.reviewed_at, "
            "(SELECT sum(coalesce(aq.manual_score, aq.auto_score)) FROM attempt_questions aq "
            " WHERE aq.attempt_id = a.id) AS score, a.max_score "
            "FROM invites i LEFT JOIN attempts a ON a.invite_id = i.id WHERE i.exam_id = %s "
            "ORDER BY i.created_at DESC",
            (exam_id,),
        )
        invites = cur.fetchall()
    return render_template(
        "admin/exam.html",
        exam=exam,
        pool=pool,
        invites=invites,
        ttl=current_app.config["INVITE_TTL_DAYS"],
        mail=mail_enabled(),
    )


def _invite_url(token):
    path = url_for("candidate.accept_invite", token=token)
    base = current_app.config["PUBLIC_BASE_URL"]
    return f"{base}{path}" if base else url_for("candidate.accept_invite", token=token, _external=True)


def _deliver(exam, created, note):
    """Email each new link (after the invites are committed). Marks status on each entry."""
    messages = [invite_message(c["email"], c["name"], exam["title"], c["url"], c["expires_at"], note) for c in created]
    results = send(messages)
    sent_ids = []
    for c in created:
        c["mail_error"] = results.get(c["email"], "not sent")
        if c["mail_error"] is None:
            sent_ids.append(c["id"])
    with cursor() as cur:
        if sent_ids:
            cur.execute("UPDATE invites SET emailed_at = now() WHERE id = ANY(%s)", (sent_ids,))
        audit(
            cur,
            g.admin_email,
            "invites_emailed",
            detail={"exam_id": exam["id"], "sent": len(sent_ids), "failed": len(created) - len(sent_ids)},
        )
    if len(sent_ids) < len(created):
        flash(f"{len(created) - len(sent_ids)} email(s) could not be sent. Copy those links below instead.", "error")
    elif sent_ids:
        flash(f"Emailed {len(sent_ids)} invitation(s).", "ok")


@bp.route("/exams/<int:exam_id>/invites", methods=["POST"])
@admin_required
def create_invites(exam_id):
    """Each line: `email` or `email, Full Name`. Links are displayed exactly once."""
    days = _int(request.form.get("days"), 1, 90, current_app.config["INVITE_TTL_DAYS"])
    lines = [ln.strip() for ln in (request.form.get("candidates") or "").splitlines() if ln.strip()]
    if not lines or len(lines) > 200:
        flash("Enter between 1 and 200 candidates, one per line.", "error")
        return redirect(url_for("admin.exam", exam_id=exam_id))
    parsed, errors = [], []
    for ln in lines:
        email, _, name = ln.partition(",")
        email = email.strip().lower()
        if not EMAIL_RE.match(email):
            errors.append(f"Invalid email: {email[:80]}")
        parsed.append((email, clean(name)))
    if errors:
        for e in errors[:20]:
            flash(e, "error")
        return redirect(url_for("admin.exam", exam_id=exam_id))
    created = []
    with cursor() as cur:
        cur.execute("SELECT id, title FROM exams WHERE id = %s", (exam_id,))
        exam = cur.fetchone() or abort(404)
        for email, name in parsed:
            token = new_token()
            cur.execute(
                "INSERT INTO invites (exam_id, email, candidate_name, token_hash, expires_at, created_by) "
                "VALUES (%s, %s, %s, %s, now() + %s, %s) RETURNING id, expires_at",
                (exam_id, email, name, hash_token(token), timedelta(days=days), g.admin_email),
            )
            row = cur.fetchone()
            created.append(
                {
                    "id": row["id"],
                    "email": email,
                    "name": name,
                    "url": _invite_url(token),
                    "expires_at": row["expires_at"],
                    "mail_error": False,
                }
            )
        audit(cur, g.admin_email, "invites_created", detail={"exam_id": exam_id, "count": len(created)})
    if request.form.get("send_email") == "on" and mail_enabled():
        _deliver(exam, created, request.form.get("note", ""))
    return render_template("admin/invites_created.html", exam=exam, created=created, days=days)


@bp.route("/invites/<int:invite_id>/reissue", methods=["POST"])
@admin_required
def reissue_invite(invite_id):
    """Replace a lost link: the old link stops working immediately.

    The identity binding (if any) is kept, so only the same verified account can use it.
    """
    days = _int(request.form.get("days"), 1, 90, current_app.config["INVITE_TTL_DAYS"])
    token = new_token()
    with cursor() as cur:
        cur.execute(
            "UPDATE invites i SET token_hash = %s, expires_at = GREATEST(i.expires_at, now() + %s), emailed_at = NULL "
            "WHERE i.id = %s AND i.revoked_at IS NULL AND NOT EXISTS "
            "(SELECT 1 FROM attempts a WHERE a.invite_id = i.id AND a.status <> 'in_progress') "
            "RETURNING i.id, i.email, i.candidate_name AS name, i.expires_at, i.exam_id",
            (hash_token(token), timedelta(days=days), invite_id),
        )
        row = cur.fetchone()
        if row is None:
            abort(409)
        cur.execute("SELECT id, title FROM exams WHERE id = %s", (row["exam_id"],))
        exam = cur.fetchone()
        audit(cur, g.admin_email, "invite_reissued", detail={"invite_id": invite_id})
    created = [{**row, "url": _invite_url(token), "mail_error": False}]
    if request.form.get("send_email") == "on" and mail_enabled():
        _deliver(exam, created, "")
    return render_template("admin/invites_created.html", exam=exam, created=created, days=days)


@bp.route("/invites/<int:invite_id>/revoke", methods=["POST"])
@admin_required
def revoke_invite(invite_id):
    with cursor() as cur:
        cur.execute(
            "UPDATE invites SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL RETURNING exam_id", (invite_id,)
        )
        row = cur.fetchone()
        if row is None:
            abort(404)
        audit(cur, g.admin_email, "invite_revoked", detail={"invite_id": invite_id})
    flash("Invitation revoked.", "ok")
    return redirect(url_for("admin.exam", exam_id=row["exam_id"]))


@bp.route("/invites/<int:invite_id>/delete", methods=["POST"])
@admin_required
def delete_invite(invite_id):
    """Erase a candidate: invite, attempt, answers and activity log. Irreversible."""
    with cursor() as cur:
        cur.execute(
            "SELECT i.exam_id, a.status FROM invites i LEFT JOIN attempts a ON a.invite_id = i.id WHERE i.id = %s",
            (invite_id,),
        )
        row = cur.fetchone() or abort(404)
        if row["status"] == "in_progress":
            flash("This candidate is taking the exam right now. Revoke the invitation first, then delete.", "error")
            return redirect(url_for("admin.exam", exam_id=row["exam_id"]))
        purge_invites(cur, [invite_id])
        audit(cur, g.admin_email, "candidate_data_deleted", detail={"exam_id": row["exam_id"]})
    flash("Candidate data deleted.", "ok")
    return redirect(url_for("admin.exam", exam_id=row["exam_id"]))


# --- Review & grading ----------------------------------------------------------


def _describe(kind, payload, answer_key, response):
    """Turn stored ids into human-readable text for reviewers."""
    if kind == "multiple_choice":
        texts = {o["id"]: o["text"] for o in payload["options"]}
        return {
            "options": [
                {
                    "text": o["text"],
                    "correct": o["id"] in answer_key["correct"],
                    "chosen": bool(response) and o["id"] in response.get("choices", []),
                }
                for o in payload["options"]
            ],
            "chosen": [texts[c] for c in (response or {}).get("choices", []) if c in texts],
        }
    if kind == "matching":
        left = {o["id"]: o["text"] for o in payload["left"]}
        right = {o["id"]: o["text"] for o in payload["right"]}
        given = (response or {}).get("pairs", {})
        return {
            "pairs": [
                {
                    "left": left[lid],
                    "expected": right[rid],
                    "given": right.get(given.get(lid), "—"),
                    "ok": given.get(lid) == rid,
                }
                for lid, rid in answer_key["pairs"].items()
            ]
        }
    return {"text": (response or {}).get("text", ""), "rubric": answer_key.get("rubric", "")}


@bp.route("/attempts/<int:attempt_id>")
@admin_required
def attempt(attempt_id):
    with cursor() as cur:
        cur.execute(
            "SELECT a.*, i.email, i.candidate_name, i.identity_provider, e.title, e.id AS exam_id "
            "FROM attempts a JOIN invites i ON i.id = a.invite_id JOIN exams e ON e.id = a.exam_id WHERE a.id = %s",
            (attempt_id,),
        )
        att = cur.fetchone() or abort(404)
        cur.execute(
            "SELECT aq.*, q.category, q.level, q.external_id, "
            "EXTRACT(EPOCH FROM (aq.answered_at - aq.served_at))::int AS seconds_taken "
            "FROM attempt_questions aq JOIN questions q ON q.id = aq.question_id "
            "WHERE aq.attempt_id = %s ORDER BY aq.position",
            (attempt_id,),
        )
        items = cur.fetchall()
        cur.execute(
            "SELECT event, detail, created_at FROM audit_events WHERE attempt_id = %s ORDER BY created_at",
            (attempt_id,),
        )
        events = cur.fetchall()
    for it in items:
        it["view"] = _describe(it["kind"], it["payload"], it["answer_key"], it["response"])
        it["score"] = it["manual_score"] if it["manual_score"] is not None else it["auto_score"]
    total = sum((it["score"] or 0) for it in items)
    pending = sum(1 for it in items if it["score"] is None)
    flags = sum(1 for ev in events if ev["event"].startswith("client_") and ev["event"] != "client_visibility_visible")
    return render_template(
        "admin/attempt.html", att=att, items=items, events=events, total=total, pending=pending, flags=flags
    )


@bp.route("/attempts/<int:attempt_id>/grade", methods=["POST"])
@admin_required
def grade(attempt_id):
    with cursor() as cur:
        cur.execute(
            "SELECT aq.position, aq.points FROM attempt_questions aq "
            "JOIN attempts a ON a.id = aq.attempt_id WHERE aq.attempt_id = %s AND a.status <> 'in_progress'",
            (attempt_id,),
        )
        rows = cur.fetchall()
        if not rows:
            abort(409)
        for r in rows:
            raw = (request.form.get(f"score-{r['position']}") or "").strip()
            note = (request.form.get(f"note-{r['position']}") or "").strip()[:2000]
            score = None
            if raw:
                try:
                    score = Decimal(raw)
                except InvalidOperation:
                    score = Decimal(-1)
                if not Decimal(0) <= score <= Decimal(r["points"]):
                    flash(f"Q{r['position']}: score must be between 0 and {r['points']}.", "error")
                    return redirect(url_for("admin.attempt", attempt_id=attempt_id))
            cur.execute(
                "UPDATE attempt_questions SET manual_score = %s, reviewer_note = %s "
                "WHERE attempt_id = %s AND position = %s",
                (score, note, attempt_id, r["position"]),
            )
        if request.form.get("finalize") == "on":
            cur.execute(
                "UPDATE attempts SET reviewed_by = %s, reviewed_at = now() WHERE id = %s", (g.admin_email, attempt_id)
            )
        audit(cur, g.admin_email, "attempt_graded", attempt_id)
    flash("Grades saved.", "ok")
    return redirect(url_for("admin.attempt", attempt_id=attempt_id))


def _csv_safe(value):
    """Neutralize spreadsheet formula injection in exported cells."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@bp.route("/exams/<int:exam_id>/results.csv")
@admin_required
def export_results(exam_id):
    with cursor() as cur:
        cur.execute(
            "SELECT i.email, i.candidate_name, a.status, a.started_at, a.submitted_at, a.max_score, a.reviewed_at, "
            "(SELECT sum(coalesce(aq.manual_score, aq.auto_score)) FROM attempt_questions aq "
            " WHERE aq.attempt_id = a.id) AS score, "
            "(SELECT count(*) FROM attempt_questions aq WHERE aq.attempt_id = a.id "
            " AND aq.manual_score IS NULL AND aq.auto_score IS NULL) AS ungraded "
            "FROM attempts a JOIN invites i ON i.id = a.invite_id WHERE a.exam_id = %s ORDER BY a.started_at",
            (exam_id,),
        )
        rows = cur.fetchall()
        audit(cur, g.admin_email, "results_exported", detail={"exam_id": exam_id})
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = [
        "email",
        "candidate_name",
        "status",
        "started_at",
        "submitted_at",
        "score",
        "max_score",
        "ungraded",
        "reviewed_at",
    ]
    w.writerow(cols)
    for r in rows:
        w.writerow([_csv_safe(r[c]) for c in cols])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=exam-{exam_id}-results.csv"},
    )


# --- Admin users ---------------------------------------------------------------


@bp.route("/admins", methods=["GET", "POST"])
@admin_required
def admins():
    with cursor() as cur:
        if request.method == "POST":
            email = (request.form.get("email") or "").strip().lower()
            if request.form.get("action") == "remove":
                if email == g.admin_email:
                    flash("You can't remove yourself.", "error")
                else:
                    cur.execute("DELETE FROM admins WHERE email = %s", (email,))
                    audit(cur, g.admin_email, "admin_removed", detail={"email": email})
            elif EMAIL_RE.match(email):
                cur.execute("INSERT INTO admins (email) VALUES (%s) ON CONFLICT DO NOTHING", (email,))
                audit(cur, g.admin_email, "admin_added", detail={"email": email})
            else:
                flash("Enter a valid email address.", "error")
            return redirect(url_for("admin.admins"))
        cur.execute("SELECT * FROM admins ORDER BY email")
        rows = cur.fetchall()
    cfg = current_app.config
    return render_template(
        "admin/admins.html", admins=rows, env_admins=cfg["ADMIN_EMAILS"], env_domains=cfg["ADMIN_EMAIL_DOMAINS"]
    )
