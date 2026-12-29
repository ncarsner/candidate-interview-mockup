"""Question images: format checks, metadata stripping, storage, per-attempt serving and confidentiality.

Test images are built byte by byte here; no image files are committed.
"""

import io
import json
import re
import struct
import zlib

import pytest

from app import images
from app.questions import ImportErrorList, bank_image_loader, build_presentation, normalize_bank, render_view

from .conftest import login_admin, login_candidate, make_exam, make_invite, must_search


def _png_chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(color=(255, 0, 0), text=None):
    """A valid 1x1 RGB PNG, optionally with a tEXt metadata chunk."""
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    chunks = [_png_chunk(b"IHDR", ihdr)]
    if text:
        chunks.append(_png_chunk(b"tEXt", b"Title\x00" + text.encode()))
    chunks.append(_png_chunk(b"IDAT", zlib.compress(b"\x00" + bytes(color))))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunks)


def _jpeg_segment(marker, data):
    return bytes([0xFF, marker]) + struct.pack(">H", len(data) + 2) + data


def jpeg():
    """A structurally valid JPEG stream with EXIF, ICC and comment segments (not decodable; never rendered)."""
    return (
        b"\xff\xd8"
        + _jpeg_segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
        + _jpeg_segment(0xE1, b"Exif\x00\x00ImageDescription: pie-chart")
        + _jpeg_segment(0xE2, b"ICC_PROFILE\x00\x01\x01")
        + _jpeg_segment(0xFE, b"comment: pie-chart.jpg")
        + _jpeg_segment(0xDA, b"\x01\x01\x00\x00\x3f\x00")
        + b"\x12\x34\x56\xff\xd9"
    )


def webp():
    """A RIFF/WEBP container with VP8X flags for EXIF and XMP, an image chunk and both metadata chunks."""

    def chunk(kind, data):
        return kind + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")

    vp8x = bytes([0x0C]) + b"\x00" * 3 + b"\x00\x00\x00" + b"\x00\x00\x00"
    body = b"WEBP" + chunk(b"VP8X", vp8x) + chunk(b"VP8L", b"\x2f\x00\x00\x00\x00")
    body += chunk(b"EXIF", b"line-chart") + chunk(b"XMP ", b"<x>line-chart</x>")
    return b"RIFF" + struct.pack("<I", len(body)) + body


SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


# --- Format checks and metadata stripping (no database) -----------------------------------


def test_sniff_uses_magic_bytes_and_rejects_svg():
    assert images.sniff(png()) == "image/png"
    assert images.sniff(jpeg()) == "image/jpeg"
    assert images.sniff(webp()) == "image/webp"
    for data in (SVG, b"GIF89a....", b"not an image"):
        with pytest.raises(images.ImageError):
            images.prepare(data)


def test_png_text_chunks_are_removed_and_hash_ignores_them():
    sha, mime, clean = images.prepare(png(text="bar-chart.png"))
    assert mime == "image/png"
    assert b"bar-chart" not in clean
    assert b"IDAT" in clean
    assert sha == images.prepare(png())[0]


def test_jpeg_descriptive_segments_are_removed():
    _, _, clean = images.prepare(jpeg())
    assert b"pie-chart" not in clean
    assert b"JFIF" in clean
    assert b"ICC_PROFILE" in clean
    assert clean.endswith(b"\x12\x34\x56\xff\xd9")


def test_webp_metadata_chunks_and_flags_are_removed():
    _, _, clean = images.prepare(webp())
    assert b"line-chart" not in clean
    assert struct.unpack("<I", clean[4:8])[0] == len(clean) - 8
    vp8x = clean.index(b"VP8X")
    assert clean[vp8x + 8] & 0x0C == 0
    assert b"VP8L" in clean


def test_truncated_and_oversized_images_are_rejected():
    with pytest.raises(images.ImageError):
        images.prepare(png()[:-20])
    with pytest.raises(images.ImageError):
        images.prepare(png() + b"\x00" * images.DEFAULT_MAX_BYTES)


# --- Bank validation (no database) ------------------------------------------------------


def _bank(*questions):
    return {
        "areas": [{"slug": "general", "name": "General"}],
        "roles": [{"slug": "img", "name": "Img"}],
        "questions": list(questions),
    }


def _icon_mc(image_path="icons/a.png", alt="A small square icon"):
    return {
        "id": "img-mc",
        "kind": "multiple_choice",
        "prompt": "Which icon is shown?",
        "area": "general",
        "roles": ["img"],
        "image": {"path": image_path, "alt": alt},
        "options": [{"text": "Option A", "image": {"path": "icons/b.png", "alt": "A second icon"}}, "Option B"],
        "correct": [0],
    }


