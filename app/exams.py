"""Attempt lifecycle. All timing is enforced server-side using the database clock.

Questions are served one at a time, in order, with no going back. Serving a question stamps `served_at` and a per-question deadline (capped by the exam deadline). Answers arriving after deadline + grace are discarded. The browser countdown is a convenience only; it is never trusted.
"""

import random
from datetime import timedelta

from flask import current_app
from psycopg2.extras import Json

from .db import audit
from .questions import UNSCORED_CONTROLS, auto_grade, build_presentation, parse_response


class ExamUnavailable(Exception):
    pass


ORDERINGS = ("grouped", "shuffled")
_rng = random.SystemRandom()


def load_blueprint(cur, blueprint_id):
    """Return a blueprint version with its allocations, or None."""
    cur.execute("SELECT * FROM blueprint_versions WHERE id = %s", (blueprint_id,))
    blueprint = cur.fetchone()
    if blueprint is None:
        return None
    cur.execute(
        "SELECT position, area_ids, kinds, levels, count FROM blueprint_allocations "
        "WHERE blueprint_id = %s ORDER BY position",
        (blueprint_id,),
    )
    blueprint["allocations"] = cur.fetchall()
    return blueprint


def _role_pool(cur, role_id):
    cur.execute(
        "SELECT q.id, q.area_id, q.kind, q.level FROM questions q "
        "JOIN question_roles qr ON qr.question_id = q.id WHERE qr.role_id = %s AND q.active AND q.control IS NULL "
        "ORDER BY q.id",
        (role_id,),
    )
    return cur.fetchall()


def _matches(allocation, q):
    return (
        (not allocation["area_ids"] or q["area_id"] in allocation["area_ids"])
        and (not allocation["kinds"] or q["kind"] in allocation["kinds"])
        and (not allocation["levels"] or q["level"] in allocation["levels"])
    )


def _assign(allocations, candidates):
    """Assign a distinct question to every allocation slot, or return None if that is impossible.

    Allocations may overlap (for example "any SQL question" and "any matching question"), so a greedy draw can fail where a valid draw exists. This is bipartite matching (Kuhn's augmenting paths) between slots and questions. Candidate lists are tried in their given order, so shuffled lists give a random draw; for non-overlapping allocations the draw is uniform.
    """
    slots = [i for i, a in enumerate(allocations) for _ in range(a["count"])]
    owner = {}

    def place(slot, seen):
        for qid in candidates[slots[slot]]:
            if qid in seen:
                continue
            seen.add(qid)
            if qid not in owner or place(owner[qid], seen):
                owner[qid] = slot
                return True
        return False

    for slot in range(len(slots)):
        if not place(slot, set()):
            return None
    return sorted(((slots[slot], qid) for qid, slot in owner.items()), key=lambda pair: pair[0])


def check_blueprint(cur, role_id, allocations):
    """Report pool sufficiency: (available count per allocation, whether every allocation can be filled at once)."""
    pool = _role_pool(cur, role_id)
    candidates = [[q["id"] for q in pool if _matches(a, q)] for a in allocations]
    return [len(c) for c in candidates], bool(allocations) and _assign(allocations, candidates) is not None


def draw_questions(cur, role_id, blueprint):
    """Draw an attempt's questions from a blueprint. Returns [(allocation position, question id)] in presentation order.

    Raises ExamUnavailable when the active pool can no longer satisfy every allocation exactly.
    """
    allocations = blueprint["allocations"]
    pool = _role_pool(cur, role_id)
    candidates = []
    for a in allocations:
        ids = [q["id"] for q in pool if _matches(a, q)]
        _rng.shuffle(ids)
        candidates.append(ids)
    assigned = _assign(allocations, candidates) if allocations else None
    if assigned is None:
        raise ExamUnavailable("This exam can't be started right now. Please contact the hiring team.")
    drawn = [(allocations[i]["position"], qid) for i, qid in assigned]
    if blueprint["ordering"] == "shuffled":
        _rng.shuffle(drawn)
    else:  # grouped: allocations in blueprint order, random within each
        groups = {}
        for position, qid in drawn:
            groups.setdefault(position, []).append(qid)
        drawn = []
        for position in sorted(groups):
            _rng.shuffle(groups[position])
            drawn.extend((position, qid) for qid in groups[position])
    return drawn


