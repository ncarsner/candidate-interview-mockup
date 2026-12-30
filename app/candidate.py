"""Candidate flow: invite link -> verify identity (OAuth) -> instructions -> timed questions."""

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for

from .auth import enabled_providers
from .db import audit, cursor
from .exams import ExamUnavailable, current_question, record_answer, remaining_seconds, served_question, start_attempt
from .images import image_response
from .questions import render_view
from .security import candidate_required, hash_token, limiter

bp = Blueprint("candidate", __name__)

CLIENT_EVENTS = {"visibility_hidden", "visibility_visible", "paste", "window_blur"}


def _load(cur, invite_id):
    cur.execute(
        "SELECT i.id, i.email, i.candidate_name, i.expires_at, i.revoked_at, "
        "e.id AS exam_id, e.title, e.instructions, e.question_count, e.time_limit_minutes, "
        "e.default_question_seconds, e.role_id, e.blueprint_id, e.active, "
        "(i.expires_at > now()) AS invite_open "
        "FROM invites i JOIN exams e ON e.id = i.exam_id WHERE i.id = %s",
        (invite_id,),
    )
    row = cur.fetchone()
    if row is None or row["revoked_at"] is not None:
        session.clear()
        abort(410)
    cur.execute("SELECT * FROM attempts WHERE invite_id = %s", (invite_id,))
    return row, cur.fetchone()


def _actor():
    return session.get("candidate_email", "candidate")


@bp.route("/i/<token>")
@limiter.limit("10 per minute")
def accept_invite(token):
    if len(token) > 128:
        abort(404)
    with cursor() as cur:
        cur.execute(
            "SELECT id FROM invites WHERE token_hash = %s AND revoked_at IS NULL AND expires_at > now()",
            (hash_token(token),),
        )
        invite = cur.fetchone()
    if invite is None:
        abort(404)  # same response for unknown, expired and revoked: no oracle.
    session.clear()
    session["pending_invite_id"] = invite["id"]
    # Redirect so the token leaves the address bar and browser history entry.
    return redirect(url_for("candidate.invite"))


@bp.route("/invite")
def invite():
    invite_id = session.get("pending_invite_id") or session.get("candidate_invite_id")
    if not invite_id:
        return redirect(url_for("main.index"))
    if session.get("candidate_invite_id"):
        return redirect(url_for("candidate.overview"))
    with cursor() as cur:
        inv, attempt = _load(cur, invite_id)
    return render_template(
        "candidate/invite.html", invite=inv, attempt=attempt, providers=enabled_providers("candidate")
    )


@bp.route("/exam")
@candidate_required
def overview():
    with cursor() as cur:
        inv, attempt = _load(cur, session["candidate_invite_id"])
    if attempt and attempt["status"] == "in_progress":
        return redirect(url_for("candidate.question"))
    return render_template("candidate/overview.html", invite=inv, attempt=attempt)


@bp.route("/exam/start", methods=["POST"])
@candidate_required
@limiter.limit("10 per minute")
def start():
    with cursor() as cur:
        inv, attempt = _load(cur, session["candidate_invite_id"])
        if attempt is None:
            if not inv["invite_open"] or not inv["active"]:
                flash("This invitation can no longer be started.", "error")
                return redirect(url_for("candidate.overview"))
            exam = {
                "id": inv["exam_id"],
                **{
                    k: inv[k]
                    for k in (
                        "role_id",
                        "blueprint_id",
                        "time_limit_minutes",
                        "default_question_seconds",
                    )
                },
            }
            try:
                start_attempt(cur, inv, exam, _actor())
            except ExamUnavailable as exc:
                flash(str(exc), "error")
                return redirect(url_for("candidate.overview"))
    return redirect(url_for("candidate.question"))


@bp.route("/exam/question")
@candidate_required
def question():
    with cursor() as cur:
        inv, attempt = _load(cur, session["candidate_invite_id"])
        if attempt is None:
            return redirect(url_for("candidate.overview"))
        attempt, row = current_question(cur, attempt["id"], _actor())
        if row is None:
            return redirect(url_for("candidate.done"))
        cur.execute("SELECT count(*) AS n FROM attempt_questions WHERE attempt_id = %s", (attempt["id"],))
        total = cur.fetchone()["n"]
    view = render_view(row["kind"], row["payload"], row["presentation"], _candidate_image_url)
    return render_template(
        "candidate/question.html",
        invite=inv,
        row=row,
        view=view,
        total=total,
        remaining=remaining_seconds(attempt, row),
    )


def _candidate_image_url(token, _sha):
    return url_for("candidate.image", token=token)


@bp.route("/exam/image/<token>")
@candidate_required
@limiter.limit("240 per minute")
def image(token):
    """An image of the question currently on screen, by its per-attempt token. Anything else is a 404."""
    with cursor() as cur:
        _inv, attempt = _load(cur, session["candidate_invite_id"])
        row = served_question(cur, attempt["id"]) if attempt else None
        sha = dict((row or {}).get("presentation", {}).get("images", [])).get(token)
        if sha is None:
            abort(404)
        cur.execute("SELECT mime, data FROM images WHERE sha256 = %s", (sha,))
        img = cur.fetchone() or abort(404)
    return image_response(img)


@bp.route("/exam/question/<int:position>", methods=["POST"])
@candidate_required
@limiter.limit("60 per minute")
def answer(position):
    with cursor() as cur:
        _inv, attempt = _load(cur, session["candidate_invite_id"])
        if attempt is None:
            abort(409)
        result = record_answer(cur, attempt["id"], position, request.form, _actor())
    if result == "late":
        flash("Time ran out before that answer arrived, so it was not recorded.", "error")
    return redirect(url_for("candidate.question"))


@bp.route("/exam/event", methods=["POST"])
@candidate_required
@limiter.limit("30 per minute")
def client_event():
    """Informational integrity signals (tab switches, pastes) for reviewers. Never auto-penalized."""
    data = request.get_json(silent=True) or {}
    event = data.get("event")
    if event not in CLIENT_EVENTS:
        abort(400)
    position = data.get("position") if isinstance(data.get("position"), int) else None
    with cursor() as cur:
        _inv, attempt = _load(cur, session["candidate_invite_id"])
        if attempt is None or attempt["status"] != "in_progress":
            return jsonify(ok=False), 409
        audit(cur, _actor(), f"client_{event}", attempt["id"], {"position": position})
    return jsonify(ok=True)


@bp.route("/exam/done")
@candidate_required
def done():
    with cursor() as cur:
        inv, attempt = _load(cur, session["candidate_invite_id"])
    if attempt is None:
        return redirect(url_for("candidate.overview"))
    if attempt["status"] == "in_progress":
        return redirect(url_for("candidate.question"))
    return render_template("candidate/done.html", invite=inv, attempt=attempt)
