"""Question bank: import validation, per-attempt presentation, and grading.

Security model for answer keys:
* `payload` (candidate-visible) and `answer_key` (never rendered) are stored apart.
* Each attempt shuffles options and replaces their ids with random opaque tokens, so neither order nor ids in the page source hint at the correct answer.
* Responses are mapped back to real ids server-side before grading.
"""

import random
import re
import secrets
from decimal import ROUND_HALF_UP, Decimal

from psycopg2.extras import Json

KINDS = ("multiple_choice", "short_answer", "matching")

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class ImportErrorList(ValueError):
    def __init__(self, errors):
        super().__init__("; ".join(errors))
        self.errors = errors


def _text(value, field, errors, where, max_len=4000, required=True):
    if not isinstance(value, str) or (required and not value.strip()):
        errors.append(f"{where}: '{field}' must be a non-empty string")
        return ""
    if len(value) > max_len:
        errors.append(f"{where}: '{field}' exceeds {max_len} characters")
    return value.strip()


def normalize_bank(data):
    """Validate an uploaded bank and return (roles, questions, areas) ready for upsert_bank().

    Raises ImportErrorList listing every problem found, so authors can fix them in one pass.
    """
    errors = []
    if not isinstance(data, dict):
        raise ImportErrorList(["top level must be an object with 'roles' and 'questions'"])

    roles = []
    for i, r in enumerate(data.get("roles", [])):
        where = f"roles[{i}]"
        if not isinstance(r, dict) or not _SLUG_RE.match(str(r.get("slug", ""))):
            errors.append(f"{where}: 'slug' must be lowercase letters, digits and dashes")
            continue
        roles.append(
            {
                "slug": r["slug"],
                "name": _text(r.get("name"), "name", errors, where, 200),
                "description": _text(r.get("description", ""), "description", errors, where, 1000, required=False),
            }
        )

    areas = []
    for i, a in enumerate(data.get("areas", [])):
        where = f"areas[{i}]"
        if not isinstance(a, dict) or not _SLUG_RE.match(str(a.get("slug", ""))):
            errors.append(f"{where}: 'slug' must be lowercase letters, digits and dashes")
            continue
        areas.append({"slug": a["slug"], "name": _text(a.get("name"), "name", errors, where, 100)})

    questions, seen = [], set()
    raw_questions = data.get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        errors.append("'questions' must be a non-empty list")
        raw_questions = []
    for i, q in enumerate(raw_questions):
        where = f"questions[{i}]"
        if not isinstance(q, dict):
            errors.append(f"{where}: must be an object")
            continue
        qid = str(q.get("id", ""))
        where = f"question '{qid}'" if qid else where
        if not _ID_RE.match(qid):
            errors.append(f"{where}: 'id' must match {_ID_RE.pattern}")
        elif qid in seen:
            errors.append(f"{where}: duplicate id")
        seen.add(qid)

        kind = q.get("kind")
        if kind not in KINDS:
            errors.append(f"{where}: 'kind' must be one of {', '.join(KINDS)}")
            continue
        q_roles = q.get("roles")
        if not isinstance(q_roles, list) or not q_roles or not all(isinstance(s, str) for s in q_roles):
            errors.append(f"{where}: 'roles' must be a non-empty list of role slugs")
            q_roles = []

        if not _SLUG_RE.match(str(q.get("area", ""))):
            errors.append(f"{where}: 'area' must be an area slug (lowercase letters, digits and dashes)")

        points = q.get("points", 1)
        if not isinstance(points, (int, float)) or isinstance(points, bool) or not 0 < points <= 1000:
            errors.append(f"{where}: 'points' must be a number between 0 and 1000")
            points = 1
        limit = q.get("time_limit_seconds")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or not 10 <= limit <= 7200):
            errors.append(f"{where}: 'time_limit_seconds' must be an integer from 10 to 7200")
            limit = None

        out = {
            "external_id": qid,
            "kind": kind,
            "prompt": _text(q.get("prompt"), "prompt", errors, where, 8000),
            "area": str(q.get("area", "")),
            "level": _text(q.get("level", "Any"), "level", errors, where, 50),
            "points": points,
            "time_limit_seconds": limit,
            "roles": q_roles,
        }
        try:
            out["payload"], out["answer_key"] = _KIND_BUILDERS[kind](q)
        except ValueError as exc:
            errors.append(f"{where}: {exc}")
            continue
        questions.append(out)

    if errors:
        raise ImportErrorList(errors)
    return roles, questions, areas


