"""Exam blueprints: managed areas, exact per-allocation draws, sufficiency checks, versioning and per-area reporting."""

import csv
import io

import pytest

from app.exams import _assign

from .conftest import login_admin, login_candidate, make_exam, make_invite


def _mc(qid, area, level="Junior"):
    return {
        "id": qid,
        "kind": "multiple_choice",
        "prompt": f"Question {qid}",
        "area": area,
        "level": level,
        "roles": ["bp"],
        "options": ["A", "B"],
        "correct": [0],
    }


def _match(qid, area):
    return {
        "id": qid,
        "kind": "matching",
        "prompt": f"Question {qid}",
        "area": area,
        "level": "Senior",
        "roles": ["bp"],
        "pairs": [["a", "1"], ["b", "2"]],
    }


@pytest.fixture
def pool(db):
    """Role `bp`: area alpha has 5 junior MC and 1 senior matching; area beta has 3 senior matching."""
    from app.questions import normalize_bank, upsert_bank

    bank = {
        "areas": [{"slug": "alpha", "name": "Alpha"}, {"slug": "beta", "name": "Beta"}],
        "roles": [{"slug": "bp", "name": "Blueprint role"}],
        "questions": [_mc(f"al-{i}", "alpha") for i in range(5)]
        + [_match("al-m", "alpha")]
        + [_match(f"be-{i}", "beta") for i in range(3)],
    }
    with db() as cur:
        upsert_bank(cur, *normalize_bank(bank))
        cur.execute("SELECT id FROM roles WHERE slug = 'bp'")
        role_id = cur.fetchone()["id"]
        cur.execute("SELECT slug, id FROM areas")
        areas = {r["slug"]: r["id"] for r in cur.fetchall()}
    return {"role_id": role_id, "areas": areas}


def _start(client, db, exam_id, email="cand@example.com"):
    invite_id, _ = make_invite(db, exam_id, email=email, token="t-" + email * 3)
    login_candidate(client, invite_id, email=email)
    client.post("/exam/start")
    with db() as cur:
        cur.execute("SELECT * FROM attempts WHERE invite_id = %s", (invite_id,))
        attempt = cur.fetchone()
        items = []
        if attempt:
            cur.execute(
                "SELECT aq.position, aq.allocation, aq.area_name, aq.kind, q.level FROM attempt_questions aq "
                "JOIN questions q ON q.id = aq.question_id WHERE aq.attempt_id = %s ORDER BY aq.position",
                (attempt["id"],),
            )
            items = cur.fetchall()
    return attempt, items


def _exam_form(pool, rows, **extra):
    form = {"title": "Blueprint exam", "role_id": str(pool["role_id"]), "time_limit_minutes": "20", "active": "on"}
    for i, row in enumerate(rows):
        form[f"a{i}_count"] = str(row["count"])
        form[f"a{i}_areas"] = [str(pool["areas"][slug]) for slug in row.get("areas", [])]
        form[f"a{i}_kinds"] = row.get("kinds", [])
        form[f"a{i}_levels"] = ", ".join(row.get("levels", []))
    form.update(extra)
    return form


# --- Matching (no database) -----------------------------------------------------


def test_assign_resolves_overlapping_allocations():
    # Allocation 0 (any area) lists beta questions first; a greedy draw would take them and starve allocation 1 (beta only).
    allocations = [{"count": 2}, {"count": 3}]
    candidates = [["b1", "b2", "b3", "a1", "a2"], ["b1", "b2", "b3"]]
    assigned = _assign(allocations, candidates)
    assert assigned is not None
    by_allocation = {i: {q for j, q in assigned if j == i} for i in (0, 1)}
    assert by_allocation[1] == {"b1", "b2", "b3"}
    assert by_allocation[0] == {"a1", "a2"}


def test_assign_reports_infeasible_overlap():
    assert _assign([{"count": 2}, {"count": 2}], [["x", "y", "z"], ["x", "y", "z"]]) is None


# --- Drawing ----------------------------------------------------------------------


