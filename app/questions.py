"""Question bank: import validation, per-attempt presentation, and grading.

Security model for answer keys:
* `payload` (candidate-visible) and `answer_key` (never rendered) are stored apart.
* Each attempt shuffles options and replaces their ids with random opaque tokens, so neither order nor ids in the page source hint at the correct answer.
* Responses are mapped back to real ids server-side before grading.
* Images are referenced in payloads by content hash. Candidates only see per-attempt opaque image tokens, which the candidate image route accepts for the question currently being answered.
"""

import random
import re
import secrets
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from psycopg2.extras import Json

from . import images as image_store

KINDS = ("multiple_choice", "short_answer", "matching")
# Control question types. Attention and AI-assistance checks are reported as flags and never scored; anchors are scored.
CONTROLS = ("attention", "anchor", "ai_check")
UNSCORED_CONTROLS = ("attention", "ai_check")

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


class _ImageRefs:
    """Resolves image references while a bank is validated.

    A reference is `{"path": ..., "alt": ...}` (read through `load_image`, relative to the bank file) or `{"sha": ..., "alt": ...}` (an image already stored, used by the browser editor). Newly read images are collected in `new` for upsert_bank() to store.
    """

    def __init__(self, load_image):
        self.load_image = load_image
        self.new = {}

    def __call__(self, ref, field):
        if not isinstance(ref, dict):
            raise ValueError(f"'{field}' must be an object with 'path' (or 'sha') and 'alt'")
        alt = ref.get("alt")
        if not isinstance(alt, str) or not alt.strip():
            raise ValueError(f"'{field}' needs 'alt' text that describes the image without giving away the answer")
        if len(alt) > image_store.MAX_ALT_CHARS:
            raise ValueError(f"'{field}.alt' exceeds {image_store.MAX_ALT_CHARS} characters")
        if "sha" in ref:
            if not isinstance(ref["sha"], str) or not image_store.SHA_RE.match(ref["sha"]):
                raise ValueError(f"'{field}.sha' must be a stored image hash")
            return {"sha": ref["sha"], "alt": alt.strip()}
        path = ref.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"'{field}' needs 'path', relative to the bank file")
        if self.load_image is None:
            raise ValueError(
                f"'{field}' references an image file; import banks with images using "
                "`flask import-questions`, or attach images in the question editor"
            )
        try:
            sha, mime, data = image_store.prepare(self.load_image(path))
        except (OSError, image_store.ImageError) as exc:
            raise ValueError(f"'{field}' ({path}): {exc}") from exc
        self.new[sha] = (mime, data)
        return {"sha": sha, "alt": alt.strip()}


def bank_image_loader(bank_path):
    """Read images referenced relative to a bank file, refusing paths that leave the bank's directory."""
    base = Path(bank_path).resolve().parent

    def load(rel):
        target = (base / rel).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            raise OSError("not a file inside the bank's directory")
        if target.stat().st_size > image_store.max_bytes():
            raise image_store.ImageError(f"images must be at most {image_store.max_bytes() // 1024} KiB")
        return target.read_bytes()

    return load


def image_shas(payload):
    """Every image hash a question payload references."""
    items = [payload, *payload.get("options", []), *payload.get("left", [])]
    return sorted({it["image"]["sha"] for it in items if it.get("image")})