def _build_multiple_choice(q):
    options, correct = q.get("options"), q.get("correct")
    if not isinstance(options, list) or not 2 <= len(options) <= 12:
        raise ValueError("'options' must list 2 to 12 strings")
    if not all(isinstance(o, str) and o.strip() and len(o) <= 2000 for o in options):
        raise ValueError("every option must be a non-empty string (max 2000 chars)")
    if not isinstance(correct, list) or not correct:
        raise ValueError("'correct' must list the zero-based index(es) of the right option(s)")
    if not all(isinstance(c, int) and not isinstance(c, bool) and 0 <= c < len(options) for c in correct):
        raise ValueError("'correct' contains an index outside 'options'")
    multiple = bool(q.get("multiple", len(correct) > 1))
    if not multiple and len(correct) != 1:
        raise ValueError("single-answer question must have exactly one 'correct' index")
    payload = {"multiple": multiple, "options": [{"id": f"o{i}", "text": o.strip()} for i, o in enumerate(options)]}
    return payload, {"correct": sorted({f"o{c}" for c in correct})}


def _build_matching(q):
    pairs, distractors = q.get("pairs"), q.get("distractors", [])
    if not isinstance(pairs, list) or not 2 <= len(pairs) <= 12:
        raise ValueError("'pairs' must list 2 to 12 [left, right] pairs")
    if not all(isinstance(p, list) and len(p) == 2 and all(isinstance(s, str) and s.strip() for s in p) for p in pairs):
        raise ValueError("each pair must be [left, right] non-empty strings")
    if not isinstance(distractors, list) or not all(isinstance(d, str) and d.strip() for d in distractors):
        raise ValueError("'distractors' must be a list of strings")
    rights = [p[1].strip() for p in pairs] + [d.strip() for d in distractors]
    if len(set(rights)) != len(rights):
        raise ValueError("right-hand items and distractors must be unique")
    payload = {
        "left": [{"id": f"l{i}", "text": p[0].strip()} for i, p in enumerate(pairs)],
        "right": [{"id": f"r{i}", "text": t} for i, t in enumerate(rights)],
    }
    return payload, {"pairs": {f"l{i}": f"r{i}" for i in range(len(pairs))}}


def _build_short_answer(q):
    max_length = q.get("max_length", 2000)
    if not isinstance(max_length, int) or not 1 <= max_length <= 20000:
        raise ValueError("'max_length' must be an integer from 1 to 20000")
    rubric = q.get("rubric", "")
    if not isinstance(rubric, str):
        raise ValueError("'rubric' must be a string")
    return {"max_length": max_length}, {"rubric": rubric.strip()}


_KIND_BUILDERS = {
    "multiple_choice": _build_multiple_choice,
    "matching": _build_matching,
    "short_answer": _build_short_answer,
}


