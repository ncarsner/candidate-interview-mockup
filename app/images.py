"""Question images: validation, metadata stripping, storage and serving.

Images are question content and as sensitive as prompts, so they live in PostgreSQL rather than under `static/`. Each image is stored once under the SHA-256 of its cleaned bytes and never changes, so attempt snapshots that reference it stay valid after a question is edited. Original file names are discarded.

Only raster formats are accepted, identified by their magic bytes. SVG is rejected because it can carry scripts and external references. Metadata that can describe the content (PNG text chunks, JPEG EXIF/XMP/comments, WebP EXIF/XMP) is removed before hashing, because a title or source file name embedded in an image can give away the answer.
"""

import hashlib
import re
import struct

from flask import Response, current_app, has_app_context

MIME_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_MAX_BYTES = 1024 * 1024
DEFAULT_MAX_QUESTION_BYTES = 4 * 1024 * 1024
MAX_ALT_CHARS = 500

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_METADATA = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"}
# APP1 (EXIF/XMP), APP3-APP13, APP15 and COM can carry descriptive text. APP0 (JFIF), APP2 (ICC profile) and APP14 (Adobe color transform) affect how the image renders, so they are kept.
_JPEG_METADATA = {0xE1, *range(0xE3, 0xEE), 0xEF, 0xFE}
_WEBP_METADATA = {b"EXIF", b"XMP "}


class ImageError(ValueError):
    pass


def max_bytes():
    return current_app.config["IMAGE_MAX_BYTES"] if has_app_context() else DEFAULT_MAX_BYTES


def max_question_bytes():
    return current_app.config["IMAGE_MAX_QUESTION_BYTES"] if has_app_context() else DEFAULT_MAX_QUESTION_BYTES


def sniff(data):
    """Return the MIME type from the file's magic bytes, ignoring any extension or client-supplied type."""
    if data.startswith(_PNG_SIGNATURE):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ImageError("only PNG, JPEG and WebP images are accepted")


def _strip_png(data):
    out, pos = [_PNG_SIGNATURE], len(_PNG_SIGNATURE)
    while pos < len(data):
        if pos + 12 > len(data):
            raise ImageError("truncated PNG")
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > len(data):
            raise ImageError("truncated PNG")
        if kind not in _PNG_METADATA:
            out.append(data[pos:end])
        pos = end
        if kind == b"IEND":
            return b"".join(out)
    raise ImageError("PNG has no end marker")


def _strip_jpeg(data):
    out, pos = [b"\xff\xd8"], 2
    while pos < len(data):
        if data[pos] != 0xFF:
            raise ImageError("malformed JPEG")
        marker = data[pos + 1] if pos + 1 < len(data) else None
        if marker is None:
            raise ImageError("truncated JPEG")
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker == 0xD9 or 0xD0 <= marker <= 0xD7 or marker == 0x01:  # markers without a length
            out.append(data[pos : pos + 2])
            pos += 2
            if marker == 0xD9:
                return b"".join(out)
            continue
        if pos + 4 > len(data):
            raise ImageError("truncated JPEG")
        (length,) = struct.unpack(">H", data[pos + 2 : pos + 4])
        end = pos + 2 + length
        if length < 2 or end > len(data):
            raise ImageError("truncated JPEG")
        if marker == 0xDA:  # start of scan: entropy-coded data follows; keep the rest as is
            out.append(data[pos:])
            return b"".join(out)
        if marker not in _JPEG_METADATA:
            out.append(data[pos:end])
        pos = end
    raise ImageError("JPEG has no image data")


def _strip_webp(data):
    (riff_size,) = struct.unpack("<I", data[4:8])
    if riff_size + 8 > len(data) or riff_size < 4:
        raise ImageError("truncated WebP")
    chunks, pos, end = [], 12, riff_size + 8
    while pos < end:
        if pos + 8 > end:
            raise ImageError("truncated WebP")
        kind = data[pos : pos + 4]
        (size,) = struct.unpack("<I", data[pos + 4 : pos + 8])
        stop = pos + 8 + size + (size & 1)
        if pos + 8 + size > end:
            raise ImageError("truncated WebP")
        chunk = data[pos : min(stop, end)]
        if kind == b"VP8X" and size >= 1:
            chunk = chunk[:8] + bytes([chunk[8] & ~0x0C & 0xFF]) + chunk[9:]  # clear the EXIF and XMP flags
        if kind not in _WEBP_METADATA:
            chunks.append(chunk)
        pos = stop
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


_STRIP = {"image/png": _strip_png, "image/jpeg": _strip_jpeg, "image/webp": _strip_webp}


def prepare(data):
    """Validate an uploaded image and return (sha256, mime, cleaned bytes). Raises ImageError."""
    if not data:
        raise ImageError("the image file is empty")
    limit = max_bytes()
    if len(data) > limit:
        raise ImageError(f"images must be at most {limit // 1024} KiB")
    mime = sniff(data)
    clean = _STRIP[mime](data)
    return hashlib.sha256(clean).hexdigest(), mime, clean


def store(cur, sha, mime, data):
    cur.execute(
        "INSERT INTO images (sha256, mime, data) VALUES (%s, %s, %s) ON CONFLICT (sha256) DO NOTHING",
        (sha, mime, data),
    )


def image_response(row):
    """Serve image bytes with an exact type, no sniffing, no caching, a generic name and a CSP that allows nothing."""
    resp = Response(bytes(row["data"]), mimetype=row["mime"])
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Disposition"] = f'inline; filename="image.{MIME_EXTENSIONS[row["mime"]]}"'
    resp.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    resp.headers["Cache-Control"] = "no-store"
    return resp
