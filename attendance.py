"""Field-sales time attendance & GPS check-in (Bangkok/Metro vs Upcountry).

Storage (zero manual SQL migration): immutable rows in chatbot_logs
  * att_checkin     one row per check-in (JSON in raw_query)
  * att_void        admin void event with reason (JSON in raw_query); original row stays immutable
  * att_token_used  single-use check-in token jti replay guard
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app import db

log = logging.getLogger("stockbot.attendance")

BKK_TZ = timezone(timedelta(hours=7))

CHECKIN_EVENT = "att_checkin"
VOID_EVENT = "att_void"
TOKEN_USED_EVENT = "att_token_used"

MAX_ACCURACY_M = 200.0
MIN_PHOTOS = 1
MAX_PHOTOS = 3
MAX_PHOTO_BYTES = 6 * 1024 * 1024  # 6 MB per photo after client compression
TOKEN_TTL_SECONDS = 900  # 15 minutes
CLOCK_SKEW_WARN_SECONDS = 300  # 5 minutes
MAX_SPEED_KMH = 180.0
JUMP_MIN_KM = 2.0

CHECKIN_TYPES: dict[str, str] = {
    "clock_in": "เข้างาน",
    "visit": "เช็คอินลูกค้า/หน้างาน",
    "clock_out": "ออกงาน",
}

AREA_LABELS: dict[str, str] = {
    "bkk_metro": "กรุงเทพฯ/ปริมณฑล",
    "upcountry": "ต่างจังหวัด",
}

FLAG_LABELS: dict[str, str] = {
    "impossible_jump": "พิกัดกระโดดเร็วผิดปกติ",
    "repeated_exact_coords": "พิกัดซ้ำเป๊ะผิดปกติ",
    "clock_skew": "เวลามือถือไม่ตรงกับเซิร์ฟเวอร์",
    "outside_thailand": "พิกัดอยู่นอกประเทศไทย",
}

# Bangkok + 5 vicinity provinces (ปริมณฑล)
BKK_METRO_PROVINCES = {
    "กรุงเทพมหานคร", "กรุงเทพ", "กทม", "bangkok", "krung thep maha nakhon",
    "นนทบุรี", "nonthaburi",
    "ปทุมธานี", "pathum thani",
    "สมุทรปราการ", "samut prakan",
    "สมุทรสาคร", "samut sakhon",
    "นครปฐม", "nakhon pathom",
}

# Polygon approximating Bangkok + 5 vicinity provinces (lat, lng) for offline / no-API fallback
_BKK_METRO_POLYGON: tuple[tuple[float, float], ...] = (
    (13.48, 100.02),
    (13.48, 100.88),
    (13.68, 100.96),
    (14.18, 100.92),
    (14.22, 100.55),
    (14.15, 100.10),
    (13.95, 99.90),
    (13.68, 99.92),
)


class AttendanceError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def now_bkk() -> datetime:
    return datetime.now(BKK_TZ)


def format_thai_dt(iso_str: str | None) -> str:
    if not iso_str:
        return "-"
    try:
        dt = datetime.fromisoformat(str(iso_str)).astimezone(BKK_TZ)
        months = ("", "ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.",
                  "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.")
        be = (dt.year + 543) % 100
        return f"{dt.day} {months[dt.month]} {be:02d} {dt.strftime('%H:%M')} น."
    except Exception:
        return str(iso_str)[:16]


def format_hhmm(iso_str: str | None) -> str:
    if not iso_str:
        return "-"
    try:
        dt = datetime.fromisoformat(str(iso_str)).astimezone(BKK_TZ)
        return dt.strftime("%H:%M")
    except Exception:
        return "-"


def format_hours(hours: float | None) -> str:
    if hours is None or hours < 0:
        return "-"
    total_mins = int(round(hours * 60))
    h, m = divmod(total_mins, 60)
    if h == 0:
        return f"{m} นาที"
    if m == 0:
        return f"{h} ชม."
    return f"{h} ชม. {m} นาที"


# ------------------------------------------------------------------ geo helpers
def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def is_in_bkk_metro_polygon(lat: float, lng: float) -> bool:
    """Ray-casting point-in-polygon check for Bangkok + 5 vicinity provinces."""
    inside = False
    poly = _BKK_METRO_POLYGON
    n = len(poly)
    j = n - 1
    for i in range(n):
        yi, xi = poly[i]
        yj, xj = poly[j]
        if ((yi > lat) != (yj > lat)) and (lng < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def is_in_thailand(lat: float, lng: float) -> bool:
    return 5.5 <= lat <= 20.6 and 97.3 <= lng <= 105.7


def classify_province(province: str | None, lat: float, lng: float) -> tuple[str, str]:
    """Return (area_code, province_display)."""
    prov = (province or "").strip()
    if prov:
        low = prov.lower().replace("จังหวัด", "").replace("changwat ", "").replace(" province", "").strip()
        if any(k in low for k in BKK_METRO_PROVINCES):
            return "bkk_metro", prov
        return "upcountry", prov
    if is_in_bkk_metro_polygon(lat, lng):
        return "bkk_metro", "กรุงเทพฯ/ปริมณฑล (จากพิกัด GPS)"
    return "upcountry", "ต่างจังหวัด (จากพิกัด GPS)"


async def reverse_geocode_and_area(lat: float, lng: float) -> dict[str, str]:
    """Determine province, readable address, and work area (bkk_metro vs upcountry).

    Tries Nominatim (OpenStreetMap) with a short timeout; falls back cleanly to polygon
    classification if disabled, offline, or slow. Never raises.
    """
    province = ""
    address = ""
    source = "polygon"
    disable_net = os.environ.get("ATTENDANCE_DISABLE_GEOCODE", "").strip().lower() in ("1", "true", "yes")
    if not disable_net:
        url = "https://nominatim.openstreetmap.org/reverse"
        params = {"format": "jsonv2", "lat": f"{lat:.6f}", "lon": f"{lng:.6f}", "accept-language": "th", "zoom": "16"}
        headers = {"User-Agent": "LineStockBot-Attendance/1.0 (contact: admin@stockbot.local)"}
        try:
            async with httpx.AsyncClient(timeout=3.5) as client:
                resp = await client.get(url, params=params, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                addr = data.get("address") or {}
                province = str(
                    addr.get("province") or addr.get("state") or addr.get("city") or addr.get("county") or ""
                ).strip()
                parts = [
                    addr.get("road"),
                    addr.get("suburb") or addr.get("quarter") or addr.get("village") or addr.get("town"),
                    addr.get("city_district") or addr.get("district") or addr.get("county"),
                    province,
                    addr.get("postcode"),
                ]
                address = " ".join(str(p).strip() for p in parts if p and str(p).strip())
                if not address:
                    address = str(data.get("display_name") or "").strip()[:240]
                if province or address:
                    source = "nominatim"
        except Exception as exc:
            log.debug("nominatim reverse geocode fallback: %s", exc)

    area, prov_display = classify_province(province, lat, lng)
    if not address:
        address = f"{prov_display} ({lat:.5f}, {lng:.5f})"
    return {
        "area": area,
        "area_label": AREA_LABELS[area],
        "province": prov_display,
        "address": address[:280],
        "geocode_source": source,
    }


def google_maps_url(lat: float, lng: float) -> str:
    return f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}"


# ------------------------------------------------------------------ signed single-use token
def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _sign(secret: str, payload_b64: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"att:{payload_b64}".encode("utf-8"), hashlib.sha256).digest()
    return _b64e(mac[:20])


def create_checkin_token(secret: str, user_id: int, now: int | None = None) -> tuple[str, int]:
    """Create a short-lived signed single-use token bound to user_id."""
    ts = int(time.time()) if now is None else int(now)
    exp = ts + TOKEN_TTL_SECONDS
    payload = {"u": int(user_id), "jti": secrets.token_hex(12), "iat": ts, "exp": exp}
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    p_b64 = _b64e(raw)
    sig = _sign(secret, p_b64)
    return f"{p_b64}.{sig}", exp


def verify_checkin_token(secret: str, token: str, expected_user_id: int, now: int | None = None) -> dict[str, Any]:
    """Verify signature, user binding, and expiry. Raises AttendanceError on failure."""
    if not token or "." not in token or len(token) > 512:
        raise AttendanceError("โทเคนเช็คอินไม่ถูกต้อง กรุณารีเฟรชหน้าแล้วลองใหม่", 400)
    parts = token.split(".", 1)
    p_b64, sig = parts[0], parts[1]
    expected_sig = _sign(secret, p_b64)
    if not hmac.compare_digest(sig, expected_sig):
        raise AttendanceError("โทเคนเช็คอินไม่ถูกต้อง กรุณารีเฟรชหน้าแล้วลองใหม่", 400)
    try:
        payload = json.loads(_b64d(p_b64).decode("utf-8"))
    except Exception as exc:
        raise AttendanceError("โทเคนเช็คอินเสียหาย กรุณารีเฟรชหน้าแล้วลองใหม่", 400) from exc
    if not isinstance(payload, dict) or int(payload.get("u", -1)) != int(expected_user_id):
        raise AttendanceError("โทเคนเช็คอินไม่ตรงกับผู้ใช้ปัจจุบัน กรุณารีเฟรชหน้า", 403)
    ts = int(time.time()) if now is None else int(now)
    if int(payload.get("exp", 0)) < ts:
        raise AttendanceError("หน้าเช็คอินหมดอายุแล้ว (เกิน 15 นาที) กรุณารีเฟรชหน้าแล้วจับพิกัดใหม่", 400)
    jti = str(payload.get("jti") or "")
    if not jti or len(jti) < 8:
        raise AttendanceError("โทเคนเช็คอินไม่สมบูรณ์", 400)
    return payload


async def _claim_token_jti(jti: str, user_id: int, line_user_id: str | None) -> bool:
    """Atomically claim a single-use token jti in DB. Returns True if newly claimed, False if already used."""
    pool = db._get_pool()
    async with pool.connection() as conn:
        async with conn.transaction():
            # Advisory lock on hash of jti prevents concurrent race conditions
            lock_key = int.from_bytes(hashlib.sha256(jti.encode("utf-8")).digest()[:8], "big", signed=True)
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
            cur = await conn.execute(
                "SELECT id FROM chatbot_logs WHERE response_type = %s AND raw_query = %s LIMIT 1",
                (TOKEN_USED_EVENT, jti),
            )
            if await cur.fetchone() is not None:
                return False
            await conn.execute(
                "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
                (int(user_id), line_user_id, jti, TOKEN_USED_EVENT),
            )
            return True


# ------------------------------------------------------------------ photo decoding
def decode_photo_data_url(item: str) -> bytes:
    """Decode base64 data URL or raw base64 string into image bytes."""
    s = (item or "").strip()
    if not s:
        raise AttendanceError("พบรูปภาพว่าง กรุณาถ่ายรูปใหม่", 400)
    if s.startswith("data:"):
        comma = s.find(",")
        if comma < 0:
            raise AttendanceError("รูปแบบข้อมูลรูปภาพไม่ถูกต้อง", 400)
        s = s[comma + 1:]
    try:
        raw = base64.b64decode(s, validate=True)
    except Exception as exc:
        raise AttendanceError("ไม่สามารถอ่านไฟล์รูปภาพได้ กรุณาถ่ายรูปใหม่", 400) from exc
    if not raw or len(raw) > MAX_PHOTO_BYTES:
        raise AttendanceError("ไฟล์รูปภาพใหญ่เกิน 6 MB กรุณาลองถ่ายใหม่", 400)
    return raw


# ------------------------------------------------------------------ suspicious flags
def detect_flags(
    *,
    lat: float,
    lng: float,
    server_dt: datetime,
    client_ts: str | None,
    recent_user_records: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Detect suspicious anomalies for admin review."""
    flags: list[str] = []
    details: list[str] = []

    if not is_in_thailand(lat, lng):
        flags.append("outside_thailand")
        details.append(f"พิกัด ({lat:.5f}, {lng:.5f}) อยู่นอกกรอบประเทศไทย")

    if client_ts:
        try:
            cdt = datetime.fromisoformat(str(client_ts).replace("Z", "+00:00"))
            if cdt.tzinfo is None:
                cdt = cdt.replace(tzinfo=BKK_TZ)
            skew = abs((server_dt - cdt.astimezone(BKK_TZ)).total_seconds())
            if skew > CLOCK_SKEW_WARN_SECONDS:
                flags.append("clock_skew")
                details.append(f"เวลามือถือต่างจากเซิร์ฟเวอร์ {int(skew // 60)} นาที")
        except Exception:
            pass

    # Compare against non-voided recent records of the same user
    active_recent = [r for r in recent_user_records if not r.get("voided")]
    if active_recent:
        # Check repeated exact coordinates within 7 days (6 decimal places ~ 0.11 m)
        lat_key, lng_key = round(lat, 6), round(lng, 6)
        cutoff_7d = server_dt - timedelta(days=7)
        for prev in active_recent:
            try:
                pdt = datetime.fromisoformat(str(prev["server_ts"])).astimezone(BKK_TZ)
            except Exception:
                continue
            if pdt < cutoff_7d:
                continue
            if round(float(prev["lat"]), 6) == lat_key and round(float(prev["lng"]), 6) == lng_key:
                flags.append("repeated_exact_coords")
                details.append(
                    f"พิกัดซ้ำเป๊ะถึงทศนิยม 6 ตำแหน่งกับรายการ {prev.get('att_id')} ({format_thai_dt(prev.get('server_ts'))})"
                )
                break

        # Check impossible travel speed vs most recent check-in within 24 hours
        latest = active_recent[-1]
        try:
            ldt = datetime.fromisoformat(str(latest["server_ts"])).astimezone(BKK_TZ)
            elapsed_h = (server_dt - ldt).total_seconds() / 3600.0
            if 0 < elapsed_h <= 24.0:
                dist_km = haversine_km(float(latest["lat"]), float(latest["lng"]), lat, lng)
                speed = dist_km / max(elapsed_h, 1.0 / 3600.0)
                if (dist_km >= JUMP_MIN_KM and speed > MAX_SPEED_KMH) or (dist_km >= 50.0 and elapsed_h < (10.0 / 60.0)):
                    flags.append("impossible_jump")
                    mins = max(1, int(round(elapsed_h * 60)))
                    details.append(
                        f"ห่างจากจุดก่อนหน้า {dist_km:.1f} กม. ภายใน {mins} นาที (ความเร็ว ~{speed:.0f} กม./ชม.)"
                    )
        except Exception:
            pass

    return flags, details


