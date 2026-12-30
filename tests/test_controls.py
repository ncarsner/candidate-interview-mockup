"""Control questions: bank marking, placement, indistinguishability, scoring, review and export.

All controls here are synthetic.
"""

import csv
import io
import re
from decimal import Decimal

import pytest

from app.exams import MIN_CONTROL_POSITION, control_count, place_controls
from app.questions import ImportErrorList, normalize_bank

from .conftest import login_admin, login_candidate, make_exam, make_invite, must_search


def _mc(qid, control=None, **extra):
    q = {
        "id": qid,
        "kind": "multiple_choice",
        "prompt": f"Prompt {qid}",
        "area": "general",
        "roles": ["ctl"],
        "options": ["Right", "Wrong", "Other"],
        "correct": [0],
        **extra,
    }
    if control:
        q["control"] = control
    return q


def _bank(*questions):
    return {
        "areas": [{"slug": "general", "name": "General"}],
        "roles": [{"slug": "ctl", "name": "Control role"}, {"slug": "other", "name": "Other role"}],
        "questions": list(questions),
    }


@pytest.fixture
def pool(db):
    """Role `ctl`: 20 regular questions, 4 attention checks, 3 AI-assistance checks and 2 anchors (all synthetic)."""
    from app.questions import upsert_bank

    questions = (
        [_mc(f"reg-{i:02}") for i in range(20)]
        + [_mc(f"att-{i}", "attention") for i in range(4)]
        + [_mc(f"ai-{i}", "ai_check", ai_signal={"options": [1]}) for i in range(3)]
        + [_mc(f"anc-{i}", "anchor") for i in range(2)]
        + [{**_mc("anc-other", "anchor"), "roles": ["other"]}]
    )
    with db() as cur:
        upsert_bank(cur, *normalize_bank(_bank(*questions)))
        cur.execute("SELECT id FROM roles WHERE slug = 'ctl'")
        return {"role_id": cur.fetchone()["id"]}


def _start(client, db, exam_id, n=0):
    email = f"c{n}@example.com"
    invite_id, _ = make_invite(db, exam_id, email=email, token=f"t-{n:04}" + "x" * 40)
    login_candidate(client, invite_id, email=email, subject=f"github:{n}")
    client.post("/exam/start")
    with db() as cur:
        cur.execute(
            "SELECT aq.position, aq.control, aq.scored, aq.points, q.external_id FROM attempt_questions aq "
            "JOIN attempts a ON a.id = aq.attempt_id JOIN questions q ON q.id = aq.question_id "
            "WHERE a.invite_id = %s ORDER BY aq.position",
            (invite_id,),
        )
        return invite_id, cur.fetchall()


def _answer_all(client, db, invite_id, wrong=()):
    """Answer every question, choosing the right option except for questions whose external id is in `wrong`."""
    while True:
        page = client.get("/exam/question")
        if page.status_code != 200:
            return
        position = int(must_search(r"Question (\d+) of", page.get_data(as_text=True), 1))
        with db() as cur:
            cur.execute(
                "SELECT aq.presentation, q.external_id FROM attempt_questions aq JOIN attempts a ON a.id = aq.attempt_id "
                "JOIN questions q ON q.id = aq.question_id WHERE a.invite_id = %s AND aq.position = %s",
                (invite_id, position),
            )
            row = cur.fetchone()
        target = "o1" if row["external_id"] in wrong else "o0"
        token = next(t for t, real in row["presentation"]["options"] if real == target)
        client.post(f"/exam/question/{position}", data={"choice": token})


# --- Bank marking (no database) ------------------------------------------------------------


def test_control_marking_is_validated():
    short = {"id": "s", "kind": "short_answer", "prompt": "p", "area": "general", "roles": ["ctl"]}
    match = {
        "id": "m",
        "kind": "matching",
        "prompt": "p",
        "area": "general",
        "roles": ["ctl"],
        "pairs": [["a", "1"], ["b", "2"]],
    }
    bad = [
        _mc("x1", "bogus"),
        {**short, "id": "x2", "control": "attention"},
        {**match, "id": "x3", "control": "ai_check", "ai_signal": {"options": [0]}},
        _mc("x4", "ai_check"),
        _mc("x5", "ai_check", ai_signal={"options": [9]}),
        _mc("x6", ai_signal={"options": [0]}),
        {**short, "id": "x7", "control": "ai_check", "ai_signal": {"phrases": []}},
    ]
    with pytest.raises(ImportErrorList) as exc:
        normalize_bank(_bank(*bad))
    assert len(exc.value.errors) == len(bad)