def upsert_bank(cur, roles, questions, areas=()):
    """Insert or update areas, roles and questions by slug / external id. Returns counts.

    Questions may reference areas declared in the same bank or already stored; any other area is rejected.
    """
    for a in areas:
        cur.execute(
            "INSERT INTO areas (slug, name) VALUES (%s, %s) ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name",
            (a["slug"], a["name"]),
        )
    cur.execute("SELECT id, slug, name FROM areas")
    area_rows = {row["slug"]: row for row in cur.fetchall()}
    missing_areas = sorted({q["area"] for q in questions if q["area"] not in area_rows})
    if missing_areas:
        raise ImportErrorList([f"unknown areas: {missing_areas}"])
    for r in roles:
        cur.execute(
            "INSERT INTO roles (slug, name, description) VALUES (%s, %s, %s) "
            "ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name, description = EXCLUDED.description",
            (r["slug"], r["name"], r["description"]),
        )
    cur.execute("SELECT id, slug FROM roles")
    role_ids = {row["slug"]: row["id"] for row in cur.fetchall()}
    missing = sorted({s for q in questions for s in q["roles"] if s not in role_ids})
    if missing:
        raise ImportErrorList([f"unknown roles: {missing}"])
    for q in questions:
        cur.execute(
            "INSERT INTO questions (external_id, kind, prompt, area_id, category, level, points, "
            "time_limit_seconds, payload, answer_key) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (external_id) DO UPDATE SET kind = EXCLUDED.kind, prompt = EXCLUDED.prompt, "
            "area_id = EXCLUDED.area_id, category = EXCLUDED.category, level = EXCLUDED.level, points = EXCLUDED.points, "
            "time_limit_seconds = EXCLUDED.time_limit_seconds, payload = EXCLUDED.payload, "
            "answer_key = EXCLUDED.answer_key, updated_at = now() RETURNING id",
            (
                q["external_id"],
                q["kind"],
                q["prompt"],
                area_rows[q["area"]]["id"],
                area_rows[q["area"]]["name"],
                q["level"],
                q["points"],
                q["time_limit_seconds"],
                Json(q["payload"]),
                Json(q["answer_key"]),
            ),
        )
        qid = cur.fetchone()["id"]
        cur.execute("DELETE FROM question_roles WHERE question_id = %s", (qid,))
        for slug in q["roles"]:
            cur.execute("INSERT INTO question_roles (question_id, role_id) VALUES (%s, %s)", (qid, role_ids[slug]))
    return {"areas": len(areas), "roles": len(roles), "questions": len(questions)}


# --- Per-attempt presentation -------------------------------------------------


def _opaque():
    return secrets.token_hex(6)


def build_presentation(kind, payload, rng=None):
    """Shuffle and relabel items. Returns {..., "map": {opaque: real}} (map stays server-side)."""
    rng = rng or random.SystemRandom()
    if kind == "multiple_choice":
        opts = list(payload["options"])
        rng.shuffle(opts)
        tokens = [(_opaque(), o) for o in opts]
        return {"options": [[t, o["id"]] for t, o in tokens]}
    if kind == "matching":
        left, right = list(payload["left"]), list(payload["right"])
        rng.shuffle(left)
        rng.shuffle(right)
        return {
            "left": [[_opaque(), o["id"]] for o in left],
            "right": [[_opaque(), o["id"]] for o in right],
        }
    return {}


def render_view(kind, payload, presentation):
    """Candidate-safe view of a question: texts with opaque ids only, never real ids or keys."""
    if kind == "multiple_choice":
        by_id = {o["id"]: o["text"] for o in payload["options"]}
        return {
            "multiple": payload["multiple"],
            "options": [{"id": t, "text": by_id[real]} for t, real in presentation["options"]],
        }
    if kind == "matching":
        left = {o["id"]: o["text"] for o in payload["left"]}
        right = {o["id"]: o["text"] for o in payload["right"]}
        return {
            "left": [{"id": t, "text": left[real]} for t, real in presentation["left"]],
            "right": [{"id": t, "text": right[real]} for t, real in presentation["right"]],
        }
    return {"max_length": payload["max_length"]}


