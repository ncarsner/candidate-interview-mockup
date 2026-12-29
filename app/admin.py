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
from .exams import (
    MIN_CONTROL_POSITION,
    ORDERINGS,
    check_blueprint,
    check_controls,
    control_count,
    expire_overdue,
    load_blueprint,
)
from .images import SHA_RE, ImageError, image_response
from .images import prepare as prepare_image
from .images import store as store_image
from .mailer import clean, invite_message, mail_enabled, send
from .questions import (
    KINDS,
    ImportErrorList,
    build_presentation,
    control_result,
    editor_items,
    normalize_bank,
    question_from_form,
    question_to_form,
    render_view,
    upsert_bank,
)
from .retention import purge_invites
from .security import admin_required, hash_token, new_token

bp = Blueprint("admin", __name__, url_prefix="/admin")

AREA_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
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
            "SELECT q.id, q.external_id, q.kind, q.control, q.prompt, ar.name AS area_name, q.level, q.points, "
            "q.time_limit_seconds, q.active, "
            "array_agg(r.slug ORDER BY r.slug) AS roles FROM questions q JOIN areas ar ON ar.id = q.area_id "
            "LEFT JOIN question_roles qr ON qr.question_id = q.id LEFT JOIN roles r ON r.id = qr.role_id "
            "WHERE (%s = '' OR q.kind = %s) "
            "GROUP BY q.id, ar.name HAVING (%s = '' OR %s = ANY(array_agg(r.slug))) "
            "ORDER BY ar.name, q.level, q.external_id LIMIT 500",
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
        bank = normalize_bank(data)
        with cursor() as cur:
            counts = upsert_bank(cur, *bank)
            audit(cur, g.admin_email, "questions_imported", detail=counts)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        flash(f"Not valid UTF-8 JSON: {exc}", "error")
    except ImportErrorList as exc:
        for err in exc.errors[:25]:
            flash(err, "error")
        if len(exc.errors) > 25:
            flash(f"...and {len(exc.errors) - 25} more problems.", "error")
    else:
        flash(f"Imported {counts['questions']} questions, {counts['roles']} roles and {counts['areas']} areas.", "ok")
    return redirect(url_for("admin.questions"))


@bp.route("/questions/new", methods=["GET", "POST"])
@bp.route("/questions/<int:qid>/edit", methods=["GET", "POST"])
@admin_required
def edit_question(qid=None):
    with cursor() as cur:
        cur.execute("SELECT * FROM roles ORDER BY name")
        roles = cur.fetchall()
        cur.execute("SELECT slug, name FROM areas ORDER BY name")
        areas = cur.fetchall()
        existing, used = None, 0
        if qid:
            cur.execute(
                "SELECT q.*, a.slug AS area_slug FROM questions q JOIN areas a ON a.id = q.area_id WHERE q.id = %s",
                (qid,),
            )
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
            return _question_page(form, form["kind"], roles, areas, qid, used)

        kind = existing["kind"] if existing else request.form.get("kind")
        if kind not in KINDS:
            abort(400)
        form = request.form.copy()
        try:
            _store_uploads(cur, form)
        except ImageError as exc:
            flash(f"Image not accepted: {exc}.", "error")
            return _rerender_question(form, kind, roles, areas, qid, used)
        data = question_from_form(form, kind)
        if existing:
            data["id"] = existing["external_id"]  # ids are immutable once created
        else:
            cur.execute("SELECT 1 FROM questions WHERE external_id = %s", (data["id"],))
            if cur.fetchone():
                flash(f"A question with id '{data['id']}' already exists.", "error")
                return _rerender_question(form, kind, roles, areas, qid, used)
        try:
            _, questions, _ = normalize_bank({"questions": [data]})
            upsert_bank(cur, [], questions)
        except ImportErrorList as exc:
            for err in exc.errors:
                flash(err.split(": ", 1)[-1], "error")
            return _rerender_question(form, kind, roles, areas, qid, used)
        audit(cur, g.admin_email, "question_saved", detail={"external_id": data["id"]})
    flash("Question saved." + (" Past attempts keep the version they were given." if used else ""), "ok")
    return redirect(url_for("admin.questions"))