def normalize_bank(data, load_image=None):
    """Validate an uploaded bank and return (roles, questions, areas) ready for upsert_bank().

    `load_image(path)` returns the bytes of an image referenced by a relative path; without it, path references are rejected. Raises ImportErrorList listing every problem found, so authors can fix them in one pass.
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
        refs = _ImageRefs(load_image)
        try:
            out["payload"], out["answer_key"] = _KIND_BUILDERS[kind](q, refs)
            if q.get("image") is not None:
                out["payload"]["image"] = refs(q["image"], "image")
            out["control"] = _control(q, kind, out["answer_key"])
        except ValueError as exc:
            errors.append(f"{where}: {exc}")
            continue
        out["new_images"] = refs.new
        questions.append(out)

    if errors:
        raise ImportErrorList(errors)
    return roles, questions, areas


def _control(q, kind, answer_key):
    """Validate the optional control marking. AI-assistance signals are added to the (server-only) answer key."""
    control = q.get("control")
    if control is None:
        if "ai_signal" in q:
            raise ValueError('\'ai_signal\' is only used with "control": "ai_check"')
        return None
    if control not in CONTROLS:
        raise ValueError(f"'control' must be one of {', '.join(CONTROLS)}")
    if control == "attention" and kind == "short_answer":
        raise ValueError("attention checks must be multiple choice or matching, so they are graded automatically")
    if control != "ai_check":
        return control
    signal = q.get("ai_signal")
    if kind == "multiple_choice":
        indexes = signal.get("options") if isinstance(signal, dict) else None
        count = len(q["options"])
        if (
            not isinstance(indexes, list)
            or not indexes
            or not all(isinstance(i, int) and not isinstance(i, bool) and 0 <= i < count for i in indexes)
        ):
            raise ValueError(
                "'ai_signal.options' must list the zero-based indexes of options that suggest AI assistance"
            )
        answer_key["ai_signal"] = {"options": sorted({f"o{i}" for i in indexes})}
    elif kind == "short_answer":
        phrases = signal.get("phrases") if isinstance(signal, dict) else None
        if not isinstance(phrases, list) or not phrases or not all(isinstance(p, str) and p.strip() for p in phrases):
            raise ValueError("'ai_signal.phrases' must list phrases whose presence suggests AI assistance")
        answer_key["ai_signal"] = {"phrases": [p.strip() for p in phrases]}
    else:
        raise ValueError("AI-assistance checks must be multiple choice or short answer")
    return control


def control_result(control, kind, payload, answer_key, response, auto_score, points):
    """Reviewer-facing outcome of a control question: {"flag": bool, "result": str}. Flags are advisory only."""
    if control == "attention":
        if response is None:
            return {"flag": True, "result": "not answered"}
        passed = auto_score is not None and Decimal(str(auto_score)) == Decimal(str(points))
        return {"flag": not passed, "result": "passed" if passed else "failed"}
    if control == "ai_check":
        if response is None:
            return {"flag": False, "result": "not answered"}
        signal = answer_key.get("ai_signal", {})
        if kind == "multiple_choice":
            texts = {o["id"]: o["text"] for o in payload["options"]}
            hits = [texts[c] for c in response.get("choices", []) if c in signal.get("options", [])]
        else:
            answer = response.get("text", "").casefold()
            hits = [p for p in signal.get("phrases", []) if p.casefold() in answer]
        if hits:
            return {"flag": True, "result": "signal observed: " + "; ".join(hits)}
        return {"flag": False, "result": "no signal"}
    if control == "anchor":
        return {"flag": False, "result": "scored normally"}
    return None


def _item(value, field, refs):
    """An option or matching item: a string, or {"text": ..., "image": {...}}. Returns the stored item without its id."""
    if isinstance(value, dict):
        text, image = value.get("text"), value.get("image")
    else:
        text, image = value, None
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise ValueError(f"every {field} needs non-empty text (max 2000 chars)")
    item = {"text": text.strip()}
    if image is not None:
        item["image"] = refs(image, f"{field} image")
    return item


def _build_multiple_choice(q, refs):
    options, correct = q.get("options"), q.get("correct")
    if not isinstance(options, list) or not 2 <= len(options) <= 12:
        raise ValueError("'options' must list 2 to 12 options")
    items = [_item(o, "option", refs) for o in options]
    if not isinstance(correct, list) or not correct:
        raise ValueError("'correct' must list the zero-based index(es) of the right option(s)")
    if not all(isinstance(c, int) and not isinstance(c, bool) and 0 <= c < len(options) for c in correct):
        raise ValueError("'correct' contains an index outside 'options'")
    multiple = bool(q.get("multiple", len(correct) > 1))
    if not multiple and len(correct) != 1:
        raise ValueError("single-answer question must have exactly one 'correct' index")
    payload = {"multiple": multiple, "options": [{"id": f"o{i}", **item} for i, item in enumerate(items)]}
    return payload, {"correct": sorted({f"o{c}" for c in correct})}


def _build_matching(q, refs):
    pairs, distractors = q.get("pairs"), q.get("distractors", [])
    if not isinstance(pairs, list) or not 2 <= len(pairs) <= 12:
        raise ValueError("'pairs' must list 2 to 12 [left, right] pairs")
    # Right-hand items render inside a <select>, which can't show images, so only left items may have one.
    if not all(isinstance(p, list) and len(p) == 2 and isinstance(p[1], str) and p[1].strip() for p in pairs):
        raise ValueError("each pair must be [left, right] with a non-empty right-hand string")
    lefts = [_item(p[0], "left item", refs) for p in pairs]
    if not isinstance(distractors, list) or not all(isinstance(d, str) and d.strip() for d in distractors):
        raise ValueError("'distractors' must be a list of strings")
    rights = [p[1].strip() for p in pairs] + [d.strip() for d in distractors]
    if len(set(rights)) != len(rights):
        raise ValueError("right-hand items and distractors must be unique")
    payload = {
        "left": [{"id": f"l{i}", **item} for i, item in enumerate(lefts)],
        "right": [{"id": f"r{i}", "text": t} for i, t in enumerate(rights)],
    }
    return payload, {"pairs": {f"l{i}": f"r{i}" for i in range(len(pairs))}}


def _build_short_answer(q, refs):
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


def _check_images(cur, questions):
    """Store newly read images, and reject references to unknown images or questions over the size limit."""
    for q in questions:
        for sha, (mime, data) in q.get("new_images", {}).items():
            image_store.store(cur, sha, mime, data)
    wanted = sorted({sha for q in questions for sha in image_shas(q["payload"])})
    if not wanted:
        return
    cur.execute("SELECT sha256, octet_length(data) AS size FROM images WHERE sha256 = ANY(%s)", (wanted,))
    sizes = {r["sha256"]: r["size"] for r in cur.fetchall()}
    errors, limit = [], image_store.max_question_bytes()
    for q in questions:
        shas = image_shas(q["payload"])
        if any(sha not in sizes for sha in shas):
            errors.append(f"question '{q['external_id']}': references an image that isn't stored")
        elif sum(sizes[sha] for sha in shas) > limit:
            errors.append(f"question '{q['external_id']}': images total more than {limit // 1024} KiB")
    if errors:
        raise ImportErrorList(errors)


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
    _check_images(cur, questions)
    for q in questions:
        cur.execute(
            "INSERT INTO questions (external_id, kind, prompt, area_id, category, level, points, "
            "time_limit_seconds, payload, answer_key, control) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (external_id) DO UPDATE SET kind = EXCLUDED.kind, prompt = EXCLUDED.prompt, "
            "control = EXCLUDED.control, "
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
                q.get("control"),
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
    """Shuffle and relabel items, and give each image an opaque token. Stored server-side as the attempt's presentation."""
    rng = rng or random.SystemRandom()
    out = {}
    if kind == "multiple_choice":
        opts = list(payload["options"])
        rng.shuffle(opts)
        out["options"] = [[_opaque(), o["id"]] for o in opts]
    elif kind == "matching":
        left, right = list(payload["left"]), list(payload["right"])
        rng.shuffle(left)
        rng.shuffle(right)
        out["left"] = [[_opaque(), o["id"]] for o in left]
        out["right"] = [[_opaque(), o["id"]] for o in right]
    shas = image_shas(payload)
    if shas:
        out["images"] = [[_opaque(), sha] for sha in shas]
    return out