def parse_response(kind, payload, presentation, form, short_max):
    """Translate submitted form fields (opaque ids) into a stored response with real ids.

    Unknown or tampered ids are dropped rather than trusted.
    """
    if kind == "multiple_choice":
        tokens = dict(presentation["options"])
        picked = [tokens[t] for t in form.getlist("choice") if t in tokens]
        if not payload["multiple"]:
            picked = picked[:1]
        return {"choices": sorted(set(picked))}
    if kind == "matching":
        left = dict(presentation["left"])
        right = dict(presentation["right"])
        pairs = {}
        for t, real_left in left.items():
            choice = form.get(f"match-{t}", "")
            if choice in right:
                pairs[real_left] = right[choice]
        return {"pairs": pairs}
    limit = min(payload["max_length"], short_max)
    return {"text": (form.get("answer") or "")[:limit]}


def auto_grade(kind, answer_key, response, points):
    """Return a Decimal score, or None when a human must grade (short answers)."""
    points = Decimal(str(points))
    if response is None:
        return Decimal("0") if kind != "short_answer" else None
    if kind == "multiple_choice":
        return points if sorted(response.get("choices", [])) == sorted(answer_key["correct"]) else Decimal("0")
    if kind == "matching":
        key = answer_key["pairs"]
        given = response.get("pairs", {})
        right = sum(1 for left, r in key.items() if given.get(left) == r)
        return (points * right / len(key)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return None


# --- Browser editor ------------------------------------------------------------
# The editor uses plain textareas so it works without JavaScript:
#   multiple choice: one option per line, correct ones prefixed with "* "
#   matching:        one "left => right" pair per line, plus distractor lines
# Forms are converted to the import format and validated by normalize_bank().

PAIR_SEP = "=>"


def _lines(text):
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def _num(value, cast):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return cast(value)
    except ValueError:
        return value  # leave invalid input for normalize_bank to report


def question_from_form(form, kind):
    """Build an import-format question dict from the editor form."""
    q = {
        "id": (form.get("external_id") or "").strip(),
        "kind": kind,
        "prompt": form.get("prompt") or "",
        "area": (form.get("area") or "").strip(),
        "level": (form.get("level") or "").strip() or "Any",
        "roles": form.getlist("roles"),
    }
    points = _num(form.get("points"), float)
    q["points"] = 1 if points is None else points
    limit = _num(form.get("time_limit_seconds"), int)
    if limit is not None:
        q["time_limit_seconds"] = limit
    if kind == "multiple_choice":
        options, correct = [], []
        for i, line in enumerate(_lines(form.get("options"))):
            if line.startswith("*"):
                correct.append(i)
                line = line[1:].strip()
            options.append(line)
        q.update(options=options, correct=correct, multiple=form.get("multiple") == "on")
    elif kind == "matching":
        pairs = []
        for line in _lines(form.get("pairs")):
            left, sep, right = line.partition(PAIR_SEP)
            pairs.append([left.strip(), right.strip()] if sep else [line, ""])
        q.update(pairs=pairs, distractors=_lines(form.get("distractors")))
    else:
        max_length = _num(form.get("max_length"), int)
        q.update(rubric=form.get("rubric") or "", max_length=2000 if max_length is None else max_length)
    return q


def question_to_form(row):
    """Inverse of question_from_form, for pre-filling the editor from a stored question."""
    payload, key = row["payload"], row["answer_key"]
    out = {k: row[k] for k in ("external_id", "kind", "prompt", "level", "time_limit_seconds")}
    out["area"] = row.get("area_slug", "")
    out["points"] = f"{row['points']:g}"
    if row["kind"] == "multiple_choice":
        out["options"] = "\n".join(("* " if o["id"] in key["correct"] else "") + o["text"] for o in payload["options"])
        out["multiple"] = payload["multiple"]
    elif row["kind"] == "matching":
        right = {o["id"]: o["text"] for o in payload["right"]}
        paired = set(key["pairs"].values())
        out["pairs"] = "\n".join(f"{o['text']} {PAIR_SEP} {right[key['pairs'][o['id']]]}" for o in payload["left"])
        out["distractors"] = "\n".join(t for rid, t in right.items() if rid not in paired)
    else:
        out["rubric"], out["max_length"] = key.get("rubric", ""), payload["max_length"]
    return out