def test_ai_signal_is_stored_in_the_answer_key():
    _, (mc, short), _ = normalize_bank(
        _bank(
            _mc("a", "ai_check", ai_signal={"options": [2, 1]}),
            {
                "id": "s",
                "kind": "short_answer",
                "prompt": "p",
                "area": "general",
                "roles": ["ctl"],
                "control": "ai_check",
                "ai_signal": {"phrases": [" As an AI "]},
            },
        )
    )
    assert mc["answer_key"]["ai_signal"] == {"options": ["o1", "o2"]}
    assert "ai_signal" not in mc["payload"]
    assert short["answer_key"]["ai_signal"] == {"phrases": ["As an AI"]}


# --- Placement (no database) ---------------------------------------------------------------


def test_control_count():
    settings = {"control_types": ["attention"], "control_every": 5, "anchor_ids": []}
    assert control_count(20, settings) == 4
    assert control_count(3, settings) == 1  # at least one
    assert control_count(20, {**settings, "anchor_ids": [1, 2]}) == 6
    assert control_count(20, {**settings, "control_types": []}) == 0


@pytest.mark.parametrize(("regular", "k", "earliest"), [(10, 2, 5), (4, 1, 5), (18, 2, 7), (30, 6, 5)])
def test_placement_is_one_per_block_and_never_before_earliest(regular, k, earliest):
    total = regular + k
    span = total - earliest + 1
    blocks = [(earliest + (j * span) // k, earliest + ((j + 1) * span) // k - 1) for j in range(k)]
    seen = [set() for _ in range(k)]
    for _ in range(200):
        seq = place_controls([f"r{i}" for i in range(regular)], [f"c{j}" for j in range(k)], earliest)
        assert len(seq) == total
        assert [x for x in seq if x.startswith("r")] == [f"r{i}" for i in range(regular)]
        positions = sorted(p for p, x in enumerate(seq, 1) if x.startswith("c"))
        assert min(positions) >= earliest >= MIN_CONTROL_POSITION
        for j, (lo, hi) in enumerate(blocks):
            in_block = [p for p in positions if lo <= p <= hi]
            assert len(in_block) == 1
            seen[j].add(in_block[0])
    # Within every block wider than one position, the control's position varies between attempts.
    assert all(len(seen[j]) > 1 for j, (lo, hi) in enumerate(blocks) if hi > lo)


# --- Drawing and scoring --------------------------------------------------------------------


def test_attempts_get_controls_in_blocks_after_question_five(client, db, pool):
    exam_id = make_exam(
        db,
        role="ctl",
        allocations=[{"count": 10}],
        controls={"control_types": ["attention", "ai_check"], "control_every": 5, "anchors": ["anc-0"]},
    )
    positions = set()
    for n in range(12):
        _, items = _start(client, db, exam_id, n)
        assert len(items) == 13  # 10 regular + 2 drawn + 1 anchor
        controls = [it for it in items if it["control"]]
        # Two drawn checks across two enabled types: one of each, plus the anchor.
        assert sorted(it["control"] for it in controls) == ["ai_check", "anchor", "attention"]
        assert [it["external_id"] for it in controls if it["control"] == "anchor"] == ["anc-0"]
        assert all(it["position"] >= 5 for it in controls)
        assert all(it["external_id"].startswith("reg-") for it in items if not it["control"])
        assert all(it["scored"] == (it["control"] not in ("attention", "ai_check")) for it in items)
        positions |= {it["position"] for it in controls}
    assert len(positions) > 3


def test_unscored_controls_do_not_affect_the_score(client, db, pool):
    exam_id = make_exam(
        db,
        role="ctl",
        allocations=[{"count": 8}],
        controls={"control_types": ["attention"], "control_every": 4, "anchors": ["anc-0"]},
    )
    results = {}
    for n, wrong in enumerate(((), ("att-0", "att-1", "att-2", "att-3"), ("anc-0",))):
        invite_id, _ = _start(client, db, exam_id, n)
        _answer_all(client, db, invite_id, wrong)
        with db() as cur:
            cur.execute(
                "SELECT a.max_score, (SELECT sum(auto_score) FROM attempt_questions aq WHERE aq.attempt_id = a.id "
                "AND aq.scored) AS score FROM attempts a WHERE a.invite_id = %s",
                (invite_id,),
            )
            results[n] = cur.fetchone()
    assert results[0]["max_score"] == Decimal(9)  # 8 regular + 1 anchor; attention checks excluded
    assert results[0]["score"] == results[1]["score"] == Decimal(9)
    assert results[2]["score"] == Decimal(8)


def test_control_pages_look_like_any_other_question(client, db, pool):
    exam_id = make_exam(
        db, role="ctl", allocations=[{"count": 4}], controls={"control_types": ["attention"], "control_every": 4}
    )
    invite_id, items = _start(client, db, exam_id)
    control_position = next(it["position"] for it in items if it["control"])

    def shape(html):
        html = re.sub(r'name="csrf_token" value="[^"]*"', "", html)
        html = re.sub(r"Prompt [\w-]+", "", html)
        html = re.sub(r"\b(Right|Wrong|Other)\b", "OPTION", html)  # options are shuffled on every page
        html = re.sub(r"[0-9a-f]{12}", "TOKEN", html)
        return re.sub(r"\d+", "0", html)

    pages = {}
    while True:
        resp = client.get("/exam/question")
        if resp.status_code != 200:
            break
        html = resp.get_data(as_text=True)
        position = int(must_search(r"Question (\d+) of", html, 1))
        pages[position] = html
        for word in ("attention", "control", "anchor", "ai_check", "quality"):
            assert word not in html.lower()
        with db() as cur:
            cur.execute(
                "SELECT aq.presentation FROM attempt_questions aq JOIN attempts a ON a.id = aq.attempt_id "
                "WHERE a.invite_id = %s AND aq.position = %s",
                (invite_id, position),
            )
            token = cur.fetchone()["presentation"]["options"][0][0]
        client.post(f"/exam/question/{position}", data={"choice": token})
    regular_shapes = {shape(html) for p, html in pages.items() if p != control_position}
    assert shape(pages[control_position]) in regular_shapes


def test_review_and_csv_report_controls(client, db, pool):
    exam_id = make_exam(
        db,
        role="ctl",
        allocations=[{"count": 5}],
        controls={"control_types": ["ai_check"], "control_every": 5, "anchors": ["anc-1"]},
    )
    invite_id, items = _start(client, db, exam_id)
    ai = next(it["external_id"] for it in items if it["control"] == "ai_check")
    _answer_all(client, db, invite_id, wrong=(ai,))
    with db() as cur:
        cur.execute("SELECT id FROM attempts WHERE invite_id = %s", (invite_id,))
        attempt_id = cur.fetchone()["id"]
        # The snapshot keeps the control type even after the bank question changes.
        cur.execute("UPDATE questions SET control = NULL WHERE external_id = %s", (ai,))

    assert "quality-check" not in client.get("/exam/done").get_data(as_text=True)
    login_admin(client)
    page = client.get(f"/admin/attempts/{attempt_id}").get_data(as_text=True)
    assert "AI-assistance check: signal observed: Wrong" in page
    assert "Calibration anchor: scored normally" in page
    assert "AI-assistance flags: 1 / 1" in page
    assert "Not scored (control question)." in page

    rows = list(csv.reader(io.StringIO(client.get(f"/admin/exams/{exam_id}/results.csv").get_data(as_text=True))))
    row = dict(zip(rows[0], rows[1], strict=True))
    assert (row["ai_assistance_flags"], row["ai_assistance_checks"]) == ("1", "1")
    assert (row["anchor_score"], row["anchor_max"]) == ("1.00", "1.00")
    assert (row["score"], row["max_score"]) == ("6.00", "6.00")


def test_candidates_are_told_generally_about_quality_checks(client, db, pool):
    exam_id = make_exam(db, role="ctl", allocations=[{"count": 2}])
    invite_id, _ = make_invite(db, exam_id)
    login_candidate(client, invite_id)
    assert "quality-check questions" in client.get("/exam").get_data(as_text=True)


# --- Exam editor -----------------------------------------------------------------------------


def _form(pool, count, **controls):
    form = {"title": "Controls", "role_id": str(pool["role_id"]), "time_limit_minutes": "20", "a0_count": str(count)}
    form.update(controls)
    return form


@pytest.mark.parametrize(
    ("count", "controls", "message"),
    [
        (3, {"control_types": ["attention"], "control_every": "5"}, "can only appear from question 5"),
        (10, {"control_types": ["attention"], "control_every": "5", "control_earliest": "4"}, "before question 5"),
        (10, {"control_types": ["attention"]}, "how often controls appear"),
        (20, {"control_types": ["attention"], "control_every": "2"}, "only 4 exist"),
        (10, {"anchor_ids": ["__other__"]}, "active anchor question for this role"),
    ],
)
def test_editor_rejects_invalid_control_settings(client, db, pool, count, controls, message):
    login_admin(client)
    if controls.get("anchor_ids") == ["__other__"]:
        with db() as cur:
            cur.execute("SELECT id FROM questions WHERE external_id = 'anc-other'")
            controls = {"anchor_ids": [str(cur.fetchone()["id"])]}
    resp = client.post("/admin/exams/new", data=_form(pool, count, **controls))
    assert resp.status_code == 400
    assert message in resp.get_data(as_text=True)


def test_editor_saves_controls_in_a_new_blueprint_version(client, db, pool):
    login_admin(client)
    resp = client.post("/admin/exams/new", data=_form(pool, 10))
    exam_id = int(resp.headers["Location"].rstrip("/").rsplit("/", 1)[-1])
    with db() as cur:
        cur.execute("SELECT id FROM questions WHERE external_id = 'anc-0'")
        anchor = cur.fetchone()["id"]
    settings = {
        "control_types": ["attention"],
        "control_every": "5",
        "control_earliest": "6",
        "anchor_ids": [str(anchor)],
    }
    assert client.post(f"/admin/exams/{exam_id}/edit", data=_form(pool, 10, **settings)).status_code == 302
    client.post(f"/admin/exams/{exam_id}/edit", data=_form(pool, 10, **settings))
    with db() as cur:
        cur.execute(
            "SELECT b.version, b.control_types, b.control_every, b.control_earliest, b.anchor_ids, e.question_count "
            "FROM exams e JOIN blueprint_versions b ON b.id = e.blueprint_id WHERE e.id = %s",
            (exam_id,),
        )
        assert cur.fetchone() == {
            "version": 2,
            "control_types": ["attention"],
            "control_every": 5,
            "control_earliest": 6,
            "anchor_ids": [anchor],
            "question_count": 13,
        }
    page = client.get(f"/admin/exams/{exam_id}").get_data(as_text=True)
    assert "3 per attempt, from question 6" in page
    form = client.get(f"/admin/exams/{exam_id}/edit").get_data(as_text=True)
    assert 'name="control_earliest" min="5" max="200" value="6"' in form


def test_editor_round_trips_control_marking(client, db, pool):
    login_admin(client)
    form = {
        "kind": "multiple_choice",
        "external_id": "ui-ai",
        "prompt": "Synthetic",
        "options": "* Right\nWrong",
        "roles": ["ctl"],
        "area": "general",
        "points": "1",
        "control": "ai_check",
        "ai_signal": "Wrong",
    }
    assert client.post("/admin/questions/new", data={**form, "ai_signal": "Not an option"}).status_code == 400
    assert client.post("/admin/questions/new", data=form).status_code == 302
    with db() as cur:
        cur.execute("SELECT id, control, answer_key FROM questions WHERE external_id = 'ui-ai'")
        q = cur.fetchone()
    assert q["control"] == "ai_check"
    assert q["answer_key"]["ai_signal"] == {"options": ["o1"]}
    page = client.get(f"/admin/questions/{q['id']}/edit").get_data(as_text=True)
    assert '<option value="ai_check" selected>' in page
    assert ">Wrong</textarea>" in page