def _store_uploads(cur, form):
    """Store uploaded editor images and put their hashes into the form. File names are discarded."""
    for field, upload in request.files.items():
        prefix = field.removesuffix("file")
        if prefix == field or not (prefix == "image_" or re.fullmatch(r"item_image_\d{1,2}_", prefix)):
            continue
        data = upload.read()
        if not data:
            continue
        sha, mime, clean = prepare_image(data)
        store_image(cur, sha, mime, clean)
        form[f"{prefix}sha"] = sha
        form.pop(f"{prefix}remove", None)


def _question_page(form, kind, roles, areas, qid, used, status=200):
    page = render_template(
        "admin/question_form.html",
        form=form,
        items=editor_items(form, kind),
        roles=roles,
        areas=areas,
        kinds=KINDS,
        qid=qid,
        used=used,
    )
    return page, status


def _rerender_question(form, kind, roles, areas, qid, used):
    values = {k: form.get(k, "") for k in form}
    values.update(kind=kind, roles=form.getlist("roles"), multiple=form.get("multiple") == "on")
    return _question_page(values, kind, roles, areas, qid, used, 400)


def _admin_image_url(_token, sha):
    return url_for("admin.image", sha=sha)


@bp.route("/images/<sha>")
@admin_required
def image(sha):
    if not SHA_RE.match(sha):
        abort(404)
    with cursor() as cur:
        cur.execute("SELECT mime, data FROM images WHERE sha256 = %s", (sha,))
        row = cur.fetchone() or abort(404)
    return image_response(row)


@bp.route("/questions/<int:qid>/preview")
@admin_required
def preview_question(qid):
    """Show a question exactly as a candidate would see it (shuffled), without timing."""
    with cursor() as cur:
        cur.execute(
            "SELECT q.*, a.name AS area_name FROM questions q JOIN areas a ON a.id = q.area_id WHERE q.id = %s", (qid,)
        )
        q = cur.fetchone() or abort(404)
    view = render_view(q["kind"], q["payload"], build_presentation(q["kind"], q["payload"]), _admin_image_url)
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


MAX_ALLOCATIONS = 30


def _exam_from_form(form, errors):
    exam = {
        "title": (form.get("title") or "").strip()[:200],
        "role_id": _int(form.get("role_id"), 1, 2**31 - 1),
        "instructions": (form.get("instructions") or "").strip()[:10000],
        "time_limit_minutes": _int(form.get("time_limit_minutes"), 1, 600),
        "default_question_seconds": _int(form.get("default_question_seconds"), 10, 7200),
        "ordering": form.get("ordering") if form.get("ordering") in ORDERINGS else "grouped",
        "active": form.get("active") == "on",
    }
    if not exam["title"]:
        errors.append("Title is required.")
    for field, label in (("role_id", "Role"), ("time_limit_minutes", "Time limit (1-600 minutes)")):
        if exam[field] is None:
            errors.append(f"{label} is required.")
    if form.get("default_question_seconds") and exam["default_question_seconds"] is None:
        errors.append("Per-question time must be 10-7200 seconds, or blank for none.")
    exam["allocations"] = _allocations_from_form(form, errors)
    exam["controls"] = _controls_from_form(form, errors)
    regular = sum(a["count"] for a in exam["allocations"])
    exam["question_count"] = regular + control_count(regular, exam["controls"])
    if not exam["allocations"]:
        errors.append("Add at least one allocation with a question count.")
    elif regular > 200:
        errors.append("An exam can draw at most 200 questions in total.")
    return exam


CONTROL_FIELDS = ("control_types", "control_every", "control_earliest", "anchor_ids")


def _controls_from_form(form, errors):
    controls = {
        "control_types": [t for t in ("attention", "ai_check") if t in form.getlist("control_types")],
        "control_every": _int(form.get("control_every"), 2, 200),
        "control_earliest": _int(form.get("control_earliest"), MIN_CONTROL_POSITION, 200),
        "anchor_ids": sorted({n for v in form.getlist("anchor_ids") if (n := _int(v, 1, 2**31 - 1))}),
    }
    if (form.get("control_every") or "").strip() and controls["control_every"] is None:
        errors.append("Control frequency must be one per 2-200 questions.")
    if controls["control_earliest"] is None:
        if (form.get("control_earliest") or "").strip():
            errors.append(f"Controls can't appear before question {MIN_CONTROL_POSITION}.")
        controls["control_earliest"] = MIN_CONTROL_POSITION
    return controls


