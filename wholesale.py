"""UO-69: Complete Wholesale ERP Engine (no SQL migrations — stored in chatbot_logs;
stock movements use inventory & stock_movements atomically).

Documents & Events (all response_type <= 32 chars):
  ws_customer   : Wholesale customer master (credit term, credit limit, price tier, tax ID)
  ws_price_tier : Per-product wholesale price tiers (tier 1/2/3 + volume min qty)
  ws_order      : Sales Order (SO), can convert from Quotation
  ws_delivery   : Delivery Note (DO), atomic stock OUT respecting reservations
  ws_invoice    : Credit Invoice / Tax Invoice (INV)
  ws_billing    : Billing Note (BN), groups multiple open invoices
  ws_receipt    : Receipt & payment recording (REC), partial/multi, cash/transfer/cheque, WHT 1%/3%
  ws_note       : Credit Note (CN, optional stock return to WH-RTN) & Debit Note (DN)
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from app import branches, companies, db, permissions, quotes

log = logging.getLogger("stockbot.wholesale")

BKK = timezone(timedelta(hours=7))
VAT_RATE = Decimal("0.07")

WS_CUSTOMER_EVENT = "ws_customer"
WS_PRICE_TIER_EVENT = "ws_price_tier"
WS_ORDER_EVENT = "ws_order"
WS_DELIVERY_EVENT = "ws_delivery"
WS_INVOICE_EVENT = "ws_invoice"
WS_BILLING_EVENT = "ws_billing"
WS_RECEIPT_EVENT = "ws_receipt"
WS_NOTE_EVENT = "ws_note"

PRICE_TIERS = ("retail", "tier1", "tier2", "tier3", "percent")
PRICE_TIER_TH = {
    "retail": "ราคาปลีกปกติ",
    "tier1": "ราคาส่ง 1",
    "tier2": "ราคาส่ง 2",
    "tier3": "ราคาส่ง 3",
    "percent": "ส่วนลด %",
}

PAYMENT_METHODS = ("cash", "transfer", "cheque")
PAYMENT_METHOD_TH = {"cash": "เงินสด", "transfer": "โอนเงิน", "cheque": "เช็ค"}

WHT_RATES = (0, 1, 3)

ORDER_STATUS_TH = {
    "draft": "ร่าง",
    "confirmed": "ยืนยันสั่งซื้อ",
    "partial_delivered": "ส่งของบางส่วน",
    "delivered": "ส่งของครบแล้ว",
    "cancelled": "ยกเลิก",
}
INVOICE_STATUS_TH = {
    "unpaid": "ค้างชำระ",
    "partial": "ชำระบางส่วน",
    "paid": "ชำระครบแล้ว",
    "void": "ยกเลิก",
}


class WholesaleError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now_bkk() -> datetime:
    return datetime.now(BKK)


def _now_iso() -> str:
    return _now_bkk().isoformat(timespec="seconds")


def _today() -> date:
    return _now_bkk().date()


def _d2(v: Any) -> Decimal:
    try:
        return Decimal(str(v if v not in (None, "") else 0).replace(",", "")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0.00")


def _f2(v: Any) -> float:
    return float(_d2(v))


def _clean_text(raw: Any, limit: int = 200) -> str:
    return re.sub(r"[\r\n]+", " ", str(raw or "")).strip()[:limit]


def _clean_multiline(raw: Any, limit: int = 500) -> str:
    return str(raw or "").strip()[:limit]


def _parse_date(raw: Any, default: date | None = None) -> str:
    s = str(raw or "").strip()[:10]
    if not s:
        return (default or _today()).isoformat()
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        raise WholesaleError(f"รูปแบบวันที่ไม่ถูกต้อง: {s} (ต้องเป็น YYYY-MM-DD)")


async def _append_event(conn: Any, event_type: str, payload: dict[str, Any], actor: dict[str, Any] | None) -> None:
    uid = int(actor["id"]) if actor and actor.get("id") else None
    lid = actor.get("line_user_id") if actor else None
    await conn.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (uid, lid, json.dumps(payload, ensure_ascii=False), event_type),
    )


async def _load_latest_map(event_type: str, id_field: str, conn: Any | None = None) -> dict[str, dict[str, Any]]:
    rows = await db._rows_of_type(event_type, conn)
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if isinstance(r, dict) and r.get(id_field):
            out[str(r[id_field])] = r
    return out


async def _next_running_no(conn: Any, event_type: str, field_name: str, prefix: str, width: int = 4) -> str:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"uo69:{event_type}:{prefix}",))
    rows = await db._rows_of_type(event_type, conn)
    max_seq = 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        val = str(r.get(field_name) or "")
        if val.startswith(prefix):
            tail = val[len(prefix):]
            if tail.isdigit():
                max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1:0{width}d}"


def _calc_doc_totals(
    items: list[dict[str, Any]],
    vat_mode: str = "exclude",
    bill_discount: Decimal = Decimal("0.00"),
    vat_registered: bool = True,
) -> dict[str, Any]:
    mode = str(vat_mode or "exclude").lower()
    if not vat_registered:
        mode = "none"
    if mode not in ("exclude", "include", "none"):
        mode = "exclude"

    subtotal = Decimal("0.00")
    line_disc = Decimal("0.00")
    clean_items: list[dict[str, Any]] = []
    for it in items:
        qty = int(it.get("qty") or 0)
        if qty <= 0:
            raise WholesaleError("จำนวนสินค้าต้องมากกว่า 0")
        up = _d2(it.get("unit_price"))
        if up < 0:
            raise WholesaleError("ราคาต่อหน่วยต้องไม่ติดลบ")
        gross = _d2(up * qty)
        dt = "percent" if str(it.get("discount_type") or "amount").lower() == "percent" else "amount"
        dv = max(Decimal("0.00"), _d2(it.get("discount_value") or 0))
        if dt == "percent":
            if dv > Decimal("100"):
                raise WholesaleError("ส่วนลดรายรายการต้องไม่เกิน 100%")
            da = _d2(gross * dv / Decimal("100"))
        else:
            da = min(gross, dv)
        net = max(Decimal("0.00"), _d2(gross - da))
        subtotal += gross
        line_disc += da
        clean_items.append({
            "product_id": int(it["product_id"]) if it.get("product_id") else None,
            "sku": _clean_text(it.get("sku") or "", 64),
            "name": _clean_text(it.get("name") or "", 200),
            "unit": _clean_text(it.get("unit") or "ชิ้น", 32),
            "qty": qty,
            "delivered_qty": int(it.get("delivered_qty") or 0),
            "unit_price": float(up),
            "discount_type": dt,
            "discount_value": float(dv),
            "discount_amount": float(da),
            "line_total": float(net),
        })

    after_line = max(Decimal("0.00"), _d2(subtotal - line_disc))
    bdisc = min(after_line, max(Decimal("0.00"), _d2(bill_discount)))
    after_disc = max(Decimal("0.00"), _d2(after_line - bdisc))

    if mode == "exclude":
        vat_base = after_disc
        vat_amount = _d2(vat_base * VAT_RATE)
        grand_total = _d2(vat_base + vat_amount)
    elif mode == "include":
        grand_total = after_disc
        vat_base = (grand_total / (Decimal("1") + VAT_RATE)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        vat_amount = _d2(grand_total - vat_base)
    else:
        vat_base = after_disc
        vat_amount = Decimal("0.00")
        grand_total = after_disc

    return {
        "items": clean_items,
        "vat_mode": mode,
        "subtotal": float(subtotal),
        "line_discount_total": float(line_disc),
        "bill_discount": float(bdisc),
        "discount_amount": float(_d2(line_disc + bdisc)),
        "vat_base": float(vat_base),
        "vat_amount": float(vat_amount),
        "grand_total": float(grand_total),
        "baht_text": quotes.baht_text(grand_total),
    }


def _customer_snapshot(c: dict[str, Any]) -> dict[str, Any]:
    bt = c.get("branch_type") or "head_office"
    bc = c.get("branch_code") or "00000"
    bl = f"สาขาที่ {bc}" if bt == "branch" and bc != "00000" else "สำนักงานใหญ่"
    return {
        "customer_id": c["customer_id"],
        "name": c["name"],
        "contact_name": c.get("contact_name") or "",
        "phone": c.get("phone") or "",
        "email": c.get("email") or "",
        "address": c.get("address") or "",
        "tax_id": c.get("tax_id") or "",
        "branch_type": bt,
        "branch_code": bc,
        "branch_label": bl,
        "credit_term_days": int(c.get("credit_term_days") or 30),
        "credit_limit": float(c.get("credit_limit") or 0),
        "price_tier": c.get("price_tier") or "retail",
        "discount_percent": float(c.get("discount_percent") or 0),
    }


# ------------------------------------------------------------------ 1. Customers
async def list_customers(*, q: str | None = None, include_inactive: bool = False) -> list[dict[str, Any]]:
    cmap = await _load_latest_map(WS_CUSTOMER_EVENT, "customer_id")
    rows = [c for c in cmap.values() if include_inactive or c.get("is_active", True)]
    if q and q.strip():
        ql = q.strip().lower()
        rows = [
            c for c in rows
            if ql in " ".join(
                str(c.get(k) or "") for k in ("customer_id", "name", "contact_name", "phone", "tax_id")
            ).lower()
        ]
    rows.sort(key=lambda c: (not c.get("is_active", True), c.get("name") or ""))
    return rows


async def get_customer(customer_id: str) -> dict[str, Any]:
    cmap = await _load_latest_map(WS_CUSTOMER_EVENT, "customer_id")
    c = cmap.get(str(customer_id or "").strip().upper())
    if not c:
        raise WholesaleError("ไม่พบข้อมูลลูกค้าขายส่งนี้", 404)
    return c


async def upsert_customer(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    name = _clean_text(fields.get("name"), 200)
    if not name:
        raise WholesaleError("กรุณาระบุชื่อลูกค้า / ชื่อบริษัท")
    tax_raw = str(fields.get("tax_id") or "").strip()
    tax_id = ""
    if tax_raw:
        try:
            tax_id = companies.validate_thai_tax_id(tax_raw, required=True)
        except companies.CompanyError as exc:
            raise WholesaleError(exc.message, exc.status_code) from None

    bt = "branch" if str(fields.get("branch_type") or "").lower() == "branch" else "head_office"
    bc_digits = re.sub(r"\D", "", str(fields.get("branch_code") or ""))
    bc = bc_digits.zfill(5) if (bt == "branch" and bc_digits) else "00000"
    if bc == "00000":
        bt = "head_office"

    try:
        term_days = max(0, min(365, int(fields.get("credit_term_days") if fields.get("credit_term_days") not in (None, "") else 30)))
    except (TypeError, ValueError):
        raise WholesaleError("เครดิตเทอม (วัน) ต้องเป็นตัวเลข")
    credit_limit = max(Decimal("0.00"), _d2(fields.get("credit_limit") or 0))
    tier = str(fields.get("price_tier") or "retail").lower()
    if tier not in PRICE_TIERS:
        tier = "retail"
    disc_pct = max(Decimal("0.00"), min(Decimal("100.00"), _d2(fields.get("discount_percent") or 0)))

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("uo69:ws_customer",))
            cmap = await _load_latest_map(WS_CUSTOMER_EVENT, "customer_id", conn)
            raw_id = str(fields.get("customer_id") or "").strip().upper()
            if raw_id and raw_id in cmap:
                cid = raw_id
                cur = cmap[cid]
            else:
                nums = [int(k[3:]) for k in cmap if k.startswith("WC-") and k[3:].isdigit()]
                cid = f"WC-{(max(nums) + 1 if nums else 1):04d}"
                cur = {}
            now = _now_iso()
            rec = {
                "customer_id": cid,
                "name": name,
                "contact_name": _clean_text(fields.get("contact_name") if "contact_name" in fields else cur.get("contact_name", ""), 120),
                "phone": _clean_text(fields.get("phone") if "phone" in fields else cur.get("phone", ""), 60),
                "email": _clean_text(fields.get("email") if "email" in fields else cur.get("email", ""), 160),
                "address": _clean_multiline(fields.get("address") if "address" in fields else cur.get("address", ""), 500),
                "tax_id": tax_id,
                "branch_type": bt,
                "branch_code": bc,
                "branch_label": f"สาขาที่ {bc}" if bt == "branch" else "สำนักงานใหญ่",
                "credit_term_days": term_days,
                "credit_limit": float(credit_limit),
                "price_tier": tier,
                "price_tier_label": PRICE_TIER_TH.get(tier, tier),
                "discount_percent": float(disc_pct),
                "owner_branch": branches.normalize_branch_code(fields.get("owner_branch") or cur.get("owner_branch")),
                "notes": _clean_multiline(fields.get("notes") if "notes" in fields else cur.get("notes", ""), 500),
                "is_active": bool(fields.get("is_active", cur.get("is_active", True))),
                "created_at": cur.get("created_at") or now,
                "updated_at": now,
                "updated_by": str(actor.get("username") or ""),
            }
            await _append_event(conn, WS_CUSTOMER_EVENT, rec, actor)
            return rec


# ------------------------------------------------------------------ 2. Price Tiers & Catalog
async def list_price_tiers() -> dict[int, dict[str, Any]]:
    rows = await db._rows_of_type(WS_PRICE_TIER_EVENT)
    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        if isinstance(r, dict) and r.get("product_id"):
            out[int(r["product_id"])] = r
    return out


async def save_price_tier(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    try:
        pid = int(fields.get("product_id") or 0)
    except (TypeError, ValueError):
        raise WholesaleError("กรุณาเลือกสินค้า")
    prod = await db.fetch_one("SELECT id, sku, name, unit, sale_price FROM products WHERE id = %s", (pid,))
    if not prod:
        raise WholesaleError("ไม่พบสินค้านี้", 404)

    rec = {
        "product_id": pid,
        "sku": prod["sku"],
        "name": prod["name"],
        "sale_price": float(prod.get("sale_price") or 0),
        "tier1_price": _f2(fields.get("tier1_price") or 0),
        "tier2_price": _f2(fields.get("tier2_price") or 0),
        "tier3_price": _f2(fields.get("tier3_price") or 0),
        "min_qty_tier1": max(0, int(fields.get("min_qty_tier1") or 0)),
        "min_qty_tier2": max(0, int(fields.get("min_qty_tier2") or 0)),
        "min_qty_tier3": max(0, int(fields.get("min_qty_tier3") or 0)),
        "updated_at": _now_iso(),
        "updated_by": str(actor.get("username") or ""),
    }
    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await _append_event(conn, WS_PRICE_TIER_EVENT, rec, actor)
    return rec


def resolve_unit_price(
    sale_price: Any,
    tier_cfg: dict[str, Any] | None,
    customer: dict[str, Any] | None,
    qty: int = 1,
) -> float:
    base = _d2(sale_price)
    t = tier_cfg or {}
    if customer:
        pt = str(customer.get("price_tier") or "retail").lower()
        if pt == "tier1" and float(t.get("tier1_price") or 0) > 0:
            return _f2(t["tier1_price"])
        if pt == "tier2" and float(t.get("tier2_price") or 0) > 0:
            return _f2(t["tier2_price"])
        if pt == "tier3" and float(t.get("tier3_price") or 0) > 0:
            return _f2(t["tier3_price"])
        if pt == "percent":
            dp = _d2(customer.get("discount_percent") or 0)
            if dp > 0:
                return _f2(base * (Decimal("100") - dp) / Decimal("100"))
    # Volume tier fallback
    for tk, mk in (("tier3_price", "min_qty_tier3"), ("tier2_price", "min_qty_tier2"), ("tier1_price", "min_qty_tier1")):
        mq = int(t.get(mk) or 0)
        tp = float(t.get(tk) or 0)
        if mq > 0 and tp > 0 and qty >= mq:
            return _f2(tp)
    return float(base)


async def wholesale_catalog(
    warehouse_code: str | None = None,
    customer_id: str | None = None,
    search: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Wholesale product catalog (never returns cost_price)."""
    wh_id = None
    if warehouse_code:
        wh = await db.fetch_one("SELECT id, code FROM warehouses WHERE UPPER(code) = UPPER(%s) AND is_active", (warehouse_code,))
        if wh:
            wh_id = int(wh["id"])
    cust = None
    if customer_id:
        try:
            cust = await get_customer(customer_id)
        except WholesaleError:
            cust = None
    tiers = await list_price_tiers()
    s = (search or "").strip()[:100]
    like = "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    if wh_id:
        rows = await db.fetch_all(
            """
            SELECT p.id, p.sku, p.barcode, p.name, p.brand, p.unit, p.sale_price,
                   COALESCE(i.on_hand_qty, 0) AS on_hand_qty,
                   COALESCE(i.reserved_qty, 0) AS reserved_qty,
                   COALESCE(i.available_qty, 0) AS available_qty
            FROM products p
            LEFT JOIN inventory i ON i.product_id = p.id AND i.warehouse_id = %s
            WHERE p.is_active
              AND (%s = '' OR p.sku ILIKE %s OR p.name ILIKE %s OR COALESCE(p.barcode,'') ILIKE %s)
            ORDER BY p.name ASC
            LIMIT %s
            """,
            (wh_id, s, like, like, like, max(1, min(limit, 200))),
        )
    else:
        rows = await db.fetch_all(
            """
            SELECT p.id, p.sku, p.barcode, p.name, p.brand, p.unit, p.sale_price,
                   COALESCE(SUM(i.on_hand_qty), 0) AS on_hand_qty,
                   COALESCE(SUM(i.reserved_qty), 0) AS reserved_qty,
                   COALESCE(SUM(i.available_qty), 0) AS available_qty
            FROM products p
            LEFT JOIN inventory i ON i.product_id = p.id
            LEFT JOIN warehouses w ON w.id = i.warehouse_id AND w.is_active AND UPPER(w.code) <> 'WH-RTN'
            WHERE p.is_active
              AND (%s = '' OR p.sku ILIKE %s OR p.name ILIKE %s OR COALESCE(p.barcode,'') ILIKE %s)
            GROUP BY p.id
            ORDER BY p.name ASC
            LIMIT %s
            """,
            (s, like, like, like, max(1, min(limit, 200))),
        )
    out = []
    for r in rows:
        pid = int(r["id"])
        t = tiers.get(pid) or {}
        eff = resolve_unit_price(r.get("sale_price"), t, cust, qty=1)
        out.append({
            "product_id": pid,
            "sku": r["sku"],
            "barcode": r.get("barcode") or "",
            "name": r["name"],
            "brand": r.get("brand") or "",
            "unit": r.get("unit") or "ชิ้น",
            "sale_price": float(r.get("sale_price") or 0),
            "tier1_price": float(t.get("tier1_price") or 0),
            "tier2_price": float(t.get("tier2_price") or 0),
            "tier3_price": float(t.get("tier3_price") or 0),
            "min_qty_tier1": int(t.get("min_qty_tier1") or 0),
            "min_qty_tier2": int(t.get("min_qty_tier2") or 0),
            "min_qty_tier3": int(t.get("min_qty_tier3") or 0),
            "effective_price": eff,
            "on_hand_qty": int(r.get("on_hand_qty") or 0),
            "reserved_qty": int(r.get("reserved_qty") or 0),
            "available_qty": int(r.get("available_qty") or 0),
        })
    return out