# --- Control questions ------------------------------------------------------------------------
# Attention and AI-assistance checks are drawn at one per `control_every` regular questions (at least one when enabled); every selected anchor is included. Controls count toward the exam's question total. The eligible positions, from `control_earliest` (never below 5) to the last question, are split into one block per control, and each control lands at a random position within its block.

MIN_CONTROL_POSITION = 5


def control_count(regular, controls):
    """Number of controls an attempt receives for `regular` blueprint questions and the given control settings."""
    every = controls["control_every"]
    drawn = max(1, regular // every) if controls["control_types"] and every else 0
    return drawn + len(controls["anchor_ids"])


def _control_pool(cur, role_id, control):
    cur.execute(
        "SELECT q.id FROM questions q JOIN question_roles qr ON qr.question_id = q.id "
        "WHERE qr.role_id = %s AND q.active AND q.control = %s ORDER BY q.id",
        (role_id, control),
    )
    return [r["id"] for r in cur.fetchall()]


def _type_counts(drawn, types, start=0):
    """Split `drawn` controls across the enabled types as evenly as possible, starting at `start`."""
    counts = dict.fromkeys(types, 0)
    for i in range(drawn):
        counts[types[(start + i) % len(types)]] += 1
    return counts


def check_controls(cur, role_id, regular, controls):
    """Problems with a blueprint's control settings, as messages for the exam editor. Empty when they are valid."""
    types, anchors = controls["control_types"], controls["anchor_ids"]
    if not types and not anchors:
        return []
    errors = []
    earliest = controls["control_earliest"]
    if earliest < MIN_CONTROL_POSITION:
        errors.append(f"Controls can't appear before question {MIN_CONTROL_POSITION}.")
    if types and not controls["control_every"]:
        errors.append("Set how often controls appear (one per N questions).")
        return errors
    k = control_count(regular, controls)
    total = regular + k
    if total < earliest or total - earliest + 1 < k:
        errors.append(
            f"This exam has {total} questions including {k} controls, but controls can only appear from question "
            f"{earliest}. Add questions, lower the earliest position, or use fewer controls."
        )
    if total > 200:
        errors.append("An exam can have at most 200 questions including controls.")
    if types:
        # Types are filled in rotation from a random start, so each type may need up to its rounded-up share.
        need = -(-(k - len(anchors)) // len(types))
        for control in types:
            available = len(_control_pool(cur, role_id, control))
            if available < need:
                label = "attention checks" if control == "attention" else "AI-assistance checks"
                errors.append(f"This exam needs {need} active {label} for the role, but only {available} exist.")
    if anchors:
        valid = set(_control_pool(cur, role_id, "anchor"))
        if not set(anchors) <= valid:
            errors.append("Every selected calibration anchor must be an active anchor question for this role.")
    return errors


def place_controls(regular, controls, earliest):
    """Interleave controls with regular questions. Returns the combined sequence in presentation order."""
    k, total = len(controls), len(regular) + len(controls)
    span = total - earliest + 1
    positions = []
    for j in range(k):
        lo, hi = earliest + (j * span) // k, earliest + ((j + 1) * span) // k - 1
        positions.append(_rng.randint(lo, hi))
    slots = dict(zip(positions, controls, strict=True))
    rest = iter(regular)
    return [slots[p] if p in slots else next(rest) for p in range(1, total + 1)]


def draw_controls(cur, role_id, regular, blueprint):
    """Draw the control questions for an attempt: [(control type, question id)] in random order."""
    types, anchors = blueprint["control_types"], blueprint["anchor_ids"]
    if not types and not anchors:
        return []
    if check_controls(cur, role_id, regular, blueprint):
        raise ExamUnavailable("This exam can't be started right now. Please contact the hiring team.")
    drawn = [("anchor", qid) for qid in anchors]
    if types:
        counts = _type_counts(control_count(regular, blueprint) - len(anchors), types, _rng.randrange(len(types)))
        for control, n in counts.items():
            pool = _control_pool(cur, role_id, control)
            if len(pool) < n:
                raise ExamUnavailable("This exam can't be started right now. Please contact the hiring team.")
            drawn += [(control, qid) for qid in _rng.sample(pool, n)]
    _rng.shuffle(drawn)
    return drawn


def start_attempt(cur, invite, exam, actor):
    """Create the attempt for an invite (idempotent). Returns the attempt row."""
    cur.execute("SELECT * FROM attempts WHERE invite_id = %s", (invite["id"],))
    existing = cur.fetchone()
    if existing:
        return existing

    blueprint = load_blueprint(cur, exam["blueprint_id"]) if exam.get("blueprint_id") else None
    if blueprint is None:
        raise ExamUnavailable("This exam can't be started right now. Please contact the hiring team.")
    regular = [(allocation, None, qid) for allocation, qid in draw_questions(cur, exam["role_id"], blueprint)]
    controls = [(None, control, qid) for control, qid in draw_controls(cur, exam["role_id"], len(regular), blueprint)]
    drawn = place_controls(regular, controls, blueprint["control_earliest"]) if controls else regular
    cur.execute(
        "SELECT q.id, q.kind, q.prompt, q.payload, q.answer_key, q.points, q.time_limit_seconds, "
        "q.area_id, a.name AS area_name FROM questions q JOIN areas a ON a.id = q.area_id WHERE q.id = ANY(%s)",
        ([qid for _, _, qid in drawn],),
    )
    rows = {q["id"]: q for q in cur.fetchall()}

    cur.execute(
        "INSERT INTO attempts (invite_id, exam_id, blueprint_id, deadline_at, max_score) "
        "VALUES (%s, %s, %s, now() + %s, %s) ON CONFLICT (invite_id) DO NOTHING RETURNING *",
        (
            invite["id"],
            exam["id"],
            blueprint["id"],
            timedelta(minutes=exam["time_limit_minutes"]),
            sum(rows[qid]["points"] for _, control, qid in drawn if control not in UNSCORED_CONTROLS),
        ),
    )
    attempt = cur.fetchone()
    if attempt is None:  # a concurrent request created it first
        cur.execute("SELECT * FROM attempts WHERE invite_id = %s", (invite["id"],))
        return cur.fetchone()

    for position, (allocation, control, qid) in enumerate(drawn, 1):
        q = rows[qid]
        cur.execute(
            "INSERT INTO attempt_questions (attempt_id, position, question_id, kind, prompt, payload, "
            "answer_key, points, time_limit_seconds, presentation, area_id, area_name, allocation, control, scored) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                attempt["id"],
                position,
                q["id"],
                q["kind"],
                q["prompt"],
                Json(q["payload"]),
                Json(q["answer_key"]),
                q["points"],
                q["time_limit_seconds"] or exam["default_question_seconds"],
                Json(build_presentation(q["kind"], q["payload"])),
                q["area_id"],
                q["area_name"],
                allocation,
                control,
                control not in UNSCORED_CONTROLS,
            ),
        )
    audit(
        cur,
        actor,
        "attempt_started",
        attempt["id"],
        {"questions": len(drawn), "blueprint_version": blueprint["version"]},
    )
    return attempt


def _lock_attempt(cur, attempt_id):
    cur.execute("SELECT *, now() AS db_now FROM attempts WHERE id = %s FOR UPDATE", (attempt_id,))
    return cur.fetchone()


def _grace():
    return timedelta(seconds=current_app.config["ANSWER_GRACE_SECONDS"])


def finalize(cur, attempt_id, status, actor):
    cur.execute(
        "UPDATE attempt_questions SET timed_out = TRUE WHERE attempt_id = %s AND answered_at IS NULL",
        (attempt_id,),
    )
    # Unanswered auto-gradable questions score zero; short answers stay ungraded.
    cur.execute(
        "UPDATE attempt_questions SET auto_score = 0 "
        "WHERE attempt_id = %s AND answered_at IS NULL AND kind <> 'short_answer'",
        (attempt_id,),
    )
    # An expired attempt ends at its deadline, regardless of when the expiry is detected.
    cur.execute(
        "UPDATE attempts SET status = %s, "
        "submitted_at = CASE WHEN %s = 'expired' THEN LEAST(now(), deadline_at) ELSE now() END "
        "WHERE id = %s AND status = 'in_progress'",
        (status, status, attempt_id),
    )
    audit(cur, actor, f"attempt_{status}", attempt_id)


def current_question(cur, attempt_id, actor):
    """Return (attempt, question_row) for the question the candidate should see now.

    question_row is None when the attempt is over (submitted, expired, or finished). Serves the next question (starting its timer) if needed.
    """
    attempt = _lock_attempt(cur, attempt_id)
    if attempt is None or attempt["status"] != "in_progress":
        return attempt, None
    now = attempt["db_now"]
    if now > attempt["deadline_at"] + _grace():
        finalize(cur, attempt_id, "expired", actor)
        return _lock_attempt(cur, attempt_id), None

    while True:
        cur.execute(
            "SELECT aq.* FROM attempt_questions aq WHERE aq.attempt_id = %s AND aq.answered_at IS NULL AND NOT aq.timed_out "
            "ORDER BY aq.position LIMIT 1",
            (attempt_id,),
        )
        row = cur.fetchone()
        if row is None:
            finalize(cur, attempt_id, "submitted", actor)
            return _lock_attempt(cur, attempt_id), None
        if row["served_at"] is None:
            limit = row["time_limit_seconds"]
            deadline = attempt["deadline_at"]
            if limit:
                deadline = min(deadline, now + timedelta(seconds=limit))
            cur.execute(
                "UPDATE attempt_questions SET served_at = %s, deadline_at = %s WHERE attempt_id = %s AND position = %s",
                (now, deadline, attempt_id, row["position"]),
            )
            row["served_at"], row["deadline_at"] = now, deadline
            return attempt, row
        if now > row["deadline_at"] + _grace():
            _time_out(cur, row)
            continue
        return attempt, row


def served_question(cur, attempt_id):
    """The question on screen now (served, unanswered and within its deadline), without serving a new one or changing any state."""
    cur.execute(
        "SELECT aq.* FROM attempt_questions aq JOIN attempts a ON a.id = aq.attempt_id "
        "WHERE aq.attempt_id = %s AND a.status = 'in_progress' AND aq.served_at IS NOT NULL "
        "AND aq.answered_at IS NULL AND NOT aq.timed_out AND now() <= aq.deadline_at + %s "
        "ORDER BY aq.position LIMIT 1",
        (attempt_id, _grace()),
    )
    return cur.fetchone()


def _time_out(cur, row):
    cur.execute(
        "UPDATE attempt_questions SET timed_out = TRUE, auto_score = %s WHERE attempt_id = %s AND position = %s",
        (None if row["kind"] == "short_answer" else 0, row["attempt_id"], row["position"]),
    )


def record_answer(cur, attempt_id, position, form, actor):
    """Store an answer for the current question. Returns 'saved', 'late', or 'stale'."""
    attempt, row = current_question(cur, attempt_id, actor)
    if row is None or row["position"] != position:
        return "stale"  # already answered, timed out, or a replayed/out-of-order post
    if attempt["db_now"] > row["deadline_at"] + _grace():
        _time_out(cur, row)
        audit(cur, actor, "answer_late", attempt_id, {"position": position})
        return "late"
    response = parse_response(
        row["kind"], row["payload"], row["presentation"], form, current_app.config["SHORT_ANSWER_MAX_CHARS"]
    )
    score = auto_grade(row["kind"], row["answer_key"], response, row["points"])
    cur.execute(
        "UPDATE attempt_questions SET response = %s, auto_score = %s, answered_at = now() "
        "WHERE attempt_id = %s AND position = %s",
        (Json(response), score, attempt_id, position),
    )
    cur.execute(
        "SELECT 1 FROM attempt_questions WHERE attempt_id = %s AND answered_at IS NULL AND NOT timed_out LIMIT 1",
        (attempt_id,),
    )
    if cur.fetchone() is None:  # last question: submit now, don't wait for another page load
        finalize(cur, attempt_id, "submitted", actor)
    return "saved"


def remaining_seconds(attempt, row):
    now = attempt["db_now"]
    return {
        "question": max(0, int((row["deadline_at"] - now).total_seconds())),
        "exam": max(0, int((attempt["deadline_at"] - now).total_seconds())),
        "question_limited": row["deadline_at"] < attempt["deadline_at"],
    }


def expire_overdue(cur, actor="system"):
    """Finalize abandoned attempts whose deadline has passed. Returns how many were closed."""
    cur.execute(
        "SELECT id FROM attempts WHERE status = 'in_progress' AND deadline_at + %s < now() FOR UPDATE SKIP LOCKED",
        (_grace(),),
    )
    ids = [r["id"] for r in cur.fetchall()]
    for attempt_id in ids:
        finalize(cur, attempt_id, "expired", actor)
    return len(ids)
