"""Sales Trip Plans (UO-43), Daily 09:24 Sales-Motivation LINE Push (UO-44), and Promotions.

All persistent data is stored in chatbot_logs (no SQL migrations required):
  * trip_plan_event     append-only per plan_id (latest row wins)
  * promo_event         append-only per promo_id (latest row wins)
  * promo_push_log      audit & quota log of manual promo blasts
  * sales_push_cfg      admin settings for daily 09:24 push (latest row wins)
  * sales_push_day_lock exact raw_query = 'YYYY-MM-DD' unique day lock under pg_advisory_xact_lock
  * sales_push_log      history & quota log of daily / test pushes
"""
from __future__ import annotations

import calendar
import json
import logging
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app import attendance, db, permissions

log = logging.getLogger("stockbot.sales_suite")

BKK_TZ = timezone(timedelta(hours=7))

TRIP_PLAN_EVENT = "trip_plan_event"
PROMO_EVENT = "promo_event"
PROMO_PUSH_LOG = "promo_push_log"
SALES_PUSH_CFG_EVENT = "sales_push_cfg"
SALES_PUSH_LOCK_EVENT = "sales_push_day_lock"
SALES_PUSH_LOG_EVENT = "sales_push_log"

LINE_FREE_PUSH_LIMIT = 300

DEFAULT_QUOTES: list[str] = [
    "วันนี้คือโอกาสใหม่ ทุกการเข้าพบลูกค้าคือก้าวเข้าใกล้เป้ายอดขายมากขึ้น ลุยกันเต็มที่ครับ!",
    "ลูกค้าไม่ได้ซื้อแค่กระเบื้อง แต่ซื้อความมั่นใจจากเรา — วันนี้สร้างความประทับใจให้ทุกดีลนะครับ!",
    "ยอดขายที่ดีเริ่มจากการติดตามลูกค้าอย่างสม่ำเสมอ วันนี้โทรหาลูกค้าเก่าสัก 3 ราย รับรองมีลุ้น!",
    "ความสำเร็จไม่มีทางลัด มีแต่ความสม่ำเสมอ — ทุกใบเสนอราคาที่ส่งวันนี้คือโอกาสปิดการขาย!",
    "โฟกัสที่การช่วยลูกค้าแก้ปัญหาเรื่องสินค้า แล้วเป้ายอดขายจะตามมาเองครับ สู้ๆ!",
    "อย่ารอให้ลูกค้าทักมา เป็นฝ่ายทักไปเสนอสินค้าโปรโมชั่นก่อน ชนะไปกว่าครึ่งแล้ว!",
    "หนึ่งวันมีค่า วางแผนเส้นทางดี เก็บงานครบทุกจุด วันนี้ปิดยอดสวยๆ แน่นอนครับ!",
    "พลังบวกส่งถึงลูกค้าได้เสมอ ยิ้มแย้ม มั่นใจ และพร้อมปิดการขายในทุกนัดหมายวันนี้!",
    "ทุกคำปฏิเสธพาเราเข้าใกล้คำว่า 'ตกลงสั่งซื้อ' มากขึ้นอีกหนึ่งก้าว อย่าหยุดเดินครับ!",
    "วันนี้ทบทวนลูกค้าที่เคยขอใบเสนอราคาไว้ ลองติดตามผลอีกครั้ง อาจปิดบิลได้ทันที!",
    "ทีมที่แข็งแกร่งเริ่มจากความตั้งใจของทุกคน วันนี้ช่วยกันดันยอด บจก. เฮ้าส์ เซรามิก ให้ทะลุเป้า!",
    "เริ่มต้นวันใหม่ด้วยเป้าหมายที่ชัดเจน วางแผนให้ชัด ลุยให้สุด แล้วมาฉลองยอดขายด้วยกันครับ!",
]

DAY_LABELS_TH = ["จ.", "อ.", "พ.", "พฤ.", "ศ.", "ส.", "อา."]


class SalesSuiteError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def now_bkk() -> datetime:
    return datetime.now(BKK_TZ)


def today_bkk_str(now_dt: datetime | None = None) -> str:
    return (now_dt or now_bkk()).astimezone(BKK_TZ).date().isoformat()


def _clean(val: Any, max_len: int = 200) -> str:
    return " ".join(str(val or "").split())[:max_len]


def _validate_date(val: Any, label: str = "วันที่") -> str:
    s = str(val or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise SalesSuiteError(f"{label}ต้องอยู่ในรูปแบบ YYYY-MM-DD")
    try:
        date.fromisoformat(s)
    except ValueError:
        raise SalesSuiteError(f"{label}ไม่ถูกต้อง") from None
    return s


def _validate_time(val: Any) -> str:
    s = str(val or "").strip()[:5]
    if not s:
        return ""
    if not re.fullmatch(r"\d{2}:\d{2}", s):
        raise SalesSuiteError("เวลาต้องอยู่ในรูปแบบ HH:MM เช่น 09:30")
    hh, mm = int(s[:2]), int(s[3:])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise SalesSuiteError("เวลาไม่ถูกต้อง (00:00 - 23:59)")
    return s


def _norm_match(s: str | None) -> str:
    return re.sub(r"[\s\-_.()\[\]/]+", "", (s or "").lower())


def format_thai_date(iso_date: str | None) -> str:
    if not iso_date:
        return "-"
    try:
        d = date.fromisoformat(str(iso_date)[:10])
        months = ("", "ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.",
                  "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.")
        be = (d.year + 543) % 100
        return f"{d.day} {months[d.month]} {be:02d}"
    except Exception:
        return str(iso_date)[:10]


def format_baht(val: float | int | None) -> str:
    n = float(val or 0)
    if abs(n - round(n)) < 0.005:
        return f"{int(round(n)):,}"
    return f"{n:,.2f}"


# ==================================================================
# 1. SALES TRIP PLANS (UO-43)
# ==================================================================
async def _load_all_trip_plans() -> dict[str, dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, user_id, raw_query, created_at FROM chatbot_logs "
        "WHERE response_type = %s ORDER BY id ASC",
        (TRIP_PLAN_EVENT,),
    )
    latest: dict[str, dict[str, Any]] = {}
    for r in rows:
        try:
            data = json.loads(r["raw_query"] or "{}")
            if not isinstance(data, dict):
                continue
            pid = str(data.get("plan_id") or "").strip()
            if pid:
                data["log_id"] = int(r["id"])
                latest[pid] = data
        except Exception:
            continue
    return latest


async def create_trip_plan(user: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    plan_date = _validate_date(fields.get("plan_date"), "วันที่เข้าพบ")
    plan_time = _validate_time(fields.get("plan_time"))
    customer_name = _clean(fields.get("customer_name"), 160)
    if not customer_name:
        raise SalesSuiteError("กรุณาระบุชื่อลูกค้าหรือร้านค้า")
    province_area = _clean(fields.get("province_area"), 120)
    if not province_area:
        raise SalesSuiteError("กรุณาระบุจังหวัดหรือพื้นที่")
    objective = _clean(fields.get("objective"), 240)
    if not objective:
        raise SalesSuiteError("กรุณาระบุวัตถุประสงค์การเข้าพบ")
    notes = _clean(fields.get("notes"), 500)

    now = now_bkk()
    today_str = now.date().isoformat()
    if plan_date < today_str and user.get("role") != "admin":
        raise SalesSuiteError("ไม่สามารถเพิ่มแผนเดินทางย้อนหลังได้")

    pid = f"TP-{now.strftime('%y%m%d')}-{secrets.token_hex(2).upper()}"
    rec = {
        "plan_id": pid,
        "user_id": int(user["id"]),
        "username": str(user.get("username") or ""),
        "full_name": str(user.get("full_name") or user.get("username") or ""),
        "plan_date": plan_date,
        "plan_time": plan_time,
        "customer_name": customer_name,
        "province_area": province_area,
        "objective": objective,
        "notes": notes,
        "status": "planned",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "updated_by": str(user.get("username") or ""),
    }
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, %s, %s)",
        (int(user["id"]), user.get("line_user_id"), json.dumps(rec, ensure_ascii=False)[:4000], TRIP_PLAN_EVENT),
    )
    return rec