# ------------------------------------------------------------------ Credit Check Helper
async def customer_outstanding_ar(customer_id: str, conn: Any | None = None) -> float:
    invs = await _load_latest_map(WS_INVOICE_EVENT, "invoice_id", conn)
    cid = str(customer_id or "").strip().upper()
    total = Decimal("0.00")
    for inv in invs.values():
        if inv.get("customer_id") == cid and inv.get("status") in ("unpaid", "partial"):
            total += _d2(inv.get("remaining_amount"))
    return float(total)


def _credit_warning(cust: dict[str, Any], current_ar: float, new_amount: float) -> dict[str, Any]:
    limit = float(cust.get("credit_limit") or 0)
    projected = round(current_ar + new_amount, 2)
    exceeded = limit > 0 and projected > limit
    msg = ""
    if exceeded:
        over = round(projected - limit, 2)
        msg = f"⚠️ เกินวงเงินเครดิต {over:,.2f} บาท (วงเงิน {limit:,.2f} · ค้างเดิม {current_ar:,.2f} + ใบนี้ {new_amount:,.2f})"
    return {
        "exceeded": exceeded,
        "credit_limit": limit,
        "current_ar": round(current_ar, 2),
        "new_amount": round(new_amount, 2),
        "projected_ar": projected,
        "message": msg,
    }