def render_view(kind, payload, presentation, image_url=None):
    """Candidate-safe view of a question: texts with opaque ids only, never real ids, keys or image hashes.

    `image_url(token, sha)` builds the URL for an image; the candidate route uses only the token.
    """
    tokens = {sha: t for t, sha in presentation.get("images", [])}

    def image(item):
        ref = item.get("image")
        if not ref or image_url is None:
            return None
        return {"url": image_url(tokens[ref["sha"]], ref["sha"]), "alt": ref["alt"]}

    view = {"image": image(payload)}
    if kind == "multiple_choice":
        by_id = {o["id"]: o for o in payload["options"]}
        view["multiple"] = payload["multiple"]
        view["options"] = [
            {"id": t, "text": by_id[real]["text"], "image": image(by_id[real])} for t, real in presentation["options"]
        ]
    elif kind == "matching":
        left = {o["id"]: o for o in payload["left"]}
        right = {o["id"]: o["text"] for o in payload["right"]}
        view["left"] = [
            {"id": t, "text": left[real]["text"], "image": image(left[real])} for t, real in presentation["left"]
        ]
        view["right"] = [{"id": t, "text": right[real]} for t, real in presentation["right"]]
    else:
        view["max_length"] = payload["max_length"]
    return view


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
#   images:          the prompt and each option / left item line i can carry an image through the fields
#                    image_sha / image_alt / image_remove and item_image_<i>_sha / item_image_<i>_alt / item_image_<i>_remove.
#                    Uploaded files are stored first and arrive here as hashes (see admin.edit_question).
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