async def update_trip_plan(
    plan_id: str,
    user: dict[str, Any],
    fields: dict[str, Any],
    *,
    is_manager: bool = False,
) -> dict[str, Any]:
    pid = str(plan_id or "").strip().upper()
    plans = await _load_all_trip_plans()
    cur = plans.get(pid)
    if not cur:
        raise SalesSuiteError("ไม่พบแผนเดินทางนี้", 404)
    if int(cur["user_id"]) != int(user["id"]) and not is_manager:
        raise SalesSuiteError("คุณแก้ไขได้เฉพาะแผนเดินทางของตัวเอง", 403)

    today_str = today_bkk_str()
    is_past = str(cur.get("plan_date") or "") < today_str
    if cur.get("status") in ("completed", "cancelled") and not is_manager:
        raise SalesSuiteError("แผนนี้เสร็จสิ้นหรือยกเลิกแล้ว ไม่สามารถแก้ไขได้")
    if is_past and not is_manager:
        raise SalesSuiteError("แผนเดินทางที่ผ่านมาแล้วถูกล็อก ไม่สามารถแก้ไขได้")

    plan_date = _validate_date(fields.get("plan_date", cur["plan_date"]), "วันที่เข้าพบ")
    if plan_date < today_str and not is_manager:
        raise SalesSuiteError("ไม่สามารถย้ายแผนไปวันที่ผ่านมาแล้วได้")
    plan_time = _validate_time(fields.get("plan_time", cur.get("plan_time", "")))
    customer_name = _clean(fields.get("customer_name", cur["customer_name"]), 160)
    province_area = _clean(fields.get("province_area", cur["province_area"]), 120)
    objective = _clean(fields.get("objective", cur["objective"]), 240)
    notes = _clean(fields.get("notes", cur.get("notes", "")), 500)
    if not customer_name or not province_area or not objective:
        raise SalesSuiteError("กรุณากรอกชื่อลูกค้า จังหวัด/พื้นที่ และวัตถุประสงค์ให้ครบ")

    status = str(fields.get("status") or cur.get("status") or "planned")
    if status not in ("planned", "completed", "cancelled"):
        status = cur.get("status") or "planned"

    now = now_bkk()
    updated = {
        **cur,
        "plan_date": plan_date,
        "plan_time": plan_time,
        "customer_name": customer_name,
        "province_area": province_area,
        "objective": objective,
        "notes": notes,
        "status": status,
        "updated_at": now.isoformat(),
        "updated_by": str(user.get("username") or ""),
    }
    updated.pop("log_id", None)
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, %s, %s)",
        (int(user["id"]), user.get("line_user_id"), json.dumps(updated, ensure_ascii=False)[:4000], TRIP_PLAN_EVENT),
    )
    return updated


async def cancel_trip_plan(
    plan_id: str,
    user: dict[str, Any],
    *,
    is_manager: bool = False,
) -> dict[str, Any]:
    pid = str(plan_id or "").strip().upper()
    plans = await _load_all_trip_plans()
    cur = plans.get(pid)
    if not cur:
        raise SalesSuiteError("ไม่พบแผนเดินทางนี้", 404)
    if int(cur["user_id"]) != int(user["id"]) and not is_manager:
        raise SalesSuiteError("คุณยกเลิกได้เฉพาะแผนเดินทางของตัวเอง", 403)
    today_str = today_bkk_str()
    if cur.get("status") == "cancelled":
        return cur
    if (cur.get("status") == "completed" or str(cur.get("plan_date") or "") < today_str) and not is_manager:
        raise SalesSuiteError("แผนที่ผ่านมาแล้วหรือเสร็จสิ้นแล้วถูกล็อก ไม่สามารถยกเลิกได้")

    now = now_bkk()
    updated = {
        **cur,
        "status": "cancelled",
        "cancelled_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "updated_by": str(user.get("username") or ""),
    }
    updated.pop("log_id", None)
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, %s, %s)",
        (int(user["id"]), user.get("line_user_id"), json.dumps(updated, ensure_ascii=False)[:4000], TRIP_PLAN_EVENT),
    )
    return updated


def _match_checkin(plan: dict[str, Any], visits: list[dict[str, Any]], used_ids: set[str]) -> dict[str, Any] | None:
    """Match a trip plan to a customer check-in on the same date by the same user."""
    p_cust = _norm_match(plan.get("customer_name"))
    p_prov = _norm_match(plan.get("province_area"))
    best: dict[str, Any] | None = None
    best_score = 0
    for rec in visits:
        aid = str(rec.get("att_id") or "")
        if aid in used_ids:
            continue
        c_cust = _norm_match(rec.get("customer_name"))
        c_note = _norm_match(rec.get("note"))
        c_prov = _norm_match(rec.get("province"))
        c_addr = _norm_match(rec.get("address"))
        score = 0
        if p_cust and c_cust and (p_cust in c_cust or c_cust in p_cust):
            score += 10
        elif p_cust and c_note and p_cust in c_note:
            score += 7
        if p_prov and (p_prov in c_prov or p_prov in c_addr):
            score += 4
        if score > best_score:
            best_score = score
            best = rec
    if best and best_score >= 4:
        return best
    # Fallback: if there is a visit check-in on that date and customer_name wasn't entered on check-in
    for rec in visits:
        aid = str(rec.get("att_id") or "")
        if aid not in used_ids and not (rec.get("customer_name") or "").strip():
            return rec
    return None