# ------------------------------------------------------------------ 3. Sales Orders (SO)
async def _resolve_items_from_products(raw_items: Any, cust: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list) or not raw_items:
        raise WholesaleError("กรุณาเลือกสินค้าอย่างน้อย 1 รายการ")
    tiers = await list_price_tiers()
    out: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        qty = int(raw.get("qty") or 0)
        if qty <= 0:
            raise WholesaleError("จำนวนสินค้าต้องมากกว่า 0")
        pid = raw.get("product_id")
        prod = None
        if pid:
            prod = await db.fetch_one("SELECT id, sku, name, unit, sale_price FROM products WHERE id = %s", (int(pid),))
        elif raw.get("sku"):
            prod = await db.fetch_one("SELECT id, sku, name, unit, sale_price FROM products WHERE UPPER(sku) = UPPER(%s)", (str(raw["sku"]).strip(),))
        if prod:
            p_id = int(prod["id"])
            sku = prod["sku"]
            name = _clean_text(raw.get("name") or prod["name"], 200)
            unit = _clean_text(raw.get("unit") or prod.get("unit") or "ชิ้น", 32)
            if raw.get("unit_price") not in (None, ""):
                up = _f2(raw["unit_price"])
            else:
                up = resolve_unit_price(prod.get("sale_price"), tiers.get(p_id), cust, qty=qty)
        else:
            p_id = None
            sku = _clean_text(raw.get("sku") or "", 64)
            name = _clean_text(raw.get("name") or "", 200)
            if not name:
                raise WholesaleError("กรุณาระบุชื่อสินค้า")
            unit = _clean_text(raw.get("unit") or "ชิ้น", 32)
            up = _f2(raw.get("unit_price") or 0)
        out.append({
            "product_id": p_id,
            "sku": sku,
            "name": name,
            "unit": unit,
            "qty": qty,
            "delivered_qty": 0,
            "unit_price": up,
            "discount_type": raw.get("discount_type") or "amount",
            "discount_value": raw.get("discount_value") or 0,
        })
    return out