def _form_image(form, prefix):
    sha = (form.get(f"{prefix}sha") or "").strip()
    if not sha or form.get(f"{prefix}remove") == "on":
        return None
    return {"sha": sha, "alt": form.get(f"{prefix}alt") or ""}


def _with_image(text, form, i):
    image = _form_image(form, f"item_image_{i}_")
    return {"text": text, "image": image} if image else text


def editor_items(form, kind):
    """The option (or left-hand item) lines currently in the form, with any attached image, for the image table."""
    if kind == "multiple_choice":
        texts = [ln.lstrip("*").strip() for ln in _lines(form.get("options"))]
    elif kind == "matching":
        texts = [ln.partition(PAIR_SEP)[0].strip() for ln in _lines(form.get("pairs"))]
    else:
        return []
    return [
        {
            "i": i,
            "text": text,
            "sha": form.get(f"item_image_{i}_sha") or "",
            "alt": form.get(f"item_image_{i}_alt") or "",
        }
        for i, text in enumerate(texts)
    ]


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
    prompt_image = _form_image(form, "image_")
    if prompt_image:
        q["image"] = prompt_image
    control = (form.get("control") or "").strip()
    if control:
        q["control"] = control
    if kind == "multiple_choice":
        options, correct = [], []
        for i, line in enumerate(_lines(form.get("options"))):
            if line.startswith("*"):
                correct.append(i)
                line = line[1:].strip()
            options.append(_with_image(line, form, i))
        q.update(options=options, correct=correct, multiple=form.get("multiple") == "on")
        if control == "ai_check":
            texts = [o["text"] if isinstance(o, dict) else o for o in options]
            # Unknown lines map to -1, which normalize_bank() reports as an error.
            q["ai_signal"] = {"options": [texts.index(t) if t in texts else -1 for t in _lines(form.get("ai_signal"))]}
    elif kind == "matching":
        pairs = []
        for i, line in enumerate(_lines(form.get("pairs"))):
            left, sep, right = line.partition(PAIR_SEP)
            pairs.append([_with_image(left.strip(), form, i), right.strip()] if sep else [line, ""])
        q.update(pairs=pairs, distractors=_lines(form.get("distractors")))
    else:
        max_length = _num(form.get("max_length"), int)
        q.update(rubric=form.get("rubric") or "", max_length=2000 if max_length is None else max_length)
        if control == "ai_check":
            q["ai_signal"] = {"phrases": _lines(form.get("ai_signal"))}
    return q


def question_to_form(row):
    """Inverse of question_from_form, for pre-filling the editor from a stored question."""
    payload, key = row["payload"], row["answer_key"]
    out = {k: row[k] for k in ("external_id", "kind", "prompt", "level", "time_limit_seconds")}
    out["area"] = row.get("area_slug", "")
    out["points"] = f"{row['points']:g}"
    out["control"] = row.get("control") or ""
    signal = key.get("ai_signal", {})
    if "options" in signal:
        texts = {o["id"]: o["text"] for o in payload["options"]}
        out["ai_signal"] = "\n".join(texts[i] for i in signal["options"])
    elif "phrases" in signal:
        out["ai_signal"] = "\n".join(signal["phrases"])
    if payload.get("image"):
        out["image_sha"], out["image_alt"] = payload["image"]["sha"], payload["image"]["alt"]
    for i, item in enumerate(payload.get("options", payload.get("left", []))):
        if item.get("image"):
            out[f"item_image_{i}_sha"], out[f"item_image_{i}_alt"] = item["image"]["sha"], item["image"]["alt"]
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