async def list_trip_plans(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    user_id: int | None = None,
    include_cancelled: bool = True,
    enrich_attendance: bool = True,
) -> dict[str, Any]:
    plans_map = await _load_all_trip_plans()
    today_str = today_bkk_str()

    filtered: list[dict[str, Any]] = []
    for p in plans_map.values():
        pd = str(p.get("plan_date") or "")
        if date_from and pd < date_from:
            continue
        if date_to and pd > date_to:
            continue
        if user_id is not None and int(p.get("user_id") or 0) != int(user_id):
            continue
        if not include_cancelled and p.get("status") == "cancelled":
            continue
        filtered.append(dict(p))

    filtered.sort(key=lambda x: (str(x.get("plan_date") or ""), str(x.get("plan_time") or "99:99"), str(x.get("plan_id") or "")))

    checkins_by_key: dict[tuple[int, str], list[dict[str, Any]]] = {}
    if enrich_attendance:
        try:
            att_rows = await attendance.list_checkins(
                date_from=date_from,
                date_to=date_to,
                user_id=user_id,
                include_voided=False,
            )
        except Exception:
            att_rows = []
        for rec in att_rows:
            if (rec.get("checkin_type") or rec.get("record_type")) != "visit":
                continue
            uid = int(rec.get("user_id") or 0)
            dstr = str(rec.get("date_bkk") or rec.get("date") or str(rec.get("server_ts") or "")[:10])
            checkins_by_key.setdefault((uid, dstr), []).append(rec)

    used_att_ids: set[str] = set()
    summary = {"total": 0, "visited": 0, "not_visited": 0, "pending": 0, "upcoming": 0, "cancelled": 0}
    out_plans: list[dict[str, Any]] = []

    for p in filtered:
        uid = int(p.get("user_id") or 0)
        dstr = str(p.get("plan_date") or "")
        visits = checkins_by_key.get((uid, dstr), [])
        matched = None
        if p.get("status") != "cancelled" and visits:
            matched = _match_checkin(p, visits, used_att_ids)
            if matched:
                used_att_ids.add(str(matched.get("att_id") or ""))

        if p.get("status") == "cancelled":
            actual_status = "cancelled"
            actual_label = "ยกเลิก"
        elif matched or p.get("status") == "completed":
            actual_status = "visited"
            actual_label = "เข้าพบแล้ว (เช็คอินแล้ว)" if matched else "เสร็จสิ้น"
        elif dstr < today_str:
            actual_status = "not_visited"
            actual_label = "ยังไม่ได้เข้าพบ"
        elif dstr == today_str:
            actual_status = "pending"
            actual_label = "รอเข้าพบวันนี้"
        else:
            actual_status = "upcoming"
            actual_label = "ตามแผน"

        is_locked = (dstr < today_str) or (p.get("status") in ("completed", "cancelled")) or bool(matched)
        p["actual_status"] = actual_status
        p["actual_label"] = actual_label
        p["is_locked"] = is_locked
        p["checkin"] = (
            {
                "att_id": matched.get("att_id"),
                "time": attendance.format_hhmm(matched.get("server_ts")),
                "customer_name": matched.get("customer_name") or "",
                "province": matched.get("province") or "",
                "address": matched.get("address") or "",
                "maps_url": matched.get("google_maps_url") or "",
            }
            if matched else None
        )
        summary["total"] += 1
        summary[actual_status] = summary.get(actual_status, 0) + 1
        out_plans.append(p)

    unplanned_visits: list[dict[str, Any]] = []
    for visits in checkins_by_key.values():
        for rec in visits:
            if str(rec.get("att_id") or "") not in used_att_ids:
                unplanned_visits.append({
                    "att_id": rec.get("att_id"),
                    "user_id": rec.get("user_id"),
                    "full_name": rec.get("full_name") or rec.get("username") or "",
                    "date": str(rec.get("date_bkk") or rec.get("date") or str(rec.get("server_ts") or "")[:10]),
                    "time": attendance.format_hhmm(rec.get("server_ts")),
                    "customer_name": rec.get("customer_name") or "-",
                    "province": rec.get("province") or "",
                    "maps_url": rec.get("google_maps_url") or "",
                })

    return {
        "today": today_str,
        "plans": out_plans,
        "summary": summary,
        "unplanned_visits": unplanned_visits,
    }


def trip_user_group(user: dict[str, Any]) -> dict[str, str]:
    """Current effective group of a trip owner: custom group, otherwise the built-in role."""
    role = user.get("role") or ""
    if role != "admin":
        gid = permissions.user_group_id(user.get("id"))
        if gid:
            g = permissions.user_group(int(user["id"]))
            if g:
                return {"key": f"group:{gid}", "name": g["name"], "type": "custom"}
    return {"key": f"role:{role}", "name": permissions.role_label(role), "type": "role"}