async def create_order(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    await branches.ensure_loaded()
    await companies.ensure_loaded()
    cust = await get_customer(str(fields.get("customer_id") or ""))
    bcode = branches.normalize_branch_code(fields.get("branch_code") or cust.get("owner_branch"))
    comp = companies.resolve_company(fields.get("company_id"), bcode)
    comp_snap = companies.company_snapshot(comp)
    wh_code = str(fields.get("warehouse_code") or "").strip().upper()
    if not wh_code:
        br = branches.get_branch(bcode)
        wh_list = (br or {}).get("warehouse_codes") or []
        wh_code = wh_list[0] if wh_list else "WH-01"

    items_in = await _resolve_items_from_products(fields.get("items"), cust)
    vat_mode = str(fields.get("vat_mode") or ("exclude" if comp_snap["vat_registered"] else "none"))
    totals = _calc_doc_totals(items_in, vat_mode=vat_mode, bill_discount=_d2(fields.get("bill_discount") or 0), vat_registered=comp_snap["vat_registered"])
    issue_date = _parse_date(fields.get("issue_date"))
    due_date = _parse_date(fields.get("due_date"), date.fromisoformat(issue_date) + timedelta(days=int(cust.get("credit_term_days") or 30)))

    now = _now_bkk()
    prefix = companies.doc_prefix_str(comp_snap, f"SO-{now.strftime('%y%m')}-")

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            cur_ar = await customer_outstanding_ar(cust["customer_id"], conn)
            cw = _credit_warning(cust, cur_ar, totals["grand_total"])
            order_no = await _next_running_no(conn, WS_ORDER_EVENT, "order_no", prefix)
            oid = "SO" + secrets.token_hex(4).upper()
            rec = {
                "order_id": oid,
                "order_no": order_no,
                "company_id": comp_snap["company_id"],
                "company_snapshot": comp_snap,
                "branch_code": bcode,
                "warehouse_code": wh_code,
                "customer_id": cust["customer_id"],
                "customer_snapshot": _customer_snapshot(cust),
                "quote_id": _clean_text(fields.get("quote_id") or "", 40),
                "quote_no": _clean_text(fields.get("quote_no") or "", 40),
                "issue_date": issue_date,
                "due_date": due_date,
                "status": "confirmed" if fields.get("confirm_immediately", True) else "draft",
                "credit_warning": cw,
                "notes": _clean_multiline(fields.get("notes") or "", 1000),
                "created_at": now.isoformat(timespec="seconds"),
                "created_by": str(actor.get("username") or ""),
                "updated_at": now.isoformat(timespec="seconds"),
                **totals,
            }
            await _append_event(conn, WS_ORDER_EVENT, rec, actor)
            return rec


async def convert_quote_to_order(quote_id: str, fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    q = await quotes.get_quote(quote_id)
    cid = str(fields.get("customer_id") or "").strip().upper()
    if not cid:
        # Auto-match or auto-create wholesale customer from quote's customer info
        qc = q.get("customer") or {}
        cname = _clean_text(qc.get("company_name") or qc.get("contact_name") or "ลูกค้าจากใบเสนอราคา", 200)
        existing = await list_customers(q=cname, include_inactive=True)
        match = next((c for c in existing if c["name"].lower() == cname.lower()), None)
        if match:
            cid = match["customer_id"]
        else:
            new_c = await upsert_customer({
                "name": cname,
                "contact_name": qc.get("contact_name") or "",
                "phone": qc.get("phone") or "",
                "email": qc.get("email") or "",
                "address": qc.get("address") or "",
                "credit_term_days": 30,
                "credit_limit": 0,
            }, actor)
            cid = new_c["customer_id"]

    q_items = []
    for it in q.get("items") or []:
        q_items.append({
            "sku": it.get("sku") or "",
            "name": it.get("name") or "",
            "unit": it.get("unit") or "ชิ้น",
            "qty": max(1, int(round(float(it.get("qty") or 1)))),
            "unit_price": float(it.get("unit_price") or 0),
            "discount_type": it.get("discount_type") or "amount",
            "discount_value": float(it.get("discount_value") or 0),
        })
    t = quotes.quote_totals(q)
    order_fields = {
        "customer_id": cid,
        "company_id": fields.get("company_id") or q.get("company_id"),
        "branch_code": fields.get("branch_code") or q.get("branch_code"),
        "warehouse_code": fields.get("warehouse_code") or "",
        "quote_id": q["quote_id"],
        "quote_no": q.get("quote_no") or "",
        "items": q_items,
        "vat_mode": t.get("vat_mode") or q.get("vat_mode") or "exclude",
        "bill_discount": t.get("overall_discount_amount") or 0,
        "notes": fields.get("notes") or f"แปลงจากใบเสนอราคา {q.get('quote_no') or q['quote_id']}",
    }
    return await create_order(order_fields, actor)


async def list_orders(*, customer_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    omap = await _load_latest_map(WS_ORDER_EVENT, "order_id")
    rows = list(omap.values())
    if customer_id:
        cid = customer_id.strip().upper()
        rows = [r for r in rows if r.get("customer_id") == cid]
    if status:
        rows = [r for r in rows if r.get("status") == status]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:limit]


async def get_order(order_id: str) -> dict[str, Any]:
    omap = await _load_latest_map(WS_ORDER_EVENT, "order_id")
    o = omap.get(str(order_id or "").strip().upper())
    if not o:
        raise WholesaleError("ไม่พบใบสั่งขายนี้", 404)
    return o


# ------------------------------------------------------------------ 4. Delivery Notes (DO) — Atomic Stock OUT
async def create_delivery(order_id: str, fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    order = await get_order(order_id)
    if order.get("status") == "cancelled":
        raise WholesaleError("ไม่สามารถออกใบส่งของให้ใบสั่งขายที่ยกเลิกแล้ว")

    wh_code = str(fields.get("warehouse_code") or order.get("warehouse_code") or "WH-01").strip().upper()
    if db.is_quarantine_warehouse(wh_code):
        raise WholesaleError("ไม่สามารถตัดสต๊อกขายส่งจากคลังพักสินค้า (WH-RTN) ได้")

    # Determine delivery items (default: remaining undelivered items of order)
    req_items = fields.get("items")
    order_items = [dict(it) for it in (order.get("items") or [])]
    deliv_lines: list[dict[str, Any]] = []
    if isinstance(req_items, list) and req_items:
        for ri in req_items:
            q_send = int(ri.get("qty") or 0)
            if q_send <= 0:
                continue
            match = None
            for oi in order_items:
                if (ri.get("product_id") and oi.get("product_id") == int(ri["product_id"])) or (
                    ri.get("sku") and str(oi.get("sku") or "").upper() == str(ri["sku"]).strip().upper()
                ):
                    match = oi
                    break
            if not match:
                raise WholesaleError(f"ไม่พบสินค้า {ri.get('sku') or ri.get('product_id')} ในใบสั่งขาย")
            rem = int(match["qty"]) - int(match.get("delivered_qty") or 0)
            if q_send > rem:
                raise WholesaleError(f"จำนวนส่ง {match['name']} ({q_send}) เกินจำนวนค้างส่ง ({rem})")
            deliv_lines.append({"order_item": match, "qty": q_send})
    else:
        for oi in order_items:
            rem = int(oi["qty"]) - int(oi.get("delivered_qty") or 0)
            if rem > 0:
                deliv_lines.append({"order_item": oi, "qty": rem})

    if not deliv_lines:
        raise WholesaleError("ใบสั่งขายนี้ส่งสินค้าครบทุกรายการแล้ว")

    comp_snap = order["company_snapshot"]
    now = _now_bkk()
    prefix = companies.doc_prefix_str(comp_snap, f"DO-{now.strftime('%y%m')}-")
    delivery_date = _parse_date(fields.get("delivery_date"))

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                "SELECT id, code, name FROM warehouses WHERE UPPER(code) = UPPER(%s) AND is_active",
                (wh_code,),
            )
            wh = await cur.fetchone()
            if not wh:
                raise WholesaleError(f"ไม่พบคลังสินค้า {wh_code}", 404)
            wh_id = int(wh["id"])

            # Group stock-tracked products and verify available_qty (respects reservations!)
            qty_by_pid: dict[int, int] = defaultdict(int)
            for dl in deliv_lines:
                pid = dl["order_item"].get("product_id")
                if pid:
                    qty_by_pid[int(pid)] += int(dl["qty"])

            pids = sorted(qty_by_pid.keys())
            if pids:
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
                        oi = next(dl["order_item"] for dl in deliv_lines if dl["order_item"].get("product_id") == pid)
                        raise WholesaleError(
                            f"สต๊อกไม่พอสำหรับ {oi['sku']} ({oi['name']}) ในคลัง {wh['code']}: พร้อมขาย {avail} ต้องการ {need} (หักยอดจองแล้ว)",
                            409,
                        )

            delivery_no = await _next_running_no(conn, WS_DELIVERY_EVENT, "delivery_no", prefix)
            did = "DO" + secrets.token_hex(4).upper()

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
                    (pid, wh_id, -q_out, delivery_no, f"ขายส่ง ใบส่งของ {delivery_no} ({order['order_no']})", int(actor["id"]), f"ws_do:{delivery_no}:{pid}"),
                )

            do_items = []
            for dl in deliv_lines:
                oi = dl["order_item"]
                oi["delivered_qty"] = int(oi.get("delivered_qty") or 0) + int(dl["qty"])
                do_items.append({
                    "product_id": oi.get("product_id"),
                    "sku": oi.get("sku") or "",
                    "name": oi["name"],
                    "unit": oi.get("unit") or "ชิ้น",
                    "qty": int(dl["qty"]),
                    "unit_price": float(oi.get("unit_price") or 0),
                    "line_total": _f2(_d2(oi.get("unit_price")) * int(dl["qty"])),
                })

            all_done = all(int(oi.get("delivered_qty") or 0) >= int(oi["qty"]) for oi in order_items)
            updated_order = dict(order)
            updated_order["items"] = order_items
            updated_order["status"] = "delivered" if all_done else "partial_delivered"
            updated_order["updated_at"] = now.isoformat(timespec="seconds")
            await _append_event(conn, WS_ORDER_EVENT, updated_order, actor)

            do_rec = {
                "delivery_id": did,
                "delivery_no": delivery_no,
                "order_id": order["order_id"],
                "order_no": order["order_no"],
                "company_id": comp_snap["company_id"],
                "company_snapshot": comp_snap,
                "branch_code": order["branch_code"],
                "warehouse_code": wh["code"],
                "warehouse_id": wh_id,
                "customer_id": order["customer_id"],
                "customer_snapshot": order["customer_snapshot"],
                "delivery_date": delivery_date,
                "receiver_name": _clean_text(fields.get("receiver_name") or "", 120),
                "notes": _clean_multiline(fields.get("notes") or "", 500),
                "items": do_items,
                "status": "delivered",
                "created_at": now.isoformat(timespec="seconds"),
                "created_by": str(actor.get("username") or ""),
            }
            await _append_event(conn, WS_DELIVERY_EVENT, do_rec, actor)
            return do_rec


async def list_deliveries(*, order_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    dmap = await _load_latest_map(WS_DELIVERY_EVENT, "delivery_id")
    rows = list(dmap.values())
    if order_id:
        oid = order_id.strip().upper()
        rows = [r for r in rows if r.get("order_id") == oid]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:limit]


async def get_delivery(delivery_id: str) -> dict[str, Any]:
    dmap = await _load_latest_map(WS_DELIVERY_EVENT, "delivery_id")
    d = dmap.get(str(delivery_id or "").strip().upper())
    if not d:
        raise WholesaleError("ไม่พบใบส่งของนี้", 404)
    return d


# ------------------------------------------------------------------ 5. Invoices / Tax Invoices (INV)
async def create_invoice(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    await branches.ensure_loaded()
    await companies.ensure_loaded()
    order = None
    delivery = None
    if fields.get("delivery_id"):
        delivery = await get_delivery(str(fields["delivery_id"]))
        order = await get_order(delivery["order_id"])
    elif fields.get("order_id"):
        order = await get_order(str(fields["order_id"]))

    if order:
        cust = await get_customer(order["customer_id"])
        bcode = order["branch_code"]
        comp_snap = order["company_snapshot"]
        raw_items = fields.get("items") or (delivery["items"] if delivery else order["items"])
        vat_mode = fields.get("vat_mode") or order.get("vat_mode") or "exclude"
        bill_disc = _d2(fields.get("bill_discount") if "bill_discount" in fields else (0 if delivery else order.get("bill_discount", 0)))
    else:
        cust = await get_customer(str(fields.get("customer_id") or ""))
        bcode = branches.normalize_branch_code(fields.get("branch_code") or cust.get("owner_branch"))
        comp = companies.resolve_company(fields.get("company_id"), bcode)
        comp_snap = companies.company_snapshot(comp)
        raw_items = await _resolve_items_from_products(fields.get("items"), cust)
        vat_mode = fields.get("vat_mode") or ("exclude" if comp_snap["vat_registered"] else "none")
        bill_disc = _d2(fields.get("bill_discount") or 0)

    totals = _calc_doc_totals(raw_items, vat_mode=str(vat_mode), bill_discount=bill_disc, vat_registered=bool(comp_snap.get("vat_registered", True)))
    issue_date = _parse_date(fields.get("issue_date"))
    due_date = _parse_date(fields.get("due_date"), date.fromisoformat(issue_date) + timedelta(days=int(cust.get("credit_term_days") or 30)))

    now = _now_bkk()
    prefix = companies.doc_prefix_str(comp_snap, f"INV-{now.strftime('%y%m')}-")

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            cur_ar = await customer_outstanding_ar(cust["customer_id"], conn)
            cw = _credit_warning(cust, cur_ar, totals["grand_total"])
            inv_no = await _next_running_no(conn, WS_INVOICE_EVENT, "invoice_no", prefix)
            iid = "INV" + secrets.token_hex(4).upper()
            rec = {
                "invoice_id": iid,
                "invoice_no": inv_no,
                "order_id": order["order_id"] if order else "",
                "order_no": order["order_no"] if order else "",
                "delivery_id": delivery["delivery_id"] if delivery else "",
                "delivery_no": delivery["delivery_no"] if delivery else "",
                "company_id": comp_snap["company_id"],
                "company_snapshot": comp_snap,
                "branch_code": bcode,
                "customer_id": cust["customer_id"],
                "customer_snapshot": _customer_snapshot(cust),
                "issue_date": issue_date,
                "due_date": due_date,
                "paid_amount": 0.0,
                "wht_total": 0.0,
                "cn_total": 0.0,
                "dn_total": 0.0,
                "remaining_amount": totals["grand_total"],
                "status": "unpaid",
                "billing_note_id": "",
                "billing_no": "",
                "credit_warning": cw,
                "notes": _clean_multiline(fields.get("notes") or "", 1000),
                "created_at": now.isoformat(timespec="seconds"),
                "created_by": str(actor.get("username") or ""),
                "updated_at": now.isoformat(timespec="seconds"),
                **totals,
            }
            await _append_event(conn, WS_INVOICE_EVENT, rec, actor)
            return rec


async def list_invoices(
    *,
    customer_id: str | None = None,
    status: str | None = None,
    company_id: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    imap = await _load_latest_map(WS_INVOICE_EVENT, "invoice_id")
    rows = list(imap.values())
    if customer_id:
        cid = customer_id.strip().upper()
        rows = [r for r in rows if r.get("customer_id") == cid]
    if status:
        rows = [r for r in rows if r.get("status") == status]
    if company_id:
        coid = company_id.strip().upper()
        rows = [r for r in rows if r.get("company_id") == coid]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:limit]


async def get_invoice(invoice_id: str) -> dict[str, Any]:
    imap = await _load_latest_map(WS_INVOICE_EVENT, "invoice_id")
    inv = imap.get(str(invoice_id or "").strip().upper())
    if not inv:
        raise WholesaleError("ไม่พบใบแจ้งหนี้นี้", 404)
    return inv


# ------------------------------------------------------------------ 6. Billing Notes (BN)
async def create_billing_note(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    raw_ids = fields.get("invoice_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise WholesaleError("กรุณาเลือกใบแจ้งหนี้อย่างน้อย 1 ใบเพื่อรวมใบวางบิล")
    ids = [str(x).strip().upper() for x in raw_ids if str(x).strip()]

    now = _now_bkk()
    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            imap = await _load_latest_map(WS_INVOICE_EVENT, "invoice_id", conn)
            invs: list[dict[str, Any]] = []
            for iid in ids:
                inv = imap.get(iid)
                if not inv:
                    raise WholesaleError(f"ไม่พบใบแจ้งหนี้ {iid}", 404)
                if inv.get("status") not in ("unpaid", "partial"):
                    raise WholesaleError(f"ใบแจ้งหนี้ {inv['invoice_no']} ไม่อยู่ในสถานะค้างชำระ")
                invs.append(inv)
            cids = {i["customer_id"] for i in invs}
            if len(cids) > 1:
                raise WholesaleError("ใบวางบิลหนึ่งใบต้องเป็นของลูกค้าคนเดียวกันเท่านั้น")
            comp_ids = {i["company_id"] for i in invs}
            if len(comp_ids) > 1:
                raise WholesaleError("ใบวางบิลหนึ่งใบต้องเป็นของบริษัทผู้ออกบิลเดียวกันเท่านั้น")

            first = invs[0]
            comp_snap = first["company_snapshot"]
            prefix = companies.doc_prefix_str(comp_snap, f"BN-{now.strftime('%y%m')}-")
            bn_no = await _next_running_no(conn, WS_BILLING_EVENT, "billing_no", prefix)
            bid = "BN" + secrets.token_hex(4).upper()
            issue_date = _parse_date(fields.get("issue_date"))
            due_date = _parse_date(fields.get("due_date"), max(date.fromisoformat(i["due_date"]) for i in invs))

            inv_rows = []
            total = Decimal("0.00")
            for inv in invs:
                rem = _d2(inv.get("remaining_amount"))
                total += rem
                inv_rows.append({
                    "invoice_id": inv["invoice_id"],
                    "invoice_no": inv["invoice_no"],
                    "issue_date": inv["issue_date"],
                    "due_date": inv["due_date"],
                    "grand_total": float(inv["grand_total"]),
                    "remaining_amount": float(rem),
                })
                upd = dict(inv)
                upd["billing_note_id"] = bid
                upd["billing_no"] = bn_no
                upd["updated_at"] = now.isoformat(timespec="seconds")
                await _append_event(conn, WS_INVOICE_EVENT, upd, actor)

            bn_rec = {
                "billing_id": bid,
                "billing_no": bn_no,
                "company_id": comp_snap["company_id"],
                "company_snapshot": comp_snap,
                "branch_code": first["branch_code"],
                "customer_id": first["customer_id"],
                "customer_snapshot": first["customer_snapshot"],
                "issue_date": issue_date,
                "due_date": due_date,
                "invoice_ids": [i["invoice_id"] for i in invs],
                "invoice_rows": inv_rows,
                "total_amount": float(total),
                "baht_text": quotes.baht_text(total),
                "notes": _clean_multiline(fields.get("notes") or "", 500),
                "status": "open",
                "created_at": now.isoformat(timespec="seconds"),
                "created_by": str(actor.get("username") or ""),
            }
            await _append_event(conn, WS_BILLING_EVENT, bn_rec, actor)
            return bn_rec


async def list_billing_notes(*, customer_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    bmap = await _load_latest_map(WS_BILLING_EVENT, "billing_id")
    rows = list(bmap.values())
    if customer_id:
        cid = customer_id.strip().upper()
        rows = [r for r in rows if r.get("customer_id") == cid]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:limit]


async def get_billing_note(billing_id: str) -> dict[str, Any]:
    bmap = await _load_latest_map(WS_BILLING_EVENT, "billing_id")
    b = bmap.get(str(billing_id or "").strip().upper())
    if not b:
        raise WholesaleError("ไม่พบใบวางบิลนี้", 404)
    return b


# ------------------------------------------------------------------ 7. Receipts & Payment Recording (REC)
async def record_payment(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    method = str(fields.get("payment_method") or "transfer").lower()
    if method not in PAYMENT_METHODS:
        raise WholesaleError("วิธีรับชำระต้องเป็น cash, transfer หรือ cheque")
    try:
        wht_rate = int(fields.get("wht_rate") or 0)
    except (TypeError, ValueError):
        wht_rate = 0
    if wht_rate not in WHT_RATES:
        raise WholesaleError("อัตราภาษีหัก ณ ที่จ่ายรองรับ 0%, 1% หรือ 3%")

    payment_date = _parse_date(fields.get("payment_date"))
    now = _now_bkk()

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            imap = await _load_latest_map(WS_INVOICE_EVENT, "invoice_id", conn)
            bmap = await _load_latest_map(WS_BILLING_EVENT, "billing_id", conn)

            alloc_in = fields.get("allocations")
            if not alloc_in and fields.get("billing_id"):
                bn = bmap.get(str(fields["billing_id"]).strip().upper())
                if not bn:
                    raise WholesaleError("ไม่พบใบวางบิลนี้", 404)
                alloc_in = [
                    {"invoice_id": iid, "amount": float(imap[iid]["remaining_amount"])}
                    for iid in bn.get("invoice_ids") or []
                    if iid in imap and float(imap[iid].get("remaining_amount") or 0) > 0
                ]
            elif not alloc_in and fields.get("invoice_id"):
                iid = str(fields["invoice_id"]).strip().upper()
                inv = imap.get(iid)
                if not inv:
                    raise WholesaleError("ไม่พบใบแจ้งหนี้นี้", 404)
                amt = fields.get("amount") if fields.get("amount") not in (None, "") else inv.get("remaining_amount")
                alloc_in = [{"invoice_id": iid, "amount": amt}]

            if not isinstance(alloc_in, list) or not alloc_in:
                raise WholesaleError("กรุณาระบุใบแจ้งหนี้และยอดรับชำระ")

            allocations: list[dict[str, Any]] = []
            gross_paid = Decimal("0.00")
            wht_total = Decimal("0.00")
            first_inv = None
            touched_bn_ids: set[str] = set()

            for a in alloc_in:
                iid = str(a.get("invoice_id") or "").strip().upper()
                inv = imap.get(iid)
                if not inv:
                    raise WholesaleError(f"ไม่พบใบแจ้งหนี้ {iid}", 404)
                if inv.get("status") not in ("unpaid", "partial"):
                    raise WholesaleError(f"ใบแจ้งหนี้ {inv['invoice_no']} ชำระครบหรือยกเลิกแล้ว")
                amt = _d2(a.get("amount"))
                rem = _d2(inv.get("remaining_amount"))
                if amt <= 0:
                    raise WholesaleError("ยอดรับชำระต้องมากกว่า 0")
                if amt > rem + Decimal("0.01"):
                    raise WholesaleError(f"ยอดรับชำระ ({amt:,.2f}) เกินยอดค้างของ {inv['invoice_no']} ({rem:,.2f})")
                amt = min(amt, rem)
                if first_inv is None:
                    first_inv = inv
                elif inv["customer_id"] != first_inv["customer_id"]:
                    raise WholesaleError("ใบเสร็จรับเงิน 1 ใบต้องรับชำระของลูกค้าคนเดียวกัน")

                # Compute WHT proportionally on pre-VAT base
                inv_gt = _d2(inv.get("grand_total"))
                inv_vb = _d2(inv.get("vat_base"))
                if wht_rate > 0 and inv_gt > 0:
                    prop_base = (amt * inv_vb / inv_gt).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    wht_amt = _d2(prop_base * Decimal(wht_rate) / Decimal("100"))
                else:
                    wht_amt = Decimal("0.00")

                gross_paid += amt
                wht_total += wht_amt

                upd = dict(inv)
                new_paid = _d2(_d2(inv.get("paid_amount")) + amt)
                new_wht = _d2(_d2(inv.get("wht_total")) + wht_amt)
                new_rem = max(Decimal("0.00"), _d2(rem - amt))
                upd["paid_amount"] = float(new_paid)
                upd["wht_total"] = float(new_wht)
                upd["remaining_amount"] = float(new_rem)
                upd["status"] = "paid" if new_rem == Decimal("0.00") else "partial"
                upd["updated_at"] = now.isoformat(timespec="seconds")
                imap[iid] = upd
                await _append_event(conn, WS_INVOICE_EVENT, upd, actor)
                if upd.get("billing_note_id"):
                    touched_bn_ids.add(upd["billing_note_id"])

                allocations.append({
                    "invoice_id": iid,
                    "invoice_no": inv["invoice_no"],
                    "amount": float(amt),
                    "wht_amount": float(wht_amt),
                    "remaining_after": float(new_rem),
                })

            # Explicit override for wht_amount if provided
            if fields.get("wht_amount") not in (None, ""):
                wht_total = min(gross_paid, max(Decimal("0.00"), _d2(fields["wht_amount"])))
            net_received = max(Decimal("0.00"), _d2(gross_paid - wht_total))

            # Update any billing note whose invoices are all paid
            for bid in touched_bn_ids:
                bn = bmap.get(bid)
                if bn and all(imap.get(i, {}).get("status") == "paid" for i in bn.get("invoice_ids") or []):
                    ubn = dict(bn)
                    ubn["status"] = "paid"
                    await _append_event(conn, WS_BILLING_EVENT, ubn, actor)

            assert first_inv is not None
            comp_snap = first_inv["company_snapshot"]
            prefix = companies.doc_prefix_str(comp_snap, f"REC-{now.strftime('%y%m')}-")
            rec_no = await _next_running_no(conn, WS_RECEIPT_EVENT, "receipt_no", prefix)
            rid = "REC" + secrets.token_hex(4).upper()
            rec = {
                "receipt_id": rid,
                "receipt_no": rec_no,
                "company_id": comp_snap["company_id"],
                "company_snapshot": comp_snap,
                "branch_code": first_inv["branch_code"],
                "customer_id": first_inv["customer_id"],
                "customer_snapshot": first_inv["customer_snapshot"],
                "payment_date": payment_date,
                "payment_method": method,
                "payment_method_label": PAYMENT_METHOD_TH[method],
                "bank_name": _clean_text(fields.get("bank_name") or "", 80),
                "cheque_no": _clean_text(fields.get("cheque_no") or "", 40),
                "cheque_date": _clean_text(fields.get("cheque_date") or "", 20),
                "allocations": allocations,
                "gross_paid": float(gross_paid),
                "wht_rate": wht_rate,
                "wht_amount": float(wht_total),
                "net_received": float(net_received),
                "baht_text": quotes.baht_text(net_received),
                "notes": _clean_multiline(fields.get("notes") or "", 500),
                "status": "active",
                "created_at": now.isoformat(timespec="seconds"),
                "created_by": str(actor.get("username") or ""),
            }
            await _append_event(conn, WS_RECEIPT_EVENT, rec, actor)
            return rec


async def list_receipts(*, customer_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    rmap = await _load_latest_map(WS_RECEIPT_EVENT, "receipt_id")
    rows = list(rmap.values())
    if customer_id:
        cid = customer_id.strip().upper()
        rows = [r for r in rows if r.get("customer_id") == cid]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:limit]


async def get_receipt(receipt_id: str) -> dict[str, Any]:
    rmap = await _load_latest_map(WS_RECEIPT_EVENT, "receipt_id")
    r = rmap.get(str(receipt_id or "").strip().upper())
    if not r:
        raise WholesaleError("ไม่พบใบเสร็จรับเงินนี้", 404)
    return r


# ------------------------------------------------------------------ 8. Credit Note (CN) & Debit Note (DN)
async def create_credit_debit_note(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    note_type = str(fields.get("note_type") or "credit").lower()
    if note_type not in ("credit", "debit"):
        raise WholesaleError("ประเภทเอกสารต้องเป็น credit (ใบลดหนี้) หรือ debit (ใบเพิ่มหนี้)")
    inv = await get_invoice(str(fields.get("invoice_id") or ""))
    if inv.get("status") == "void":
        raise WholesaleError("ไม่สามารถออกใบลดหนี้/เพิ่มหนี้ให้ใบแจ้งหนี้ที่ยกเลิกแล้ว")
    reason = _clean_text(fields.get("reason") or "", 300)
    if not reason:
        raise WholesaleError("กรุณาระบุเหตุผลในการออกใบลดหนี้/เพิ่มหนี้")

    raw_items = fields.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise WholesaleError("กรุณาระบุรายการสินค้าอย่างน้อย 1 รายการ")
    comp_snap = inv["company_snapshot"]
    totals = _calc_doc_totals(raw_items, vat_mode=inv.get("vat_mode") or "exclude", vat_registered=bool(comp_snap.get("vat_registered", True)))
    return_to_stock = bool(fields.get("return_to_stock", False)) and note_type == "credit"
    issue_date = _parse_date(fields.get("issue_date"))
    now = _now_bkk()
    base_pref = "CN" if note_type == "credit" else "DN"
    prefix = companies.doc_prefix_str(comp_snap, f"{base_pref}-{now.strftime('%y%m')}-")

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            note_no = await _next_running_no(conn, WS_NOTE_EVENT, "note_no", prefix)
            nid = base_pref + secrets.token_hex(4).upper()

            returned_wh = ""
            if return_to_stock:
                cur = await conn.execute(
                    "SELECT id, code FROM warehouses WHERE UPPER(code) = 'WH-RTN' LIMIT 1"
                )
                wh_rtn = await cur.fetchone()
                if not wh_rtn:
                    # Fallback to any active warehouse if WH-RTN not seeded
                    cur = await conn.execute("SELECT id, code FROM warehouses WHERE is_active ORDER BY id LIMIT 1")
                    wh_rtn = await cur.fetchone()
                if wh_rtn:
                    wh_id = int(wh_rtn["id"])
                    returned_wh = wh_rtn["code"]
                    for it in totals["items"]:
                        pid = it.get("product_id")
                        if not pid and it.get("sku"):
                            c2 = await conn.execute("SELECT id FROM products WHERE UPPER(sku) = UPPER(%s)", (it["sku"],))
                            pr = await c2.fetchone()
                            if pr:
                                pid = int(pr["id"])
                        if pid:
                            q_in = int(it["qty"])
                            await conn.execute(
                                "INSERT INTO inventory (product_id, warehouse_id, on_hand_qty, reserved_qty) "
                                "VALUES (%s, %s, %s, 0) "
                                "ON CONFLICT (product_id, warehouse_id) DO UPDATE "
                                "SET on_hand_qty = inventory.on_hand_qty + EXCLUDED.on_hand_qty, updated_at = NOW()",
                                (pid, wh_id, q_in),
                            )
                            await conn.execute(
                                "INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note, created_by, idempotency_key) "
                                "VALUES (%s, %s, 'IN', %s, %s, %s, %s, %s)",
                                (pid, wh_id, q_in, note_no, f"รับคืนจากใบลดหนี้ขายส่ง {note_no} ({inv['invoice_no']})", int(actor["id"]), f"ws_cn:{note_no}:{pid}"),
                            )

            # Update invoice remaining balance
            upd = dict(inv)
            amt = _d2(totals["grand_total"])
            if note_type == "credit":
                upd["cn_total"] = float(_d2(_d2(inv.get("cn_total")) + amt))
                new_rem = max(Decimal("0.00"), _d2(_d2(inv.get("remaining_amount")) - amt))
            else:
                upd["dn_total"] = float(_d2(_d2(inv.get("dn_total")) + amt))
                new_rem = _d2(_d2(inv.get("remaining_amount")) + amt)
            upd["remaining_amount"] = float(new_rem)
            if new_rem == Decimal("0.00"):
                upd["status"] = "paid"
            elif float(upd.get("paid_amount") or 0) > 0:
                upd["status"] = "partial"
            else:
                upd["status"] = "unpaid"
            upd["updated_at"] = now.isoformat(timespec="seconds")
            await _append_event(conn, WS_INVOICE_EVENT, upd, actor)

            rec = {
                "note_id": nid,
                "note_no": note_no,
                "note_type": note_type,
                "note_type_label": "ใบลดหนี้" if note_type == "credit" else "ใบเพิ่มหนี้",
                "invoice_id": inv["invoice_id"],
                "invoice_no": inv["invoice_no"],
                "company_id": comp_snap["company_id"],
                "company_snapshot": comp_snap,
                "branch_code": inv["branch_code"],
                "customer_id": inv["customer_id"],
                "customer_snapshot": inv["customer_snapshot"],
                "issue_date": issue_date,
                "reason": reason,
                "return_to_stock": return_to_stock,
                "return_warehouse_code": returned_wh,
                "status": "active",
                "created_at": now.isoformat(timespec="seconds"),
                "created_by": str(actor.get("username") or ""),
                **totals,
            }
            await _append_event(conn, WS_NOTE_EVENT, rec, actor)
            return rec


async def list_notes(*, note_type: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    nmap = await _load_latest_map(WS_NOTE_EVENT, "note_id")
    rows = list(nmap.values())
    if note_type:
        rows = [r for r in rows if r.get("note_type") == note_type]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:limit]


async def get_note(note_id: str) -> dict[str, Any]:
    nmap = await _load_latest_map(WS_NOTE_EVENT, "note_id")
    n = nmap.get(str(note_id or "").strip().upper())
    if not n:
        raise WholesaleError("ไม่พบใบลดหนี้/ใบเพิ่มหนี้นี้", 404)
    return n


# ------------------------------------------------------------------ 9. AR Aging & Dashboard + LINE Lookup
async def ar_dashboard(*, company_id: str | None = None, today: date | None = None) -> dict[str, Any]:
    ref_day = today or _today()
    cmap = await _load_latest_map(WS_CUSTOMER_EVENT, "customer_id")
    imap = await _load_latest_map(WS_INVOICE_EVENT, "invoice_id")
    omap = await _load_latest_map(WS_ORDER_EVENT, "order_id")

    buckets = {
        "current": {"label": "ยังไม่ครบกำหนด", "count": 0, "amount": 0.0},
        "1_30": {"label": "เกิน 1–30 วัน", "count": 0, "amount": 0.0},
        "31_60": {"label": "เกิน 31–60 วัน", "count": 0, "amount": 0.0},
        "61_90": {"label": "เกิน 61–90 วัน", "count": 0, "amount": 0.0},
        "90_plus": {"label": "เกิน 90+ วัน", "count": 0, "amount": 0.0},
    }
    by_cust: dict[str, dict[str, Any]] = {}
    total_outstanding = Decimal("0.00")
    total_overdue = Decimal("0.00")
    open_count = 0
    overdue_count = 0
    open_invoices: list[dict[str, Any]] = []

    for inv in imap.values():
        if company_id and inv.get("company_id") != company_id.strip().upper():
            continue
        if inv.get("status") not in ("unpaid", "partial"):
            continue
        rem = _d2(inv.get("remaining_amount"))
        if rem <= 0:
            continue
        due = date.fromisoformat(str(inv.get("due_date") or ref_day.isoformat())[:10])
        days_over = (ref_day - due).days
        if days_over <= 0:
            bkey = "current"
        elif days_over <= 30:
            bkey = "1_30"
        elif days_over <= 60:
            bkey = "31_60"
        elif days_over <= 90:
            bkey = "61_90"
        else:
            bkey = "90_plus"

        buckets[bkey]["count"] += 1
        buckets[bkey]["amount"] = _f2(_d2(buckets[bkey]["amount"]) + rem)
        total_outstanding += rem
        open_count += 1
        if days_over > 0:
            total_overdue += rem
            overdue_count += 1

        cid = inv["customer_id"]
        cinfo = cmap.get(cid) or inv.get("customer_snapshot") or {}
        entry = by_cust.setdefault(cid, {
            "customer_id": cid,
            "name": cinfo.get("name") or cid,
            "phone": cinfo.get("phone") or "",
            "credit_limit": float(cinfo.get("credit_limit") or 0),
            "credit_term_days": int(cinfo.get("credit_term_days") or 30),
            "open_count": 0,
            "outstanding": 0.0,
            "overdue": 0.0,
            "over_limit": False,
        })
        entry["open_count"] += 1
        entry["outstanding"] = _f2(_d2(entry["outstanding"]) + rem)
        if days_over > 0:
            entry["overdue"] = _f2(_d2(entry["overdue"]) + rem)

        open_invoices.append({
            "invoice_id": inv["invoice_id"],
            "invoice_no": inv["invoice_no"],
            "customer_id": cid,
            "customer_name": entry["name"],
            "company_id": inv.get("company_id"),
            "issue_date": inv.get("issue_date"),
            "due_date": inv.get("due_date"),
            "days_overdue": max(0, days_over),
            "bucket": bkey,
            "grand_total": float(inv.get("grand_total") or 0),
            "remaining_amount": float(rem),
        })

    for entry in by_cust.values():
        entry["over_limit"] = entry["credit_limit"] > 0 and entry["outstanding"] > entry["credit_limit"]

    cust_rows = sorted(by_cust.values(), key=lambda x: -x["outstanding"])
    over_limit_rows = [c for c in cust_rows if c["over_limit"]]
    open_invoices.sort(key=lambda x: (-x["days_overdue"], -x["remaining_amount"]))

    pending_orders = sum(1 for o in omap.values() if o.get("status") in ("draft", "confirmed", "partial_delivered"))

    return {
        "as_of": ref_day.isoformat(),
        "total_outstanding": float(total_outstanding),
        "total_overdue": float(total_overdue),
        "open_invoice_count": open_count,
        "overdue_count": overdue_count,
        "pending_order_count": pending_orders,
        "customer_count": len(cmap),
        "over_limit_count": len(over_limit_rows),
        "aging_buckets": buckets,
        "by_customer": cust_rows,
        "over_limit_customers": over_limit_rows,
        "open_invoices": open_invoices[:50],
    }


async def lookup_customer_ar_line(query: str) -> dict[str, Any]:
    """Quick lookup for LINE command 'ยอดค้างลูกค้า <ชื่อ>'."""
    q = (query or "").strip()
    dash = await ar_dashboard()
    all_custs = await list_customers(q=q or None, include_inactive=True)
    by_id = {c["customer_id"]: c for c in dash["by_customer"]}

    matches: list[dict[str, Any]] = []
    for c in all_custs[:6]:
        cid = c["customer_id"]
        ar = by_id.get(cid)
        invs = [i for i in dash["open_invoices"] if i["customer_id"] == cid][:5]
        matches.append({
            "customer_id": cid,
            "name": c["name"],
            "phone": c.get("phone") or "",
            "credit_limit": float(c.get("credit_limit") or 0),
            "credit_term_days": int(c.get("credit_term_days") or 30),
            "outstanding": ar["outstanding"] if ar else 0.0,
            "overdue": ar["overdue"] if ar else 0.0,
            "over_limit": ar["over_limit"] if ar else False,
            "open_count": ar["open_count"] if ar else 0,
            "invoices": invs,
        })
    return {"query": q, "matches": matches, "summary": dash}
