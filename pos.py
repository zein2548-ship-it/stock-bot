"""UO-68: POS cash-sale engine, concurrency-safe abbreviated & full tax invoice numbering,
atomic stock OUT/IN movements, receipt designer settings, daily close summary,
and customer self-service full tax invoice issuance (3-day window, 13-digit Thai Tax ID checksum).
All POS metadata lives in chatbot_logs (no SQL migrations); stock uses inventory & stock_movements.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from app import branches, companies, db, exports, permissions, quotes

log = logging.getLogger(__name__)

BKK = timezone(timedelta(hours=7))

# response_type values in chatbot_logs (all <= 32 chars)
POS_SETTINGS_EVENT = "pos_settings"
POS_SALE_EVENT = "pos_sale"
POS_TAX_INV_EVENT = "pos_tax_inv"

VAT_RATE = Decimal("0.07")
DEFAULT_TAX_WINDOW_DAYS = 3

# Simple sliding-window rate limiter for public /tax-invoice/<token> submissions
_RATE_BUCKETS: dict[str, list[float]] = defaultdict(list)
RATE_LIMIT_MAX = 15
RATE_LIMIT_WINDOW_SEC = 600


class PosError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now_bkk() -> datetime:
    return datetime.now(BKK)


def _now_iso() -> str:
    return _now_bkk().isoformat(timespec="seconds")


def _d2(v: Any) -> Decimal:
    try:
        return Decimal(str(v or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except Exception:
        return Decimal("0.00")


def _f2(v: Any) -> float:
    return float(_d2(v))


def _parse_json(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _clean_text(v: Any, limit: int = 200) -> str:
    return " ".join(str(v or "").strip().split())[:limit]


def _clean_multiline(v: Any, limit: int = 800) -> str:
    return str(v or "").strip()[:limit]


def check_public_rate_limit(key: str) -> None:
    now = time.monotonic()
    arr = [t for t in _RATE_BUCKETS[key] if now - t < RATE_LIMIT_WINDOW_SEC]
    if len(arr) >= RATE_LIMIT_MAX:
        raise PosError("มีการส่งคำขอถี่เกินไป กรุณารอสักครู่แล้วลองใหม่", 429)
    arr.append(now)
    _RATE_BUCKETS[key] = arr


def validate_thai_tax_id(raw: Any) -> tuple[str | None, str | None]:
    """Validate 13-digit Thai Tax ID / National ID checksum. Returns (clean_digits, error_msg)."""
    digits = re.sub(r"[^0-9]", "", str(raw or ""))
    if len(digits) != 13:
        return None, "เลขประจำตัวผู้เสียภาษีต้องมี 13 หลัก"
    total = sum(int(digits[i]) * (13 - i) for i in range(12))
    check = (11 - (total % 11)) % 10
    if check != int(digits[12]):
        return None, "เลขประจำตัวผู้เสียภาษี 13 หลักไม่ถูกต้อง (Checksum ไม่ผ่าน)"
    return digits, None


# ------------------------------------------------------------------ Settings / Receipt Designer
def default_pos_settings() -> dict[str, Any]:
    return {
        "paper_width": 80,            # 80 or 58 mm
        "font_size": "md",            # sm | md | lg
        "show_logo": True,
        "pos_id": "POS-01",
        "rd_approval_no": "",         # เลขที่อนุมัติ ภ.พ.06 / รหัสเครื่องบันทึกการเก็บเงิน
        "branch_pos_ids": {},         # {branch_code: {"pos_id": "...", "rd_approval_no": "..."}}
        "header_lines": ["ยินดีต้อนรับ · ขอบคุณที่ใช้บริการ"],
        "show_vat_breakdown": True,
        "show_cashier": True,
        "show_customer": True,
        "show_sku": True,
        "show_tax_invoice_qr": True,
        "tax_invoice_window_days": DEFAULT_TAX_WINDOW_DAYS,
        "notify_tax_invoice_line": True,
        "footer_blocks": [
            {
                "id": "fb_welcome",
                "type": "text",
                "title": "ขอบคุณที่อุดหนุน",
                "text": "สินค้าซื้อแล้วเปลี่ยนคืนได้ภายใน 7 วันพร้อมใบเสร็จ",
            },
        ],
        "updated_at": None,
        "updated_by": None,
    }


def _clean_footer_blocks(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for i, b in enumerate(raw[:12]):
        if not isinstance(b, dict):
            continue
        btype = str(b.get("type") or "text").strip().lower()
        if btype not in ("text", "qr", "coupon"):
            continue
        bid = _clean_text(b.get("id") or f"fb_{i+1}", 40)
        item: dict[str, Any] = {"id": bid, "type": btype, "title": _clean_text(b.get("title") or "", 80)}
        if btype == "text":
            item["text"] = _clean_multiline(b.get("text") or "", 400)
        elif btype == "qr":
            item["qr_value"] = _clean_text(b.get("qr_value") or "", 300)
            item["caption"] = _clean_text(b.get("caption") or "", 120)
        elif btype == "coupon":
            dtype = "percent" if str(b.get("discount_type") or "").lower() == "percent" else "amount"
            dval = max(0.0, _f2(b.get("discount_value") or 0))
            if dtype == "percent":
                dval = min(100.0, dval)
            try:
                exp_days = max(1, min(int(b.get("expiry_days") or 30), 365))
            except (TypeError, ValueError):
                exp_days = 30
            prefix = re.sub(r"[^A-Za-z0-9]", "", str(b.get("prefix") or "SAVE").upper())[:10] or "SAVE"
            item.update({
                "discount_type": dtype,
                "discount_value": dval,
                "expiry_days": exp_days,
                "prefix": prefix,
                "auto_unique": bool(b.get("auto_unique", True)),
                "static_code": _clean_text(b.get("static_code") or "", 32),
                "note": _clean_text(b.get("note") or "", 160),
                "show_qr": bool(b.get("show_qr", True)),
            })
        out.append(item)
    return out


async def get_pos_settings() -> dict[str, Any]:
    base = default_pos_settings()
    rows = await db._rows_of_type(POS_SETTINGS_EVENT)
    if rows:
        last = rows[-1]
        if isinstance(last, dict):
            base.update(last)
    return base


async def save_pos_settings(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    await permissions.ensure_loaded()
    if actor.get("role") != "admin" and not permissions.can(actor, "pos.settings"):
        raise PosError("⛔ บัญชีนี้ไม่มีสิทธิ์ตั้งค่า POS (pos.settings)", 403)
    cur = await get_pos_settings()
    if "paper_width" in fields:
        cur["paper_width"] = 58 if int(fields.get("paper_width") or 80) == 58 else 80
    if "font_size" in fields:
        fs = str(fields.get("font_size") or "md").lower()
        cur["font_size"] = fs if fs in ("sm", "md", "lg") else "md"
    for bk in ("show_logo", "show_vat_breakdown", "show_cashier", "show_customer",
               "show_sku", "show_tax_invoice_qr", "notify_tax_invoice_line"):
        if bk in fields:
            cur[bk] = bool(fields[bk])
    if "pos_id" in fields:
        cur["pos_id"] = _clean_text(fields.get("pos_id") or "POS-01", 40)
    if "rd_approval_no" in fields:
        cur["rd_approval_no"] = _clean_text(fields.get("rd_approval_no") or "", 80)
    if "branch_pos_ids" in fields and isinstance(fields["branch_pos_ids"], dict):
        clean_bp: dict[str, dict[str, str]] = {}
        for bc, cfg in fields["branch_pos_ids"].items():
            if not isinstance(cfg, dict):
                continue
            code = branches.normalize_branch_code(bc)
            clean_bp[code] = {
                "pos_id": _clean_text(cfg.get("pos_id") or "", 40),
                "rd_approval_no": _clean_text(cfg.get("rd_approval_no") or "", 80),
            }
        cur["branch_pos_ids"] = clean_bp
    if "header_lines" in fields and isinstance(fields["header_lines"], list):
        cur["header_lines"] = [_clean_text(x, 120) for x in fields["header_lines"][:6] if _clean_text(x, 120)]
    if "tax_invoice_window_days" in fields:
        try:
            wd = int(fields["tax_invoice_window_days"])
        except (TypeError, ValueError):
            wd = DEFAULT_TAX_WINDOW_DAYS
        cur["tax_invoice_window_days"] = max(1, min(wd, 60))
    if "footer_blocks" in fields:
        cur["footer_blocks"] = _clean_footer_blocks(fields["footer_blocks"])
    cur["updated_at"] = _now_iso()
    cur["updated_by"] = actor.get("username") or str(actor.get("id") or "")
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (int(actor["id"]), actor.get("line_user_id"), json.dumps(cur, ensure_ascii=False), POS_SETTINGS_EVENT),
    )
    return cur


def branch_pos_meta(pos_settings: dict[str, Any], branch_code: str) -> tuple[str, str]:
    bp = (pos_settings.get("branch_pos_ids") or {}).get(branches.normalize_branch_code(branch_code)) or {}
    pos_id = str(bp.get("pos_id") or pos_settings.get("pos_id") or "POS-01").strip()
    rd_no = str(bp.get("rd_approval_no") or pos_settings.get("rd_approval_no") or "").strip()
    return pos_id, rd_no


# ------------------------------------------------------------------ Catalog & Warehouse Scope
async def pos_catalog(user: dict[str, Any], warehouse_code: str, search: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
    """Product catalog for POS screen (never returns cost_price)."""
    wh = await db.fetch_one("SELECT id, code, name FROM warehouses WHERE UPPER(code) = UPPER(%s) AND is_active", (warehouse_code,))
    if not wh:
        raise PosError("ไม่พบคลังสินค้าที่เลือก", 404)
    if db.is_quarantine_warehouse(wh["code"]):
        raise PosError("ไม่สามารถขายจากคลังพักสินค้า (WH-RTN) ได้")
    s = (search or "").strip()[:100]
    like = "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = await db.fetch_all(
        """
        SELECT p.id, p.sku, p.barcode, p.name, p.brand, p.unit, p.sale_price,
               (SELECT COALESCE(pi.image_url, pi.thumbnail_url) FROM product_images pi WHERE pi.product_id = p.id
                ORDER BY pi.is_primary DESC, pi.sort_order ASC, pi.id ASC LIMIT 1) AS image_url,
               COALESCE(i.available_qty, 0) AS available_qty,
               COALESCE(i.on_hand_qty, 0) AS on_hand_qty
        FROM products p
        LEFT JOIN inventory i ON i.product_id = p.id AND i.warehouse_id = %(wid)s
        WHERE p.is_active
          AND (%(q)s = '' OR p.barcode = %(q)s OR UPPER(p.sku) = UPPER(%(q)s)
               OR p.sku ILIKE %(like)s ESCAPE '\\' OR p.name ILIKE %(like)s ESCAPE '\\'
               OR COALESCE(p.brand, '') ILIKE %(like)s ESCAPE '\\')
        ORDER BY (CASE WHEN p.barcode = %(q)s OR UPPER(p.sku) = UPPER(%(q)s) THEN 0 ELSE 1 END), p.sku ASC
        LIMIT %(limit)s
        """,
        {"wid": int(wh["id"]), "q": s, "like": like, "limit": max(1, min(int(limit or 30), 100))},
    )
    return [
        {
            "id": int(r["id"]),
            "sku": r["sku"],
            "barcode": r.get("barcode") or "",
            "name": r["name"],
            "brand": r.get("brand") or "",
            "unit": r.get("unit") or "ชิ้น",
            "sale_price": _f2(r.get("sale_price")),
            "image_url": r.get("image_url"),
            "available_qty": int(r.get("available_qty") or 0),
        }
        for r in (rows or [])
    ]


# ------------------------------------------------------------------ Running Numbering (concurrency-safe)
async def _next_running_no(conn: Any, response_type: str, key_field: str, prefix: str) -> str:
    """Acquire transaction-scoped advisory lock and compute next sequential number without gaps."""
    lock_key = int.from_bytes(hashlib.sha256(f"{response_type}:{prefix}".encode("utf-8")).digest()[:8], "big", signed=True)
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
    cur = await conn.execute(
        "SELECT raw_query FROM chatbot_logs WHERE response_type = %s AND raw_query LIKE %s",
        (response_type, f'%"{prefix}%'),
    )
    rows = await cur.fetchall()
    max_seq = 0
    pat = re.compile(r"^" + re.escape(prefix) + r"(\d+)$")
    for r in rows or []:
        d = _parse_json(r["raw_query"])
        if not d:
            continue
        val = str(d.get(key_field) or "")
        m = pat.match(val)
        if m:
            max_seq = max(max_seq, int(m.group(1)))
    return f"{prefix}{max_seq + 1:04d}"


# ------------------------------------------------------------------ Sale Creation (atomic stock OUT)
def _generate_coupons(pos_settings: dict[str, Any], receipt_no: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    today = _now_bkk().date()
    for blk in pos_settings.get("footer_blocks") or []:
        if blk.get("type") != "coupon":
            continue
        prefix = str(blk.get("prefix") or "SAVE").upper()
        code = (
            f"{prefix}-{secrets.token_hex(3).upper()}"
            if blk.get("auto_unique", True)
            else (str(blk.get("static_code") or f"{prefix}-NEXT"))
        )
        exp_date = (today + timedelta(days=int(blk.get("expiry_days") or 30))).isoformat()
        dtype = blk.get("discount_type") or "amount"
        dval = _f2(blk.get("discount_value") or 0)
        label = (f"ส่วนลด {dval:g}% ครั้งถัดไป" if dtype == "percent" else f"ส่วนลด {dval:,.0f} บาท ครั้งถัดไป")
        out.append({
            "block_id": blk.get("id"),
            "title": blk.get("title") or "คูปองส่วนลดท้ายใบเสร็จ",
            "code": code,
            "discount_type": dtype,
            "discount_value": dval,
            "label": label,
            "expires_on": exp_date,
            "note": blk.get("note") or "",
            "show_qr": bool(blk.get("show_qr", True)),
            "receipt_no": receipt_no,
        })
    return out


async def create_cash_sale(payload: dict[str, Any], cashier: dict[str, Any]) -> dict[str, Any]:
    """Atomically record a cash-only POS sale, deduct inventory (OUT), and issue abbreviated tax invoice."""
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    if cashier.get("role") != "admin" and not permissions.can(cashier, "pos.sell"):
        raise PosError("⛔ บัญชีนี้ไม่มีสิทธิ์ขายหน้าร้าน POS (pos.sell)", 403)

    bcode = branches.normalize_branch_code(payload.get("branch_code") or branches.default_branch_for_user(cashier, require_edit=True))
    if not branches.can_branch(cashier, bcode, "edit"):
        raise PosError("⛔ ไม่มีสิทธิ์ขายในสาขานี้", 403)

    wh_code = str(payload.get("warehouse_code") or "").strip().upper()
    if not wh_code:
        raise PosError("กรุณาเลือกคลังสินค้าที่ตัดสต็อก")
    if db.is_quarantine_warehouse(wh_code):
        raise PosError("ไม่สามารถตัดสต็อกขายจากคลังพักสินค้า (WH-RTN) ได้")
    vis_wh = permissions.visible_warehouse_codes(cashier)
    if vis_wh is not None and wh_code not in {w.upper() for w in vis_wh}:
        raise PosError("⛔ ไม่มีสิทธิ์ตัดสต็อกจากคลังสินค้านี้", 403)

    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise PosError("กรุณาเพิ่มสินค้าอย่างน้อย 1 รายการ")

    # Validate & aggregate requested items
    req_lines: list[dict[str, Any]] = []
    qty_by_pid: dict[int, int] = defaultdict(int)
    for raw in raw_items[:100]:
        if not isinstance(raw, dict):
            continue
        try:
            pid = int(raw.get("product_id"))
            qty = int(raw.get("qty") or 0)
        except (TypeError, ValueError):
            raise PosError("ข้อมูลสินค้าและจำนวนไม่ถูกต้อง") from None
        if qty <= 0:
            raise PosError("จำนวนสินค้าต้องเป็นจำนวนเต็มมากกว่า 0")
        ld_type = "percent" if str(raw.get("discount_type") or "amount").lower() == "percent" else "amount"
        ld_val = max(Decimal("0.00"), _d2(raw.get("discount_value") or 0))
        if ld_type == "percent" and ld_val > Decimal("100"):
            raise PosError("ส่วนลดรายรายการต้องไม่เกิน 100%")
        req_lines.append({
            "product_id": pid,
            "qty": qty,
            "unit_price": raw.get("unit_price"),
            "discount_type": ld_type,
            "discount_value": ld_val,
        })
        qty_by_pid[pid] += qty

    bill_disc_type = "percent" if str(payload.get("bill_discount_type") or "amount").lower() == "percent" else "amount"
    bill_disc_val = max(Decimal("0.00"), _d2(payload.get("bill_discount_value") or 0))
    if bill_disc_type == "percent" and bill_disc_val > Decimal("100"):
        raise PosError("ส่วนลดท้ายบิลต้องไม่เกิน 100%")

    cash_received = _d2(payload.get("cash_received") or 0)
    pos_settings = await get_pos_settings()
    await companies.ensure_loaded()
    req_cid = str(payload.get("company_id") or "").strip().upper() or None
    comp = companies.resolve_company(req_cid, bcode)
    comp_snap = companies.company_snapshot(comp)
    profile = companies.to_quote_profile(comp_snap, await quotes.get_profile())
    branch_info = branches.branch_print_info(bcode, profile)
    pos_id, rd_approval_no = branch_pos_meta(pos_settings, bcode)

    now = _now_bkk()
    yymm = now.strftime("%y%m")
    rc_prefix = companies.doc_prefix_str(comp_snap, f"RC-{bcode}-{yymm}-")

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                "SELECT id, code, name FROM warehouses WHERE UPPER(code) = UPPER(%s) AND is_active",
                (wh_code,),
            )
            wh = await cur.fetchone()
            if not wh:
                raise PosError("ไม่พบคลังสินค้าที่เลือก", 404)
            wh_id = int(wh["id"])

            # Load products
            pids = sorted(qty_by_pid.keys())
            cur = await conn.execute(
                "SELECT id, sku, barcode, name, brand, unit, sale_price FROM products WHERE id = ANY(%s) AND is_active",
                (pids,),
            )
            prods = {int(r["id"]): dict(r) for r in (await cur.fetchall() or [])}
            for pid in pids:
                if pid not in prods:
                    raise PosError("ไม่พบสินค้าบางรายการ หรือสินค้าถูกปิดใช้งาน")

            # Lock inventory rows in deterministic order and verify available_qty (respects reservations!)
            cur = await conn.execute(
                "SELECT product_id, on_hand_qty, reserved_qty, available_qty FROM inventory "
                "WHERE warehouse_id = %s AND product_id = ANY(%s) ORDER BY product_id FOR UPDATE",
                (wh_id, pids),
            )
            inv_map = {int(r["product_id"]): dict(r) for r in (await cur.fetchall() or [])}
            for pid in pids:
                avail = int((inv_map.get(pid) or {}).get("available_qty") or 0)
                need = qty_by_pid[pid]
                if avail < need:
                    p = prods[pid]
                    raise PosError(
                        f"สต็อกไม่พอสำหรับ {p['sku']} ({p['name']}) ในคลัง {wh['code']}: พร้อมขาย {avail} ต้องการ {need}",
                        409,
                    )

            # Compute VAT-inclusive line totals and bill totals
            items_out: list[dict[str, Any]] = []
            subtotal = Decimal("0.00")
            line_disc_total = Decimal("0.00")
            for ln in req_lines:
                p = prods[ln["product_id"]]
                # Only admins / pos.settings holders may override the catalogue price.
                can_override = cashier.get("role") == "admin" or permissions.can(cashier, "pos.settings")
                use_client = can_override and ln["unit_price"] not in (None, "")
                up = _d2(ln["unit_price"] if use_client else p.get("sale_price"))
                gross = _d2(up * ln["qty"])
                if ln["discount_type"] == "percent":
                    ld_amt = _d2(gross * ln["discount_value"] / Decimal("100"))
                else:
                    ld_amt = min(gross, ln["discount_value"])
                net = max(Decimal("0.00"), _d2(gross - ld_amt))
                subtotal += gross
                line_disc_total += ld_amt
                items_out.append({
                    "product_id": int(p["id"]),
                    "sku": p["sku"],
                    "name": p["name"],
                    "unit": p.get("unit") or "ชิ้น",
                    "qty": ln["qty"],
                    "unit_price": float(up),
                    "discount_type": ln["discount_type"],
                    "discount_value": float(ln["discount_value"]),
                    "discount_amount": float(ld_amt),
                    "line_total": float(net),
                })

            after_line = max(Decimal("0.00"), _d2(subtotal - line_disc_total))
            if bill_disc_type == "percent":
                bill_disc_amt = _d2(after_line * bill_disc_val / Decimal("100"))
            else:
                bill_disc_amt = min(after_line, bill_disc_val)
            grand_total = max(Decimal("0.00"), _d2(after_line - bill_disc_amt))

            if cash_received < grand_total:
                raise PosError(f"รับเงินสดไม่พอ (รับ {cash_received:,.2f} ยอดสุทธิ {grand_total:,.2f} บาท)")
            change_amount = _d2(cash_received - grand_total)

            # VAT-inclusive 7% calculation
            vat_base = (grand_total / (Decimal("1") + VAT_RATE)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            vat_amount = _d2(grand_total - vat_base)

            # Concurrency-safe running receipt number
            receipt_no = await _next_running_no(conn, POS_SALE_EVENT, "receipt_no", rc_prefix)
            sale_id = "POS" + secrets.token_hex(4).upper()
            public_token = secrets.token_urlsafe(24)

            # Deduct inventory + record OUT stock_movements
            for pid in pids:
                q_out = qty_by_pid[pid]
                await conn.execute(
                    "UPDATE inventory SET on_hand_qty = on_hand_qty - %s, updated_at = NOW() "
                    "WHERE product_id = %s AND warehouse_id = %s",
                    (q_out, pid, wh_id),
                )
                await conn.execute(
                    "INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note, created_by, idempotency_key) "
                    "VALUES (%s, %s, 'OUT', %s, %s, %s, %s, %s)",
                    (pid, wh_id, -q_out, receipt_no, "ขายหน้าร้าน POS (เงินสด)", int(cashier["id"]), f"pos:{receipt_no}:{pid}"),
                )

            coupons = _generate_coupons(pos_settings, receipt_no)
            sale: dict[str, Any] = {
                "sale_id": sale_id,
                "receipt_no": receipt_no,
                "public_token": public_token,
                "payment_method": "cash",
                "company_id": comp_snap["company_id"],
                "company_snapshot": comp_snap,
                "branch_code": bcode,
                "branch_label": branch_info["display_title"],
                "warehouse_code": wh["code"],
                "warehouse_id": wh_id,
                "pos_id": pos_id,
                "rd_approval_no": rd_approval_no,
                "cashier_id": int(cashier["id"]),
                "cashier_username": cashier.get("username") or "",
                "cashier_name": cashier.get("full_name") or cashier.get("username") or "",
                "customer_name": _clean_text(payload.get("customer_name") or "", 120),
                "customer_phone": _clean_text(payload.get("customer_phone") or "", 32),
                "items": items_out,
                "subtotal": float(subtotal),
                "line_discount_total": float(line_disc_total),
                "bill_discount_type": bill_disc_type,
                "bill_discount_value": float(bill_disc_val),
                "bill_discount_amount": float(bill_disc_amt),
                "grand_total": float(grand_total),
                "vat_rate": 7,
                "vat_base": float(vat_base),
                "vat_amount": float(vat_amount),
                "baht_text": quotes.baht_text(grand_total),
                "cash_received": float(cash_received),
                "change_amount": float(change_amount),
                "coupons": coupons,
                "status": "active",
                "void_reason": None,
                "void_at": None,
                "void_by": None,
                "print_count": 1,
                "tax_invoice_id": None,
                "tax_invoice_no": None,
                "tax_invoice_reset_count": 0,
                "created_at": now.isoformat(timespec="seconds"),
            }
            await conn.execute(
                "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
                (int(cashier["id"]), cashier.get("line_user_id"), json.dumps(sale, ensure_ascii=False), POS_SALE_EVENT),
            )
            return sale


# ------------------------------------------------------------------ Lookup / List / Void
async def _load_all_sales() -> dict[str, dict[str, Any]]:
    rows = await db._rows_of_type(POS_SALE_EVENT)
    by_id: dict[str, dict[str, Any]] = {}
    for r in rows:
        if isinstance(r, dict) and r.get("sale_id"):
            by_id[str(r["sale_id"])] = r
    return by_id


async def get_sale(sale_id: str) -> dict[str, Any] | None:
    sales = await _load_all_sales()
    return sales.get(str(sale_id or "").strip())


async def find_sale_by_token(token: str) -> dict[str, Any] | None:
    tok = str(token or "").strip()
    if not tok:
        return None
    sales = await _load_all_sales()
    for s in sales.values():
        if s.get("public_token") == tok:
            return s
    return None


async def list_sales(
    user: dict[str, Any],
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    branch_code: str | None = None,
    cashier: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    await branches.ensure_loaded()
    vis = branches.visible_branch_codes(user)
    sales = list((await _load_all_sales()).values())
    sales.sort(key=lambda s: str(s.get("created_at") or ""), reverse=True)
    df = (date_from or "").strip()[:10]
    dt = (date_to or "").strip()[:10]
    bc = branches.normalize_branch_code(branch_code) if branch_code else ""
    cs = (cashier or "").strip().lower()
    st = (status or "").strip().lower()
    kw = (q or "").strip().lower()
    out: list[dict[str, Any]] = []
    for s in sales:
        sb = branches.normalize_branch_code(s.get("branch_code"))
        if vis is not None and sb not in vis:
            continue
        if bc and sb != bc:
            continue
        day = str(s.get("created_at") or "")[:10]
        if df and day < df:
            continue
        if dt and day > dt:
            continue
        if st and str(s.get("status") or "").lower() != st:
            continue
        if cs:
            hay_c = f"{s.get('cashier_username') or ''} {s.get('cashier_name') or ''}".lower()
            if cs not in hay_c:
                continue
        if kw:
            hay = f"{s.get('receipt_no') or ''} {s.get('tax_invoice_no') or ''} {s.get('customer_name') or ''} {s.get('customer_phone') or ''}".lower()
            if kw not in hay:
                continue
        out.append(s)
        if len(out) >= limit:
            break
    return out


async def void_sale(sale_id: str, reason: str, actor: dict[str, Any]) -> dict[str, Any]:
    """Atomically void a POS receipt and reverse stock via IN movement."""
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    if actor.get("role") != "admin" and not permissions.can(actor, "pos.void"):
        raise PosError("⛔ บัญชีนี้ไม่มีสิทธิ์ยกเลิกใบเสร็จ POS (pos.void)", 403)
    clean_reason = _clean_text(reason, 200)
    if not clean_reason:
        raise PosError("กรุณาระบุเหตุผลการยกเลิกใบเสร็จ")

    sale = await get_sale(sale_id)
    if not sale:
        raise PosError("ไม่พบใบเสร็จนี้", 404)
    bcode = branches.normalize_branch_code(sale.get("branch_code"))
    if not branches.can_branch(actor, bcode, "edit"):
        raise PosError("⛔ ไม่มีสิทธิ์ยกเลิกใบเสร็จของสาขานี้", 403)
    if sale.get("status") == "void":
        raise PosError("ใบเสร็จนี้ถูกยกเลิกไปแล้ว")

    qty_by_pid: dict[int, int] = defaultdict(int)
    for it in sale.get("items") or []:
        qty_by_pid[int(it["product_id"])] += int(it["qty"])
    pids = sorted(qty_by_pid.keys())
    wh_id = int(sale["warehouse_id"])
    receipt_no = str(sale["receipt_no"])

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT product_id FROM inventory WHERE warehouse_id = %s AND product_id = ANY(%s) ORDER BY product_id FOR UPDATE",
                (wh_id, pids),
            )
            for pid in pids:
                q_in = qty_by_pid[pid]
                await conn.execute(
                    "INSERT INTO inventory (product_id, warehouse_id, on_hand_qty) VALUES (%s, %s, %s) "
                    "ON CONFLICT (product_id, warehouse_id) DO UPDATE SET on_hand_qty = inventory.on_hand_qty + EXCLUDED.on_hand_qty, updated_at = NOW()",
                    (pid, wh_id, q_in),
                )
                await conn.execute(
                    "INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note, created_by, idempotency_key) "
                    "VALUES (%s, %s, 'IN', %s, %s, %s, %s, %s)",
                    (pid, wh_id, q_in, receipt_no, f"ยกเลิกใบเสร็จ POS: {clean_reason}", int(actor["id"]), f"pos-void:{receipt_no}:{pid}"),
                )
            updated = dict(sale)
            updated.update({
                "status": "void",
                "void_reason": clean_reason,
                "void_at": _now_iso(),
                "void_by": actor.get("full_name") or actor.get("username") or "",
            })
            await conn.execute(
                "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
                (int(actor["id"]), actor.get("line_user_id"), json.dumps(updated, ensure_ascii=False), POS_SALE_EVENT),
            )
            return updated


# ------------------------------------------------------------------ Daily Close Summary
async def daily_close_summary(
    user: dict[str, Any],
    *,
    target_date: str | None = None,
    branch_code: str | None = None,
) -> dict[str, Any]:
    day = (target_date or _now_bkk().date().isoformat())[:10]
    rows = await list_sales(user, date_from=day, date_to=day, branch_code=branch_code, limit=2000)
    by_branch: dict[str, dict[str, Any]] = {}
    by_cashier: dict[str, dict[str, Any]] = {}
    total_sales = Decimal("0.00")
    total_vat_base = Decimal("0.00")
    total_vat = Decimal("0.00")
    active_count = 0
    void_count = 0
    void_amount = Decimal("0.00")

    for s in rows:
        gt = _d2(s.get("grand_total"))
        vb = _d2(s.get("vat_base"))
        va = _d2(s.get("vat_amount"))
        bc = str(s.get("branch_code") or "HQ")
        bl = str(s.get("branch_label") or bc)
        ck = str(s.get("cashier_username") or s.get("cashier_name") or "-")
        cn = str(s.get("cashier_name") or ck)

        b_rec = by_branch.setdefault(bc, {"branch_code": bc, "branch_label": bl, "count": 0, "void_count": 0, "total": 0.0, "vat_base": 0.0, "vat_amount": 0.0})
        c_rec = by_cashier.setdefault(ck, {"cashier": cn, "username": ck, "count": 0, "void_count": 0, "total": 0.0, "vat_amount": 0.0})

        if s.get("status") == "void":
            void_count += 1
            void_amount += gt
            b_rec["void_count"] += 1
            c_rec["void_count"] += 1
            continue
        active_count += 1
        total_sales += gt
        total_vat_base += vb
        total_vat += va
        b_rec["count"] += 1
        b_rec["total"] = _f2(Decimal(str(b_rec["total"])) + gt)
        b_rec["vat_base"] = _f2(Decimal(str(b_rec["vat_base"])) + vb)
        b_rec["vat_amount"] = _f2(Decimal(str(b_rec["vat_amount"])) + va)
        c_rec["count"] += 1
        c_rec["total"] = _f2(Decimal(str(c_rec["total"])) + gt)
        c_rec["vat_amount"] = _f2(Decimal(str(c_rec["vat_amount"])) + va)

    return {
        "date": day,
        "active_count": active_count,
        "void_count": void_count,
        "void_amount": float(void_amount),
        "total_cash": float(total_sales),
        "vat_base": float(total_vat_base),
        "vat_amount": float(total_vat),
        "by_branch": list(by_branch.values()),
        "by_cashier": sorted(by_cashier.values(), key=lambda x: -x["total"]),
    }


# ------------------------------------------------------------------ Full Tax Invoice (Self-service & Admin)
async def _load_all_tax_invoices() -> dict[str, dict[str, Any]]:
    rows = await db._rows_of_type(POS_TAX_INV_EVENT)
    by_id: dict[str, dict[str, Any]] = {}
    for r in rows:
        if isinstance(r, dict) and r.get("tax_invoice_id"):
            by_id[str(r["tax_invoice_id"])] = r
    return by_id


async def get_tax_invoice(tax_invoice_id: str) -> dict[str, Any] | None:
    all_tx = await _load_all_tax_invoices()
    return all_tx.get(str(tax_invoice_id or "").strip())


def check_tax_invoice_eligibility(sale: dict[str, Any], pos_settings: dict[str, Any], *, is_admin: bool = False) -> tuple[bool, str | None]:
    if sale.get("status") == "void":
        return False, "ใบเสร็จนี้ถูกยกเลิกแล้ว ไม่สามารถออกใบกำกับภาษีเต็มรูปได้"
    if sale.get("tax_invoice_no"):
        return False, f"ใบเสร็จนี้ได้ออกใบกำกับภาษีเต็มรูปแล้ว เลขที่ {sale['tax_invoice_no']}"
    if is_admin:
        return True, None
    window_days = int(pos_settings.get("tax_invoice_window_days") or DEFAULT_TAX_WINDOW_DAYS)
    try:
        created = datetime.fromisoformat(str(sale.get("created_at")))
        if created.tzinfo is None:
            created = created.replace(tzinfo=BKK)
    except Exception:
        return False, "ไม่สามารถตรวจสอบวันที่ใบเสร็จได้"
    age_days = (_now_bkk() - created).total_seconds() / 86400.0
    if age_days > window_days:
        return False, f"เกินกำหนดเวลาขอใบกำกับภาษีเต็มรูปออนไลน์ ({window_days} วันนับจากวันขาย) กรุณาติดต่อร้านค้า"
    return True, None


async def reset_tax_invoice_lock(sale_id: str, actor: dict[str, Any]) -> dict[str, Any]:
    """Admin-only reset so a receipt can re-issue a full tax invoice if buyer made a typo."""
    if actor.get("role") != "admin" and not permissions.can(actor, "pos.settings"):
        raise PosError("⛔ ไม่มีสิทธิ์ปลดล็อกใบกำกับภาษี", 403)
    sale = await get_sale(sale_id)
    if not sale:
        raise PosError("ไม่พบใบเสร็จนี้", 404)
    updated = dict(sale)
    updated["tax_invoice_id"] = None
    updated["tax_invoice_no"] = None
    updated["tax_invoice_reset_count"] = int(sale.get("tax_invoice_reset_count") or 0) + 1
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (int(actor["id"]), actor.get("line_user_id"), json.dumps(updated, ensure_ascii=False), POS_SALE_EVENT),
    )
    return updated


async def issue_full_tax_invoice(
    sale: dict[str, Any],
    buyer: dict[str, Any],
    *,
    issued_via: str = "self_service",
    actor: dict[str, Any] | None = None,
    line: Any = None,
    base_url: str = "",
) -> dict[str, Any]:
    """Issue a full tax invoice (TX-<branch>-YYMM-0001) referencing the abbreviated receipt."""
    pos_settings = await get_pos_settings()
    ok, err = check_tax_invoice_eligibility(sale, pos_settings, is_admin=(issued_via == "admin"))
    if not ok:
        raise PosError(err or "ไม่สามารถออกใบกำกับภาษีเต็มรูปได้", 409 if sale.get("tax_invoice_no") else 400)

    b_name = _clean_text(buyer.get("buyer_name") or buyer.get("company_name") or "", 200)
    b_addr = _clean_multiline(buyer.get("buyer_address") or buyer.get("address") or "", 500)
    if not b_name:
        raise PosError("กรุณาระบุชื่อบุคคล / ชื่อบริษัท")
    if not b_addr:
        raise PosError("กรุณาระบุที่อยู่สำหรับออกใบกำกับภาษี")
    tax_id, tax_err = validate_thai_tax_id(buyer.get("buyer_tax_id") or buyer.get("tax_id"))
    if tax_err or not tax_id:
        raise PosError(tax_err or "เลขประจำตัวผู้เสียภาษีไม่ถูกต้อง")

    b_type = "branch" if str(buyer.get("buyer_branch_type") or "hq").lower() == "branch" else "hq"
    if b_type == "branch":
        bno = re.sub(r"[^0-9]", "", str(buyer.get("buyer_branch_no") or ""))
        if not bno or len(bno) > 5:
            raise PosError("กรุณาระบุเลขสาขา (ตัวเลข 1-5 หลัก เช่น 00001)")
        bno = bno.zfill(5)
    else:
        bno = "00000"

    b_email = _clean_text(buyer.get("buyer_email") or "", 120)
    b_phone = _clean_text(buyer.get("buyer_phone") or "", 32)

    bcode = branches.normalize_branch_code(sale.get("branch_code"))
    await companies.ensure_loaded()
    comp_snap = sale.get("company_snapshot")
    if not isinstance(comp_snap, dict) or not comp_snap:
        comp_snap = companies.company_snapshot(companies.resolve_company(sale.get("company_id"), bcode))
    now = _now_bkk()
    tx_prefix = companies.doc_prefix_str(comp_snap, f"TX-{bcode}-{now.strftime('%y%m')}-")

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            tx_no = await _next_running_no(conn, POS_TAX_INV_EVENT, "tax_invoice_no", tx_prefix)
            tx_id = "TXI" + secrets.token_hex(4).upper()
            tx_doc: dict[str, Any] = {
                "tax_invoice_id": tx_id,
                "tax_invoice_no": tx_no,
                "sale_id": sale["sale_id"],
                "receipt_no": sale["receipt_no"],
                "public_token": sale["public_token"],
                "company_id": comp_snap["company_id"],
                "company_snapshot": comp_snap,
                "branch_code": bcode,
                "branch_label": sale.get("branch_label") or bcode,
                "sale_date": str(sale.get("created_at") or "")[:10],
                "issue_date": now.date().isoformat(),
                "created_at": now.isoformat(timespec="seconds"),
                "buyer_name": b_name,
                "buyer_address": b_addr,
                "buyer_tax_id": tax_id,
                "buyer_branch_type": b_type,
                "buyer_branch_no": bno,
                "buyer_branch_label": "สำนักงานใหญ่" if b_type == "hq" else f"สาขาที่ {bno}",
                "buyer_email": b_email,
                "buyer_phone": b_phone,
                "items": sale.get("items") or [],
                "subtotal": sale.get("subtotal"),
                "line_discount_total": sale.get("line_discount_total"),
                "bill_discount_amount": sale.get("bill_discount_amount"),
                "vat_base": sale.get("vat_base"),
                "vat_amount": sale.get("vat_amount"),
                "grand_total": sale.get("grand_total"),
                "baht_text": sale.get("baht_text") or quotes.baht_text(sale.get("grand_total") or 0),
                "issued_via": issued_via,
                "issued_by": (actor.get("full_name") or actor.get("username")) if actor else "ลูกค้าขอผ่านออนไลน์",
            }
            await conn.execute(
                "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
                (int(actor["id"]) if actor else None, actor.get("line_user_id") if actor else None, json.dumps(tx_doc, ensure_ascii=False), POS_TAX_INV_EVENT),
            )
            updated_sale = dict(sale)
            updated_sale["tax_invoice_id"] = tx_id
            updated_sale["tax_invoice_no"] = tx_no
            await conn.execute(
                "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
                (int(actor["id"]) if actor else None, actor.get("line_user_id") if actor else None, json.dumps(updated_sale, ensure_ascii=False), POS_SALE_EVENT),
            )

    # Notify staff in LINE on customer self-service (if enabled in POS settings)
    if issued_via == "self_service" and line is not None and pos_settings.get("notify_tax_invoice_line", True):
        try:
            await _notify_staff_tax_invoice(tx_doc, line, base_url=base_url)
        except Exception:
            log.debug("tax invoice LINE notify failed", exc_info=True)

    return tx_doc


async def _notify_staff_tax_invoice(tx_doc: dict[str, Any], line: Any, *, base_url: str = "") -> int:
    from app import flex
    await permissions.ensure_loaded()
    rows = await db.fetch_all(
        "SELECT id, username, full_name, role, line_user_id, is_active FROM users WHERE is_active AND line_user_id IS NOT NULL AND line_user_id <> ''"
    )
    targets: list[str] = []
    for u in rows or []:
        if u["role"] == "admin" or permissions.can(dict(u), "pos.settings"):
            lid = str(u["line_user_id"]).strip()
            if lid and lid not in targets:
                targets.append(lid)
    if not targets:
        return 0
    msg = (
        f"🧾 ลูกค้าขอใบกำกับภาษีเต็มรูปออนไลน์\n"
        f"เลขที่เต็มรูป: {tx_doc['tax_invoice_no']}\n"
        f"อ้างอิงใบย่อ: {tx_doc['receipt_no']}\n"
        f"ผู้ซื้อ: {tx_doc['buyer_name']} ({tx_doc['buyer_tax_id']})\n"
        f"ยอดรวม: {float(tx_doc['grand_total'] or 0):,.2f} บาท"
    )
    if base_url.startswith("https://"):
        msg += f"\nดูรายการ: {base_url.rstrip('/')}/admin/pos"
    sent = 0
    for lid in targets[:5]:  # cap to preserve LINE 300/month push quota
        try:
            await line.push_message(lid, [flex.text_message(msg)])
            sent += 1
        except Exception:
            pass
    return sent


def export_sales_xlsx(sales: list[dict[str, Any]]) -> bytes:
    rows = [
        [
            s.get("receipt_no"),
            (s.get("created_at") or "").replace("T", " ")[:19],
            s.get("branch_code"),
            s.get("warehouse_code"),
            s.get("cashier_name"),
            s.get("customer_name") or "-",
            s.get("customer_phone") or "-",
            s.get("vat_base"),
            s.get("vat_amount"),
            s.get("grand_total"),
            s.get("cash_received"),
            s.get("change_amount"),
            "ยกเลิก" if s.get("status") == "void" else "ปกติ",
            s.get("tax_invoice_no") or "-",
            s.get("void_reason") or "",
        ]
        for s in sales
    ]
    return exports.to_xlsx_multi([
        (
            "ใบเสร็จ POS เงินสด",
            [
                "เลขที่ใบเสร็จ", "วันเวลา", "สาขา", "คลัง", "แคชเชียร์", "ลูกค้า", "โทร",
                "มูลค่าก่อน VAT", "VAT 7%", "ยอดสุทธิ", "รับเงินสด", "เงินทอน", "สถานะ", "ใบกำกับเต็มรูป", "เหตุผลยกเลิก",
            ],
            rows,
        )
    ])