# ------------------------------------------------------------------ storage / queries
def _new_att_id(dt: datetime) -> str:
    return f"ATT-{dt.strftime('%y%m%d')}-{secrets.token_hex(3).upper()}"


async def _load_all_raw() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load all attendance check-ins and void events from chatbot_logs."""
    rows = await db.fetch_all(
        "SELECT id, user_id, line_user_id, raw_query, response_type, created_at "
        "FROM chatbot_logs WHERE response_type IN (%s, %s) ORDER BY id ASC",
        (CHECKIN_EVENT, VOID_EVENT),
    )
    checkins: list[dict[str, Any]] = []
    voids: dict[str, dict[str, Any]] = {}
    for r in rows:
        try:
            data = json.loads(r["raw_query"] or "{}")
            if not isinstance(data, dict):
                continue
        except Exception:
            continue
        if r["response_type"] == VOID_EVENT:
            aid = str(data.get("att_id") or "")
            if aid:
                voids[aid] = data
        else:
            data["log_id"] = int(r["id"])
            checkins.append(data)
    for rec in checkins:
        aid = str(rec.get("att_id") or "")
        if aid in voids:
            rec["voided"] = True
            rec["void_info"] = voids[aid]
        else:
            rec["voided"] = False
            rec["void_info"] = None
    return checkins, voids


async def list_checkins(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    user_id: int | None = None,
    username: str | None = None,
    area: str | None = None,
    checkin_type: str | None = None,
    flagged_only: bool = False,
    include_voided: bool = False,
    limit: int = 500,
) -> list[dict[str, Any]]:
    checkins, _ = await _load_all_raw()
    out: list[dict[str, Any]] = []
    uname_low = (username or "").strip().lower()
    for rec in checkins:
        if not include_voided and rec.get("voided"):
            continue
        d = str(rec.get("date_bkk") or "")
        if date_from and d < date_from:
            continue
        if date_to and d > date_to:
            continue
        if user_id is not None and int(rec.get("user_id") or 0) != int(user_id):
            continue
        if uname_low and str(rec.get("username") or "").lower() != uname_low:
            continue
        if area and area in AREA_LABELS and rec.get("area") != area:
            continue
        if checkin_type and checkin_type in CHECKIN_TYPES and rec.get("checkin_type") != checkin_type:
            continue
        if flagged_only and not (rec.get("flags") or []):
            continue
        out.append(rec)
    out.sort(key=lambda r: str(r.get("server_ts") or ""), reverse=True)
    return out[:max(1, min(limit, 2000))]


async def record_checkin(
    *,
    user: dict[str, Any],
    settings: Any,
    token: str,
    checkin_type: str,
    lat: float,
    lng: float,
    accuracy_m: float,
    photos_b64: list[str],
    client_ts: str | None = None,
    customer_name: str | None = None,
    note: str | None = None,
    ip: str | None = None,
    ua: str | None = None,
    upload_fn: Any = None,
) -> dict[str, Any]:
    """Validate everything, upload 1-3 photos, reverse geocode, detect flags, and save immutable record."""
    if checkin_type not in CHECKIN_TYPES:
        raise AttendanceError("ประเภทการเช็คอินไม่ถูกต้อง (เลือก เข้างาน / เช็คอินลูกค้า / ออกงาน)", 400)

    # Validate coordinates
    try:
        lat_f = float(lat)
        lng_f = float(lng)
        acc_f = float(accuracy_m)
    except (TypeError, ValueError) as exc:
        raise AttendanceError("พิกัด GPS ไม่ถูกต้อง กรุณาเปิด GPS แล้วลองใหม่", 400) from exc

    if not (math.isfinite(lat_f) and math.isfinite(lng_f) and math.isfinite(acc_f)):
        raise AttendanceError("พิกัด GPS ไม่ถูกต้อง กรุณาเปิด GPS แล้วลองใหม่", 400)
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0) or (abs(lat_f) < 1e-6 and abs(lng_f) < 1e-6):
        raise AttendanceError("ไม่สามารถอ่านพิกัด GPS จริงได้ กรุณาเปิดบริการตำแหน่ง (Location)", 400)
    if acc_f <= 0 or acc_f > MAX_ACCURACY_M:
        raise AttendanceError(
            f"สัญญาณ GPS ไม่แม่นยำพอ (คลาดเคลื่อน {acc_f:.0f} ม. เกินเกณฑ์ {int(MAX_ACCURACY_M)} ม.) "
            "กรุณาเปิด GPS แบบแม่นยำสูง (High Accuracy) และออกไปยังที่โล่งแล้วลองใหม่",
            400,
        )

    # Validate photos count & decode
    if not isinstance(photos_b64, list) or len(photos_b64) < MIN_PHOTOS:
        raise AttendanceError(f"กรุณาถ่ายรูปแนบอย่างน้อย {MIN_PHOTOS} รูป (สูงสุด {MAX_PHOTOS} รูป)", 400)
    if len(photos_b64) > MAX_PHOTOS:
        raise AttendanceError(f"แนบรูปได้สูงสุด {MAX_PHOTOS} รูปต่อการเช็คอิน", 400)
    photo_bytes_list = [decode_photo_data_url(p) for p in photos_b64]

    # Verify token signature & expiry first (before claiming)
    payload = verify_checkin_token(settings.action_signing_secret, token, int(user["id"]))
    jti = str(payload["jti"])

    # Claim single-use token atomically
    claimed = await _claim_token_jti(jti, int(user["id"]), user.get("line_user_id"))
    if not claimed:
        raise AttendanceError("โทเคนเช็คอินนี้ถูกใช้งานแล้ว ไม่สามารถส่งซ้ำได้ กรุณารีเฟรชหน้าเพื่อเช็คอินใหม่", 409)

    server_dt = now_bkk()
    att_id = _new_att_id(server_dt)

    # Upload photos to Supabase Storage under attendance/YYYY/MM/
    from app import storage as _storage

    uploader = upload_fn or _storage.upload_attendance_image
    uploaded_photos: list[dict[str, Any]] = []
    for raw_bytes in photo_bytes_list:
        try:
            url, path = await uploader(settings, int(user["id"]), raw_bytes, dt=server_dt)
        except TypeError:
            url, path = await uploader(settings, int(user["id"]), raw_bytes)
        uploaded_photos.append({
            "url": url,
            "path": path,
            "ts": server_dt.isoformat(timespec="seconds"),
            "lat": round(lat_f, 6),
            "lng": round(lng_f, 6),
        })

    # Reverse geocode & classify Bangkok/Metro vs Upcountry
    geo = await reverse_geocode_and_area(lat_f, lng_f)

    # Load user's recent check-ins for suspicious flag checks
    all_user = await list_checkins(user_id=int(user["id"]), include_voided=False, limit=100)
    all_user.sort(key=lambda r: str(r.get("server_ts") or ""))
    flags, flag_details = detect_flags(
        lat=lat_f,
        lng=lng_f,
        server_dt=server_dt,
        client_ts=client_ts,
        recent_user_records=all_user,
    )

    rec: dict[str, Any] = {
        "att_id": att_id,
        "user_id": int(user["id"]),
        "username": str(user.get("username") or ""),
        "full_name": str(user.get("full_name") or user.get("username") or ""),
        "role": str(user.get("role") or ""),
        "checkin_type": checkin_type,
        "checkin_type_label": CHECKIN_TYPES[checkin_type],
        "area": geo["area"],
        "area_label": geo["area_label"],
        "province": geo["province"],
        "address": geo["address"],
        "geocode_source": geo["geocode_source"],
        "lat": round(lat_f, 6),
        "lng": round(lng_f, 6),
        "accuracy_m": round(acc_f, 1),
        "maps_url": google_maps_url(lat_f, lng_f),
        "client_ts": (client_ts or "")[:40] or None,
        "server_ts": server_dt.isoformat(timespec="seconds"),
        "date_bkk": server_dt.date().isoformat(),
        "customer_name": (customer_name or "").strip()[:120] or None,
        "note": (note or "").strip()[:300] or None,
        "photos": uploaded_photos,
        "flags": flags,
        "flag_details": flag_details,
        "token_jti": jti,
        "ip": (ip or "")[:64] or None,
        "ua": (ua or "")[:180] or None,
        "voided": False,
        "void_info": None,
    }

    row = await db.fetch_one(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, %s, %s) RETURNING id",
        (int(user["id"]), user.get("line_user_id"), json.dumps(rec, ensure_ascii=False), CHECKIN_EVENT),
    )
    if row:
        rec["log_id"] = int(row["id"])
    return rec


async def void_checkin(att_id: str, admin_user: dict[str, Any], reason: str) -> dict[str, Any]:
    """Admin-only voiding of an attendance record (original record stays immutable)."""
    clean_reason = (reason or "").strip()[:300]
    if not clean_reason:
        raise AttendanceError("กรุณาระบุเหตุผลในการยกเลิกรายการ", 400)
    checkins, voids = await _load_all_raw()
    target = next((r for r in checkins if r.get("att_id") == att_id), None)
    if target is None:
        raise AttendanceError("ไม่พบรายการลงเวลาที่ระบุ", 404)
    if att_id in voids:
        raise AttendanceError("รายการนี้ถูกยกเลิกไปแล้ว", 409)
    info = {
        "att_id": att_id,
        "voided_by": int(admin_user["id"]),
        "voided_by_name": str(admin_user.get("full_name") or admin_user.get("username") or "admin"),
        "reason": clean_reason,
        "voided_at": now_bkk().isoformat(timespec="seconds"),
    }
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (int(admin_user["id"]), admin_user.get("line_user_id"), json.dumps(info, ensure_ascii=False), VOID_EVENT),
    )
    target["voided"] = True
    target["void_info"] = info
    return target


def build_daily_summary(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate non-voided check-ins per (user_id, date_bkk): first_in, last_out, hours_worked, visits, areas, flags."""
    groups: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for r in records:
        if r.get("voided"):
            continue
        key = (int(r.get("user_id") or 0), str(r.get("date_bkk") or ""))
        groups.setdefault(key, []).append(r)

    summary: list[dict[str, Any]] = []
    for (uid, day), items in groups.items():
        items.sort(key=lambda x: str(x.get("server_ts") or ""))
        ins = [x for x in items if x.get("checkin_type") == "clock_in"]
        outs = [x for x in items if x.get("checkin_type") == "clock_out"]
        visits = [x for x in items if x.get("checkin_type") == "visit"]
        first_in = ins[0] if ins else items[0]
        last_out = outs[-1] if outs else None

        hours_worked: float | None = None
        if first_in and last_out:
            try:
                t1 = datetime.fromisoformat(str(first_in["server_ts"])).astimezone(BKK_TZ)
                t2 = datetime.fromisoformat(str(last_out["server_ts"])).astimezone(BKK_TZ)
                diff_h = (t2 - t1).total_seconds() / 3600.0
                if diff_h >= 0:
                    hours_worked = round(diff_h, 2)
            except Exception:
                hours_worked = None

        areas_seen = sorted({str(x.get("area_label") or "") for x in items if x.get("area_label")})
        provinces_seen = sorted({str(x.get("province") or "") for x in items if x.get("province")})
        flag_count = sum(len(x.get("flags") or []) for x in items)
        sample = items[0]
        summary.append({
            "user_id": uid,
            "username": sample.get("username") or "",
            "full_name": sample.get("full_name") or sample.get("username") or "",
            "date_bkk": day,
            "first_in_ts": first_in.get("server_ts") if first_in else None,
            "first_in_hhmm": format_hhmm(first_in.get("server_ts")) if first_in else "-",
            "last_out_ts": last_out.get("server_ts") if last_out else None,
            "last_out_hhmm": format_hhmm(last_out.get("server_ts")) if last_out else "-",
            "hours_worked": hours_worked,
            "hours_label": format_hours(hours_worked),
            "total_checkins": len(items),
            "visit_count": len(visits),
            "areas": areas_seen,
            "area_summary": " / ".join(areas_seen) or "-",
            "provinces": provinces_seen,
            "flag_count": flag_count,
        })
    summary.sort(key=lambda s: (s["date_bkk"], s["full_name"]), reverse=True)
    return summary