def _write_bank_dir(tmp_path):
    (tmp_path / "icons").mkdir()
    (tmp_path / "icons" / "a.png").write_bytes(png((255, 0, 0), text="secret-name"))
    (tmp_path / "icons" / "b.png").write_bytes(png((0, 0, 255)))
    return tmp_path / "bank.json"


def test_image_paths_need_the_cli_loader_and_alt_text(tmp_path):
    with pytest.raises(ImportErrorList) as exc:
        normalize_bank(_bank(_icon_mc()))
    assert any("flask import-questions" in e for e in exc.value.errors)
    with pytest.raises(ImportErrorList) as exc:
        normalize_bank(_bank(_icon_mc(alt=" ")), load_image=lambda p: png())
    assert any("'alt'" in e for e in exc.value.errors)


def test_loader_refuses_paths_outside_the_bank_directory(tmp_path):
    (tmp_path / "secret.png").write_bytes(png())
    bank = tmp_path / "bank"
    bank.mkdir()
    load = bank_image_loader(bank / "bank.json")
    for rel in ("../secret.png", str(tmp_path / "secret.png"), "missing.png"):
        with pytest.raises(OSError, match="inside the bank's directory"):
            load(rel)


def test_right_hand_matching_items_cannot_have_images():
    q = {
        "id": "m",
        "kind": "matching",
        "prompt": "Match",
        "area": "general",
        "roles": ["img"],
        "pairs": [["a", {"text": "1", "image": {"sha": "0" * 64, "alt": "x"}}], ["b", "2"]],
    }
    with pytest.raises(ImportErrorList) as exc:
        normalize_bank(_bank(q))
    assert any("right-hand" in e for e in exc.value.errors)


def test_candidate_view_carries_only_per_attempt_tokens():
    _, (q,), _ = normalize_bank(
        _bank(_icon_mc()), load_image=lambda p: png() if p.endswith("a.png") else png((1, 2, 3))
    )
    a, b = build_presentation(q["kind"], q["payload"]), build_presentation(q["kind"], q["payload"])
    view = render_view(q["kind"], q["payload"], a, lambda token, sha: f"/exam/image/{token}")
    page = repr(view)
    for sha in {o["image"]["sha"] for o in q["payload"]["options"] if o.get("image")} | {q["payload"]["image"]["sha"]}:
        assert sha not in page
    assert view["image"]["alt"] == "A small square icon"
    assert {t for t, _ in a["images"]}.isdisjoint({t for t, _ in b["images"]})


# --- Storage and serving (database) --------------------------------------------------------


@pytest.fixture
def image_exam(db, tmp_path):
    """Import a one-question image bank through the CLI loader and create an exam for it."""
    from app.questions import upsert_bank

    path = _write_bank_dir(tmp_path)
    path.write_text(json.dumps(_bank(_icon_mc())))
    with db() as cur:
        upsert_bank(cur, *normalize_bank(json.loads(path.read_text()), load_image=bank_image_loader(path)))
    return make_exam(db, role="img", allocations=[{"count": 1}])


def _tokens(page):
    return re.findall(r'src="/exam/image/([0-9a-f]+)"', page)


def test_import_stores_cleaned_images_by_hash(db, image_exam):
    with db() as cur:
        cur.execute("SELECT sha256, mime, data FROM images ORDER BY sha256")
        rows = cur.fetchall()
        cur.execute("SELECT payload FROM questions WHERE external_id = 'img-mc'")
        payload = cur.fetchone()["payload"]
    assert len(rows) == 2
    assert all(r["mime"] == "image/png" and b"secret-name" not in bytes(r["data"]) for r in rows)
    assert "a.png" not in str(payload)
    assert payload["image"]["sha"] in {r["sha256"] for r in rows}


