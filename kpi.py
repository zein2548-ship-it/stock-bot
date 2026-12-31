"""UO-47 & UO-48: Shipping KPI, All-Menu KPI Dashboard, and Daily Sales Report by Category.

All new settings/targets are stored in chatbot_logs (no SQL migrations):
  * kpi_settings  latest row wins (work start time, sales targets by user/group, visit & photo targets)
"""
from __future__ import annotations
from . import branches

import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app import attendance, db, permissions, sales_suite

BKK_TZ = timezone(timedelta(hours=7))
KPI_SETTINGS_EVENT = "kpi_settings"

DEFAULT_KPI_SETTINGS: dict[str, Any] = {
    "work_start_time": "08:30",
    "daily_visits_target": 3,
    "shipping_photo_target_pct": 100.0,
    "monthly_sales_targets_by_user": {},
    "monthly_sales_targets_by_group": {},
}


def now_bkk() -> datetime:
    return datetime.now(BKK_TZ)


def today_bkk() -> date:
    return now_bkk().date()


def _r2(v: float | int | None) -> float:
    return round(float(v or 0.0), 2)


def _pct(num: float, den: float) -> float | None:
    if not den:
        return None
    return round((float(num) / float(den)) * 100.0, 1)


def _parse_iso(val: Any) -> datetime | None:
    if not val:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    s = str(val).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _bkk_date_str(val: Any) -> str:
    dt = _parse_iso(val)
    if dt is not None:
        return dt.astimezone(BKK_TZ).date().isoformat()
    s = str(val or "").strip()
    return s[:10] if len(s) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", s) else ""


def resolve_period(
    period: str | None = "month",
    date_from: str | None = None,
    date_to: str | None = None,
    now_dt: datetime | None = None,
) -> tuple[str, str, str, str]:
    """Return (period_key, start_iso_date, end_iso_date, thai_label)."""
    cur = (now_dt or now_bkk()).astimezone(BKK_TZ).date()
    p = (period or "month").strip().lower()
    if p == "custom" and date_from and date_to:
        d1 = date.fromisoformat(str(date_from).strip()[:10])
        d2 = date.fromisoformat(str(date_to).strip()[:10])
        if d2 < d1:
            d1, d2 = d2, d1
        return "custom", d1.isoformat(), d2.isoformat(), f"กำหนดเอง ({d1.isoformat()} ถึง {d2.isoformat()})"
    if p == "week":
        mon = cur - timedelta(days=cur.weekday())
        sun = mon + timedelta(days=6)
        return "week", mon.isoformat(), sun.isoformat(), f"รายสัปดาห์ ({mon.isoformat()} – {sun.isoformat()})"
    if p == "year":
        d1 = date(cur.year, 1, 1)
        d2 = date(cur.year, 12, 31)
        return "year", d1.isoformat(), d2.isoformat(), f"รายปี (พ.ศ. {cur.year + 543})"
    # default: month
    d1 = cur.replace(day=1)
    next_m = date(cur.year + (1 if cur.month == 12 else 0), 1 if cur.month == 12 else cur.month + 1, 1)
    d2 = next_m - timedelta(days=1)
    return "month", d1.isoformat(), d2.isoformat(), f"รายเดือน ({d1.strftime('%m')}/{cur.year + 543})"


def parse_thai_or_iso_date(raw: str | None, fallback: date | None = None) -> str:
    """Parse YYYY-MM-DD, DD/MM/YYYY, or DD/MM/2569 (Buddhist year)."""
    base = fallback or today_bkk()
    s = (raw or "").strip()
    if not s:
        return base.isoformat()
    if s in ("วันนี้", "today"):
        return base.isoformat()
    if s in ("เมื่อวาน", "yesterday"):
        return (base - timedelta(days=1)).isoformat()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y > 2400:
            y -= 543
        return date(y, mo, d).isoformat()
    m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y > 2400:
            y -= 543
        return date(y, mo, d).isoformat()
    raise ValueError("รูปแบบวันที่ไม่ถูกต้อง (ใช้ YYYY-MM-DD หรือ วัน/เดือน/ปี)")


# ==================================================================
# KPI SETTINGS / TARGETS (stored in chatbot_logs)
# ==================================================================
async def get_kpi_settings() -> dict[str, Any]:
    row = await db.fetch_one(
        "SELECT raw_query, created_at FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 1",
        (KPI_SETTINGS_EVENT,),
    )
    out = json.loads(json.dumps(DEFAULT_KPI_SETTINGS))
    if row:
        try:
            d = json.loads(row["raw_query"] or "{}")
            if isinstance(d, dict):
                if isinstance(d.get("work_start_time"), str) and re.fullmatch(r"\d{2}:\d{2}", d["work_start_time"]):
                    out["work_start_time"] = d["work_start_time"]
                if d.get("daily_visits_target") is not None:
                    out["daily_visits_target"] = max(0, int(d["daily_visits_target"]))
                if d.get("shipping_photo_target_pct") is not None:
                    out["shipping_photo_target_pct"] = max(0.0, min(100.0, float(d["shipping_photo_target_pct"])))
                if isinstance(d.get("monthly_sales_targets_by_user"), dict):
                    out["monthly_sales_targets_by_user"] = {
                        str(k): _r2(v) for k, v in d["monthly_sales_targets_by_user"].items()
                        if v not in (None, "") and float(v) >= 0
                    }
                if isinstance(d.get("monthly_sales_targets_by_group"), dict):
                    out["monthly_sales_targets_by_group"] = {
                        str(k): _r2(v) for k, v in d["monthly_sales_targets_by_group"].items()
                        if v not in (None, "") and float(v) >= 0
                    }
                out["updated_by"] = d.get("updated_by")
                out["updated_at"] = d.get("updated_at")
        except Exception:
            pass
    return out