def _allocations_from_form(form, errors):
    """Rows are a{i}_areas (area ids), a{i}_kinds, a{i}_levels (comma-separated) and a{i}_count. Rows without a count are ignored."""
    allocations = []
    for i in range(MAX_ALLOCATIONS):
        raw = (form.get(f"a{i}_count") or "").strip()
        if not raw:
            continue
        count = _int(raw, 1, 200)
        if count is None:
            errors.append(f"Allocation {len(allocations) + 1}: count must be 1-200.")
            continue
        allocations.append(
            {
                "position": len(allocations) + 1,
                "area_ids": sorted({n for v in form.getlist(f"a{i}_areas") if (n := _int(v, 1, 2**31 - 1))}),
                "kinds": [k for k in KINDS if k in form.getlist(f"a{i}_kinds")],
                "levels": _csv_list(form.get(f"a{i}_levels")),
                "count": count,
            }
        )
    return allocations


def _same_blueprint(blueprint, data):
    if blueprint is None or blueprint["ordering"] != data["ordering"]:
        return False
    controls = {f: blueprint[f] for f in CONTROL_FIELDS}
    if not data["controls"]["control_types"]:
        controls["control_every"] = data["controls"]["control_every"]  # ignored while no drawn controls are enabled
    if controls != data["controls"]:
        return False
    fields = ("area_ids", "kinds", "levels", "count")
    return [tuple(a[f] for f in fields) for a in blueprint["allocations"]] == [
        tuple(a[f] for f in fields) for a in data["allocations"]
    ]


def _save_blueprint(cur, exam_id, current, data):
    """Create a new blueprint version unless the composition or control settings are unchanged. Returns the version id."""
    if _same_blueprint(current, data):
        return current["id"]
    c = data["controls"]
    cur.execute(
        "INSERT INTO blueprint_versions (exam_id, version, ordering, control_types, control_every, control_earliest, "
        "anchor_ids, created_by) "
        "SELECT %s, coalesce(max(version), 0) + 1, %s, %s, %s, %s, %s, %s FROM blueprint_versions WHERE exam_id = %s "
        "RETURNING id",
        (
            exam_id,
            data["ordering"],
            c["control_types"],
            c["control_every"],
            c["control_earliest"],
            c["anchor_ids"],
            g.admin_email,
            exam_id,
        ),
    )
    blueprint_id = cur.fetchone()["id"]
    for a in data["allocations"]:
        cur.execute(
            "INSERT INTO blueprint_allocations (blueprint_id, position, area_ids, kinds, levels, count) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (blueprint_id, a["position"], a["area_ids"], a["kinds"], a["levels"], a["count"]),
        )
    cur.execute("UPDATE exams SET blueprint_id = %s WHERE id = %s", (blueprint_id, exam_id))
    return blueprint_id


def _anchor_choices(cur):
    cur.execute(
        "SELECT q.id, q.external_id, q.prompt, array_agg(r.name ORDER BY r.name) AS roles FROM questions q "
        "LEFT JOIN question_roles qr ON qr.question_id = q.id LEFT JOIN roles r ON r.id = qr.role_id "
        "WHERE q.control = 'anchor' AND q.active GROUP BY q.id ORDER BY q.external_id"
    )
    return cur.fetchall()


def _exam_form(cur, exam, roles, areas, status=200):
    allocations = list(exam.get("allocations") or [])
    blank = {"area_ids": [], "kinds": [], "levels": [], "count": None}
    rows = (allocations + [blank] * 3)[: max(len(allocations) + 3, 4)][:MAX_ALLOCATIONS]
    controls = exam.get("controls") or {
        "control_types": [],
        "control_every": None,
        "control_earliest": MIN_CONTROL_POSITION,
        "anchor_ids": [],
    }
    page = render_template(
        "admin/exam_form.html",
        exam=exam,
        rows=rows,
        controls=controls,
        anchors=_anchor_choices(cur),
        min_control_position=MIN_CONTROL_POSITION,
        roles=roles,
        areas=areas,
        kinds=KINDS,
        orderings=ORDERINGS,
    )
    return page, status


def _allocation_report(cur, role_id, allocations):
    """Per-allocation availability plus an overall verdict, for the editor and the exam page."""
    available, feasible = check_blueprint(cur, role_id, allocations)
    return [{**a, "available": n} for a, n in zip(allocations, available, strict=True)], feasible


