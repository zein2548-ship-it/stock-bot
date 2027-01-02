"""Supabase Storage helpers for product photos (httpx, with Pillow image optimization).

The service role key is used ONLY server-side and is never returned to the browser.
"""
from __future__ import annotations

import asyncio
import io
import logging
import threading
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from io import BytesIO
import re
import secrets
import time
from typing import Any
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

UPLOAD_TIMEOUT_SECONDS = 30.0


class StorageError(Exception):
    """Upload failed (network, timeout or non-2xx from Supabase Storage)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def detect_image_type(data: bytes) -> tuple[str, str] | None:
    """Detect JPEG / PNG / WebP from magic bytes. Returns (mime, extension) or None."""
    if not data:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_storage_filename(sku: str, ext: str) -> str:
    """ASCII-safe object name: <sku>-<timestamp>-<rand8>.<ext> (no '..', no leading '/')."""
    ext = ext.lower().lstrip(".")
    if ext not in ("jpg", "png", "webp"):
        raise ValueError("unsupported extension")
    safe_sku = _UNSAFE_RE.sub("-", (sku or "").strip())
    safe_sku = re.sub(r"\.{2,}", ".", safe_sku).strip("-._")[:40] or "product"
    # Stored at the root of the bucket (matches existing files such as 495.95.003.png).
    return f"{safe_sku}-{int(time.time())}-{secrets.token_hex(4)}.{ext}"


def _bucket(settings: Any) -> str:
    return (settings.supabase_storage_bucket or "product").strip().strip('"\' ').strip().strip("/") or "product"


def public_url_prefix(settings: Any) -> str:
    return f"{settings.supabase_url.rstrip('/')}/storage/v1/object/public/{quote(_bucket(settings))}/"


def _check_base_url(base: str) -> None:
    if "supabase.com/dashboard" in (base or "").lower():
        raise StorageError("ค่า SUPABASE_URL ผิด: กรุณาใช้ Project URL แบบ https://<project>.supabase.co ไม่ใช่ลิงก์หน้า Dashboard")
    if not (base or "").startswith("https://"):
        raise StorageError("ค่า SUPABASE_URL ต้องขึ้นต้นด้วย https:// เช่น https://<project>.supabase.co")


def _auth_headers(settings: Any) -> dict[str, str]:
    key = settings.supabase_service_role_key
    return {"Authorization": f"Bearer {key}", "apikey": key}


# ------------------------------------------------------------------ shared image optimization

# kind -> (maximum longest side in pixels, JPEG quality)
IMAGE_LIMITS: dict[str, tuple[int, int]] = {
    "product": (1280, 80),
    "logo": (512, 85),
    "ocr": (2000, 88),
    "attendance": (1600, 80),
    "rma": (1600, 80),
    "logistics": (1600, 80),
    "archive": (1600, 80),
}
MAX_OPTIMIZE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
MAX_NON_JPEG_PIXELS = 24_000_000
_IMAGE_LOCK = threading.Lock()
_upload_stats: ContextVar[dict | None] = ContextVar("image_upload_stats", default=None)


@contextmanager
def capture_upload_stats():
    """Collect before/after sizes for uploads made in the current async context."""
    stats: dict[str, int] = {}
    token = _upload_stats.set(stats)
    try:
        yield stats
    finally:
        _upload_stats.reset(token)


def format_image_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{max(1, round(n / 1024))} KB"


def compression_note(stats: dict | None) -> str:
    if not stats:
        return ""
    before, after = stats.get("before", 0), stats.get("after", 0)
    if before and after and after < before:
        return f"(ย่อจาก {format_image_size(before)} เหลือ {format_image_size(after)})"
    return ""


def _strip_metadata(data: bytes, ext: str) -> bytes:
    """Remove metadata without re-encoding, preserving image pixels and transparency."""
    if ext == "jpg":
        out = bytearray(data[:2])
        i = 2
        while i + 4 <= len(data):
            if data[i] != 0xFF:
                raise ValueError("invalid JPEG segment")
            marker = data[i + 1]
            if marker == 0xDA:  # start of scan
                out.extend(data[i:])
                return bytes(out)
            if marker == 0xD9:
                out.extend(data[i:])
                return bytes(out)
            if marker == 0xFF:
                out.append(data[i])
                i += 1
                continue
            length = int.from_bytes(data[i + 2:i + 4], "big")
            if length < 2 or i + 2 + length > len(data):
                raise ValueError("invalid JPEG length")
            segment = data[i:i + 2 + length]
            # Keep APP2 only when it is a colour profile; MPF data is not needed.
            drop = marker in (0xE1, 0xED, 0xFE) or (
                marker == 0xE2 and not data[i + 4:i + 2 + length].startswith(b"ICC_PROFILE\x00")
            )
            if not drop:
                out.extend(segment)
            i += 2 + length
        raise ValueError("incomplete JPEG")
    if ext == "png":
        out = bytearray(data[:8])
        i = 8
        while i + 12 <= len(data):
            length = int.from_bytes(data[i:i + 4], "big")
            kind = data[i + 4:i + 8]
            end = i + 12 + length
            if end > len(data):
                raise ValueError("invalid PNG chunk")
            if kind not in (b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"tIME"):
                out.extend(data[i:end])
            i = end
            if kind == b"IEND":
                return bytes(out)
        raise ValueError("incomplete PNG")
    if ext == "webp":
        out = bytearray()
        i = 12
        while i + 8 <= len(data):
            kind = data[i:i + 4]
            length = int.from_bytes(data[i + 4:i + 8], "little")
            end = i + 8 + length + (length & 1)
            if i + 8 + length > len(data):
                raise ValueError("invalid WebP chunk")
            chunk = bytearray(data[i:min(end, len(data))])
            if kind == b"VP8X" and len(chunk) >= 9:
                chunk[8] &= ~0x0C & 0xFF  # clear EXIF and XMP flags
            if kind not in (b"EXIF", b"XMP "):
                out.extend(chunk)
            i = end
        body = b"WEBP" + bytes(out)
        return b"RIFF" + len(body).to_bytes(4, "little") + body
    return data


def _has_metadata(im: Any) -> bool:
    if len(im.getexif()):
        return True
    if any(im.info.get(k) for k in ("exif", "xmp", "XML:com.adobe.xmp", "comment", "photoshop")):
        return True
    return bool(im.format == "PNG" and getattr(im, "text", {}))


def optimize_image(data: bytes, kind: str = "product", *, preserve_format: bool = False) -> tuple[bytes, str, str]:
    """Resize and compress an image. Returns (bytes, content type, extension).

    On any processing error, log it and return the original bytes so the upload can continue.
    """
    detected = detect_image_type(data)
    mime, ext = detected or ("application/octet-stream", "bin")
    original = (data, mime, ext)
    try:
        from PIL import Image, ImageOps

        if kind not in IMAGE_LIMITS:
            raise ValueError(f"unknown image kind: {kind}")
        if not detected:
            raise ValueError("unsupported image format")
        if len(data) > MAX_OPTIMIZE_BYTES:
            raise ValueError(f"input exceeds {MAX_OPTIMIZE_BYTES // (1024 * 1024)} MB")
        limit, quality = IMAGE_LIMITS[kind]
        with _IMAGE_LOCK, ExitStack() as stack:
            Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
            source = stack.enter_context(BytesIO(data))
            im = stack.enter_context(Image.open(source, formats=["JPEG", "PNG", "WEBP"]))
            width, height = im.size
            pixels = width * height
            if pixels > MAX_IMAGE_PIXELS:
                raise ValueError(f"image has too many pixels: {width}x{height}")
            if im.format not in ("JPEG", "MPO") and pixels > MAX_NON_JPEG_PIXELS:
                raise ValueError(f"image has too many pixels: {width}x{height}")
            # MPO files are JPEGs with embedded secondary images; use the primary frame.
            if getattr(im, "is_animated", False) and im.format != "MPO":
                log.info("image optimization skipped: animated %s image", kind)
                return original

            exif = im.getexif()
            orientation = exif.get(274, 1)
            has_metadata = _has_metadata(im)
            within = max(width, height) <= limit

            if im.format in ("JPEG", "MPO") and not within:
                ratio = limit / max(width, height)
                im.draft(None, (max(1, int(width * ratio)), max(1, int(height * ratio))))
            im.load()

            transparency = im.mode in ("RGBA", "LA", "PA", "RGBa", "La") or "transparency" in im.info
            exif_bytes = exif.tobytes() if orientation in (2, 3, 4, 5, 6, 7, 8) else b""
            current = im
            owned = None

            def replace(image):
                nonlocal owned
                if owned is not None and owned is not image:
                    owned.close()
                    owned = None
                if image is not im:
                    owned = image
                return image

            def close_owned():
                if owned is not None:
                    owned.close()
            stack.callback(close_owned)

            if current.mode in ("I", "I;16", "I;16L", "I;16B"):
                current = replace(current.point(lambda v: v / 256).convert("L"))
            elif current.mode == "F":
                current = replace(current.convert("L"))

            if kind == "logo" or transparency:
                target_mode = "RGBA" if transparency else "RGB"
            else:
                target_mode = "L" if current.mode in ("L", "1") else "RGB"

            if current.mode not in ("RGB", "L", "RGBA") or (transparency and current.mode != "RGBA"):
                current = replace(current.convert(target_mode))

            if not within:
                ratio = limit / max(width, height)
                new_size = (max(1, min(limit, round(width * ratio))),
                            max(1, min(limit, round(height * ratio))))
                if current.mode == "L" and target_mode != "L":
                    current = replace(current.convert(target_mode))
                current = replace(current.resize(new_size, Image.Resampling.LANCZOS, reducing_gap=3.0))

            keep_alpha = kind == "logo" or (preserve_format and ext in ("png", "webp"))
            if transparency and not keep_alpha:
                bg = Image.new("RGB", current.size, (255, 255, 255))
                stack.callback(bg.close)
                with current.getchannel("A") as alpha:
                    bg.paste(current, mask=alpha)
                current = replace(bg)
            elif current.mode != target_mode:
                current = replace(current.convert(target_mode))

            if exif_bytes:
                current.info["exif"] = exif_bytes
                ImageOps.exif_transpose(current, in_place=True)

            # Remove all inherited metadata before encoding.
            current.info.clear()
            output = stack.enter_context(BytesIO())
            if preserve_format and ext in ("png", "webp"):
                if ext == "png":
                    current.save(output, format="PNG", optimize=True)
                else:
                    current.save(output, format="WEBP", quality=quality)
                out_mime, out_ext = mime, ext
            elif kind == "logo":
                current.save(output, format="PNG", optimize=True)
                out_mime, out_ext = "image/png", "png"
            else:
                save_args: dict[str, Any] = dict(format="JPEG", quality=quality, optimize=True, progressive=True)
                if kind == "ocr":
                    save_args["subsampling"] = 0  # keep small coloured text readable
                current.save(output, **save_args)
                out_mime, out_ext = "image/jpeg", "jpg"
            result = output.getvalue()

            if len(result) >= len(data) and within:
                if exif_bytes:
                    return result, out_mime, out_ext
                if has_metadata:
                    return _strip_metadata(data, ext), mime, ext
                return original
            return result, out_mime, out_ext
    except Exception as exc:
        log.warning("image optimization failed (kind=%s, bytes=%s): %s; storing original",
                    kind, len(data) if data is not None else 0, type(exc).__name__ + ": " + str(exc))
        return original


async def _prepare_upload(data: bytes, kind: str) -> tuple[bytes, str, str]:
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    return await asyncio.to_thread(optimize_image, data, kind)


def _record_upload(original: bytes, stored: bytes) -> None:
    stats = _upload_stats.get()
    if stats is not None:
        stats.update(before=len(original), after=len(stored))


async def upload_product_image(settings: Any, sku: str, data: bytes) -> str:
    """Upload image bytes to Supabase Storage and return the public https URL."""
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    original_data = data
    data, mime, ext = await _prepare_upload(data, "product")
    path = safe_storage_filename(sku, ext)
    base = settings.supabase_url.rstrip("/")
    _check_base_url(base)
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{quote(path)}"
    headers = {**_auth_headers(settings), "Content-Type": mime, "x-upsert": "true"}
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, content=data, headers=headers)
    except httpx.TimeoutException as exc:
        raise StorageError("อัปโหลดรูปไปยัง Supabase Storage ไม่สำเร็จ (หมดเวลาเชื่อมต่อ) กรุณาลองใหม่") from exc
    except httpx.HTTPError as exc:
        raise StorageError("เชื่อมต่อ Supabase Storage ไม่สำเร็จ กรุณาลองใหม่") from exc
    if not (200 <= resp.status_code < 300):
        log.warning("supabase storage upload failed: status=%s", resp.status_code)
        if resp.status_code in (401, 403):
            raise StorageError("อัปโหลดรูปไม่สำเร็จ: Supabase ปฏิเสธสิทธิ์ กรุณาตรวจสอบ SUPABASE_SERVICE_ROLE_KEY")
        if resp.status_code == 404:
            raise StorageError(f"อัปโหลดรูปไม่สำเร็จ: ไม่พบ bucket '{_bucket(settings)}' ใน Supabase Storage")
        if resp.status_code == 413:
            raise StorageError("อัปโหลดรูปไม่สำเร็จ: ไฟล์ใหญ่เกินกว่าที่ Supabase Storage อนุญาต")
        raise StorageError(f"อัปโหลดรูปไปยัง Supabase Storage ไม่สำเร็จ (รหัส {resp.status_code})")
    _record_upload(original_data, data)
    return public_url_prefix(settings) + quote(path)


async def delete_product_image_if_owned(settings: Any, image_url: str) -> None:
    """Best-effort delete of a stored file, only if the URL belongs to our bucket."""
    if not image_url or not settings.storage_upload_enabled:
        return
    prefix = public_url_prefix(settings)
    if not image_url.startswith(prefix):
        return
    path = image_url[len(prefix):]
    if not path or ".." in path or path.startswith("/"):
        return
    base = settings.supabase_url.rstrip("/")
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{path}"
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            await client.delete(url, headers=_auth_headers(settings))
    except Exception:  # never break DB delete because the file is already gone / network issue
        log.info("supabase storage delete skipped (best effort)")



# ------------------------------------------------------------------ UO-19: logistics packing / POD photos
def logistics_storage_path(shipment_id: str, kind: str, ext: str) -> str:
    """Object path inside the bucket: logistics/<shipment_id>/<packing|pod|bill>/<name>.<ext>"""
    ext = ext.lower().lstrip(".")
    if ext not in ("jpg", "png", "webp"):
        raise ValueError("unsupported extension")
    if kind not in ("packing", "pod", "bill"):
        raise ValueError("unsupported kind")
    sid = _UNSAFE_RE.sub("-", (shipment_id or "").strip()).strip("-._")[:40] or "shipment"
    return f"logistics/{sid}/{kind}/{kind}-{int(time.time())}-{secrets.token_hex(4)}.{ext}"


async def upload_logistics_image(settings: Any, shipment_id: str, kind: str, data: bytes) -> tuple[str, str]:
    """Upload a packing / POD photo. Returns (public_url, object_path)."""
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    original_data = data
    data, mime, ext = await _prepare_upload(data, "logistics")
    path = logistics_storage_path(shipment_id, kind, ext)
    base = settings.supabase_url.rstrip("/")
    _check_base_url(base)
    enc_path = "/".join(quote(p, safe="") for p in path.split("/"))
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{enc_path}"
    headers = {**_auth_headers(settings), "Content-Type": mime, "x-upsert": "true"}
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, content=data, headers=headers)
    except httpx.TimeoutException as exc:
        raise StorageError("อัปโหลดรูปไปยัง Supabase Storage ไม่สำเร็จ (หมดเวลาเชื่อมต่อ) กรุณาลองใหม่") from exc
    except httpx.HTTPError as exc:
        raise StorageError("เชื่อมต่อ Supabase Storage ไม่สำเร็จ กรุณาลองใหม่") from exc
    if not (200 <= resp.status_code < 300):
        log.warning("supabase storage logistics upload failed: status=%s", resp.status_code)
        if resp.status_code in (401, 403):
            raise StorageError("อัปโหลดรูปไม่สำเร็จ: Supabase ปฏิเสธสิทธิ์ กรุณาตรวจสอบ SUPABASE_SERVICE_ROLE_KEY")
        if resp.status_code == 404:
            raise StorageError(f"อัปโหลดรูปไม่สำเร็จ: ไม่พบ bucket '{_bucket(settings)}' ใน Supabase Storage")
        if resp.status_code == 413:
            raise StorageError("อัปโหลดรูปไม่สำเร็จ: ไฟล์ใหญ่เกินกว่าที่ Supabase Storage อนุญาต")
        raise StorageError(f"อัปโหลดรูปไปยัง Supabase Storage ไม่สำเร็จ (รหัส {resp.status_code})")
    _record_upload(original_data, data)
    return public_url_prefix(settings) + enc_path, path


async def delete_logistics_image(settings: Any, path: str | None) -> None:
    """Best-effort delete of a logistics photo (only paths under logistics/)."""
    if not path or not settings.storage_upload_enabled:
        return
    if not path.startswith("logistics/") or ".." in path or "//" in path:
        return
    base = settings.supabase_url.rstrip("/")
    enc_path = "/".join(quote(p, safe="") for p in path.split("/"))
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{enc_path}"
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            await client.delete(url, headers=_auth_headers(settings))
    except Exception:
        log.info("supabase storage logistics delete skipped (best effort)")


# ------------------------------------------------------------------ UO-20: OCR source document images
def ocr_storage_path(scan_id: str, ext: str) -> str:
    """Object path inside the bucket: ocr/<scan_id>/<name>.<ext>"""
    ext = ext.lower().lstrip(".")
    if ext not in ("jpg", "png", "webp"):
        raise ValueError("unsupported extension")
    sid = _UNSAFE_RE.sub("-", (scan_id or "").strip()).strip("-._")[:40] or "scan"
    return f"ocr/{sid}/doc-{int(time.time())}-{secrets.token_hex(4)}.{ext}"


async def upload_ocr_image(settings: Any, scan_id: str, data: bytes) -> tuple[str, str]:
    """Upload a scanned source document. Returns (public_url, object_path)."""
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    original_data = data
    data, mime, ext = await _prepare_upload(data, "ocr")
    path = ocr_storage_path(scan_id, ext)
    base = settings.supabase_url.rstrip("/")
    _check_base_url(base)
    enc_path = "/".join(quote(p, safe="") for p in path.split("/"))
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{enc_path}"
    headers = {**_auth_headers(settings), "Content-Type": mime, "x-upsert": "true"}
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, content=data, headers=headers)
    except httpx.TimeoutException as exc:
        raise StorageError("อัปโหลดรูปไปยัง Supabase Storage ไม่สำเร็จ (หมดเวลาเชื่อมต่อ) กรุณาลองใหม่") from exc
    except httpx.HTTPError as exc:
        raise StorageError("เชื่อมต่อ Supabase Storage ไม่สำเร็จ กรุณาลองใหม่") from exc
    if not (200 <= resp.status_code < 300):
        log.warning("supabase storage ocr upload failed: status=%s", resp.status_code)
        raise StorageError(f"อัปโหลดรูปเอกสารไปยัง Supabase Storage ไม่สำเร็จ (รหัส {resp.status_code})")
    _record_upload(original_data, data)
    return public_url_prefix(settings) + enc_path, path


# ------------------------------------------------------------------ UO-21: RMA evidence photos
def rma_storage_path(rma_id: str, ext: str) -> str:
    """Object path inside the bucket: rma/<rma_id>/<name>.<ext>"""
    ext = ext.lower().lstrip(".")
    if ext not in ("jpg", "png", "webp"):
        raise ValueError("unsupported extension")
    rid = _UNSAFE_RE.sub("-", (rma_id or "").strip()).strip("-._")[:40] or "rma"
    return f"rma/{rid}/evidence-{int(time.time())}-{secrets.token_hex(4)}.{ext}"


async def upload_rma_image(settings: Any, rma_id: str, data: bytes) -> tuple[str, str]:
    """Upload an RMA evidence photo. Returns (public_url, object_path)."""
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    original_data = data
    data, mime, ext = await _prepare_upload(data, "rma")
    path = rma_storage_path(rma_id, ext)
    base = settings.supabase_url.rstrip("/")
    _check_base_url(base)
    enc_path = "/".join(quote(p, safe="") for p in path.split("/"))
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{enc_path}"
    headers = {**_auth_headers(settings), "Content-Type": mime, "x-upsert": "true"}
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, content=data, headers=headers)
    except httpx.TimeoutException as exc:
        raise StorageError("อัปโหลดรูปไปยัง Supabase Storage ไม่สำเร็จ (หมดเวลาเชื่อมต่อ) กรุณาลองใหม่") from exc
    except httpx.HTTPError as exc:
        raise StorageError("เชื่อมต่อ Supabase Storage ไม่สำเร็จ กรุณาลองใหม่") from exc
    if not (200 <= resp.status_code < 300):
        log.warning("supabase storage rma upload failed: status=%s", resp.status_code)
        raise StorageError(f"อัปโหลดรูปไปยัง Supabase Storage ไม่สำเร็จ (รหัส {resp.status_code})")
    _record_upload(original_data, data)
    return public_url_prefix(settings) + enc_path, path


# ------------------------------------------------------------------ UO-29: quotation company logo (LINE upload)
def logo_storage_path(ext: str) -> str:
    """Object path inside the bucket: logos/company-logo-<timestamp>-<rand8>.<ext>"""
    ext = ext.lower().lstrip(".")
    if ext not in ("jpg", "png", "webp"):
        raise ValueError("unsupported extension")
    return f"logos/company-logo-{int(time.time())}-{secrets.token_hex(4)}.{ext}"


async def upload_company_logo(settings: Any, data: bytes) -> str:
    """Upload a company logo to the existing bucket under logos/. Returns the public https URL."""
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    original_data = data
    data, mime, ext = await _prepare_upload(data, "logo")
    path = logo_storage_path(ext)
    base = settings.supabase_url.rstrip("/")
    _check_base_url(base)
    enc_path = "/".join(quote(p, safe="") for p in path.split("/"))
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{enc_path}"
    headers = {**_auth_headers(settings), "Content-Type": mime, "x-upsert": "true"}
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, content=data, headers=headers)
    except httpx.TimeoutException as exc:
        raise StorageError("อัปโหลดโลโก้ไปยัง Supabase Storage ไม่สำเร็จ (หมดเวลาเชื่อมต่อ) กรุณาลองใหม่") from exc
    except httpx.HTTPError as exc:
        raise StorageError("เชื่อมต่อ Supabase Storage ไม่สำเร็จ กรุณาลองใหม่") from exc
    if not (200 <= resp.status_code < 300):
        log.warning("supabase storage logo upload failed: status=%s", resp.status_code)
        if resp.status_code in (401, 403):
            raise StorageError("อัปโหลดโลโก้ไม่สำเร็จ: Supabase ปฏิเสธสิทธิ์ กรุณาตรวจสอบ SUPABASE_SERVICE_ROLE_KEY")
        if resp.status_code == 404:
            raise StorageError(f"อัปโหลดโลโก้ไม่สำเร็จ: ไม่พบ bucket '{_bucket(settings)}' ใน Supabase Storage")
        if resp.status_code == 413:
            raise StorageError("อัปโหลดโลโก้ไม่สำเร็จ: ไฟล์ใหญ่เกินกว่าที่ Supabase Storage อนุญาต")
        raise StorageError(f"อัปโหลดโลโก้ไปยัง Supabase Storage ไม่สำเร็จ (รหัส {resp.status_code})")
    _record_upload(original_data, data)
    return public_url_prefix(settings) + enc_path


# ------------------------------------------------------------------ UO-39: attendance check-in photos
def attendance_storage_path(user_id: int, ext: str, dt: Any = None) -> str:
    """Object path inside the bucket: attendance/YYYY/MM/u<user_id>-<ts>-<rand8>.<ext>"""
    from datetime import datetime, timedelta, timezone

    ext = ext.lower().lstrip(".")
    if ext not in ("jpg", "png", "webp"):
        raise ValueError("unsupported extension")
    if dt is None:
        dt = datetime.now(timezone(timedelta(hours=7)))
    ym = dt.strftime("%Y/%m")
    return f"attendance/{ym}/u{int(user_id)}-{int(time.time())}-{secrets.token_hex(4)}.{ext}"


async def upload_attendance_image(settings: Any, user_id: int, data: bytes, dt: Any = None) -> tuple[str, str]:
    """Upload a field-attendance photo to Supabase Storage under attendance/YYYY/MM/. Returns (public_url, path)."""
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    original_data = data
    data, mime, ext = await _prepare_upload(data, "attendance")
    path = attendance_storage_path(user_id, ext, dt=dt)
    base = settings.supabase_url.rstrip("/")
    _check_base_url(base)
    enc_path = "/".join(quote(p, safe="") for p in path.split("/"))
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{enc_path}"
    headers = {**_auth_headers(settings), "Content-Type": mime, "x-upsert": "true"}
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, content=data, headers=headers)
    except httpx.TimeoutException as exc:
        raise StorageError("อัปโหลดรูปเช็คอินไปยัง Supabase Storage ไม่สำเร็จ (หมดเวลาเชื่อมต่อ) กรุณาลองใหม่") from exc
    except httpx.HTTPError as exc:
        raise StorageError("เชื่อมต่อ Supabase Storage ไม่สำเร็จ กรุณาลองใหม่") from exc
    if not (200 <= resp.status_code < 300):
        log.warning("supabase storage attendance upload failed: status=%s", resp.status_code)
        raise StorageError(f"อัปโหลดรูปเช็คอินไปยัง Supabase Storage ไม่สำเร็จ (รหัส {resp.status_code})")
    _record_upload(original_data, data)
    return public_url_prefix(settings) + enc_path, path


# ------------------------------------------------------------------ existing storage: admin maintenance
MAINTENANCE_BATCH_SIZE = 10
MAINTENANCE_SKIP_BYTES = 300 * 1024
_maintenance: dict[str, Any] = {}
_maintenance_task: Any = None


def _storage_kind(path: str) -> str | None:
    if "/" not in path:
        return "product"
    folder = path.split("/", 1)[0]
    return {
        "products": "product",
        "logos": "logo",
        "ocr": "ocr",
        "rma": "rma",
        "attendance": "attendance",
        "logistics": "logistics",
    }.get(folder)


def _maintenance_inspect(data: bytes, kind: str) -> tuple[bool, tuple[int, int]]:
    """Return whether the image is already small enough and animated status is handled by caller."""
    from PIL import Image

    with _IMAGE_LOCK, BytesIO(data) as source:
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(source, formats=["JPEG", "PNG", "WEBP"]) as im:
            size = im.size
            skip = len(data) <= MAINTENANCE_SKIP_BYTES and max(size) <= IMAGE_LIMITS[kind][0]
            if getattr(im, "is_animated", False) and im.format != "MPO":
                skip = True
            return skip, size


class _MaintenanceMissing(Exception):
    pass


async def _maintenance_download(client: Any, url: str, settings: Any, *, partial: bool = False) -> tuple[bytes, str, bool, str]:
    headers = dict(_auth_headers(settings))
    if partial:
        headers["Range"] = "bytes=0-65535"
    async with client.stream("GET", url, headers=headers) as resp:
        if resp.status_code == 404:
            raise _MaintenanceMissing()
        if resp.status_code not in (200, 206):
            raise StorageError(f"ดาวน์โหลดรูปไม่สำเร็จ (รหัส {resp.status_code})")
        with BytesIO() as buf:
            async for chunk in resp.aiter_bytes():
                if buf.tell() + len(chunk) > MAX_OPTIMIZE_BYTES:
                    raise StorageError("ไฟล์รูปใหญ่เกินขนาดที่ระบบรองรับการย่อ")
                buf.write(chunk)
            data = buf.getvalue()
        ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        return data, ctype, resp.status_code == 206, resp.headers.get("etag", "")


def maintenance_summary(job: dict[str, Any] | None = None) -> str:
    job = _maintenance if job is None else job
    if not job:
        return "ยังไม่ได้เริ่มตรวจสอบรูปเดิม"
    dry = job["dry_run"]
    mb = job["saved_bytes"] / (1024 * 1024)
    if job["state"] == "running":
        verb = "กำลังตรวจสอบรูปเดิม" if dry else "กำลังย่อรูปสินค้าเดิม"
        return (f"🗜️ {verb}: ตรวจแล้ว {job['scanned']} รูป\n"
                f"{'ย่อได้' if dry else 'ย่อแล้ว'} {job['processed']} รูป · "
                f"{'จะประหยัดได้ประมาณ' if dry else 'ประหยัดได้'} {mb:.2f} MB")
    if job["state"] == "cancelled":
        prefix = "⚠️ การทำงานถูกหยุด"
    elif job["state"] == "failed":
        prefix = "⚠️ ดำเนินการไม่สำเร็จ: " + str(job.get("error") or "เกิดข้อผิดพลาด")
    else:
        prefix = "✅ ตรวจสอบรูปเดิมเสร็จแล้ว (ยังไม่ได้แก้ไขรูป)" if dry else "✅ ย่อรูปสินค้าเดิมเสร็จแล้ว"
    lines = [
        prefix,
        f"ตรวจทั้งหมด {job['scanned']} รูป · {'ย่อได้' if dry else 'ย่อแล้ว'} {job['processed']} รูป",
        f"ข้าม {job['skipped']} รูป · ผิดพลาด {job['failed']} รูป",
        (f"ประมาณการพื้นที่ที่จะประหยัดได้ {mb:.2f} MB" if dry else f"ประหยัดพื้นที่ได้ {mb:.2f} MB"),
    ]
    if dry and job["state"] == "done":
        lines.append(
            f"ในจำนวนนี้ เป็นรูปสินค้าที่ย่อทับไฟล์เดิมได้โดยลิงก์ไม่เปลี่ยน {job['applicable']} รูป "
            f"({job['applicable_bytes'] / (1024 * 1024):.2f} MB)"
        )
        if job.get("convertible"):
            lines.append(
                f"รูปอื่นที่ย่อได้ {job['convertible']} รูป (รูปหลักฐาน โลโก้ หรือรูปที่มีชนิดไฟล์ไม่ตรงกัน) "
                "จะไม่ถูกแก้ไขอัตโนมัติ"
            )
        if job["applicable"]:
            lines.append("การย่อทับไฟล์เดิมไม่สามารถกู้คืนรูปต้นฉบับได้ โปรดสำรองรูปก่อนยืนยัน")
    if not dry and job["processed"]:
        lines.append("ลิงก์รูปเดิมยังใช้ได้ แต่บางอุปกรณ์อาจแสดงรูปก่อนย่อจนกว่าแคชจะหมดอายุ")
    return "\n".join(lines)


def maintenance_status() -> dict[str, Any]:
    if not _maintenance:
        return {"ok": True, "state": "idle", "message": "", "can_apply": False}
    result = {k: v for k, v in _maintenance.items() if not k.startswith("_")}
    result.update(ok=True, message=maintenance_summary(), can_apply=_maintenance_can_apply())
    return result


def _maintenance_can_apply() -> bool:
    return bool(
        _maintenance
        and _maintenance.get("dry_run")
        and _maintenance.get("state") == "done"
        and _maintenance.get("applicable", 0) > 0
        and time.time() - _maintenance.get("finished_at", 0) <= 3600
    )


async def run_image_maintenance(settings: Any, job: dict[str, Any]) -> None:
    """Scan the configured bucket in small batches. Never changes database references."""
    base = settings.supabase_url.rstrip("/")
    _check_base_url(base)
    bucket = quote(_bucket(settings))
    folders = [""]
    seen: set[str] = set()

    async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
        while folders:
            folder = folders.pop(0)
            offset = 0
            while True:
                resp = await client.post(
                    f"{base}/storage/v1/object/list/{bucket}",
                    headers=_auth_headers(settings),
                    json={"prefix": folder, "limit": MAINTENANCE_BATCH_SIZE, "offset": offset,
                          "sortBy": {"column": "name", "order": "asc"}},
                )
                if not (200 <= resp.status_code < 300):
                    raise StorageError(f"อ่านรายการรูปจาก Supabase Storage ไม่สำเร็จ (รหัส {resp.status_code})")
                items = resp.json()
                if not isinstance(items, list):
                    raise StorageError("Supabase Storage ส่งรายการรูปในรูปแบบที่ไม่ถูกต้อง")
                if not items:
                    break
                offset += len(items)
                for item in items:
                    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                        job["skipped"] += 1
                        continue
                    name = item["name"]
                    path = f"{folder}/{name}" if folder else name
                    if not name or name in (".", "..") or "/" in name:
                        job["scanned"] += 1
                        job["skipped"] += 1
                        continue
                    if path in seen:
                        continue
                    seen.add(path)
                    if item.get("id") is None:
                        # Avoid descending into unlimited directory trees.
                        if path.count("/") < 8:
                            folders.append(path)
                        else:
                            job["skipped"] += 1
                        continue
                    job["scanned"] += 1
                    kind = _storage_kind(path)
                    if kind is None or name == ".emptyFolderPlaceholder":
                        job["skipped"] += 1
                        continue
                    if not job["dry_run"] and kind != "product":
                        job["skipped"] += 1
                        continue
                    meta = item.get("metadata") or {}
                    try:
                        listed_size = int(meta.get("size") or 0)
                        listed_type = str(meta.get("mimetype") or "").split(";", 1)[0].strip().lower()
                        if listed_type and listed_type not in ("image/jpeg", "image/png", "image/webp"):
                            job["skipped"] += 1
                            continue
                        if listed_size > MAX_OPTIMIZE_BYTES:
                            raise StorageError("ไฟล์รูปใหญ่เกินขนาดที่ระบบรองรับการย่อ")
                        enc = "/".join(quote(part, safe="") for part in path.split("/"))
                        url = f"{base}/storage/v1/object/{bucket}/{enc}"

                        small = 0 < listed_size <= MAINTENANCE_SKIP_BYTES
                        data, ctype, partial, etag = await _maintenance_download(
                            client, url, settings, partial=small)
                        if partial:
                            head_skip = False
                            try:
                                from PIL import Image

                                def inspect_head(blob: bytes) -> bool:
                                    with BytesIO(blob) as src, Image.open(src, formats=["JPEG", "PNG", "WEBP"]) as im:
                                        return max(im.size) <= IMAGE_LIMITS[kind][0]
                                head_skip = await asyncio.to_thread(inspect_head, data)
                            except Exception:
                                head_skip = False
                            if head_skip:
                                job["skipped"] += 1
                                del data
                                continue
                            data, ctype, _, etag = await _maintenance_download(client, url, settings)

                        detected = detect_image_type(data)
                        if not detected:
                            job["skipped"] += 1
                            del data
                            continue
                        skip, _size = await asyncio.to_thread(_maintenance_inspect, data, kind)
                        if skip:
                            job["skipped"] += 1
                            del data
                            continue

                        same_type = detected[0] == ctype and (not listed_type or listed_type == ctype)
                        # Preserve the stored format so every existing URL remains valid.
                        if kind == "product" and same_type:
                            optimized, new_type, _ext = await asyncio.to_thread(
                                optimize_image, data, kind, preserve_format=True)
                            inplace = optimized
                        else:
                            optimized, new_type, _ext = await asyncio.to_thread(optimize_image, data, kind)
                            inplace = b""

                        can_inplace = kind == "product" and bool(inplace) and len(inplace) < len(data)
                        if job["dry_run"]:
                            best = min(len(data), len(optimized), len(inplace) if inplace else len(data))
                            if can_inplace:
                                saved = len(data) - len(inplace)
                                job["applicable"] += 1
                                job["applicable_bytes"] += saved
                                job["processed"] += 1
                                job["saved_bytes"] += saved
                            elif best < len(data):
                                job["convertible"] += 1
                                job["processed"] += 1
                                job["saved_bytes"] += len(data) - best
                            else:
                                # Distinguish corrupt images from images that simply cannot shrink.
                                await asyncio.to_thread(_maintenance_validate, data)
                                job["skipped"] += 1
                        else:
                            if not can_inplace:
                                await asyncio.to_thread(_maintenance_validate, data)
                                job["skipped"] += 1
                            else:
                                # Do not recreate an object that was deleted while it was being processed.
                                exists = await _maintenance_exists(client, url, settings, etag)
                                if not exists:
                                    job["skipped"] += 1
                                else:
                                    up = await client.post(
                                        url, content=inplace,
                                        headers={**_auth_headers(settings), "Content-Type": ctype, "x-upsert": "true"})
                                    if not (200 <= up.status_code < 300):
                                        raise StorageError(f"บันทึกรูปที่ย่อแล้วไม่สำเร็จ (รหัส {up.status_code})")
                                    job["processed"] += 1
                                    job["saved_bytes"] += len(data) - len(inplace)
                        del data, optimized, inplace
                    except _MaintenanceMissing:
                        job["skipped"] += 1
                    except Exception as exc:
                        job["failed"] += 1
                        log.warning("existing image optimization failed for %s: %s", path, type(exc).__name__)
                await asyncio.sleep(0.05)


def _maintenance_validate(data: bytes) -> None:
    from PIL import Image

    with _IMAGE_LOCK, BytesIO(data) as src:
        with Image.open(src, formats=["JPEG", "PNG", "WEBP"]) as im:
            if im.width * im.height > MAX_IMAGE_PIXELS:
                raise ValueError("image has too many pixels")
            if im.format not in ("JPEG", "MPO") and im.width * im.height > MAX_NON_JPEG_PIXELS:
                raise ValueError("image has too many pixels")
            if im.format in ("JPEG", "MPO"):
                im.draft(None, (128, 128))
            im.load()


async def _maintenance_exists(client: Any, url: str, settings: Any, etag: str) -> bool:
    """Check existence and, when available, whether the stored object changed."""
    async with client.stream("GET", url, headers={**_auth_headers(settings), "Range": "bytes=0-0"}) as resp:
        if resp.status_code == 404:
            return False
        if resp.status_code not in (200, 206):
            raise StorageError(f"ตรวจสอบรูปเดิมไม่สำเร็จ (รหัส {resp.status_code})")
        current = resp.headers.get("etag", "")
        if etag and current and etag != current:
            return False
        return True


def start_image_maintenance(settings: Any, *, apply: bool = False, on_done: Any = None) -> bool:
    """Start one background job. Returns False if another job is already running."""
    global _maintenance_task
    if _maintenance and _maintenance.get("state") == "running":
        return False
    if not settings.storage_upload_enabled:
        raise StorageError("ยังไม่ได้ตั้งค่า Supabase Storage")
    _check_base_url(settings.supabase_url.rstrip("/"))
    if apply and not _maintenance_can_apply():
        raise StorageError("กรุณาตรวจสอบรูปเดิมก่อน แล้วจึงยืนยันการย่อรูป")
    job: dict[str, Any] = {
        "id": secrets.token_hex(8), "state": "running", "dry_run": not apply,
        "scanned": 0, "processed": 0, "skipped": 0, "failed": 0,
        "saved_bytes": 0, "applicable": 0, "applicable_bytes": 0, "convertible": 0,
        "started_at": time.time(),
    }
    _maintenance.clear()
    _maintenance.update(job)

    async def runner() -> None:
        try:
            await run_image_maintenance(settings, _maintenance)
            _maintenance["state"] = "done"
        except asyncio.CancelledError:
            _maintenance["state"] = "cancelled"
            raise
        except Exception as exc:
            _maintenance["state"] = "failed"
            _maintenance["error"] = exc.message if isinstance(exc, StorageError) else "เกิดข้อผิดพลาด กรุณาลองใหม่"
            log.warning("image maintenance failed: %s", type(exc).__name__)
        finally:
            _maintenance["finished_at"] = time.time()
        if on_done is not None:
            try:
                await on_done(maintenance_summary())
            except Exception:
                log.warning("image maintenance notification failed")

    _maintenance_task = asyncio.create_task(runner())
    return True


async def stop_image_maintenance() -> None:
    global _maintenance_task
    task = _maintenance_task
    _maintenance_task = None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass


# ------------------------------------------------------------------ UO-57: E-signature & contract documents
def esign_signature_path(doc_id: str, role: str) -> str:
    """Object path inside bucket: esign/<doc_id>/sig-<role>-<ts>-<rand>.png"""
    did = _UNSAFE_RE.sub("-", (doc_id or "").strip()).strip("-._")[:40] or "doc"
    r = "internal" if role == "internal" else "customer"
    return f"esign/{did}/sig-{r}-{int(time.time())}-{secrets.token_hex(4)}.png"


def esign_document_path(doc_id: str, ext: str) -> str:
    """Object path inside bucket: esign/<doc_id>/contract-<ts>-<rand>.<ext>"""
    ext = ext.lower().lstrip(".")
    if ext not in ("pdf", "jpg", "png", "webp"):
        raise ValueError("unsupported extension")
    did = _UNSAFE_RE.sub("-", (doc_id or "").strip()).strip("-._")[:40] or "doc"
    return f"esign/{did}/contract-{int(time.time())}-{secrets.token_hex(4)}.{ext}"


async def upload_esign_signature(settings: Any, doc_id: str, role: str, data: bytes) -> tuple[str, str]:
    """Upload a signature PNG/image without lossy conversion. Returns (public_url, object_path)."""
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ลายเซ็นไม่ใช่รูปภาพ PNG/JPEG/WebP ที่ถูกต้อง")
    mime, _ext = detected
    path = esign_signature_path(doc_id, role)
    base = settings.supabase_url.rstrip("/")
    _check_base_url(base)
    enc_path = "/".join(quote(p, safe="") for p in path.split("/"))
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{enc_path}"
    headers = {**_auth_headers(settings), "Content-Type": mime, "x-upsert": "true"}
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, content=data, headers=headers)
    except httpx.TimeoutException as exc:
        raise StorageError("อัปโหลดลายเซ็นไม่สำเร็จ (หมดเวลาเชื่อมต่อ) กรุณาลองใหม่") from exc
    except httpx.HTTPError as exc:
        raise StorageError("เชื่อมต่อ Supabase Storage ไม่สำเร็จ กรุณาลองใหม่") from exc
    if not (200 <= resp.status_code < 300):
        log.warning("supabase storage esign sig upload failed: status=%s", resp.status_code)
        raise StorageError(f"อัปโหลดลายเซ็นไม่สำเร็จ (รหัส {resp.status_code})")
    return public_url_prefix(settings) + enc_path, path


async def upload_esign_document(
    settings: Any,
    doc_id: str,
    data: bytes,
    filename: str | None = None,
) -> tuple[str, str, str]:
    """Upload a PDF or image contract for e-signature. Returns (public_url, object_path, mime)."""
    if not data:
        raise StorageError("ไฟล์เอกสารว่างเปล่า")
    if data[:5] == b"%PDF-":
        mime, ext = "application/pdf", "pdf"
    else:
        detected = detect_image_type(data)
        if not detected:
            raise StorageError("รองรับเฉพาะไฟล์ PDF หรือรูปภาพ JPEG, PNG, WebP เท่านั้น")
        mime, ext = detected
    path = esign_document_path(doc_id, ext)
    base = settings.supabase_url.rstrip("/")
    _check_base_url(base)
    enc_path = "/".join(quote(p, safe="") for p in path.split("/"))
    url = f"{base}/storage/v1/object/{quote(_bucket(settings))}/{enc_path}"
    headers = {**_auth_headers(settings), "Content-Type": mime, "x-upsert": "true"}
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, content=data, headers=headers)
    except httpx.TimeoutException as exc:
        raise StorageError("อัปโหลดเอกสารไม่สำเร็จ (หมดเวลาเชื่อมต่อ) กรุณาลองใหม่") from exc
    except httpx.HTTPError as exc:
        raise StorageError("เชื่อมต่อ Supabase Storage ไม่สำเร็จ กรุณาลองใหม่") from exc
    if not (200 <= resp.status_code < 300):
        log.warning("supabase storage esign doc upload failed: status=%s", resp.status_code)
        raise StorageError(f"อัปโหลดเอกสารไม่สำเร็จ (รหัส {resp.status_code})")
    return public_url_prefix(settings) + enc_path, path, mime


# ------------------------------------------------------------------ UO-67: Private storage (chat archive & backups)
PRIVATE_UPLOAD_TIMEOUT_SECONDS = 120.0


def private_bucket(settings: Any) -> str:
    raw = (getattr(settings, "supabase_private_bucket", "") or "").strip().strip(chr(34) + chr(39) + " ").strip("/")
    # Never fall back to the public product bucket: archives/backups hold private data.
    return raw or "private-archive"


def make_thumbnail(data: bytes, max_side: int = 320, quality: int = 75) -> bytes:
    """Create a small JPEG thumbnail from raw image bytes using Pillow."""
    from PIL import Image, ImageOps
    if not data:
        raise StorageError("ไฟล์รูปภาพว่างเปล่า")
    with _IMAGE_LOCK:
        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                if im.mode in ("RGBA", "LA") or "transparency" in im.info:
                    rgba = im.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                else:
                    bg.paste(im.convert("RGB"))
                im = bg
            else:
                im = im.convert("RGB")
            im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=quality, optimize=True)
            return out.getvalue()


async def upload_private_object(
    settings: Any,
    path: str,
    data: bytes,
    content_type: str = "application/octet-stream",
    *,
    bucket: str | None = None,
) -> tuple[str, str]:
    """Upload bytes to Supabase Storage private path. Never returns a public URL."""
    if not data:
        raise StorageError("ไฟล์ว่างเปล่า")
    base = (getattr(settings, "supabase_url", "") or "").rstrip("/")
    _check_base_url(base)
    bkt = (bucket or private_bucket(settings)).strip("/")
    clean_path = "/".join(p for p in str(path).split("/") if p and p not in (".", ".."))
    enc_path = "/".join(quote(p, safe="") for p in clean_path.split("/"))
    url = f"{base}/storage/v1/object/{quote(bkt)}/{enc_path}"
    headers = {**_auth_headers(settings), "Content-Type": content_type or "application/octet-stream", "x-upsert": "true"}
    try:
        async with httpx.AsyncClient(timeout=PRIVATE_UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, content=data, headers=headers)
    except httpx.TimeoutException as exc:
        raise StorageError("อัปโหลดไฟล์ไม่สำเร็จ (หมดเวลาเชื่อมต่อ)") from exc
    except httpx.HTTPError as exc:
        raise StorageError("เชื่อมต่อ Supabase Storage ไม่สำเร็จ") from exc
    if not (200 <= resp.status_code < 300):
        log.warning("supabase private upload failed: status=%s path=%s", resp.status_code, clean_path)
        raise StorageError(f"อัปโหลดไฟล์ไม่สำเร็จ (รหัส {resp.status_code})")
    return bkt, clean_path


async def create_signed_url(
    settings: Any,
    path: str,
    *,
    expires_in: int = 120,
    bucket: str | None = None,
    download: str | None = None,
) -> str:
    """Create a short-lived signed URL for a private Supabase Storage object."""
    base = (getattr(settings, "supabase_url", "") or "").rstrip("/")
    _check_base_url(base)
    bkt = (bucket or private_bucket(settings)).strip("/")
    clean_path = "/".join(p for p in str(path).split("/") if p and p not in (".", ".."))
    enc_path = "/".join(quote(p, safe="") for p in clean_path.split("/"))
    url = f"{base}/storage/v1/object/sign/{quote(bkt)}/{enc_path}"
    payload: dict[str, Any] = {"expiresIn": max(30, min(int(expires_in), 3600))}
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, json=payload, headers=_auth_headers(settings))
    except httpx.HTTPError as exc:
        raise StorageError("สร้างลิงก์ดาวน์โหลดไม่สำเร็จ") from exc
    if not (200 <= resp.status_code < 300):
        raise StorageError(f"สร้างลิงก์ดาวน์โหลดไม่สำเร็จ (รหัส {resp.status_code})")
    body = resp.json() if resp.content else {}
    signed = str(body.get("signedURL") or body.get("signedUrl") or "").strip()
    if not signed:
        raise StorageError("ไม่ได้รับลิงก์ดาวน์โหลดจาก Storage")
    if signed.startswith("http://") or signed.startswith("https://"):
        full = signed
    elif signed.startswith("/storage/v1/"):
        full = base + signed
    else:
        full = base + "/storage/v1" + (signed if signed.startswith("/") else "/" + signed)
    if download:
        sep = "&" if "?" in full else "?"
        full += f"{sep}download={quote(download, safe='')}"
    return full


async def download_private_object(
    settings: Any,
    path: str,
    *,
    bucket: str | None = None,
) -> tuple[bytes, str]:
    """Download bytes from a private Supabase Storage object using service-role auth."""
    base = (getattr(settings, "supabase_url", "") or "").rstrip("/")
    _check_base_url(base)
    bkt = (bucket or private_bucket(settings)).strip("/")
    clean_path = "/".join(p for p in str(path).split("/") if p and p not in (".", ".."))
    enc_path = "/".join(quote(p, safe="") for p in clean_path.split("/"))
    url = f"{base}/storage/v1/object/authenticated/{quote(bkt)}/{enc_path}"
    try:
        async with httpx.AsyncClient(timeout=PRIVATE_UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.get(url, headers=_auth_headers(settings))
    except httpx.HTTPError as exc:
        raise StorageError("ดาวน์โหลดไฟล์จาก Storage ไม่สำเร็จ") from exc
    if resp.status_code == 404:
        raise StorageError("ไม่พบไฟล์ใน Storage")
    if not (200 <= resp.status_code < 300):
        raise StorageError(f"ดาวน์โหลดไฟล์ไม่สำเร็จ (รหัส {resp.status_code})")
    return resp.content, resp.headers.get("content-type", "application/octet-stream")


async def delete_private_object(
    settings: Any,
    path: str | None,
    *,
    bucket: str | None = None,
) -> bool:
    """Delete a private object from Supabase Storage. Returns True if deleted or already absent."""
    if not path:
        return True
    base = (getattr(settings, "supabase_url", "") or "").rstrip("/")
    if not base.startswith("https://") or not getattr(settings, "supabase_service_role_key", ""):
        return False
    bkt = (bucket or private_bucket(settings)).strip("/")
    clean_path = "/".join(p for p in str(path).split("/") if p and p not in (".", ".."))
    enc_path = "/".join(quote(p, safe="") for p in clean_path.split("/"))
    url = f"{base}/storage/v1/object/{quote(bkt)}/{enc_path}"
    try:
        async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT_SECONDS) as client:
            resp = await client.delete(url, headers=_auth_headers(settings))
        return resp.status_code in (200, 204, 404)
    except Exception:
        log.warning("supabase private delete failed: path=%s", clean_path, exc_info=True)
        return False
