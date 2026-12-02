"""Unit tests for bank validation, presentation and grading (no database needed)."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from werkzeug.datastructures import MultiDict

from app.questions import ImportErrorList, auto_grade, build_presentation, normalize_bank, parse_response, render_view

SAMPLE = Path(__file__).resolve().parent.parent / "data" / "sample_questions.json"


def bank(*questions):
    return {
        "areas": [{"slug": "general", "name": "General"}],
        "roles": [{"slug": "dev", "name": "Dev"}],
        "questions": list(questions),
    }


MC = {
    "id": "mc1",
    "kind": "multiple_choice",
    "prompt": "Pick B",
    "area": "general",
    "roles": ["dev"],
    "options": ["A", "B", "C"],
    "correct": [1],
}
MATCH = {
    "id": "m1",
    "kind": "matching",
    "prompt": "Match",
    "area": "general",
    "roles": ["dev"],
    "points": 4,
    "pairs": [["a", "1"], ["b", "2"], ["c", "3"], ["d", "4"]],
    "distractors": ["5"],
}
SHORT = {
    "id": "s1",
    "kind": "short_answer",
    "prompt": "Explain",
    "area": "general",
    "roles": ["dev"],
    "rubric": "secret rubric",
}


def test_sample_bank_is_valid():
    roles, questions, areas = normalize_bank(json.loads(SAMPLE.read_text()))
    assert roles
    assert questions
    assert {q["area"] for q in questions} <= {a["slug"] for a in areas}
    assert {q["kind"] for q in questions} == {"multiple_choice", "matching", "short_answer"}


def test_validation_reports_all_errors():
    bad_mc = {**MC, "id": "mc2", "correct": [7]}
    bad_kind = {**MC, "id": "x", "kind": "essay"}
    dup = dict(MC)
    with pytest.raises(ImportErrorList) as exc:
        normalize_bank(bank(MC, dup, bad_mc, bad_kind, {"id": "bad id!", "kind": "short_answer"}))
    text = " ".join(exc.value.errors)
    assert "duplicate id" in text
    assert "outside 'options'" in text
    assert "'kind'" in text
    assert "'id' must" in text


def test_single_answer_requires_one_correct():
    with pytest.raises(ImportErrorList):
        normalize_bank(bank({**MC, "correct": [0, 1], "multiple": False}))


def test_payload_and_key_are_separated():
    _, (mc, match, short), _ = normalize_bank(bank(MC, MATCH, SHORT))
    assert mc["answer_key"] == {"correct": ["o1"]}
    assert "correct" not in json.dumps(mc["payload"])
    assert "secret rubric" not in json.dumps(short["payload"])
    assert match["answer_key"]["pairs"] == {"l0": "r0", "l1": "r1", "l2": "r2", "l3": "r3"}


def test_presentation_hides_real_ids():
    _, (mc, match), _ = normalize_bank(bank(MC, MATCH))
    view = render_view("multiple_choice", mc["payload"], build_presentation("multiple_choice", mc["payload"]))
    ids = {o["id"] for o in view["options"]}
    assert not ids & {"o0", "o1", "o2"}
    mview = render_view("matching", match["payload"], build_presentation("matching", match["payload"]))
    assert not {o["id"] for o in mview["left"] + mview["right"]} & {"l0", "r0", "l1", "r1"}


def _token_for(presentation, key, real):
    return next(t for t, r in presentation[key] if r == real)


def test_mc_grading_roundtrip_and_tamper_resistance():
    _, (mc,), _ = normalize_bank(bank(MC))
    pres = build_presentation("multiple_choice", mc["payload"])
    right = MultiDict([("choice", _token_for(pres, "options", "o1"))])
    assert (
        auto_grade(
            "multiple_choice", mc["answer_key"], parse_response("multiple_choice", mc["payload"], pres, right, 100), 1
        )
        == 1
    )
    # Submitting the real id (or anything unknown) is ignored, not trusted.
    forged = MultiDict([("choice", "o1")])
    resp = parse_response("multiple_choice", mc["payload"], pres, forged, 100)
    assert resp == {"choices": []}
    # Single-answer questions accept only one choice even if several are posted.
    many = MultiDict([("choice", t) for t, _ in pres["options"]])
    assert len(parse_response("multiple_choice", mc["payload"], pres, many, 100)["choices"]) == 1


def test_multi_select_requires_exact_set():
    q = {**MC, "id": "mm", "correct": [0, 2], "multiple": True}
    _, (mc,), _ = normalize_bank(bank(q))
    assert auto_grade("multiple_choice", mc["answer_key"], {"choices": ["o0", "o2"]}, 2) == 2
    assert auto_grade("multiple_choice", mc["answer_key"], {"choices": ["o0"]}, 2) == 0
    assert auto_grade("multiple_choice", mc["answer_key"], {"choices": ["o0", "o1", "o2"]}, 2) == 0


def test_matching_partial_credit():
    _, (m,), _ = normalize_bank(bank(MATCH))
    pres = build_presentation("matching", m["payload"])
    form = MultiDict()
    for real_left, real_right in (("l0", "r0"), ("l1", "r1"), ("l2", "r4"), ("l3", "r2")):
        form[f"match-{_token_for(pres, 'left', real_left)}"] = _token_for(pres, "right", real_right)
    resp = parse_response("matching", m["payload"], pres, form, 100)
    assert auto_grade("matching", m["answer_key"], resp, 4) == Decimal("2.00")


def test_short_answer_truncated_and_manual():
    _, (s,), _ = normalize_bank(bank({**SHORT, "max_length": 10}))
    resp = parse_response("short_answer", s["payload"], {}, MultiDict([("answer", "x" * 50)]), 5000)
    assert resp == {"text": "x" * 10}
    assert auto_grade("short_answer", s["answer_key"], resp, 5) is None


def test_unanswered_scores_zero():
    _, (mc,), _ = normalize_bank(bank(MC))
    assert auto_grade("multiple_choice", mc["answer_key"], None, 1) == 0


# --- Browser editor form conversion ---------------------------------------------


def _roundtrip(q):
    from app.questions import question_from_form, question_to_form

    _, (normalized,), _ = normalize_bank(bank(q))
    row = {**normalized, "points": Decimal(str(normalized["points"])), "area_slug": normalized["area"]}
    form = question_to_form(row)
    md = MultiDict({k: str(v) for k, v in form.items() if v is not None and k != "multiple"})
    if form.get("multiple"):
        md["multiple"] = "on"
    md.setlist("roles", ["dev"])
    _, (again,), _ = normalize_bank(bank(question_from_form(md, q["kind"])))
    return normalized, again


@pytest.mark.parametrize("q", [MC, {**MC, "id": "mm", "correct": [0, 2], "multiple": True}, MATCH, SHORT])
def test_editor_roundtrip_preserves_question(q):
    before, after = _roundtrip(q)
    for field in ("payload", "answer_key", "prompt", "points", "kind", "area"):
        assert before[field] == after[field], field


def test_editor_marks_correct_options_with_star():
    from app.questions import question_from_form

    form = MultiDict({"external_id": "x1", "prompt": "p", "options": "A\n* B\n  \nC", "points": "2"})
    form.setlist("roles", ["dev"])
    q = question_from_form(form, "multiple_choice")
    assert q["options"] == ["A", "B", "C"]
    assert q["correct"] == [1]
    assert q["points"] == 2.0


def test_editor_reports_bad_input():
    from app.questions import question_from_form

    form = MultiDict({"external_id": "x1", "prompt": "p", "pairs": "a => 1\nno separator", "points": "0"})
    form.setlist("roles", ["dev"])
    with pytest.raises(ImportErrorList) as exc:
        normalize_bank(bank(question_from_form(form, "matching")))
    assert any("points" in e for e in exc.value.errors)
    assert any("pair" in e for e in exc.value.errors)


def test_question_requires_an_area_slug():
    with pytest.raises(ImportErrorList) as exc:
        normalize_bank(bank({**MC, "area": "Not A Slug"}, {**SHORT, "area": None}))
    assert sum("'area'" in e for e in exc.value.errors) == 2