def trip_groups(users: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    """Built-in role groups followed by custom groups. Only names and keys, no permission details."""
    out = [{"key": f"role:{r}", "name": permissions.role_label(r), "type": "role"} for r in permissions.ROLES]
    for g in permissions.groups_public():
        out.append({"key": f"group:{g['id']}", "name": g["name"], "type": "custom"})
    return out


async def filter_trip_plans_by_group(data: dict[str, Any], group: str | None = None) -> dict[str, Any]:
    """Annotate already-authorized trip data with current groups and optionally filter it."""
    await permissions.ensure_loaded()
    selected = (group or "").strip()
    if selected == "all":
        selected = ""
    if selected and selected not in {g["key"] for g in trip_groups()}:
        raise SalesSuiteError("ไม่พบกลุ่ม / ตำแหน่งที่เลือก กรุณาเลือกใหม่")
    users = await db.fetch_all("SELECT id, role FROM users")
    by_user = {int(u["id"]): trip_user_group(dict(u)) for u in users}
    unknown = {"key": "", "name": "ไม่ระบุ", "type": ""}

    plans = []
    for p in data["plans"]:
        g = by_user.get(int(p.get("user_id") or 0), unknown)
        if selected and g["key"] != selected:
            continue
        p["group_key"] = g["key"]
        p["group_name"] = g["name"]
        plans.append(p)
    unplanned = [
        u for u in data.get("unplanned_visits") or []
        if not selected or by_user.get(int(u.get("user_id") or 0), unknown)["key"] == selected
    ]
    summary = {"total": 0, "visited": 0, "not_visited": 0, "pending": 0, "upcoming": 0, "cancelled": 0}
    for p in plans:
        summary["total"] += 1
        st = p.get("actual_status") or ""
        summary[st] = summary.get(st, 0) + 1
    return {**data, "plans": plans, "unplanned_visits": unplanned, "summary": summary}


def trip_plans_export_rows(plans: list[dict[str, Any]]) -> tuple[list[str], list[list[Any]]]:
    headers = [
        "รหัสแผน", "วันที่", "เวลา", "พนักงานขาย", "กลุ่ม / ตำแหน่ง", "ลูกค้า / ร้านค้า",
        "จังหวัด / พื้นที่", "วัตถุประสงค์", "หมายเหตุ", "สถานะแผน",
        "ผลเข้าพบจริง", "เวลาเช็คอินจริง", "พิกัดเช็คอิน",
    ]
    rows: list[list[Any]] = []
    for p in plans:
        ci = p.get("checkin") or {}
        rows.append([
            p.get("plan_id") or "",
            p.get("plan_date") or "",
            p.get("plan_time") or "-",
            p.get("full_name") or p.get("username") or "",
            p.get("group_name") or "",
            p.get("customer_name") or "",
            p.get("province_area") or "",
            p.get("objective") or "",
            p.get("notes") or "",
            p.get("status") or "",
            p.get("actual_label") or "",
            ci.get("time") or "-",
            ci.get("maps_url") or "-",
        ])
    return headers, rows


# ==================================================================
# 2. PROMOTIONS (สินค้าโปรโมชั่น)
# ==================================================================
async def _load_all_promotions() -> dict[str, dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, user_id, raw_query, created_at FROM chatbot_logs "
        "WHERE response_type = %s ORDER BY id ASC",
        (PROMO_EVENT,),
    )
    latest: dict[str, dict[str, Any]] = {}
    for r in rows:
        try:
            data = json.loads(r["raw_query"] or "{}")
            if not isinstance(data, dict):
                continue
            pid = str(data.get("promo_id") or "").strip()
            if pid:
                latest[pid] = data
        except Exception:
            continue
    return latest


def _parse_bundle_items(raw: Any) -> list[dict[str, int]]:
    if not isinstance(raw, list) or not raw:
        raise SalesSuiteError("กรุณาเลือกสินค้าในชุดอย่างน้อย 1 รายการ")
    items: list[dict[str, int]] = []
    seen: set[int] = set()
    for it in raw[:20]:
        if isinstance(it, dict):
            pid_raw, qty_raw = it.get("product_id"), it.get("qty", 1)
        else:
            pid_raw, qty_raw = it, 1
        try:
            pid = int(pid_raw)
        except (TypeError, ValueError):
            raise SalesSuiteError("รายการสินค้าในชุดไม่ถูกต้อง") from None
        if pid <= 0:
            raise SalesSuiteError("รายการสินค้าในชุดไม่ถูกต้อง")
        if qty_raw in (None, ""):
            qty_raw = 1
        try:
            qty_f = float(qty_raw)
        except (TypeError, ValueError):
            raise SalesSuiteError("จำนวนสินค้าในชุดไม่ถูกต้อง") from None
        if qty_f != int(qty_f) or not (1 <= qty_f <= 9999):
            raise SalesSuiteError("จำนวนสินค้าในชุดต้องเป็นจำนวนเต็ม 1–9,999")
        if pid in seen:
            for old in items:
                if old["product_id"] == pid:
                    old["qty"] += int(qty_f)
            continue
        seen.add(pid)
        items.append({"product_id": pid, "qty": int(qty_f)})
    return items


def _parse_promo_fields(fields: dict[str, Any]) -> dict[str, Any]:
    title = _clean(fields.get("title"), 160)
    if not title:
        raise SalesSuiteError("กรุณาระบุชื่อโปรโมชั่น")
    promo_type = str(fields.get("promo_type") or "standard").strip().lower()
    if promo_type in ("bundle", "ชุด", "ชุดสินค้า"):
        promo_type = "bundle"
    elif promo_type in ("", "standard", "product", "products"):
        promo_type = "standard"
    else:
        raise SalesSuiteError("ประเภทโปรโมชั่นไม่ถูกต้อง")
    bundle_items: list[dict[str, int]] = []
    if promo_type == "bundle":
        raw_items = fields.get("items")
        if raw_items is None and isinstance(fields.get("product_ids"), list):
            raw_items = [{"product_id": x, "qty": 1} for x in fields["product_ids"]]
        bundle_items = _parse_bundle_items(raw_items)
        fields = dict(fields)
        fields["product_ids"] = [it["product_id"] for it in bundle_items]
        if fields.get("bundle_price") not in (None, ""):
            fields["promo_price"] = fields.get("bundle_price")
        if fields.get("promo_price") in (None, ""):
            raise SalesSuiteError("กรุณาระบุราคาชุด")
    raw_pids = fields.get("product_ids")
    if not isinstance(raw_pids, list) or not raw_pids:
        raise SalesSuiteError("กรุณาเลือกสินค้าอย่างน้อย 1 รายการ")
    product_ids: list[int] = []
    for x in raw_pids[:30]:
        try:
            i = int(x)
            if i > 0 and i not in product_ids:
                product_ids.append(i)
        except (TypeError, ValueError):
            pass
    if not product_ids:
        raise SalesSuiteError("รายการสินค้าไม่ถูกต้อง")

    promo_price: float | None = None
    if fields.get("promo_price") not in (None, ""):
        try:
            promo_price = round(float(fields["promo_price"]), 2)
            if promo_price < 0:
                raise SalesSuiteError("ราคาโปรโมชั่นต้องไม่ติดลบ")
        except (TypeError, ValueError):
            raise SalesSuiteError("ราคาโปรโมชั่นไม่ถูกต้อง") from None

    discount_pct: float | None = None
    if fields.get("discount_pct") not in (None, ""):
        try:
            discount_pct = round(float(fields["discount_pct"]), 2)
            if not (0 < discount_pct <= 100):
                raise SalesSuiteError("ส่วนลด (%) ต้องอยู่ระหว่าง 0.01 - 100")
        except (TypeError, ValueError):
            raise SalesSuiteError("ส่วนลด (%) ไม่ถูกต้อง") from None

    if promo_price is None and discount_pct is None:
        raise SalesSuiteError("กรุณาระบุราคาโปรโมชั่น หรือ ส่วนลด (%) อย่างน้อย 1 อย่าง")

    start_date = _validate_date(fields.get("start_date"), "วันเริ่มโปรโมชั่น")
    end_date = _validate_date(fields.get("end_date"), "วันสิ้นสุดโปรโมชั่น")
    if end_date < start_date:
        raise SalesSuiteError("วันสิ้นสุดโปรโมชั่นต้องไม่ก่อนวันเริ่มต้น")

    conditions = _clean(fields.get("conditions"), 500)
    image_url = str(fields.get("image_url") or "").strip()[:500]
    if image_url and not (image_url.startswith("https://") or image_url.startswith("http://") or image_url.startswith("/")):
        raise SalesSuiteError("ลิงก์รูปภาพต้องขึ้นต้นด้วย https:// หรือ /")

    out = {
        "title": title,
        "product_ids": product_ids,
        "promo_price": promo_price,
        "discount_pct": discount_pct,
        "start_date": start_date,
        "end_date": end_date,
        "conditions": conditions,
        "image_url": image_url,
    }
    if promo_type == "bundle":
        out["promo_type"] = "bundle"
        out["items"] = bundle_items
        out["bundle_price"] = promo_price
    else:
        out["promo_type"] = "standard"
        out["items"] = []
    return out


async def create_promotion(actor: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    clean = _parse_promo_fields(fields)
    now = now_bkk()
    pid = f"PR-{now.strftime('%y%m%d')}-{secrets.token_hex(2).upper()}"
    rec = {
        "promo_id": pid,
        **clean,
        "status": "draft" if str(fields.get("status") or "").strip().lower() == "draft" else "active",
        "created_by": str(actor.get("username") or ""),
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, %s, %s)",
        (int(actor["id"]), actor.get("line_user_id"), json.dumps(rec, ensure_ascii=False)[:4000], PROMO_EVENT),
    )
    return rec


async def update_promotion(promo_id: str, actor: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    pid = str(promo_id or "").strip().upper()
    promos = await _load_all_promotions()
    cur = promos.get(pid)
    if not cur:
        raise SalesSuiteError("ไม่พบโปรโมชั่นนี้", 404)
    fields = dict(fields)
    # Status-only updates (e.g. publishing a draft) keep every stored field.
    for k in ("title", "product_ids", "promo_price", "discount_pct", "start_date", "end_date",
              "conditions", "image_url", "bundle_price"):
        if k not in fields and k in cur:
            fields[k] = cur[k]
    if fields.get("promo_type") == "bundle" or (not fields.get("promo_type") and cur.get("promo_type") == "bundle"):
        if fields.get("promo_price") in (None, "") and fields.get("bundle_price") not in (None, ""):
            fields["promo_price"] = fields["bundle_price"]
    if not fields.get("promo_type"):
        fields["promo_type"] = cur.get("promo_type") or "standard"
        if fields["promo_type"] == "bundle" and fields.get("items") is None and not fields.get("product_ids"):
            fields["items"] = cur.get("items")
    clean = _parse_promo_fields(fields)
    status = str(fields.get("status") or cur.get("status") or "active")
    if status not in ("active", "ended", "draft"):
        status = cur.get("status") or "active"
    now = now_bkk()
    updated = {
        **cur,
        **clean,
        "status": status,
        "updated_by": str(actor.get("username") or ""),
        "updated_at": now.isoformat(),
    }
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, %s, %s)",
        (int(actor["id"]), actor.get("line_user_id"), json.dumps(updated, ensure_ascii=False)[:4000], PROMO_EVENT),
    )
    return updated