@bp.route("/exams/new", methods=["GET", "POST"])
@bp.route("/exams/<int:exam_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_exam(exam_id=None):
    with cursor() as cur:
        cur.execute("SELECT * FROM roles ORDER BY name")
        roles = cur.fetchall()
        cur.execute("SELECT id, slug, name FROM areas ORDER BY name")
        areas = cur.fetchall()
        exam, blueprint = None, None
        if exam_id:
            cur.execute("SELECT * FROM exams WHERE id = %s", (exam_id,))
            exam = cur.fetchone() or abort(404)
            blueprint = load_blueprint(cur, exam["blueprint_id"]) if exam["blueprint_id"] else None
        if request.method == "GET":
            if exam is None:
                return _exam_form(cur, {"active": True, "ordering": "grouped"}, roles, areas)
            ordering = blueprint["ordering"] if blueprint else "grouped"
            allocations = blueprint["allocations"] if blueprint else []
            controls = {f: blueprint[f] for f in CONTROL_FIELDS} if blueprint else None
            return _exam_form(
                cur, {**exam, "ordering": ordering, "allocations": allocations, "controls": controls}, roles, areas
            )

        errors = []
        data = _exam_from_form(request.form, errors)
        if not errors:
            report, feasible = _allocation_report(cur, data["role_id"], data["allocations"])
            data["allocations"] = report
            for a in report:
                if a["available"] < a["count"]:
                    errors.append(
                        f"Allocation {a['position']} needs {a['count']} questions but only {a['available']} "
                        "active questions for this role match it."
                    )
            if feasible is False and not errors:
                errors.append(
                    "The allocations overlap and share too few questions to fill all of them at once. "
                    "Lower a count or narrow an allocation."
                )
            regular = sum(a["count"] for a in data["allocations"])
            errors += check_controls(cur, data["role_id"], regular, data["controls"])
        if errors:
            for e in errors:
                flash(e, "error")
            return _exam_form(cur, {**(exam or {}), **data}, roles, areas, 400)

        cols = ("title", "role_id", "instructions", "question_count", "time_limit_minutes", "default_question_seconds")
        values = tuple(data[c] for c in cols)
        if exam_id:
            cur.execute(
                "UPDATE exams SET title=%s, role_id=%s, instructions=%s, question_count=%s, "
                "time_limit_minutes=%s, default_question_seconds=%s, active=%s WHERE id = %s",
                (*values, data["active"], exam_id),
            )
        else:
            cur.execute(
                "INSERT INTO exams (title, role_id, instructions, question_count, time_limit_minutes, "
                "default_question_seconds, active, created_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (*values, data["active"], g.admin_email),
            )
            exam_id = cur.fetchone()["id"]
        blueprint_id = _save_blueprint(cur, exam_id, blueprint, data)
        audit(cur, g.admin_email, "exam_saved", detail={"exam_id": exam_id, "blueprint_id": blueprint_id})
    flash("Exam saved.", "ok")
    return redirect(url_for("admin.exam", exam_id=exam_id))


@bp.route("/exams/<int:exam_id>")
@admin_required
def exam(exam_id):
    with cursor() as cur:
        expire_overdue(cur, g.admin_email)
        cur.execute(
            "SELECT e.*, r.name AS role_name FROM exams e JOIN roles r ON r.id = e.role_id WHERE e.id = %s", (exam_id,)
        )
        exam = cur.fetchone() or abort(404)
        blueprint = load_blueprint(cur, exam["blueprint_id"]) if exam["blueprint_id"] else None
        allocations, feasible = _allocation_report(cur, exam["role_id"], blueprint["allocations"] if blueprint else [])
        controls = None
        if blueprint and (blueprint["control_types"] or blueprint["anchor_ids"]):
            regular = sum(a["count"] for a in blueprint["allocations"])
            problems = check_controls(cur, exam["role_id"], regular, blueprint)
            cur.execute(
                "SELECT external_id FROM questions WHERE id = ANY(%s) ORDER BY external_id", (blueprint["anchor_ids"],)
            )
            controls = {
                **{f: blueprint[f] for f in CONTROL_FIELDS},
                "count": control_count(regular, blueprint),
                "anchors": [r["external_id"] for r in cur.fetchall()],
                "problems": problems,
            }
            feasible = feasible and not problems
        cur.execute("SELECT id, name FROM areas")
        area_names = {a["id"]: a["name"] for a in cur.fetchall()}
        cur.execute(
            "SELECT i.id, i.email, i.candidate_name, i.expires_at, i.revoked_at, i.created_at, i.emailed_at, "
            "i.expires_at < now() AS expired, a.id AS attempt_id, a.status, a.reviewed_at, "
            "(SELECT sum(coalesce(aq.manual_score, aq.auto_score)) FROM attempt_questions aq "
            " WHERE aq.attempt_id = a.id AND aq.scored) AS score, a.max_score "
            "FROM invites i LEFT JOIN attempts a ON a.invite_id = i.id WHERE i.exam_id = %s "
            "ORDER BY i.created_at DESC",
            (exam_id,),
        )
        invites = cur.fetchall()
    return render_template(
        "admin/exam.html",
        exam=exam,
        blueprint=blueprint,
        allocations=allocations,
        feasible=feasible,
        controls=controls,
        area_names=area_names,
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


def _review_image(item):
    ref = item.get("image")
    return {"url": url_for("admin.image", sha=ref["sha"]), "alt": ref["alt"]} if ref else None


def _describe(kind, payload, answer_key, response):
    """Turn stored ids into human-readable text (and images) for reviewers."""
    view = {"image": _review_image(payload)}
    if kind == "multiple_choice":
        texts = {o["id"]: o["text"] for o in payload["options"]}
        view["options"] = [
            {
                "text": o["text"],
                "image": _review_image(o),
                "correct": o["id"] in answer_key["correct"],
                "chosen": bool(response) and o["id"] in response.get("choices", []),
            }
            for o in payload["options"]
        ]
        view["chosen"] = [texts[c] for c in (response or {}).get("choices", []) if c in texts]
        return view
    if kind == "matching":
        left = {o["id"]: o for o in payload["left"]}
        right = {o["id"]: o["text"] for o in payload["right"]}
        given = (response or {}).get("pairs", {})
        view["pairs"] = [
            {
                "left": left[lid]["text"],
                "image": _review_image(left[lid]),
                "expected": right[rid],
                "given": right.get(given.get(lid), "—"),
                "ok": given.get(lid) == rid,
            }
            for lid, rid in answer_key["pairs"].items()
        ]
        return view
    view.update(text=(response or {}).get("text", ""), rubric=answer_key.get("rubric", ""))
    return view


def control_summary(items):
    """Per-attempt control results for review and export. Items need control, kind, payload, answer_key, response, points and score."""
    summary = {
        "attention": 0,
        "attention_passed": 0,
        "ai_check": 0,
        "ai_flags": 0,
        "anchor_score": Decimal(0),
        "anchor_max": Decimal(0),
    }
    for it in items:
        control = it["control"]
        if control is None:
            continue
        it["control_result"] = control_result(
            control, it["kind"], it["payload"], it["answer_key"], it["response"], it["score"], it["points"]
        )
        if control == "attention":
            summary["attention"] += 1
            summary["attention_passed"] += not it["control_result"]["flag"]
        elif control == "ai_check":
            summary["ai_check"] += 1
            summary["ai_flags"] += it["control_result"]["flag"]
        else:
            summary["anchor_score"] += it["score"] or 0
            summary["anchor_max"] += it["points"]
    return summary


def area_subtotals(items):
    """Score, maximum and ungraded count per area, in order of first appearance. Items need area_name, points and score."""
    totals = {}
    for it in items:
        if not it["scored"]:
            continue
        t = totals.setdefault(
            it["area_name"], {"area": it["area_name"], "score": Decimal(0), "max": Decimal(0), "pending": 0}
        )
        t["score"] += it["score"] if it["score"] is not None else 0
        t["max"] += it["points"]
        t["pending"] += it["score"] is None
    return list(totals.values())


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
            "SELECT aq.*, q.level, q.external_id, "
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
    scored = [it for it in items if it["scored"]]
    total = sum((it["score"] or 0) for it in scored)
    pending = sum(1 for it in scored if it["score"] is None)
    subtotals = area_subtotals(items)
    controls = control_summary(items)
    flags = sum(1 for ev in events if ev["event"].startswith("client_") and ev["event"] != "client_visibility_visible")
    return render_template(
        "admin/attempt.html",
        att=att,
        items=items,
        events=events,
        total=total,
        pending=pending,
        flags=flags,
        subtotals=subtotals,
        controls=controls,
    )


@bp.route("/attempts/<int:attempt_id>/grade", methods=["POST"])
@admin_required
def grade(attempt_id):
    with cursor() as cur:
        cur.execute(
            "SELECT aq.position, aq.points, aq.scored FROM attempt_questions aq "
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
            if raw and not r["scored"]:
                raw = ""  # unscored controls take notes only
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
            "SELECT a.id, i.email, i.candidate_name, a.status, a.started_at, a.submitted_at, a.max_score, "
            "a.reviewed_at, b.version AS blueprint_version, "
            "(SELECT sum(coalesce(aq.manual_score, aq.auto_score)) FROM attempt_questions aq "
            " WHERE aq.attempt_id = a.id AND aq.scored) AS score, "
            "(SELECT count(*) FROM attempt_questions aq WHERE aq.attempt_id = a.id AND aq.scored "
            " AND aq.manual_score IS NULL AND aq.auto_score IS NULL) AS ungraded "
            "FROM attempts a JOIN invites i ON i.id = a.invite_id "
            "LEFT JOIN blueprint_versions b ON b.id = a.blueprint_id WHERE a.exam_id = %s ORDER BY a.started_at",
            (exam_id,),
        )
        rows = cur.fetchall()
        cur.execute(
            "SELECT aq.attempt_id, aq.area_name, aq.points, aq.scored, aq.control, aq.kind, aq.payload, "
            "aq.answer_key, aq.response, coalesce(aq.manual_score, aq.auto_score) AS score "
            "FROM attempt_questions aq JOIN attempts a ON a.id = aq.attempt_id WHERE a.exam_id = %s "
            "ORDER BY aq.attempt_id, aq.position",
            (exam_id,),
        )
        by_attempt = {}
        for item in cur.fetchall():
            by_attempt.setdefault(item["attempt_id"], []).append(item)
        audit(cur, g.admin_email, "results_exported", detail={"exam_id": exam_id})
    areas = sorted({item["area_name"] for items in by_attempt.values() for item in items if item["scored"]})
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
        "blueprint_version",
    ]
    control_cols = [
        "attention_checks_passed",
        "attention_checks",
        "ai_assistance_flags",
        "ai_assistance_checks",
        "anchor_score",
        "anchor_max",
    ]
    w.writerow(cols + control_cols + [f"{label}: {area}" for area in areas for label in ("score", "max")])
    for r in rows:
        items = by_attempt.get(r["id"], [])
        subtotals = {t["area"]: t for t in area_subtotals(items)}
        ctl = control_summary(items)
        control_values = [
            ctl["attention_passed"],
            ctl["attention"],
            ctl["ai_flags"],
            ctl["ai_check"],
            ctl["anchor_score"],
            ctl["anchor_max"],
        ]
        per_area = []
        for area in areas:
            t = subtotals.get(area)
            per_area += [t["score"], t["max"]] if t else ["", ""]
        w.writerow([_csv_safe(v) for v in [r[c] for c in cols] + control_values + per_area])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=exam-{exam_id}-results.csv"},
    )