def test_draw_is_exact_per_allocation_and_grouped(client, db, pool):
    exam_id = make_exam(
        db,
        role="bp",
        ordering="grouped",
        allocations=[{"areas": ["alpha"], "kinds": ["multiple_choice"], "count": 3}, {"areas": ["beta"], "count": 2}],
    )
    for n in range(5):
        attempt, items = _start(client, db, exam_id, email=f"c{n}@example.com")
        assert [it["allocation"] for it in items] == [1, 1, 1, 2, 2]
        assert {it["area_name"] for it in items[:3]} == {"Alpha"}
        assert {it["kind"] for it in items[:3]} == {"multiple_choice"}
        assert {it["area_name"] for it in items[3:]} == {"Beta"}
        assert len({it["position"] for it in items}) == 5
        assert attempt["blueprint_id"] is not None


def test_level_filter_and_shuffled_order(client, db, pool):
    exam_id = make_exam(
        db,
        role="bp",
        ordering="shuffled",
        allocations=[{"levels": ["Senior"], "count": 4}, {"levels": ["Junior"], "count": 5}],
    )
    _, items = _start(client, db, exam_id)
    assert sorted(it["allocation"] for it in items) == [1] * 4 + [2] * 5
    assert all(it["level"] == ("Senior" if it["allocation"] == 1 else "Junior") for it in items)


def test_start_fails_cleanly_when_pool_shrinks(client, db, pool):
    exam_id = make_exam(db, role="bp", allocations=[{"areas": ["beta"], "count": 3}])
    with db() as cur:
        cur.execute("UPDATE questions SET active = FALSE WHERE external_id = 'be-0'")
    attempt, _ = _start(client, db, exam_id)
    assert attempt is None
    assert "started right now" in client.get("/exam").get_data(as_text=True)


# --- Editing, sufficiency and versioning ----------------------------------------------


def test_save_rejects_allocation_larger_than_pool(client, db, pool):
    login_admin(client)
    resp = client.post("/admin/exams/new", data=_exam_form(pool, [{"areas": ["beta"], "count": 4}]))
    assert resp.status_code == 400
    assert "only 3 active questions" in resp.get_data(as_text=True)
    with db() as cur:
        cur.execute("SELECT count(*) AS n FROM exams")
        assert cur.fetchone()["n"] == 0


def test_save_rejects_infeasible_overlap(client, db, pool):
    login_admin(client)
    # Each allocation fits alone (4 matching questions exist), but together they need 5 distinct ones.
    rows = [{"kinds": ["matching"], "count": 3}, {"levels": ["Senior"], "count": 2}]
    resp = client.post("/admin/exams/new", data=_exam_form(pool, rows))
    assert resp.status_code == 400
    assert "overlap" in resp.get_data(as_text=True)


def test_save_requires_an_allocation(client, db, pool):
    login_admin(client)
    resp = client.post("/admin/exams/new", data=_exam_form(pool, []))
    assert resp.status_code == 400
    assert "at least one allocation" in resp.get_data(as_text=True)


def test_editing_blueprint_creates_version_and_attempts_keep_theirs(client, db, pool):
    login_admin(client)
    rows = [{"areas": ["alpha"], "kinds": ["multiple_choice"], "count": 2}, {"areas": ["beta"], "count": 1}]
    resp = client.post("/admin/exams/new", data=_exam_form(pool, rows))
    assert resp.status_code == 302
    exam_id = int(resp.headers["Location"].rstrip("/").rsplit("/", 1)[-1])
    page = client.get(f"/admin/exams/{exam_id}").get_data(as_text=True)
    assert "blueprint v1" in page
    assert "Alpha" in page

    _, items = _start(client, db, exam_id)
    assert len(items) == 3

    login_admin(client)
    # Saving with no composition change keeps the version; a changed count creates version 2.
    client.post(f"/admin/exams/{exam_id}/edit", data=_exam_form(pool, rows, title="Renamed"))
    client.post(
        f"/admin/exams/{exam_id}/edit", data=_exam_form(pool, [{**rows[0], "count": 4}, rows[1]], title="Renamed")
    )
    with db() as cur:
        cur.execute("SELECT version FROM blueprint_versions WHERE exam_id = %s ORDER BY version", (exam_id,))
        assert [r["version"] for r in cur.fetchall()] == [1, 2]
        cur.execute(
            "SELECT e.question_count, e.title, b.version FROM exams e "
            "JOIN blueprint_versions b ON b.id = e.blueprint_id WHERE e.id = %s",
            (exam_id,),
        )
        assert cur.fetchone() == {"question_count": 5, "title": "Renamed", "version": 2}
        cur.execute("SELECT b.version FROM attempts a JOIN blueprint_versions b ON b.id = a.blueprint_id")
        assert cur.fetchone()["version"] == 1
    _, items = _start(client, db, exam_id, email="second@example.com")
    assert len(items) == 5

    login_admin(client)
    form = client.get(f"/admin/exams/{exam_id}/edit").get_data(as_text=True)
    assert 'name="a0_count" min="1" max="200" value="4"' in form