async def list_admin_line_ids(exclude_user_id: int | None = None) -> list[str]:
    rows = await db.fetch_all(
        "SELECT id, line_user_id FROM users WHERE role = 'admin' AND is_active = TRUE AND line_user_id IS NOT NULL"
    )
    out: list[str] = []
    for r in rows:
        if exclude_user_id is not None and int(r["id"]) == int(exclude_user_id):
            continue
        lid = str(r.get("line_user_id") or "").strip()
        if lid:
            out.append(lid)
    return out


def export_headers_and_rows(records: list[dict[str, Any]]) -> tuple[list[str], list[list[Any]]]:
    headers = [
        "รหัสรายการ", "วันที่", "เวลา (เซิร์ฟเวอร์)", "ชื่อผู้ใช้", "ชื่อ-นามสกุล",
        "ประเภท", "พื้นที่ทำงาน", "จังหวัด", "ที่อยู่โดยประมาณ",
        "ละติจูด", "ลองจิจูด", "ความแม่นยำ (ม.)", "ลิงก์ Google Maps",
        "ลูกค้า/สถานที่", "หมายเหตุ", "จำนวนรูป", "ลิงก์รูปแรก",
        "ธงตรวจสอบ", "สถานะ", "เหตุผลยกเลิก",
    ]
    rows: list[list[Any]] = []
    for r in records:
        photos = r.get("photos") or []
        flags = [FLAG_LABELS.get(f, f) for f in (r.get("flags") or [])]
        vinfo = r.get("void_info") or {}
        rows.append([
            r.get("att_id") or "",
            r.get("date_bkk") or "",
            format_thai_dt(r.get("server_ts")),
            r.get("username") or "",
            r.get("full_name") or "",
            r.get("checkin_type_label") or CHECKIN_TYPES.get(str(r.get("checkin_type")), ""),
            r.get("area_label") or "",
            r.get("province") or "",
            r.get("address") or "",
            r.get("lat") if r.get("lat") is not None else "",
            r.get("lng") if r.get("lng") is not None else "",
            r.get("accuracy_m") if r.get("accuracy_m") is not None else "",
            r.get("maps_url") or "",
            r.get("customer_name") or "",
            r.get("note") or "",
            len(photos),
            photos[0]["url"] if photos else "",
            ", ".join(flags),
            "ยกเลิกแล้ว" if r.get("voided") else "ปกติ",
            vinfo.get("reason") or "",
        ])
    return headers, rows