def test_candidate_sees_images_only_for_the_current_question(client, db, image_exam, app):
    invite_id, _ = make_invite(db, image_exam)
    login_candidate(client, invite_id)
    client.post("/exam/start")
    page = client.get("/exam/question").get_data(as_text=True)
    tokens = _tokens(page)
    assert len(tokens) == 2
    with db() as cur:
        cur.execute("SELECT sha256 FROM images")
        for r in cur.fetchall():
            assert r["sha256"] not in page

    resp = client.get(f"/exam/image/{tokens[0]}")
    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Content-Security-Policy"] == "default-src 'none'; frame-ancestors 'none'"
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Content-Disposition"] == 'inline; filename="image.png"'
    assert client.get("/exam/image/" + "0" * 12).status_code == 404

    # Another candidate's tokens don't work for this candidate, and vice versa.
    other_id, _ = make_invite(db, image_exam, email="other@example.com", token="t-" + "b" * 40)
    login_candidate(client, other_id, email="other@example.com", subject="github:2")
    client.post("/exam/start")
    other_tokens = _tokens(client.get("/exam/question").get_data(as_text=True))
    assert client.get(f"/exam/image/{tokens[0]}").status_code == 404
    assert client.get(f"/exam/image/{other_tokens[0]}").status_code == 200

    # Once the question is answered, its images are gone too.
    client.post("/exam/question/1", data={})
    assert client.get(f"/exam/image/{other_tokens[0]}").status_code == 404
    assert client.get("/admin/images/" + "0" * 64).status_code in (302, 401, 403)


def test_snapshot_keeps_original_image_after_replacement(client, db, image_exam):
    invite_id, _ = make_invite(db, image_exam)
    login_candidate(client, invite_id)
    client.post("/exam/start")
    before = client.get(f"/exam/image/{_tokens(client.get('/exam/question').get_data(as_text=True))[0]}").data

    login_admin(client)
    with db() as cur:
        cur.execute("SELECT id FROM questions WHERE external_id = 'img-mc'")
        qid = cur.fetchone()["id"]
    form = _editor_form(client, qid)
    form["image_file"] = (io.BytesIO(png((9, 9, 9))), "replacement.png")
    assert client.post(f"/admin/questions/{qid}/edit", data=form, content_type="multipart/form-data").status_code == 302

    login_candidate(client, invite_id)
    after = client.get(f"/exam/image/{_tokens(client.get('/exam/question').get_data(as_text=True))[0]}").data
    assert after == before
    with db() as cur:
        cur.execute("SELECT payload FROM questions WHERE id = %s", (qid,))
        assert images.prepare(png((9, 9, 9)))[0] == cur.fetchone()["payload"]["image"]["sha"]


# --- Editor -------------------------------------------------------------------------------


def _editor_form(client, qid):
    page = client.get(f"/admin/questions/{qid}/edit").get_data(as_text=True)
    fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page))
    fields.update(dict(re.findall(r'<input name="(\w+)" value="([^"]*)"', page)))
    fields.pop("csrf_token", None)
    options = must_search(r'<textarea name="options"[^>]*>([^<]*)</textarea>', page, 1)
    prompt = must_search(r'<textarea name="prompt"[^>]*>([^<]*)</textarea>', page, 1)
    return {**fields, "options": options, "prompt": prompt, "area": "general", "roles": ["img"], "points": "1"}


def test_editor_rejects_bad_uploads_and_missing_alt(client, db, image_exam, app, monkeypatch):
    login_admin(client)
    with db() as cur:
        cur.execute("SELECT id FROM questions WHERE external_id = 'img-mc'")
        qid = cur.fetchone()["id"]
    base = _editor_form(client, qid)
    assert base["item_image_0_sha"]
    assert base["image_alt"] == "A small square icon"

    for name, data in (
        ("icon.png", SVG),
        ("icon.png", b"GIF89a"),
        ("big.png", png() + b"\x00" * images.DEFAULT_MAX_BYTES),
    ):
        resp = client.post(
            f"/admin/questions/{qid}/edit",
            data={**base, "image_file": (io.BytesIO(data), name)},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400, name
        assert "Image not accepted" in resp.get_data(as_text=True)

    resp = client.post(
        f"/admin/questions/{qid}/edit",
        data={**base, "item_image_1_file": (io.BytesIO(png((5, 5, 5))), "x.png")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "without giving away the answer" in resp.get_data(as_text=True)

    monkeypatch.setitem(app.config, "IMAGE_MAX_QUESTION_BYTES", 100)
    resp = client.post(f"/admin/questions/{qid}/edit", data=base, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "images total more than" in resp.get_data(as_text=True)


def test_editor_preview_and_review_render_images(client, db, image_exam):
    login_admin(client)
    with db() as cur:
        cur.execute("SELECT id, payload FROM questions WHERE external_id = 'img-mc'")
        q = cur.fetchone()
    preview = client.get(f"/admin/questions/{q['id']}/preview").get_data(as_text=True)
    sha = q["payload"]["image"]["sha"]
    assert f'src="/admin/images/{sha}" alt="A small square icon"' in preview
    resp = client.get(f"/admin/images/{sha}")
    assert resp.status_code == 200
    assert resp.headers["Content-Security-Policy"] == "default-src 'none'; frame-ancestors 'none'"
    assert client.get("/admin/images/not-a-hash").status_code == 404