# --- Areas and reporting --------------------------------------------------------------


def test_areas_page_creates_and_renames(client, db):
    login_admin(client)
    client.post("/admin/areas", data={"slug": "data-quality", "name": "Data quality"})
    client.post("/admin/areas", data={"slug": "data-quality", "name": "Data Quality"})
    assert client.post("/admin/areas", data={"slug": "Bad Slug", "name": "x"}).status_code == 302
    with db() as cur:
        cur.execute("SELECT slug, name FROM areas WHERE slug LIKE 'data-%%' OR slug LIKE 'bad%%' ORDER BY slug")
        assert cur.fetchall() == [{"slug": "data-quality", "name": "Data Quality"}]
    assert "Data Quality" in client.get("/admin/areas").get_data(as_text=True)


def test_review_and_csv_show_area_subtotals(client, db, pool):
    exam_id = make_exam(
        db,
        role="bp",
        allocations=[{"areas": ["alpha"], "kinds": ["multiple_choice"], "count": 2}, {"areas": ["beta"], "count": 1}],
    )
    attempt, _ = _start(client, db, exam_id)
    with db() as cur:
        cur.execute(
            "UPDATE attempt_questions SET auto_score = CASE WHEN area_name = 'Alpha' THEN 1 ELSE 0 END WHERE attempt_id = %s",
            (attempt["id"],),
        )
        cur.execute("UPDATE attempts SET status = 'submitted', submitted_at = now() WHERE id = %s", (attempt["id"],))

    login_admin(client)
    page = client.get(f"/admin/attempts/{attempt['id']}").get_data(as_text=True)
    assert "Alpha 2.0 / 2.0" in page
    assert "Beta 0.0 / 1.0" in page

    rows = list(csv.reader(io.StringIO(client.get(f"/admin/exams/{exam_id}/results.csv").get_data(as_text=True))))
    header, row = rows[0], dict(zip(rows[0], rows[1], strict=True))
    assert header[-4:] == ["score: Alpha", "max: Alpha", "score: Beta", "max: Beta"]
    assert (row["score: Alpha"], row["max: Alpha"], row["blueprint_version"]) == ("2.00", "2.00", "1")
    assert (row["score: Beta"], row["max: Beta"]) == ("0.00", "1.00")


# --- Migration ------------------------------------------------------------------------


def test_schema_migrates_legacy_exams_to_a_single_allocation(app, db):
    from app.db import init_schema

    with db() as cur:
        cur.execute(
            "INSERT INTO exams (title, role_id, question_count, time_limit_minutes, levels, categories, kinds, created_by) "
            "SELECT 'Legacy', id, 2, 10, '{Junior}', '{SQL, Web}', '{multiple_choice}', 'test' FROM roles "
            "WHERE slug = 'sample-analyst' RETURNING id"
        )
        exam_id = cur.fetchone()["id"]
    with app.app_context():
        init_schema()
        init_schema()  # idempotent
    with db() as cur:
        cur.execute(
            "SELECT b.version, b.ordering, al.position, al.kinds, al.levels, al.count, "
            "ARRAY(SELECT slug FROM areas WHERE id = ANY(al.area_ids) ORDER BY slug) AS areas "
            "FROM exams e JOIN blueprint_versions b ON b.id = e.blueprint_id "
            "JOIN blueprint_allocations al ON al.blueprint_id = b.id WHERE e.id = %s",
            (exam_id,),
        )
        assert cur.fetchall() == [
            {
                "version": 1,
                "ordering": "shuffled",
                "position": 1,
                "kinds": ["multiple_choice"],
                "levels": ["Junior"],
                "count": 2,
                "areas": ["sql", "web"],
            }
        ]