async def save_kpi_settings(actor: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    cur = await get_kpi_settings()
    if "work_start_time" in fields and fields["work_start_time"] is not None:
        ws = str(fields["work_start_time"]).strip()
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", ws):
            raise ValueError("เวลาเข้างานต้องอยู่ในรูปแบบ HH:MM เช่น 08:30")
        cur["work_start_time"] = ws
    if "daily_visits_target" in fields and fields["daily_visits_target"] not in (None, ""):
        try:
            dv = int(fields["daily_visits_target"])
        except (TypeError, ValueError):
            raise ValueError("เป้าจำนวนเช็คอินลูกค้า/วันต้องเป็นจำนวนเต็ม") from None
        if dv < 0 or dv > 100:
            raise ValueError("เป้าจำนวนเช็คอินลูกค้า/วันต้องอยู่ระหว่าง 0–100")
        cur["daily_visits_target"] = dv
    if "shipping_photo_target_pct" in fields and fields["shipping_photo_target_pct"] not in (None, ""):
        try:
            sp = float(fields["shipping_photo_target_pct"])
        except (TypeError, ValueError):
            raise ValueError("เป้าความครบถ้วนรูปจัดส่งต้องเป็นตัวเลข") from None
        if sp < 0 or sp > 100:
            raise ValueError("เป้าความครบถ้วนรูปจัดส่งต้องอยู่ระหว่าง 0–100")
        cur["shipping_photo_target_pct"] = round(sp, 1)
    if isinstance(fields.get("monthly_sales_targets_by_user"), dict):
        cleaned_u: dict[str, float] = {}
        for k, v in fields["monthly_sales_targets_by_user"].items():
            if v in (None, ""):
                continue
            fv = float(v)
            if fv < 0:
                raise ValueError("เป้ายอดขายต้องไม่ติดลบ")
            if fv > 0:
                cleaned_u[str(k).strip()] = _r2(fv)
        cur["monthly_sales_targets_by_user"] = cleaned_u
    if isinstance(fields.get("monthly_sales_targets_by_group"), dict):
        cleaned_g: dict[str, float] = {}
        for k, v in fields["monthly_sales_targets_by_group"].items():
            if v in (None, ""):
                continue
            fv = float(v)
            if fv < 0:
                raise ValueError("เป้ายอดขายต้องไม่ติดลบ")
            if fv > 0:
                cleaned_g[str(k).strip()] = _r2(fv)
        cur["monthly_sales_targets_by_group"] = cleaned_g
    cur["updated_by"] = actor.get("username")
    cur["updated_at"] = now_bkk().isoformat()
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (int(actor["id"]), json.dumps(cur, ensure_ascii=False), KPI_SETTINGS_EVENT),
    )
    return cur


# ==================================================================
# A) SHIPPING KPI (UO-47)
# ==================================================================
def _first_status_ts(sh: dict[str, Any], statuses: tuple[str, ...]) -> datetime | None:
    for h in sh.get("history") or []:
        if h.get("status") in statuses:
            dt = _parse_iso(h.get("at"))
            if dt:
                return dt
    return None