async def end_promotion(promo_id: str, actor: dict[str, Any]) -> dict[str, Any]:
    pid = str(promo_id or "").strip().upper()
    promos = await _load_all_promotions()
    cur = promos.get(pid)
    if not cur:
        raise SalesSuiteError("ไม่พบโปรโมชั่นนี้", 404)
    now = now_bkk()
    updated = {
        **cur,
        "status": "ended",
        "ended_at": now.isoformat(),
        "updated_by": str(actor.get("username") or ""),
        "updated_at": now.isoformat(),
    }
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, %s, %s)",
        (int(actor["id"]), actor.get("line_user_id"), json.dumps(updated, ensure_ascii=False)[:4000], PROMO_EVENT),
    )
    return updated


async def _enrich_promo_products(
    product_ids: list[int],
    *,
    allowed_warehouse_ids: set[int] | None = None,
    can_view_cost: bool = False,
) -> dict[int, dict[str, Any]]:
    if not product_ids:
        return {}
    rows = await db.fetch_all(
        """
        SELECT p.id, p.sku, p.name, p.brand, p.unit, p.sale_price, p.is_active,
               c.name AS category_name,
               COALESCE(img.thumbnail_url, img.image_url) AS thumbnail_url,
               img.image_url AS image_url
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        LEFT JOIN LATERAL (
            SELECT thumbnail_url, image_url FROM product_images
            WHERE product_id = p.id ORDER BY is_primary DESC, sort_order ASC, id ASC LIMIT 1
        ) img ON TRUE
        WHERE p.id = ANY(%s)
        """,
        (product_ids,),
    )
    # Stock per product respecting warehouse scope
    stock_map: dict[int, int] = {}
    if allowed_warehouse_ids is None:
        srows = await db.fetch_all(
            "SELECT product_id, COALESCE(SUM(available_qty), 0) AS avail "
            "FROM inventory WHERE product_id = ANY(%s) GROUP BY product_id",
            (product_ids,),
        )
        for sr in srows:
            stock_map[int(sr["product_id"])] = int(sr["avail"] or 0)
    elif len(allowed_warehouse_ids) > 0:
        srows = await db.fetch_all(
            "SELECT product_id, COALESCE(SUM(available_qty), 0) AS avail "
            "FROM inventory WHERE product_id = ANY(%s) AND warehouse_id = ANY(%s) GROUP BY product_id",
            (product_ids, list(allowed_warehouse_ids)),
        )
        for sr in srows:
            stock_map[int(sr["product_id"])] = int(sr["avail"] or 0)

    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        pid = int(r["id"])
        item: dict[str, Any] = {
            "id": pid,
            "sku": r["sku"],
            "name": r["name"],
            "brand": r["brand"] or "",
            "unit": r["unit"] or "",
            "category_name": r["category_name"] or "",
            "sale_price": float(r["sale_price"] or 0),
            "image_url": r["image_url"] or "",
            "thumbnail_url": r["thumbnail_url"] or r["image_url"] or "",
            "is_active": bool(r["is_active"]),
            "available_qty": stock_map.get(pid, 0) if (allowed_warehouse_ids is None or len(allowed_warehouse_ids) > 0) else None,
        }
        # Never expose cost unless can_view_cost is True
        if can_view_cost:
            item["can_view_cost"] = True
        out[pid] = item
    return out


async def _bundle_stock(
    product_ids: list[int],
    allowed_warehouse_ids: set[int] | None,
) -> dict[int, int]:
    """Available quantity per product within active, non-quarantine, visible warehouses."""
    if not product_ids:
        return {}
    if allowed_warehouse_ids is not None and not allowed_warehouse_ids:
        return {pid: 0 for pid in product_ids}
    sql = (
        "SELECT i.product_id, COALESCE(SUM(i.available_qty), 0) AS avail "
        "FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id "
        "WHERE i.product_id = ANY(%s) AND w.is_active AND upper(w.code) <> 'WH-RTN'"
    )
    params: list[Any] = [product_ids]
    if allowed_warehouse_ids is not None:
        sql += " AND i.warehouse_id = ANY(%s)"
        params.append(list(allowed_warehouse_ids))
    rows = await db.fetch_all(sql + " GROUP BY i.product_id", tuple(params))
    out = {pid: 0 for pid in product_ids}
    for r in rows:
        out[int(r["product_id"])] = max(0, int(r["avail"] or 0))
    return out


def _bundle_items_of(pr: dict[str, Any]) -> list[dict[str, int]]:
    items = pr.get("items")
    if isinstance(items, list) and items:
        out = []
        for it in items:
            try:
                if isinstance(it, dict):
                    out.append({"product_id": int(it["product_id"]), "qty": max(1, int(it.get("qty") or 1))})
                else:
                    out.append({"product_id": int(it), "qty": 1})
            except (KeyError, TypeError, ValueError):
                continue
        if out:
            return out
    return [{"product_id": int(pid), "qty": 1} for pid in (pr.get("product_ids") or [])]


