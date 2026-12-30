"""Supabase Storage helpers for product photos (httpx only, no extra dependencies).

The service role key is used ONLY server-side and is never returned to the browser.
"""
from __future__ import annotations

import logging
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


async def upload_product_image(settings: Any, sku: str, data: bytes) -> str:
    """Upload image bytes to Supabase Storage and return the public https URL."""
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    mime, ext = detected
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
    """Object path inside the bucket: logistics/<shipment_id>/<packing|pod>/<name>.<ext>"""
    ext = ext.lower().lstrip(".")
    if ext not in ("jpg", "png", "webp"):
        raise ValueError("unsupported extension")
    if kind not in ("packing", "pod"):
        raise ValueError("unsupported kind")
    sid = _UNSAFE_RE.sub("-", (shipment_id or "").strip()).strip("-._")[:40] or "shipment"
    return f"logistics/{sid}/{kind}/{kind}-{int(time.time())}-{secrets.token_hex(4)}.{ext}"


async def upload_logistics_image(settings: Any, shipment_id: str, kind: str, data: bytes) -> tuple[str, str]:
    """Upload a packing / POD photo. Returns (public_url, object_path)."""
    detected = detect_image_type(data)
    if not detected:
        raise StorageError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    mime, ext = detected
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
    mime, ext = detected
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
    mime, ext = detected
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
    mime, ext = detected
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
    mime, ext = detected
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
    return public_url_prefix(settings) + enc_path, path