def _shipment_packers(sh: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for h in sh.get("history") or []:
        if h.get("status") in ("packing", "ready_to_ship") or (h.get("event") == "photo_add" and h.get("kind") == "packing"):
            nm = str(h.get("by_name") or h.get("by") or "").strip()
            if nm and nm not in names:
                names.append(nm)
    return names


async def compute_shipping_kpi(
    *,
    period: str | None = "month",
    date_from: str | None = None,
    date_to: str | None = None,
    warehouse_code: str | None = None,
    visible_warehouses: set[str] | None = None,
    branch_code: str | None = None,
    visible_branches: set[str] | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    await branches.ensure_loaded()
    pkey, d1, d2, label = resolve_period(period, date_from, date_to, now_dt=now_dt)
    wh_filter = (warehouse_code or "").strip().upper()
    br_filter = branches._clean_code(branch_code) if branch_code and branch_code.lower() != "all" else ""
    rows, _ = await db.list_shipments()

    matched: list[dict[str, Any]] = []
    for sh in rows:
        cd = _bkk_date_str(sh.get("created_at"))
        if not cd or cd < d1 or cd > d2:
            continue
        wh = str(sh.get("warehouse_code") or "").strip().upper()
        if visible_warehouses is not None and wh and wh not in visible_warehouses:
            continue
        if wh_filter and wh != wh_filter:
            continue
        bc = branches.normalize_branch_code(sh.get("branch_code"))
        if visible_branches is not None and bc not in visible_branches:
            continue
        if br_filter and bc != br_filter:
            continue
        matched.append(sh)

    total_bills = len(matched)
    total_amount = 0.0
    bills_with_amount = 0
    total_boxes = 0
    delivered = 0
    pending = 0
    issue = 0
    bill_photo_ok = 0
    packing_photo_ok = 0
    pod_photo_ok = 0
    pod_delivered_ok = 0
    box_mismatch_count = 0
    expected_tracked = 0
    on_time_count = 0

    lt_c2p: list[float] = []
    lt_p2d: list[float] = []
    lt_d2del: list[float] = []
    lt_c2del: list[float] = []

    by_driver: dict[str, dict[str, Any]] = {}
    by_packer: dict[str, dict[str, Any]] = {}
    by_creator: dict[str, dict[str, Any]] = {}
    by_warehouse: dict[str, dict[str, Any]] = {}
    trend_map: dict[str, dict[str, Any]] = {}

    def _acc(bucket_map: dict[str, dict[str, Any]], key: str, amt: float, boxes: int, is_del: bool) -> None:
        b = bucket_map.setdefault(key, {"name": key, "bills": 0, "delivered": 0, "amount": 0.0, "boxes": 0})
        b["bills"] += 1
        if is_del:
            b["delivered"] += 1
        b["amount"] = _r2(b["amount"] + amt)
        b["boxes"] += boxes

    use_monthly_trend = (pkey == "year") or ((date.fromisoformat(d2) - date.fromisoformat(d1)).days > 45)

    for sh in matched:
        st = sh.get("status") or "pending_pack"
        is_del = st == "delivered"
        if is_del:
            delivered += 1
        elif st == "issue":
            issue += 1
        else:
            pending += 1

        raw_amt = sh.get("bill_amount")
        amt = 0.0
        if raw_amt is not None and raw_amt != "":
            try:
                amt = float(raw_amt)
                bills_with_amount += 1
            except (TypeError, ValueError):
                amt = 0.0
        total_amount = _r2(total_amount + amt)
        boxes = db.shipment_box_count(sh)
        total_boxes += boxes

        if sh.get("bill_photos"):
            bill_photo_ok += 1
        if sh.get("packing_photos"):
            packing_photo_ok += 1
        if sh.get("pod_photos"):
            pod_photo_ok += 1
            if is_del:
                pod_delivered_ok += 1
        if db.shipment_box_mismatch(sh):
            box_mismatch_count += 1

        # Lead times
        t_create = _parse_iso(sh.get("created_at"))
        t_pack = _first_status_ts(sh, ("packing", "ready_to_ship"))
        t_disp = _first_status_ts(sh, ("in_transit",))
        t_del = _first_status_ts(sh, ("delivered",))
        if t_create and t_pack and t_pack >= t_create:
            lt_c2p.append((t_pack - t_create).total_seconds() / 3600.0)
        if t_pack and t_disp and t_disp >= t_pack:
            lt_p2d.append((t_disp - t_pack).total_seconds() / 3600.0)
        if t_disp and t_del and t_del >= t_disp:
            lt_d2del.append((t_del - t_disp).total_seconds() / 3600.0)
        if t_create and t_del and t_del >= t_create:
            lt_c2del.append((t_del - t_create).total_seconds() / 3600.0)

        exp = str(sh.get("expected_date") or "").strip()[:10]
        if exp and is_del and t_del:
            expected_tracked += 1
            if t_del.astimezone(BKK_TZ).date().isoformat() <= exp:
                on_time_count += 1

        drv = str(sh.get("carrier_or_driver") or "").strip() or "ไม่ระบุคนขับ/ขนส่ง"
        _acc(by_driver, drv, amt, boxes, is_del)
        packers = _shipment_packers(sh) or ["ไม่ระบุผู้แพ็ก"]
        for pk in packers:
            _acc(by_packer, pk, amt, boxes, is_del)
        creator = str(sh.get("created_by") or "").strip() or "ไม่ระบุผู้สร้าง"
        _acc(by_creator, creator, amt, boxes, is_del)
        wh = str(sh.get("warehouse_code") or "").strip().upper() or "ไม่ระบุคลัง"
        _acc(by_warehouse, wh, amt, boxes, is_del)

        cd = _bkk_date_str(sh.get("created_at"))
        tkey = cd[:7] if use_monthly_trend else cd
        tb = trend_map.setdefault(tkey, {"label": tkey, "bills": 0, "amount": 0.0, "boxes": 0})
        tb["bills"] += 1
        tb["amount"] = _r2(tb["amount"] + amt)
        tb["boxes"] += boxes

    def _avg(vals: list[float]) -> float | None:
        return round(sum(vals) / len(vals), 2) if vals else None

    def _sorted_breakdown(m: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(m.values(), key=lambda x: (-x["amount"], -x["bills"], x["name"]))

    return {
        "period": pkey,
        "date_from": d1,
        "date_to": d2,
        "period_label": label,
        "summary": {
            "total_bills": total_bills,
            "bills_with_amount": bills_with_amount,
            "total_amount": _r2(total_amount),
            "avg_amount_per_bill": _r2(total_amount / total_bills) if total_bills else 0.0,
            "avg_amount_priced": _r2(total_amount / bills_with_amount) if bills_with_amount else 0.0,
            "total_boxes": total_boxes,
            "delivered": delivered,
            "pending": pending,
            "issue": issue,
            "cancelled": 0,
            "box_mismatch_count": box_mismatch_count,
        },
        "on_time": {
            "tracked_count": expected_tracked,
            "on_time_count": on_time_count,
            "late_count": max(0, expected_tracked - on_time_count),
            "rate_pct": _pct(on_time_count, expected_tracked),
        },
        "lead_times": {
            "created_to_packed_hrs": _avg(lt_c2p),
            "packed_to_dispatched_hrs": _avg(lt_p2d),
            "dispatched_to_delivered_hrs": _avg(lt_d2del),
            "created_to_delivered_hrs": _avg(lt_c2del),
        },
        "completeness": {
            "bill_photo_count": bill_photo_ok,
            "bill_photo_rate_pct": _pct(bill_photo_ok, total_bills),
            "packing_photo_count": packing_photo_ok,
            "packing_photo_rate_pct": _pct(packing_photo_ok, total_bills),
            "pod_photo_count": pod_photo_ok,
            "pod_photo_rate_pct": _pct(pod_photo_ok, total_bills),
            "pod_delivered_rate_pct": _pct(pod_delivered_ok, delivered),
        },
        "by_driver": _sorted_breakdown(by_driver),
        "by_packer": _sorted_breakdown(by_packer),
        "by_creator": _sorted_breakdown(by_creator),
        "by_warehouse": _sorted_breakdown(by_warehouse),
        "trend": [trend_map[k] for k in sorted(trend_map.keys())],
        "bills": [
            {
                "shipment_id": sh.get("shipment_id"),
                "ref_no": sh.get("ref_no"),
                "created_date": _bkk_date_str(sh.get("created_at")),
                "customer_name": sh.get("customer_name") or sh.get("project_name") or "",
                "status_label": db.SHIPMENT_STATUS_TH.get(sh.get("status") or "pending_pack", ""),
                "bill_amount": sh.get("bill_amount"),
                "box_count": db.shipment_box_count(sh),
                "boxes_received": sh.get("boxes_received"),
                "box_mismatch": db.shipment_box_mismatch(sh),
                "carrier_or_driver": sh.get("carrier_or_driver") or "",
                "created_by": sh.get("created_by") or "",
                "warehouse_code": sh.get("warehouse_code") or "",
                "bill_photos": len(sh.get("bill_photos") or []),
                "packing_photos": len(sh.get("packing_photos") or []),
                "pod_photos": len(sh.get("pod_photos") or []),
            }
            for sh in matched
        ],
    }


def shipping_kpi_export_rows(kpi_data: dict[str, Any]) -> tuple[list[str], list[list[Any]]]:
    headers = [
        "รหัสจัดส่ง", "วันที่สร้าง", "เลขที่เอกสาร", "ลูกค้า / โครงการ", "สถานะ",
        "ยอดเงินรวมบิล (บาท)", "จำนวนกล่อง", "กล่องที่ได้รับ", "กล่องไม่ตรง",
        "คนขับ / ขนส่ง", "ผู้สร้าง", "คลัง", "รูปบิล", "รูปแพ็ก", "รูป POD",
    ]
    rows: list[list[Any]] = []
    for b in kpi_data.get("bills") or []:
        rows.append([
            b.get("shipment_id") or "",
            b.get("created_date") or "",
            b.get("ref_no") or "",
            b.get("customer_name") or "",
            b.get("status_label") or "",
            b.get("bill_amount") if b.get("bill_amount") is not None else "",
            b.get("box_count") or 1,
            b.get("boxes_received") if b.get("boxes_received") is not None else "",
            "ใช่" if b.get("box_mismatch") else "ไม่",
            b.get("carrier_or_driver") or "",
            b.get("created_by") or "",
            b.get("warehouse_code") or "",
            b.get("bill_photos") or 0,
            b.get("packing_photos") or 0,
            b.get("pod_photos") or 0,
        ])
    return headers, rows


# ==================================================================
# C) DAILY SALES REPORT BY CATEGORY (UO-48)
# ==================================================================
async def compute_daily_sales_report(
    *,
    report_date: str | None = None,
    user: dict[str, Any] | None = None,
    can_view_all: bool = False,
    group: str | None = None,
    filter_user_id: int | None = None,
    warehouse_code: str | None = None,
    visible_warehouses: set[str] | None = None,
    branch_code: str | None = None,
    visible_branches: set[str] | None = None,
    can_view_cost: bool = False,
) -> dict[str, Any]:
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    d_str = parse_thai_or_iso_date(report_date)
    d_obj = date.fromisoformat(d_str)
    start_ts = datetime(d_obj.year, d_obj.month, d_obj.day, tzinfo=BKK_TZ)
    end_ts = start_ts + timedelta(days=1)

    selected_group = (group or "").strip()
    if selected_group == "all":
        selected_group = ""
    if can_view_all and selected_group:
        valid_keys = {g["key"] for g in sales_suite.trip_groups()}
        if selected_group not in valid_keys:
            raise ValueError("ไม่พบกลุ่ม / ตำแหน่งที่เลือก")

    wh_filter = (warehouse_code or "").strip().upper()
    params: list[Any] = [start_ts, end_ts]
    where = ["m.movement_type = 'OUT'", "m.created_at >= %s", "m.created_at < %s"]
    if not can_view_all:
        where.append("m.created_by = %s")
        params.append(int((user or {}).get("id") or 0))
    elif filter_user_id is not None:
        where.append("m.created_by = %s")
        params.append(int(filter_user_id))
    if visible_warehouses is not None:
        if not visible_warehouses:
            where.append("FALSE")
        else:
            where.append("upper(w.code) = ANY(%s)")
            params.append(sorted(visible_warehouses))
    br_filter = branches._clean_code(branch_code) if branch_code and branch_code.lower() != "all" else ""
    if br_filter:
        br_whs = branches.warehouses_for_branch(br_filter)
        if br_whs:
            where.append("upper(w.code) = ANY(%s)")
            params.append(sorted(br_whs))
    elif visible_branches is not None:
        if not visible_branches:
            where.append("FALSE")
        else:
            linked: set[str] = set()
            for _bc in visible_branches:
                linked |= branches.warehouses_for_branch(_bc)
            if linked:
                where.append("upper(w.code) = ANY(%s)")
                params.append(sorted(linked))
    if wh_filter:
        where.append("upper(w.code) = %s")
        params.append(wh_filter)

    rows = await db.fetch_all(
        f"""
        SELECT m.id, m.created_by AS user_id, u.username, u.full_name, u.role,
               COALESCE(c.id, 0) AS category_id,
               COALESCE(c.name, 'ไม่ระบุหมวด') AS category_name,
               p.id AS product_id,
               ABS(m.qty_change) AS qty,
               COALESCE(p.sale_price, 0) AS sale_price,
               w.code AS warehouse_code
        FROM stock_movements m
        JOIN products p ON p.id = m.product_id
        LEFT JOIN categories c ON c.id = p.category_id
        JOIN warehouses w ON w.id = m.warehouse_id
        JOIN users u ON u.id = m.created_by
        WHERE {' AND '.join(where)}
        ORDER BY m.id ASC
        """,
        tuple(params),
    )

    cat_totals: dict[str, dict[str, Any]] = {}
    group_map: dict[str, dict[str, Any]] = {}
    grand_qty = 0
    grand_amount = 0.0
    grand_cost = 0.0
    tx_count = 0

    cost_map = await db.latest_costs() if can_view_cost else {}

    for r in rows:
        u_info = {"id": int(r["user_id"]), "role": r["role"]}
        g = sales_suite.trip_user_group(u_info)
        if can_view_all and selected_group and g["key"] != selected_group:
            continue

        qty = int(r["qty"] or 0)
        amt = _r2(qty * float(r["sale_price"] or 0))
        cp = float((cost_map.get(int(r["product_id"])) or {}).get("cost_price") or 0) if can_view_cost else 0.0
        cost = _r2(qty * cp)
        cname = str(r["category_name"] or "ไม่ระบุหมวด")
        cid = int(r["category_id"] or 0)

        tx_count += 1
        grand_qty += qty
        grand_amount = _r2(grand_amount + amt)
        grand_cost = _r2(grand_cost + cost)

        ct = cat_totals.setdefault(cname, {"category_id": cid, "category_name": cname, "qty": 0, "amount": 0.0, "_cost": 0.0})
        ct["qty"] += qty
        ct["amount"] = _r2(ct["amount"] + amt)
        ct["_cost"] = _r2(ct["_cost"] + cost)

        grp = group_map.setdefault(g["key"], {
            "group_key": g["key"], "group_name": g["name"], "group_type": g["type"],
            "qty": 0, "amount": 0.0, "_cost": 0.0, "_cats": {}, "_people": {},
        })
        grp["qty"] += qty
        grp["amount"] = _r2(grp["amount"] + amt)
        grp["_cost"] = _r2(grp["_cost"] + cost)
        gc = grp["_cats"].setdefault(cname, {"category_id": cid, "category_name": cname, "qty": 0, "amount": 0.0, "_cost": 0.0})
        gc["qty"] += qty
        gc["amount"] = _r2(gc["amount"] + amt)
        gc["_cost"] = _r2(gc["_cost"] + cost)

        uid = int(r["user_id"])
        peep = grp["_people"].setdefault(uid, {
            "user_id": uid, "username": r["username"],
            "full_name": r.get("full_name") or r["username"],
            "qty": 0, "amount": 0.0, "_cost": 0.0, "_cats": {},
        })
        peep["qty"] += qty
        peep["amount"] = _r2(peep["amount"] + amt)
        peep["_cost"] = _r2(peep["_cost"] + cost)
        pc = peep["_cats"].setdefault(cname, {"category_id": cid, "category_name": cname, "qty": 0, "amount": 0.0, "_cost": 0.0})
        pc["qty"] += qty
        pc["amount"] = _r2(pc["amount"] + amt)
        pc["_cost"] = _r2(pc["_cost"] + cost)

    def _strip_cost(item: dict[str, Any]) -> dict[str, Any]:
        c = item.pop("_cost", 0.0)
        if can_view_cost:
            item["cost_total"] = _r2(c)
            item["profit"] = _r2(item["amount"] - c)
        return item

    by_category = sorted([_strip_cost(v) for v in cat_totals.values()], key=lambda x: (-x["amount"], -x["qty"], x["category_name"]))
    by_group: list[dict[str, Any]] = []
    for grp in sorted(group_map.values(), key=lambda x: (-x["amount"], x["group_name"])):
        g_cats = sorted([_strip_cost(v) for v in grp.pop("_cats").values()], key=lambda x: (-x["amount"], x["category_name"]))
        people = []
        for p in sorted(grp.pop("_people").values(), key=lambda x: (-x["amount"], x["full_name"])):
            p["categories"] = sorted([_strip_cost(v) for v in p.pop("_cats").values()], key=lambda x: (-x["amount"], x["category_name"]))
            people.append(_strip_cost(p))
        grp["categories"] = g_cats
        grp["salespeople"] = people
        by_group.append(_strip_cost(grp))

    grand: dict[str, Any] = {
        "qty": grand_qty,
        "amount": _r2(grand_amount),
        "transactions": tx_count,
    }
    if can_view_cost:
        grand["cost_total"] = _r2(grand_cost)
        grand["profit"] = _r2(grand_amount - grand_cost)

    return {
        "date": d_str,
        "date_thai": sales_suite.format_thai_date(d_str),
        "can_view_all": can_view_all,
        "can_view_cost": can_view_cost,
        "grand_total": grand,
        "by_category": by_category,
        "by_group": by_group,
        "attribution_note": (
            "ยอดขายคำนวณจากรายการตัดสต็อกออก (stock_movements ประเภท OUT) คูณราคาขาย (sale_price) "
            "โดยผูกยอดกับผู้ทำรายการตัดสต็อก (created_by) และแยกตามหมวดหมู่สินค้าปัจจุบัน"
        ),
    }


def daily_sales_export_rows(report: dict[str, Any], can_view_cost: bool = False) -> tuple[list[str], list[list[Any]]]:
    headers = ["วันที่", "กลุ่ม / ตำแหน่ง", "พนักงานขาย", "หมวดสินค้า", "จำนวน (ชิ้น/กล่อง)", "ยอดขาย (บาท)"]
    if can_view_cost:
        headers += ["ต้นทุนรวม (บาท)", "กำไรขั้นต้น (บาท)"]
    rows: list[list[Any]] = []
    d = report.get("date") or ""
    for grp in report.get("by_group") or []:
        for p in grp.get("salespeople") or []:
            for c in p.get("categories") or []:
                row = [d, grp["group_name"], p["full_name"], c["category_name"], c["qty"], c["amount"]]
                if can_view_cost:
                    row += [c.get("cost_total", 0.0), c.get("profit", 0.0)]
                rows.append(row)
    return headers, rows


async def compute_yesterday_category_summary(today_date: date | None = None) -> list[dict[str, Any]]:
    """Top 3 categories by yesterday's sales amount (for the 09:24 daily push)."""
    y = (today_date or today_bkk()) - timedelta(days=1)
    y_start = datetime(y.year, y.month, y.day, tzinfo=BKK_TZ)
    t_start = y_start + timedelta(days=1)
    rows = await db.fetch_all(
        """
        SELECT COALESCE(c.name, 'ไม่ระบุหมวด') AS category_name,
               COALESCE(SUM(ABS(m.qty_change)), 0) AS qty,
               COALESCE(SUM(ABS(m.qty_change) * COALESCE(p.sale_price, 0)), 0) AS amount
        FROM stock_movements m
        JOIN products p ON p.id = m.product_id
        LEFT JOIN categories c ON c.id = p.category_id
        WHERE m.movement_type = 'OUT' AND m.created_at >= %s AND m.created_at < %s
        GROUP BY COALESCE(c.name, 'ไม่ระบุหมวด')
        ORDER BY amount DESC, qty DESC
        LIMIT 3
        """,
        (y_start, t_start),
    )
    return [{"category_name": r["category_name"], "qty": int(r["qty"] or 0), "amount": _r2(r["amount"])} for r in rows if float(r["amount"] or 0) > 0]


# ==================================================================
# B) ALL-MENU KPI DASHBOARD (UO-47)
# ==================================================================
async def compute_all_kpi(
    *,
    period: str | None = "month",
    date_from: str | None = None,
    date_to: str | None = None,
    user: dict[str, Any] | None = None,
    can_view_all: bool = False,
    filter_user_id: int | None = None,
    group: str | None = None,
    warehouse_code: str | None = None,
    visible_warehouses: set[str] | None = None,
    branch_code: str | None = None,
    visible_branches: set[str] | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    pkey, d1, d2, label = resolve_period(period, date_from, date_to, now_dt=now_dt)
    cfg = await get_kpi_settings()

    selected_group = (group or "").strip()
    if selected_group == "all":
        selected_group = ""
    if can_view_all and selected_group:
        if selected_group not in {g["key"] for g in sales_suite.trip_groups()}:
            raise ValueError("ไม่พบกลุ่ม / ตำแหน่งที่เลือก")

    all_users = await db.fetch_all("SELECT id, username, full_name, role, is_active FROM users WHERE is_active ORDER BY id")
    user_map: dict[int, dict[str, Any]] = {}
    for u in all_users:
        ud = dict(u)
        ud["group"] = sales_suite.trip_user_group(ud)
        user_map[int(u["id"])] = ud

    if not can_view_all:
        my_id = int((user or {}).get("id") or 0)
        scoped_uids = {my_id} if my_id else set()
    else:
        scoped_uids = set(user_map.keys())
        if selected_group:
            scoped_uids = {uid for uid in scoped_uids if user_map[uid]["group"]["key"] == selected_group}
        if filter_user_id is not None:
            scoped_uids = {int(filter_user_id)} if int(filter_user_id) in scoped_uids else set()

    # Per-user KPI accumulators
    per_user: dict[int, dict[str, Any]] = {}
    for uid in sorted(scoped_uids):
        u = user_map.get(uid) or {"id": uid, "username": f"user-{uid}", "full_name": f"User {uid}", "role": "", "group": {"key": "", "name": ""}}
        per_user[uid] = {
            "user_id": uid,
            "username": u["username"],
            "full_name": u.get("full_name") or u["username"],
            "group_key": u["group"]["key"],
            "group_name": u["group"]["name"],
            "sales_amount": 0.0,
            "sales_qty": 0,
            "sales_target": _r2(cfg["monthly_sales_targets_by_user"].get(str(uid), 0.0)),
            "sales_achieved_pct": None,
            "clock_ins": 0,
            "on_time_clock_ins": 0,
            "on_time_pct": None,
            "work_hours": 0.0,
            "visits": 0,
            "flagged_checkins": 0,
            "trip_planned": 0,
            "trip_visited": 0,
            "trip_rate_pct": None,
            "stock_out": 0,
            "stock_in": 0,
            "stock_transfer": 0,
            "shipments_created": 0,
            "ocr_scans": 0,
        }

    # 1. Attendance
    att_rows = await attendance.list_checkins(date_from=d1, date_to=d2, include_voided=False, limit=5000)
    work_start = cfg["work_start_time"]
    clock_in_total = 0
    on_time_total = 0
    visits_total = 0
    flagged_total = 0
    ci_by_ud: dict[tuple[int, str], datetime] = {}
    co_by_ud: dict[tuple[int, str], datetime] = {}
    visit_days_by_u: dict[int, set[str]] = {}
    for rec in att_rows:
        uid = int(rec.get("user_id") or 0)
        if uid not in per_user:
            continue
        pu = per_user[uid]
        ctype = rec.get("checkin_type") or ""
        ts = _parse_iso(rec.get("server_ts"))
        dbkk = str(rec.get("date_bkk") or _bkk_date_str(rec.get("server_ts")))
        if rec.get("flagged") or rec.get("flags"):
            flagged_total += 1
            pu["flagged_checkins"] += 1
        if ctype == "clock_in":
            clock_in_total += 1
            pu["clock_ins"] += 1
            hhmm = attendance.format_hhmm(rec.get("server_ts"))
            if hhmm and hhmm <= work_start:
                on_time_total += 1
                pu["on_time_clock_ins"] += 1
            if ts and ((uid, dbkk) not in ci_by_ud or ts < ci_by_ud[(uid, dbkk)]):
                ci_by_ud[(uid, dbkk)] = ts
        elif ctype == "clock_out":
            if ts and ((uid, dbkk) not in co_by_ud or ts > co_by_ud[(uid, dbkk)]):
                co_by_ud[(uid, dbkk)] = ts
        elif ctype == "visit":
            visits_total += 1
            pu["visits"] += 1
            if dbkk:
                visit_days_by_u.setdefault(uid, set()).add(dbkk)

    paired_hours: list[float] = []
    for (uid, dbkk), t_in in ci_by_ud.items():
        t_out = co_by_ud.get((uid, dbkk))
        if t_out and t_out > t_in:
            hrs = min(24.0, (t_out - t_in).total_seconds() / 3600.0)
            paired_hours.append(hrs)
            per_user[uid]["work_hours"] = round(per_user[uid]["work_hours"] + hrs, 2)

    active_visit_days = sum(len(ds) for ds in visit_days_by_u.values())
    avg_visits_per_day = round(visits_total / active_visit_days, 2) if active_visit_days else 0.0

    # 2. Trip Plans
    trip_data = await sales_suite.list_trip_plans(date_from=d1, date_to=d2, include_cancelled=False, enrich_attendance=True)
    trip_planned = 0
    trip_visited = 0
    for p in trip_data.get("plans") or []:
        uid = int(p.get("user_id") or 0)
        if uid not in per_user:
            continue
        trip_planned += 1
        per_user[uid]["trip_planned"] += 1
        if p.get("actual_status") == "visited":
            trip_visited += 1
            per_user[uid]["trip_visited"] += 1

    # 3. Sales + Stock Ops from stock_movements
    d1_obj = date.fromisoformat(d1)
    d2_obj = date.fromisoformat(d2)
    start_ts = datetime(d1_obj.year, d1_obj.month, d1_obj.day, tzinfo=BKK_TZ)
    end_ts = datetime(d2_obj.year, d2_obj.month, d2_obj.day, tzinfo=BKK_TZ) + timedelta(days=1)
    wh_filter = (warehouse_code or "").strip().upper()
    m_where = ["m.created_at >= %s", "m.created_at < %s"]
    m_params: list[Any] = [start_ts, end_ts]
    if visible_warehouses is not None:
        if not visible_warehouses:
            m_where.append("FALSE")
        else:
            m_where.append("upper(w.code) = ANY(%s)")
            m_params.append(sorted(visible_warehouses))
    if wh_filter:
        m_where.append("upper(w.code) = %s")
        m_params.append(wh_filter)

    mv_rows = await db.fetch_all(
        f"""
        SELECT m.created_by AS user_id, m.movement_type,
               COUNT(*) AS cnt,
               COALESCE(SUM(ABS(m.qty_change)), 0) AS qty,
               COALESCE(SUM(ABS(m.qty_change) * COALESCE(p.sale_price, 0)), 0) AS amt
        FROM stock_movements m
        JOIN products p ON p.id = m.product_id
        JOIN warehouses w ON w.id = m.warehouse_id
        WHERE {' AND '.join(m_where)}
        GROUP BY m.created_by, m.movement_type
        """,
        tuple(m_params),
    )
    stock_counts = {"OUT": 0, "IN": 0, "TRANSFER": 0, "ADJUST": 0}
    total_sales_amt = 0.0
    total_sales_qty = 0
    sales_by_group: dict[str, dict[str, Any]] = {}
    for r in mv_rows:
        uid = int(r["user_id"] or 0)
        if uid not in per_user:
            continue
        mt = str(r["movement_type"] or "")
        cnt = int(r["cnt"] or 0)
        if mt in stock_counts:
            stock_counts[mt] += cnt
        if mt == "OUT":
            per_user[uid]["stock_out"] += cnt
            amt = _r2(r["amt"])
            qty = int(r["qty"] or 0)
            per_user[uid]["sales_amount"] = _r2(per_user[uid]["sales_amount"] + amt)
            per_user[uid]["sales_qty"] += qty
            total_sales_amt = _r2(total_sales_amt + amt)
            total_sales_qty += qty
        elif mt == "IN":
            per_user[uid]["stock_in"] += cnt
        elif mt == "TRANSFER":
            per_user[uid]["stock_transfer"] += cnt

    for pu in per_user.values():
        gk = pu["group_key"]
        gn = pu["group_name"]
        if gk:
            gb = sales_by_group.setdefault(gk, {
                "group_key": gk, "group_name": gn, "amount": 0.0, "qty": 0,
                "target": _r2(cfg["monthly_sales_targets_by_group"].get(gk, 0.0)), "achieved_pct": None,
            })
            gb["amount"] = _r2(gb["amount"] + pu["sales_amount"])
            gb["qty"] += pu["sales_qty"]
    for gb in sales_by_group.values():
        gb["achieved_pct"] = _pct(gb["amount"], gb["target"]) if gb["target"] > 0 else None

    # 4. Shipping KPI
    ship_kpi = await compute_shipping_kpi(
        period=pkey, date_from=d1, date_to=d2,
        warehouse_code=warehouse_code, visible_warehouses=visible_warehouses,
        branch_code=branch_code, visible_branches=visible_branches, now_dt=now_dt,
    )
    username_to_uid = {u["username"]: uid for uid, u in user_map.items()}
    for b in ship_kpi.get("bills") or []:
        cid = username_to_uid.get(b.get("created_by") or "")
        if cid in per_user:
            per_user[cid]["shipments_created"] += 1

    # 5. RMA turnaround
    rma_rows, _ = await db.list_rmas()
    rma_total = 0
    rma_resolved = 0
    rma_hrs: list[float] = []
    for r in rma_rows:
        cd = _bkk_date_str(r.get("created_at"))
        if not cd or cd < d1 or cd > d2:
            continue
        rma_total += 1
        if r.get("status") == "resolved":
            rma_resolved += 1
            t0 = _parse_iso(r.get("created_at"))
            t1 = _parse_iso(r.get("updated_at"))
            for h in reversed(r.get("history") or []):
                if h.get("status") == "resolved":
                    t1 = _parse_iso(h.get("at")) or t1
                    break
            if t0 and t1 and t1 >= t0:
                rma_hrs.append((t1 - t0).total_seconds() / 3600.0)

    # 6. Approvals turnaround (stocktakes + expense claims)
    st_rows, _ = await db.list_stocktakes()
    st_approved = 0
    st_hrs: list[float] = []
    for st in st_rows:
        cd = _bkk_date_str(st.get("created_at"))
        if not cd or cd < d1 or cd > d2:
            continue
        if st.get("status") == "approved":
            st_approved += 1
            t_sub = None
            t_app = None
            for h in st.get("history") or []:
                if h.get("status") == "submitted" and not t_sub:
                    t_sub = _parse_iso(h.get("at"))
                if h.get("status") == "approved":
                    t_app = _parse_iso(h.get("at"))
            t_sub = t_sub or _parse_iso(st.get("created_at"))
            if t_sub and t_app and t_app >= t_sub:
                st_hrs.append((t_app - t_sub).total_seconds() / 3600.0)

    exp_rows = await db.list_expense_claims(date_from=d1, date_to=d2)
    exp_approved = 0
    exp_hrs: list[float] = []
    for ex in exp_rows:
        if ex.get("status") in ("approved", "paid"):
            exp_approved += 1
            t0 = _parse_iso(ex.get("created_at"))
            t1 = None
            for h in ex.get("history") or []:
                if h.get("status") in ("approved", "paid") or h.get("event") in ("approve", "paid"):
                    t1 = _parse_iso(h.get("at"))
                    break
            if t0 and t1 and t1 >= t0:
                exp_hrs.append((t1 - t0).total_seconds() / 3600.0)

    all_app_hrs = st_hrs + exp_hrs

    # 7. OCR & Accounting
    ocr_rows = await db.fetch_all(
        """
        SELECT user_id, response_type, COUNT(*) AS cnt
        FROM chatbot_logs
        WHERE response_type IN (%s, %s) AND created_at >= %s AND created_at < %s
        GROUP BY user_id, response_type
        """,
        (db.OCR_SCAN_EVENT, db.ACCOUNTING_EVENT, start_ts, end_ts),
    )
    ocr_total = 0
    acct_total = 0
    for r in ocr_rows:
        uid = int(r["user_id"] or 0)
        if uid not in per_user:
            continue
        cnt = int(r["cnt"] or 0)
        if r["response_type"] == db.OCR_SCAN_EVENT:
            ocr_total += cnt
            per_user[uid]["ocr_scans"] += cnt
        else:
            acct_total += cnt

    # 8. Promotions
    promo_rows = await sales_suite.list_promotions(active_only=False)
    active_promos = [p for p in promo_rows if p.get("is_active_today")]

    # Finalize per-user percentages
    users_kpi: list[dict[str, Any]] = []
    for pu in per_user.values():
        pu["sales_achieved_pct"] = _pct(pu["sales_amount"], pu["sales_target"]) if pu["sales_target"] > 0 else None
        pu["on_time_pct"] = _pct(pu["on_time_clock_ins"], pu["clock_ins"])
        pu["trip_rate_pct"] = _pct(pu["trip_visited"], pu["trip_planned"])
        users_kpi.append(pu)
    users_kpi.sort(key=lambda x: (-x["sales_amount"], -x["visits"], x["full_name"]))

    return {
        "period": pkey,
        "date_from": d1,
        "date_to": d2,
        "period_label": label,
        "can_view_all": can_view_all,
        "settings": cfg,
        "attendance": {
            "clock_ins": clock_in_total,
            "on_time_clock_ins": on_time_total,
            "on_time_rate_pct": _pct(on_time_total, clock_in_total),
            "work_start_time": work_start,
            "avg_work_hours": round(sum(paired_hours) / len(paired_hours), 2) if paired_hours else None,
            "visits": visits_total,
            "avg_visits_per_day": avg_visits_per_day,
            "daily_visits_target": cfg["daily_visits_target"],
            "flagged_checkins": flagged_total,
        },
        "trips": {
            "planned": trip_planned,
            "visited": trip_visited,
            "visit_rate_pct": _pct(trip_visited, trip_planned),
        },
        "sales": {
            "total_amount": _r2(total_sales_amt),
            "total_qty": total_sales_qty,
            "by_group": sorted(sales_by_group.values(), key=lambda x: (-x["amount"], x["group_name"])),
        },
        "shipping": ship_kpi["summary"] | {
            "completeness": ship_kpi["completeness"],
            "lead_times": ship_kpi["lead_times"],
            "on_time": ship_kpi["on_time"],
        },
        "stock_ops": {
            "out_count": stock_counts["OUT"],
            "in_count": stock_counts["IN"],
            "transfer_count": stock_counts["TRANSFER"],
            "adjust_count": stock_counts["ADJUST"],
            "rma_total": rma_total,
            "rma_resolved": rma_resolved,
            "rma_avg_turnaround_hrs": round(sum(rma_hrs) / len(rma_hrs), 2) if rma_hrs else None,
        },
        "approvals": {
            "stocktake_approved": st_approved,
            "expense_approved": exp_approved,
            "avg_turnaround_hrs": round(sum(all_app_hrs) / len(all_app_hrs), 2) if all_app_hrs else None,
        },
        "ocr": {
            "scans": ocr_total,
            "accounting_entries": acct_total,
        },
        "promotions": {
            "active_count": len(active_promos),
            "total_count": len(promo_rows),
        },
        "users_kpi": users_kpi,
    }


def all_kpi_export_rows(kpi_data: dict[str, Any]) -> tuple[list[str], list[list[Any]]]:
    headers = [
        "พนักงาน", "กลุ่ม / ตำแหน่ง", "ยอดขาย (บาท)", "เป้ายอดขาย/เดือน (บาท)", "% ทำได้ตามเป้า",
        "ลงเวลาเข้างาน", "เข้างานตรงเวลา (%)", "ชั่วโมงทำงานรวม", "เช็คอินลูกค้า", "เช็คอินน่าสงสัย",
        "แผนเข้าพบ", "เข้าพบจริง", "อัตราเข้าพบตามแผน (%)",
        "ตัดสต็อก (ครั้ง)", "รับเข้า (ครั้ง)", "โอนย้าย (ครั้ง)", "สร้างบิลจัดส่ง", "สแกน OCR",
    ]
    rows: list[list[Any]] = []
    for u in kpi_data.get("users_kpi") or []:
        rows.append([
            u["full_name"], u["group_name"], u["sales_amount"],
            u["sales_target"] or "", u["sales_achieved_pct"] if u["sales_achieved_pct"] is not None else "",
            u["clock_ins"], u["on_time_pct"] if u["on_time_pct"] is not None else "",
            u["work_hours"], u["visits"], u["flagged_checkins"],
            u["trip_planned"], u["trip_visited"], u["trip_rate_pct"] if u["trip_rate_pct"] is not None else "",
            u["stock_out"], u["stock_in"], u["stock_transfer"], u["shipments_created"], u["ocr_scans"],
        ])
    return headers, rows