async def list_promotions(
    *,
    active_only: bool = False,
    today_str: str | None = None,
    allowed_warehouse_ids: set[int] | None = None,
    can_view_cost: bool = False,
) -> list[dict[str, Any]]:
    promos = await _load_all_promotions()
    today = date.fromisoformat(today_str or today_bkk_str())
    all_pids: list[int] = []
    for pr in promos.values():
        for pid in pr.get("product_ids") or []:
            if int(pid) not in all_pids:
                all_pids.append(int(pid))
    prod_map = await _enrich_promo_products(
        all_pids, allowed_warehouse_ids=allowed_warehouse_ids, can_view_cost=can_view_cost
    )
    bundle_pids = sorted({
        it["product_id"]
        for pr in promos.values() if pr.get("promo_type") == "bundle"
        for it in _bundle_items_of(pr)
    })
    bundle_stock = await _bundle_stock(bundle_pids, allowed_warehouse_ids) if bundle_pids else {}
    costs: dict[int, float] = {}
    if can_view_cost and bundle_pids:
        try:
            for pid, c in (await db.latest_costs()).items():
                if c.get("cost_price") is not None:
                    costs[int(pid)] = float(c["cost_price"])
        except Exception:
            costs = {}

    out: list[dict[str, Any]] = []
    for pr in promos.values():
        try:
            sd = date.fromisoformat(str(pr.get("start_date") or "1970-01-01"))
            ed = date.fromisoformat(str(pr.get("end_date") or "1970-01-01"))
        except ValueError:
            continue
        is_active_today = (pr.get("status") == "active") and (sd <= today <= ed)
        if active_only and not is_active_today:
            continue
        days_left = (ed - today).days
        days_since_start = (today - sd).days
        is_ending_soon = is_active_today and (0 <= days_left <= 3)
        is_new = is_active_today and (0 <= days_since_start <= 3)

        products: list[dict[str, Any]] = []
        for pid in pr.get("product_ids") or []:
            pm = prod_map.get(int(pid))
            if not pm:
                continue
            sale = float(pm["sale_price"] or 0)
            if pr.get("promo_price") is not None:
                final_price = float(pr["promo_price"])
            elif pr.get("discount_pct") is not None and sale > 0:
                final_price = round(sale * (1.0 - float(pr["discount_pct"]) / 100.0), 2)
            else:
                final_price = sale
            products.append({**pm, "final_price": final_price})

        cover_image = (pr.get("image_url") or "").strip()
        if not cover_image and products:
            cover_image = products[0].get("thumbnail_url") or products[0].get("image_url") or ""

        bundle: dict[str, Any] | None = None
        collage: list[str] = []
        if pr.get("promo_type") == "bundle":
            by_id = {int(p["id"]): p for p in products}
            b_items: list[dict[str, Any]] = []
            normal_total = 0.0
            sets: int | None = None
            cost_total = 0.0
            cost_known = True
            for it in _bundle_items_of(pr):
                pm = by_id.get(it["product_id"])
                if not pm:
                    continue
                qty = it["qty"]
                line = round(float(pm.get("sale_price") or 0) * qty, 2)
                normal_total += line
                avail = bundle_stock.get(it["product_id"], 0)
                can_make = avail // qty
                sets = can_make if sets is None else min(sets, can_make)
                if it["product_id"] in costs:
                    cost_total += costs[it["product_id"]] * qty
                else:
                    cost_known = False
                img = str(pm.get("thumbnail_url") or pm.get("image_url") or "")
                if img and img not in collage:
                    collage.append(img)
                b_items.append({
                    "product_id": it["product_id"], "qty": qty, "sku": pm.get("sku"),
                    "name": pm.get("name"), "unit": pm.get("unit"),
                    "sale_price": pm.get("sale_price"), "line_total": line,
                    "available_qty": avail, "image_url": img,
                })
            normal_total = round(normal_total, 2)
            price = pr.get("bundle_price", pr.get("promo_price"))
            if price is None and pr.get("discount_pct") is not None:
                price = round(normal_total * (1 - float(pr["discount_pct"]) / 100.0), 2)
            price = float(price or 0)
            saving = round(normal_total - price, 2)
            bundle = {
                "items": b_items,
                "normal_total": normal_total,
                "bundle_price": price,
                "saving": saving,
                "saving_pct": round(saving / normal_total * 100.0, 1) if normal_total > 0 else 0.0,
                "available_sets": int(sets or 0),
            }
            if can_view_cost and cost_known and b_items:
                bundle["cost_total"] = round(cost_total, 2)
                bundle["margin"] = round(price - cost_total, 2)
                bundle["margin_pct"] = round((price - cost_total) / price * 100.0, 1) if price > 0 else 0.0

        if pr.get("status") == "draft":
            state_label = "ฉบับร่าง (ยังไม่เผยแพร่)"
        elif pr.get("status") == "ended":
            state_label = "จบโปรแล้ว"
        elif today > ed:
            state_label = "หมดเขตแล้ว"
        elif today < sd:
            state_label = "กำลังจะเริ่ม"
        elif is_ending_soon:
            state_label = f"ใกล้หมดเขต (เหลือ {days_left} วัน)" if days_left > 0 else "หมดเขตวันนี้!"
        elif is_new:
            state_label = "โปรมาใหม่!"
        else:
            state_label = "กำลังจัดโปร"

        out.append({
            **pr,
            "products": products,
            "cover_image": cover_image,
            "is_active_today": is_active_today,
            "is_ending_soon": is_ending_soon,
            "is_new": is_new,
            "days_left": days_left,
            "state_label": state_label,
            "promo_type": "bundle" if bundle is not None else "standard",
            "is_bundle": bundle is not None,
            "bundle": bundle,
            "collage_images": [] if (pr.get("image_url") or "").strip() else collage[:4],
        })

    # Sort: active first, ending_soon & new first, then soonest end_date
    out.sort(key=lambda x: (
        0 if x["is_active_today"] else 1,
        0 if x["is_ending_soon"] else (1 if x["is_new"] else 2),
        str(x.get("end_date") or "9999"),
        str(x.get("promo_id") or ""),
    ))
    return out


async def get_daily_push_promotions(
    today_str: str | None = None,
    limit: int = 4,
    allowed_warehouse_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    active = await list_promotions(
        active_only=True,
        today_str=today_str,
        allowed_warehouse_ids=allowed_warehouse_ids,
        can_view_cost=False,
    )
    return active[:max(1, min(limit, 5))]


# ==================================================================
# 3. DAILY 09:24 SALES-MOTIVATION LINE PUSH (UO-44)
# ==================================================================
def _default_push_settings() -> dict[str, Any]:
    return {
        "enabled": True,
        "send_time": "09:24",
        "days": [0, 1, 2, 3, 4, 5, 6],  # 0=Mon..6=Sun
        "recipient_mode": "all",  # "all" | "groups"
        "recipient_roles": ["admin", "warehouse", "sales", "viewer"],
        "quotes": list(DEFAULT_QUOTES),
    }


async def get_push_settings() -> dict[str, Any]:
    row = await db.fetch_one(
        "SELECT raw_query, created_at FROM chatbot_logs "
        "WHERE response_type = %s ORDER BY id DESC LIMIT 1",
        (SALES_PUSH_CFG_EVENT,),
    )
    base = _default_push_settings()
    if row:
        try:
            saved = json.loads(row["raw_query"] or "{}")
            if isinstance(saved, dict):
                base.update(saved)
        except Exception:
            pass
    if not isinstance(base.get("quotes"), list) or not base["quotes"]:
        base["quotes"] = list(DEFAULT_QUOTES)
    if not isinstance(base.get("days"), list):
        base["days"] = [0, 1, 2, 3, 4, 5, 6]
    return base


async def save_push_settings(actor: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    cur = await get_push_settings()
    enabled = bool(fields.get("enabled", cur["enabled"]))
    send_time = _validate_time(fields.get("send_time", cur["send_time"])) or "09:24"

    raw_days = fields.get("days", cur["days"])
    if not isinstance(raw_days, list):
        raise SalesSuiteError("รายการวันส่งไม่ถูกต้อง")
    days = sorted({int(d) for d in raw_days if str(d).isdigit() and 0 <= int(d) <= 6})

    recipient_mode = str(fields.get("recipient_mode", cur["recipient_mode"]) or "all")
    if recipient_mode not in ("all", "groups"):
        recipient_mode = "all"

    raw_roles = fields.get("recipient_roles", cur["recipient_roles"])
    if not isinstance(raw_roles, list):
        raw_roles = ["admin", "warehouse", "sales", "viewer"]
    recipient_roles = [str(r).strip() for r in raw_roles if str(r).strip()][:50]

    raw_quotes = fields.get("quotes", cur["quotes"])
    if isinstance(raw_quotes, str):
        raw_quotes = [line.strip() for line in raw_quotes.splitlines() if line.strip()]
    if not isinstance(raw_quotes, list):
        raw_quotes = list(DEFAULT_QUOTES)
    quotes = [_clean(q, 240) for q in raw_quotes if _clean(q, 240)][:50]
    if not quotes:
        quotes = list(DEFAULT_QUOTES)

    cfg = {
        "enabled": enabled,
        "send_time": send_time,
        "days": days,
        "recipient_mode": recipient_mode,
        "recipient_roles": recipient_roles,
        "quotes": quotes,
        "updated_by": str(actor.get("username") or ""),
        "updated_at": now_bkk().isoformat(),
    }
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, %s, %s)",
        (int(actor["id"]), actor.get("line_user_id"), json.dumps(cfg, ensure_ascii=False)[:16000], SALES_PUSH_CFG_EVENT),
    )
    return cfg