# --- Assessment areas ------------------------------------------------------------


@bp.route("/areas", methods=["GET", "POST"])
@admin_required
def areas():
    """Managed assessment areas. Slugs are permanent because banks reference them; names can be changed."""
    with cursor() as cur:
        if request.method == "POST":
            slug = (request.form.get("slug") or "").strip().lower()
            name = (request.form.get("name") or "").strip()
            if not AREA_SLUG_RE.match(slug) or not 0 < len(name) <= 100:
                flash(
                    "Enter a slug (lowercase letters, digits and dashes) and a name of up to 100 characters.", "error"
                )
                return redirect(url_for("admin.areas"))
            cur.execute(
                "INSERT INTO areas (slug, name) VALUES (%s, %s) ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name",
                (slug, name),
            )
            # questions.category mirrors the area name for compatibility; keep it in sync on rename.
            cur.execute(
                "UPDATE questions SET category = %s WHERE area_id = (SELECT id FROM areas WHERE slug = %s)",
                (name, slug),
            )
            audit(cur, g.admin_email, "area_saved", detail={"slug": slug})
            flash(f"Saved area '{name}'.", "ok")
            return redirect(url_for("admin.areas"))
        cur.execute(
            "SELECT a.slug, a.name, count(q.id) FILTER (WHERE q.active) AS active, count(q.id) AS total "
            "FROM areas a LEFT JOIN questions q ON q.area_id = a.id GROUP BY a.id ORDER BY a.name"
        )
        rows = cur.fetchall()
    return render_template("admin/areas.html", areas=rows)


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