async def get_eligible_push_recipients(cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    users = await db.list_active_line_users()
    if cfg is None or cfg.get("recipient_mode", "all") == "all":
        return users
    await permissions.ensure_loaded()
    allowed = set(cfg.get("recipient_roles") or [])
    out: list[dict[str, Any]] = []
    for u in users:
        gid = permissions.user_group_id(int(u["id"]))
        if u.get("role") in allowed or (gid and gid in allowed):
            out.append(u)
    return out


async def get_monthly_push_usage(year_month: str | None = None) -> dict[str, Any]:
    now = now_bkk()
    ym = year_month or now.strftime("%Y-%m")
    rows = await db.fetch_all(
        "SELECT raw_query, response_type, created_at FROM chatbot_logs "
        "WHERE response_type IN (%s, %s) ORDER BY id DESC LIMIT 1000",
        (SALES_PUSH_LOG_EVENT, PROMO_PUSH_LOG),
    )
    used = 0
    for r in rows:
        try:
            d = json.loads(r["raw_query"] or "{}")
            dt_str = str(d.get("date") or d.get("sent_at") or "")[:7]
            if dt_str == ym:
                used += int(d.get("sent") or 0)
        except Exception:
            continue
    cfg = await get_push_settings()
    recipients = await get_eligible_push_recipients(cfg)
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    active_days_ratio = len(cfg.get("days") or []) / 7.0
    est_days = max(0, int(round(days_in_month * active_days_ratio)))
    est_monthly = len(recipients) * est_days if cfg.get("enabled") else 0
    return {
        "month": ym,
        "used": used,
        "free_limit": LINE_FREE_PUSH_LIMIT,
        "remaining": max(0, LINE_FREE_PUSH_LIMIT - used),
        "active_recipients": len(recipients),
        "estimated_monthly_pushes": est_monthly,
        "over_free_limit": (used >= LINE_FREE_PUSH_LIMIT) or (est_monthly > LINE_FREE_PUSH_LIMIT),
    }


async def list_push_history(limit: int = 40) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT id, raw_query, response_type, created_at FROM chatbot_logs "
        "WHERE response_type IN (%s, %s) ORDER BY id DESC LIMIT %s",
        (SALES_PUSH_LOG_EVENT, PROMO_PUSH_LOG, int(limit)),
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            d = json.loads(r["raw_query"] or "{}")
            if isinstance(d, dict):
                d["log_id"] = int(r["id"])
                d["kind"] = "promo_blast" if r["response_type"] == PROMO_PUSH_LOG else "daily_sales"
                out.append(d)
        except Exception:
            continue
    return out


async def compute_sales_stats(today_bkk: date | None = None) -> dict[str, Any]:
    """Compute yesterday's company sales, MTD company sales, and per-user MTD sales."""
    today = today_bkk or now_bkk().date()
    yesterday = today - timedelta(days=1)
    month_start = today.replace(day=1)

    y_start = datetime(yesterday.year, yesterday.month, yesterday.day, tzinfo=BKK_TZ)
    t_start = datetime(today.year, today.month, today.day, tzinfo=BKK_TZ)
    m_start = datetime(month_start.year, month_start.month, month_start.day, tzinfo=BKK_TZ)
    t_end = t_start + timedelta(days=1)

    # 1. Stock OUT movements valued at sale_price (never cost!)
    y_out_row = await db.fetch_one(
        """
        SELECT COALESCE(SUM(ABS(m.qty_change) * COALESCE(p.sale_price, 0)), 0) AS amt,
               COALESCE(SUM(ABS(m.qty_change)), 0) AS qty
        FROM stock_movements m JOIN products p ON p.id = m.product_id
        WHERE m.movement_type = 'OUT' AND m.created_at >= %s AND m.created_at < %s
        """,
        (y_start, t_start),
    )
    m_out_rows = await db.fetch_all(
        """
        SELECT m.created_by AS user_id,
               COALESCE(SUM(ABS(m.qty_change) * COALESCE(p.sale_price, 0)), 0) AS amt,
               COALESCE(SUM(ABS(m.qty_change)), 0) AS qty
        FROM stock_movements m JOIN products p ON p.id = m.product_id
        WHERE m.movement_type = 'OUT' AND m.created_at >= %s AND m.created_at < %s
        GROUP BY m.created_by
        """,
        (m_start, t_end),
    )
    out_y_amt = float((y_out_row or {}).get("amt") or 0)
    out_y_qty = int((y_out_row or {}).get("qty") or 0)
    out_m_amt = sum(float(r["amt"] or 0) for r in m_out_rows)
    out_m_qty = sum(int(r["qty"] or 0) for r in m_out_rows)
    out_by_uid: dict[int, float] = {
        int(r["user_id"]): float(r["amt"] or 0)
        for r in m_out_rows if r.get("user_id") is not None
    }

    # 2. AR invoices (non-cancelled)
    ar_y_amt = 0.0
    ar_m_amt = 0.0
    ar_by_username: dict[str, float] = {}
    try:
        snap = await db.ar_snapshot(today)
        y_iso = yesterday.isoformat()
        m_iso = month_start.isoformat()
        t_iso = today.isoformat()
        for inv in snap.get("invoices") or []:
            if inv.get("status") == "cancelled":
                continue
            idate = str(inv.get("issue_date") or "")[:10]
            amt = float(inv.get("amount") or 0)
            if idate == y_iso:
                ar_y_amt += amt
            if m_iso <= idate <= t_iso:
                ar_m_amt += amt
                uname = str(inv.get("created_by") or "")
                if uname:
                    ar_by_username[uname] = ar_by_username.get(uname, 0.0) + amt
    except Exception:
        pass

    y_cat_rows = await db.fetch_all(
        """
        SELECT COALESCE(c.name, 'ไม่ระบุหมวด') AS category_name,
               COALESCE(SUM(ABS(m.qty_change) * COALESCE(p.sale_price, 0)), 0) AS amt
        FROM stock_movements m
        JOIN products p ON p.id = m.product_id
        LEFT JOIN categories c ON c.id = p.category_id
        WHERE m.movement_type = 'OUT' AND m.created_at >= %s AND m.created_at < %s
        GROUP BY COALESCE(c.name, 'ไม่ระบุหมวด')
        ORDER BY amt DESC
        LIMIT 3
        """,
        (y_start, t_start),
    )
    y_categories = [
        {"name": str(r["category_name"]), "amount": round(float(r["amt"] or 0), 2)}
        for r in y_cat_rows if float(r["amt"] or 0) > 0
    ]
    use_ar = ar_m_amt > 0
    return {
        "today": today.isoformat(),
        "yesterday_categories": y_categories,
        "yesterday": yesterday.isoformat(),
        "month_label": f"{today.month:02d}/{today.year + 543}",
        "source": "ar" if use_ar else "stock_out",
        "source_label": "ยอดใบแจ้งหนี้" if use_ar else "ยอดขายจากตัดสต็อก",
        "yesterday_sales": round(ar_y_amt if use_ar else out_y_amt, 2),
        "mtd_sales": round(ar_m_amt if use_ar else out_m_amt, 2),
        "yesterday_qty": out_y_qty,
        "mtd_qty": out_m_qty,
        "by_user_id": out_by_uid,
        "by_username": ar_by_username,
    }


def _pick_quote(quotes: list[str], today: date) -> str:
    if not quotes:
        return DEFAULT_QUOTES[0]
    idx = today.timetuple().tm_yday % len(quotes)
    return quotes[idx]


async def run_daily_sales_push(
    line_client: Any,
    *,
    trigger: str = "cron",
    now_dt: datetime | None = None,
    force_test_user: dict[str, Any] | None = None,
    base_url: str = "",
) -> dict[str, Any]:
    """Idempotent daily 09:24 sales-motivation push (or immediate single-user test push)."""
    from app import flex

    now = (now_dt or now_bkk()).astimezone(BKK_TZ)
    today = now.date()
    today_str = today.isoformat()
    cfg = await get_push_settings()

    if force_test_user is not None:
        recipients = [force_test_user] if (force_test_user.get("line_user_id") or "").strip() else []
        if not recipients:
            return {"ok": False, "status": "no_line_linked", "message": "บัญชีของคุณยังไม่ได้เชื่อมต่อ LINE"}
    else:
        if not cfg.get("enabled"):
            return {"ok": True, "status": "disabled", "date": today_str}
        if today.weekday() not in (cfg.get("days") or []):
            return {"ok": True, "status": "day_disabled", "date": today_str}
        send_time = str(cfg.get("send_time") or "09:24")
        if now.strftime("%H:%M") < send_time:
            return {"ok": True, "status": "not_due_yet", "date": today_str, "send_time": send_time, "now": now.strftime("%H:%M")}

        # DB-level advisory lock + unique day marker in chatbot_logs to prevent double-sends across workers
        async with db._get_pool().connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('daily_sales_push:' || %s))",
                    (today_str,),
                )
                existing = await (await conn.execute(
                    "SELECT id FROM chatbot_logs WHERE response_type = %s AND raw_query = %s LIMIT 1",
                    (SALES_PUSH_LOCK_EVENT, today_str),
                )).fetchone()
                if existing:
                    return {"ok": True, "status": "already_sent", "date": today_str}
                await conn.execute(
                    "INSERT INTO chatbot_logs (raw_query, response_type) VALUES (%s, %s)",
                    (today_str, SALES_PUSH_LOCK_EVENT),
                )

        recipients = await get_eligible_push_recipients(cfg)

    await permissions.ensure_loaded()
    stats = await compute_sales_stats(today)
    quote = _pick_quote(cfg.get("quotes") or DEFAULT_QUOTES, today)

    # Pre-load today's trip plans for all users
    trips_data = await list_trip_plans(date_from=today_str, date_to=today_str, include_cancelled=False, enrich_attendance=False)
    plans_by_uid: dict[int, list[dict[str, Any]]] = {}
    for p in trips_data["plans"]:
        plans_by_uid.setdefault(int(p["user_id"]), []).append(p)

    # Pre-load today's active promotions (max 4, prioritizing ending-soon & new)
    active_promos = await get_daily_push_promotions(today_str=today_str, limit=4)

    sent = 0
    failed = 0
    recipient_names: list[str] = []

    for u in recipients:
        lid = str(u.get("line_user_id") or "").strip()
        if not lid:
            continue
        uid = int(u["id"])
        uname = str(u.get("username") or "")

        # Respect permissions: sales figures only if user can view summary/ar/quotes/sales role, never cost
        can_sales_stats = (
            u.get("role") in ("admin", "sales")
            or permissions.can(u, "stock.summary")
            or permissions.can(u, "ar.view")
        )
        can_trips = permissions.can(u, "trips.own")
        can_promos = permissions.can(u, "promo.view")

        own_mtd = 0.0
        if stats["source"] == "ar":
            own_mtd = float(stats["by_username"].get(uname, 0.0))
        else:
            own_mtd = float(stats["by_user_id"].get(uid, 0.0))

        user_plans = plans_by_uid.get(uid, []) if can_trips else []
        user_promos = active_promos if can_promos else []

        msg = flex.daily_sales_push_card(
            user_name=str(u.get("full_name") or uname or "ทีมงาน"),
            date_label=format_thai_date(today_str),
            quote=quote,
            sales_stats=stats if can_sales_stats else None,
            own_mtd=own_mtd if can_sales_stats else None,
            today_plans=user_plans,
            promotions=user_promos,
            trips_url=f"{base_url.rstrip('/')}/liff/trips" if base_url else None,
            promos_url=f"{base_url.rstrip('/')}/liff/promotions" if base_url else None,
        )

        ok = False
        if line_client is not None:
            try:
                ok = await line_client.push_message(lid, [msg])
            except Exception:
                log.exception("daily sales push failed for user_id=%s", uid)
                ok = False
        if ok:
            sent += 1
            recipient_names.append(str(u.get("full_name") or uname))
        else:
            failed += 1

    log_entry = {
        "date": today_str,
        "sent_at": now.isoformat(),
        "trigger": "test" if force_test_user is not None else trigger,
        "sent": sent,
        "failed": failed,
        "total_recipients": len(recipients),
        "recipients": recipient_names[:20],
        "quote": quote[:160],
        "promo_count": len(active_promos),
    }
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (
            int(force_test_user["id"]) if force_test_user else None,
            json.dumps(log_entry, ensure_ascii=False)[:4000],
            SALES_PUSH_LOG_EVENT,
        ),
    )

    return {
        "ok": True,
        "status": "sent" if force_test_user is None else "test_sent",
        "date": today_str,
        "trigger": log_entry["trigger"],
        "sent": sent,
        "failed": failed,
        "total_recipients": len(recipients),
    }


async def send_promo_blast(
    promo_id: str,
    actor: dict[str, Any],
    line_client: Any,
    *,
    base_url: str = "",
) -> dict[str, Any]:
    """Send an immediate LINE push for a specific promotion to all active staff with promo.view."""
    from app import flex

    pid = str(promo_id or "").strip().upper()
    promos = await list_promotions(active_only=False)
    promo = next((p for p in promos if p["promo_id"] == pid), None)
    if not promo:
        raise SalesSuiteError("ไม่พบโปรโมชั่นนี้", 404)
    if promo.get("status") == "draft":
        raise SalesSuiteError("โปรโมชั่นนี้ยังเป็นฉบับร่าง กรุณาเผยแพร่ก่อนส่งแจ้งเตือน", 400)

    await permissions.ensure_loaded()
    all_users = await db.list_active_line_users()
    recipients = [u for u in all_users if permissions.can(u, "promo.view")]

    msg = flex.promo_blast_card(
        promo,
        promos_url=f"{base_url.rstrip('/')}/liff/promotions" if base_url else None,
    )

    sent = 0
    failed = 0
    for u in recipients:
        lid = str(u.get("line_user_id") or "").strip()
        if not lid:
            continue
        ok = False
        if line_client is not None:
            try:
                ok = await line_client.push_message(lid, [msg])
            except Exception:
                ok = False
        if ok:
            sent += 1
        else:
            failed += 1

    now = now_bkk()
    entry = {
        "date": now.date().isoformat(),
        "sent_at": now.isoformat(),
        "trigger": "promo_blast",
        "promo_id": pid,
        "promo_title": promo["title"],
        "sent": sent,
        "failed": failed,
        "total_recipients": len(recipients),
        "by": str(actor.get("username") or ""),
    }
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (int(actor["id"]), json.dumps(entry, ensure_ascii=False)[:4000], PROMO_PUSH_LOG),
    )
    usage = await get_monthly_push_usage()
    return {
        "ok": True,
        "promo_id": pid,
        "sent": sent,
        "failed": failed,
        "total_recipients": len(recipients),
        "usage": usage,
    }
