"""UO-24: B2B quotations stored as append-only JSON events in chatbot_logs.

Events: quote_event (latest snapshot per quote_id wins) and quote_profile (seller header, latest row wins).
No schema migration. Quotations are customer-facing: nothing here reads or stores cost / margin.
"""
from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from . import branches, companies, db, promptpay

QUOTE_EVENT = "quote_event"
QUOTE_PROFILE_EVENT = "quote_profile"

QUOTE_STATUSES = ("draft", "sent", "approved", "rejected", "expired")
QUOTE_STATUS_TH = {"draft": "ร่าง", "sent": "ส่งแล้ว", "approved": "อนุมัติ/สั่งซื้อ", "rejected": "ไม่อนุมัติ",
                   "expired": "หมดอายุ"}
VAT_MODES = ("exclude", "include", "none")
VAT_MODE_TH = {"exclude": "แยก VAT 7%", "include": "รวม VAT 7% แล้ว", "none": "ไม่มี VAT"}
VAT_RATE = Decimal("0.07")
BKK = timezone(timedelta(hours=7))

PROFILE_LIMITS = {"company_name": 200, "company_name_en": 200, "address": 500, "tax_id": 30, "phone": 60,
                  "email": 200, "website": 200, "logo_url": 1000, "default_terms": 3000,
                  "default_payment_terms": 500, "default_delivery_time": 500, "signatory_name": 200,
                  "promptpay_id": 600, "promptpay_name": 120}
PROFILE_DEFAULTS: dict[str, Any] = {k: "" for k in PROFILE_LIMITS}
PROFILE_DEFAULTS.update({"default_validity_days": 30, "default_vat_mode": "exclude", "promptpay_enabled": True})


class QuoteError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _dec(v: Any, label: str, default: str | None = None) -> Decimal:
    if v is None or (isinstance(v, str) and not v.strip()):
        if default is not None:
            return Decimal(default)
        raise QuoteError(f"กรุณาระบุ{label}")
    try:
        d = Decimal(str(v).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        raise QuoteError(f"{label}ต้องเป็นตัวเลข") from None
    if not d.is_finite():
        raise QuoteError(f"{label}ต้องเป็นตัวเลข")
    return d


def _money(d: Decimal) -> Decimal:
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _f(d: Decimal) -> float:
    return float(_money(d))


_TH_DIGITS = ["ศูนย์", "หนึ่ง", "สอง", "สาม", "สี่", "ห้า", "หก", "เจ็ด", "แปด", "เก้า"]
_TH_PLACES = ["", "สิบ", "ร้อย", "พัน", "หมื่น", "แสน"]


def _read_group(s: str) -> str:
    s = s.lstrip("0")
    if not s:
        return ""
    out = []
    n = len(s)
    for i, ch in enumerate(s):
        dg = int(ch)
        pos = n - i - 1
        if dg == 0:
            continue
        if pos == 0:
            out.append("เอ็ด" if dg == 1 and n > 1 else _TH_DIGITS[dg])
        elif pos == 1:
            out.append("สิบ" if dg == 1 else ("ยี่สิบ" if dg == 2 else _TH_DIGITS[dg] + "สิบ"))
        else:
            out.append(_TH_DIGITS[dg] + _TH_PLACES[pos])
    return "".join(out)


def _read_int(n: int) -> str:
    if n == 0:
        return "ศูนย์"
    s = str(n)
    if len(s) <= 6:
        return _read_group(s)
    head, tail = s[:-6], s[-6:]
    txt = _read_int(int(head)) + "ล้าน"
    txt += "เอ็ด" if tail.lstrip("0") == "1" else _read_group(tail)
    return txt


def baht_text(amount: Any) -> str:
    """Thai baht text: 23500 -> (สองหมื่นสามพันห้าร้อยบาทถ้วน); 21.25 -> (ยี่สิบเอ็ดบาทยี่สิบห้าสตางค์)."""
    d = _money(_dec(amount, "จำนวนเงิน", "0"))
    neg = d < 0
    d = abs(d)
    baht = int(d)
    satang = int(((d - baht) * 100).to_integral_value(rounding=ROUND_HALF_UP))
    if satang >= 100:
        baht += 1
        satang -= 100
    text = _read_int(baht) + "บาท" + ("ถ้วน" if satang == 0 else _read_int(satang) + "สตางค์")
    if neg and (baht or satang):
        text = "ลบ" + text
    return "(" + text + ")"


def bkk_today() -> date:
    return datetime.now(BKK).date()


def parse_date(v: Any, label: str = "วันที่") -> str | None:
    if v is None:
        return None
    t = str(v).strip()
    if not t:
        return None
    t = t[:10] if "T" in t else t
    try:
        if len(t.split("-")) == 3 and len(t.split("-")[0]) == 4:
            y, m, d = (int(x) for x in t.split("-"))
        elif len(t.split("/")) == 3:
            d, m, y = (int(x) for x in t.split("/"))
        else:
            raise ValueError
        if y >= 2400:
            y -= 543
        return date(y, m, d).isoformat()
    except ValueError:
        raise QuoteError(f"{label}ไม่ถูกต้อง (ใช้รูปแบบ ปปปป-ดด-วว)") from None


def _txt(v: Any, limit: int, label: str) -> str | None:
    s = str(v if v is not None else "").strip()
    if len(s) > limit:
        raise QuoteError(f"{label}ยาวเกิน {limit} ตัวอักษร")
    return s or None


def _image_url(v: Any) -> str | None:
    s = str(v or "").strip()
    if not s:
        return None
    if len(s) > 2000:
        raise QuoteError("ลิงก์รูปสินค้ายาวเกินไป")
    low = s.lower()
    if low.startswith("https://") or (s.startswith("/") and not s.startswith("//")):
        return s
    raise QuoteError("ลิงก์รูปสินค้าต้องขึ้นต้นด้วย https://")


def clean_items(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise QuoteError("กรุณาเพิ่มรายการสินค้าอย่างน้อย 1 รายการ")
    if len(raw) > 200:
        raise QuoteError("รายการสินค้ามากเกินไป (สูงสุด 200 รายการ)")
    out = []
    for idx, it in enumerate(raw, 1):
        if not isinstance(it, dict):
            raise QuoteError(f"รายการที่ {idx} ไม่ถูกต้อง")
        name = _txt(it.get("name"), 500, f"ชื่อสินค้ารายการที่ {idx}")
        if not name:
            raise QuoteError(f"กรุณาระบุชื่อ/รายการของรายการที่ {idx}")
        qty = _dec(it.get("qty"), f"จำนวนรายการที่ {idx}", "1")
        if qty <= 0 or qty > Decimal("1000000"):
            raise QuoteError(f"จำนวนรายการที่ {idx} ต้องมากกว่า 0")
        price = _dec(it.get("unit_price"), f"ราคา/หน่วยรายการที่ {idx}", "0")
        if price < 0 or price > Decimal("999999999"):
            raise QuoteError(f"ราคา/หน่วยรายการที่ {idx} ไม่ถูกต้อง")
        dtype = str(it.get("discount_type") or "amount")
        if dtype not in ("amount", "percent"):
            raise QuoteError(f"ประเภทส่วนลดรายการที่ {idx} ไม่ถูกต้อง")
        dval = _dec(it.get("discount_value"), f"ส่วนลดรายการที่ {idx}", "0")
        if dval < 0 or (dtype == "percent" and dval > 100):
            raise QuoteError(f"ส่วนลดรายการที่ {idx} ไม่ถูกต้อง")
        gross = _money(qty * price)
        disc = _money(gross * dval / 100 if dtype == "percent" else dval)
        if disc > gross:
            raise QuoteError(f"ส่วนลดรายการที่ {idx} มากกว่ามูลค่ารายการ")
        pid = it.get("product_id")
        try:
            pid = int(pid) if pid not in (None, "") else None
        except (TypeError, ValueError):
            pid = None
        out.append({
            "product_id": pid,
            "sku": _txt(it.get("sku"), 128, "รหัสสินค้า"),
            "name": name,
            "brand": _txt(it.get("brand"), 300, "แบรนด์"),
            "description": _txt(it.get("description"), 1000, "รายละเอียด"),
            "unit": _txt(it.get("unit"), 64, "หน่วย") or "ชิ้น",
            "qty": float(qty.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)),
            "unit_price": _f(price),
            "discount_type": dtype,
            "discount_value": _f(dval),
            "discount_amount": _f(disc),
            "gross": _f(gross),
            "line_total": _f(gross - disc),
            "image_url": _image_url(it.get("image_url")),
        })
    return out


def compute_totals(items: list[dict[str, Any]], dtype: Any, dval: Any, vat_mode: str) -> dict[str, Any]:
    subtotal = _money(sum((Decimal(str(i["line_total"])) for i in items), Decimal("0")))
    dtype = dtype if dtype in ("amount", "percent") else "amount"
    dv = _dec(dval, "ส่วนลดท้ายบิล", "0")
    if dv < 0 or (dtype == "percent" and dv > 100):
        raise QuoteError("ส่วนลดท้ายบิลไม่ถูกต้อง")
    disc = _money(subtotal * dv / 100 if dtype == "percent" else dv)
    if disc > subtotal:
        raise QuoteError("ส่วนลดท้ายบิลมากกว่ายอดรวม")
    after = _money(subtotal - disc)
    if vat_mode not in VAT_MODES:
        raise QuoteError("รูปแบบ VAT ไม่ถูกต้อง")
    if vat_mode == "exclude":
        base = after
        vat = _money(after * VAT_RATE)
        grand = base + vat
    elif vat_mode == "include":
        grand = after
        base = _money(grand / (1 + VAT_RATE))
        vat = grand - base
    else:
        base, vat, grand = after, Decimal("0"), after
    return {
        "subtotal": _f(subtotal), "overall_discount_type": dtype, "overall_discount_value": _f(dv),
        "overall_discount_amount": _f(disc), "after_discount": _f(after),
        "amount_before_vat": _f(base), "vat_mode": vat_mode, "vat_amount": _f(vat), "grand_total": _f(grand),
        "baht_text": baht_text(grand),
    }


async def _events(event: str, conn: Any | None = None) -> list[dict[str, Any]]:
    try:
        return await db._rows_of_type(event, conn)
    except RuntimeError:
        return []
    except Exception:
        db.log.exception("uo24 event read failed")
        return []


def _latest_map(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for d in rows:
        k = str(d.get("quote_id") or "")
        if k:
            latest[k] = d
    return latest


async def latest_quotes() -> dict[str, dict[str, Any]]:
    return _latest_map(await _events(QUOTE_EVENT))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def effective_status(q: dict[str, Any], today: date | None = None) -> str:
    st = q.get("status") or "draft"
    if st in ("draft", "sent") and q.get("valid_until"):
        try:
            if date.fromisoformat(str(q["valid_until"])[:10]) < (today or bkk_today()):
                return "expired"
        except ValueError:
            pass
    return st


def view(q: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in q.items() if not k.startswith("_") and k not in ("share_token", "deleted")}
    st = effective_status(q)
    out["status"] = st
    out["stored_status"] = q.get("status") or "draft"
    out["branch_code"] = branches.normalize_branch_code(q.get("branch_code"))
    out["branch_name"] = branches.branch_label(out["branch_code"])
    out["status_label"] = QUOTE_STATUS_TH.get(st, st)
    out["vat_mode_label"] = VAT_MODE_TH.get(q.get("vat_mode"), q.get("vat_mode"))
    tok = q.get("share_token")
    out["share_enabled"] = bool(tok) and not q.get("share_revoked")
    out["share_path"] = f"/quote/{tok}" if out["share_enabled"] else None
    return out


PUBLIC_FIELDS = ("quote_no", "branch_code", "issue_date", "valid_until", "reference", "payment_terms", "delivery_time",
                 "notes", "totals", "signatory_prepared", "signatory_approved", "signatory_customer")
PUBLIC_ITEM_FIELDS = ("sku", "name", "brand", "description", "unit", "qty", "unit_price", "discount_type",
                      "discount_value", "discount_amount", "line_total", "image_url")
PUBLIC_CUSTOMER_FIELDS = ("company_name", "project_name", "contact_name", "phone", "email", "address", "tax_id")
PROFILE_PUBLIC = ("company_name", "company_name_en", "address", "tax_id", "phone", "email", "website", "logo_url")


def resolve_promptpay_config(
    prof: dict[str, Any],
    *,
    env_id: str = "",
    env_name: str = "",
) -> dict[str, Any]:
    """Resolve active PromptPay config from DB quote_profile with optional env fallback."""
    db_id = str(prof.get("promptpay_id") or "").strip()
    db_name = str(prof.get("promptpay_name") or "").strip()
    db_enabled = bool(prof.get("promptpay_enabled", True))
    company_name = str(prof.get("company_name") or "").strip()

    raw_id = ""
    raw_name = ""
    source = "none"
    enabled = db_enabled
    if db_id:
        raw_id = db_id
        raw_name = db_name or company_name
        source = "db"
    elif env_id and env_id.strip() and db_enabled:
        raw_id = env_id.strip()
        raw_name = (env_name or "").strip() or db_name or company_name
        source = "env"
    explicit_name = db_name or ((env_name or "").strip() if source == "env" else "")

    if not raw_id:
        return {
            "configured": False,
            "enabled": enabled,
            "promptpay_id": "",
            "promptpay_id_display": "",
            "promptpay_id_masked": "",
            "promptpay_name": db_name or company_name,
            "target_type": "",
            "target_type_label": "",
            "source": source,
        }
    try:
        digits, kind = promptpay.clean_promptpay_id(raw_id)
    except promptpay.PromptPayError:
        return {
            "configured": False,
            "enabled": False,
            "promptpay_id": "",
            "promptpay_id_display": "",
            "promptpay_id_masked": "",
            "promptpay_name": raw_name,
            "target_type": "",
            "target_type_label": "",
            "source": source,
        }
    if kind == "bill_payment" and not explicit_name:
        try:
            merchant = promptpay.bill_payment_info(digits).get("merchant_name") or ""
        except promptpay.PromptPayError:
            merchant = ""
        if merchant:
            raw_name = merchant
    return {
        "configured": bool(enabled),
        "enabled": bool(enabled),
        "promptpay_id": digits,
        "promptpay_id_display": promptpay.format_promptpay_id(digits, masked=False),
        "promptpay_id_masked": promptpay.format_promptpay_id(digits, masked=True),
        "promptpay_name": raw_name,
        "target_type": kind,
        "target_type_label": promptpay.TARGET_TYPE_TH.get(kind, kind),
        "source": source,
    }


async def public_view(
    q: dict[str, Any],
    *,
    env_promptpay_id: str = "",
    env_promptpay_name: str = "",
) -> dict[str, Any]:
    v = view(q)
    out = {k: v.get(k) for k in PUBLIC_FIELDS}
    out["items"] = [{k: it.get(k) for k in PUBLIC_ITEM_FIELDS} for it in v.get("items") or []]
    out["customer"] = {k: (v.get("customer") or {}).get(k) for k in PUBLIC_CUSTOMER_FIELDS}
    legacy_name = (v.get("customer") or {}).get("name")
    if legacy_name and not out["customer"].get("company_name"):
        out["customer"]["name"] = legacy_name
    out["totals"] = {k: val for k, val in quote_totals(q).items() if k in (
        "subtotal", "overall_discount_type", "overall_discount_value", "overall_discount_amount",
        "after_discount", "amount_before_vat", "vat_mode", "vat_amount", "grand_total", "baht_text")}
    prof = await get_profile()
    await branches.ensure_loaded()
    bc = branches.normalize_branch_code(q.get("branch_code"))
    out["branch_code"] = bc
    out["branch"] = branches.branch_print_info(bc, prof)
    out["profile"] = {k: prof.get(k) for k in PROFILE_PUBLIC}
    out["status"] = v["status"]
    out["status_label"] = v["status_label"]
    out["vat_mode_label"] = v["vat_mode_label"]
    pp_cfg = resolve_promptpay_config(prof, env_id=env_promptpay_id, env_name=env_promptpay_name)
    grand = float((v.get("totals") or {}).get("grand_total") or 0)
    if pp_cfg["configured"] and grand > 0:
        try:
            payload = promptpay.build_promptpay_payload(pp_cfg["promptpay_id"], grand)
            tok = str(q.get("share_token") or "")
            out["promptpay"] = {
                "enabled": True,
                "amount": round(grand, 2),
                "amount_text": f"{grand:,.2f}",
                "promptpay_id_display": pp_cfg["promptpay_id_display"],
                "promptpay_name": pp_cfg["promptpay_name"],
                "target_type_label": pp_cfg["target_type_label"],
                "payload": payload,
                "svg": promptpay.render_qr_svg(payload),
                "png_path": f"/api/public/quote/{tok}/promptpay-qr.png" if tok else None,
            }
        except promptpay.PromptPayError:
            out["promptpay"] = None
    else:
        out["promptpay"] = None
    return out


async def get_profile() -> dict[str, Any]:
    rows = await _events(QUOTE_PROFILE_EVENT)
    prof = dict(PROFILE_DEFAULTS)
    if rows:
        for k in PROFILE_DEFAULTS:
            if k in rows[-1]:
                prof[k] = rows[-1][k]
    prof["updated_at"] = rows[-1].get("updated_at") if rows else None
    return prof


async def save_profile(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    prof = await get_profile()
    for k, lim in PROFILE_LIMITS.items():
        if k in fields:
            prof[k] = _txt(fields.get(k), lim, "ข้อมูลบริษัท") or ""
    if prof.get("logo_url"):
        logo = _image_url(prof["logo_url"]) or ""
        prof["logo_url"] = logo
    if "default_validity_days" in fields:
        try:
            n = int(str(fields.get("default_validity_days") if fields.get("default_validity_days") not in (None, "") else 30).strip())
        except ValueError:
            raise QuoteError("จำนวนวันที่ยืนราคาต้องเป็นจำนวนเต็ม") from None
        if n < 0 or n > 3650:
            raise QuoteError("จำนวนวันที่ยืนราคาต้องอยู่ระหว่าง 0–3650")
        prof["default_validity_days"] = n
    if fields.get("default_vat_mode"):
        if fields["default_vat_mode"] not in VAT_MODES:
            raise QuoteError("รูปแบบ VAT ไม่ถูกต้อง")
        prof["default_vat_mode"] = fields["default_vat_mode"]
    if "promptpay_id" in fields:
        raw_pp = str(fields.get("promptpay_id") or "").strip()
        if raw_pp:
            try:
                digits, _ = promptpay.clean_promptpay_id(raw_pp)
            except promptpay.PromptPayError as exc:
                raise QuoteError(str(exc)) from exc
            prof["promptpay_id"] = digits
        else:
            prof["promptpay_id"] = ""
    if "promptpay_enabled" in fields:
        prof["promptpay_enabled"] = bool(fields.get("promptpay_enabled"))
    prof["updated_at"] = _now()
    prof["updated_by"] = actor.get("username")
    async with db._get_pool().connection() as conn:
        await db._uo21_append(conn, QUOTE_PROFILE_EVENT, prof, actor, None)
    return prof


def customer_name(customer: Any) -> str:
    if not isinstance(customer, dict):
        return ""
    for key in ("company_name", "contact_name", "name", "project_name"):
        value = str(customer.get(key) or "").strip()
        if value:
            return value
    return ""


def quote_totals(q: dict[str, Any]) -> dict[str, Any]:
    """Read the canonical nested totals; tolerate legacy flat records."""
    t = q.get("totals")
    if isinstance(t, dict) and t:
        return t
    return {
        "subtotal": q.get("subtotal") or 0,
        "overall_discount_amount": q.get("overall_discount_amount") or q.get("discount_amount") or 0,
        "after_discount": q.get("after_discount") or 0,
        "amount_before_vat": q.get("amount_before_vat") or 0,
        "vat_mode": q.get("vat_mode") or "none",
        "vat_amount": q.get("vat_amount") or 0,
        "grand_total": q.get("grand_total") or 0,
        "baht_text": q.get("baht_text") or baht_text(q.get("grand_total") or 0),
    }


def _customer(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    limits = {"company_name": 200, "project_name": 200, "contact_name": 200, "phone": 60, "email": 200,
              "address": 500, "tax_id": 30}
    out = {k: _txt(raw.get(k), lim, "ข้อมูลลูกค้า") for k, lim in limits.items()}
    if not out.get("company_name") and raw.get("name"):
        out["company_name"] = _txt(raw.get("name"), 200, "ข้อมูลลูกค้า")
    return out


HEADER_TEXT = (("reference", 300, "เอกสารอ้างอิง/โครงการ"), ("payment_terms", 500, "เงื่อนไขการชำระเงิน"),
               ("delivery_time", 500, "กำหนดส่งมอบ"), ("notes", 3000, "หมายเหตุ/เงื่อนไข"),
               ("signatory_prepared", 200, "ผู้เสนอราคา"), ("signatory_approved", 200, "ผู้อนุมัติ"),
               ("signatory_customer", 200, "ผู้สั่งซื้อ"))


async def _build(fields: dict[str, Any], base: dict[str, Any] | None) -> dict[str, Any]:
    is_new = base is None
    base = dict(base or {})
    prof = await get_profile()
    if "items" in fields or is_new:
        base["items"] = clean_items(fields.get("items"))
    items = base["items"]
    if "customer" in fields or "customer" not in base:
        base["customer"] = _customer(fields.get("customer"))
    if "customer_id" in fields:
        base["customer_id"] = _txt(fields.get("customer_id"), 40, "รหัสลูกค้า")
    issue = parse_date(fields.get("issue_date"), "วันที่ออกใบเสนอราคา") if "issue_date" in fields else None
    issue_changed = False
    if issue:
        issue_changed = issue != base.get("issue_date")
        base["issue_date"] = issue
    elif not base.get("issue_date"):
        base["issue_date"] = bkk_today().isoformat()
    if fields.get("validity_days") not in (None, ""):
        try:
            vd = int(str(fields["validity_days"]).strip())
        except ValueError:
            raise QuoteError("จำนวนวันที่ยืนราคาต้องเป็นจำนวนเต็ม") from None
        if vd < 0 or vd > 3650:
            raise QuoteError("จำนวนวันที่ยืนราคาต้องอยู่ระหว่าง 0–3650")
        base["validity_days"] = vd
    valid = parse_date(fields.get("valid_until"), "วันที่ยืนราคาถึง") if "valid_until" in fields else None
    if valid:
        base["valid_until"] = valid
    elif is_new or fields.get("validity_days") not in (None, "") or (issue_changed and "valid_until" not in fields):
        vd = base.get("validity_days")
        if vd is None:
            vd = int(prof.get("default_validity_days") or 30)
        base["validity_days"] = vd
        base["valid_until"] = (date.fromisoformat(base["issue_date"]) + timedelta(days=int(vd))).isoformat()
    if base.get("valid_until") and base["valid_until"] < base["issue_date"]:
        raise QuoteError("วันที่ยืนราคาถึงต้องไม่ก่อนวันที่ออกใบเสนอราคา")
    for k, lim, label in HEADER_TEXT:
        if k in fields:
            base[k] = _txt(fields.get(k), lim, label)
        elif k not in base:
            base[k] = None
    if is_new:
        for k, pk in (("notes", "default_terms"), ("payment_terms", "default_payment_terms"),
                      ("delivery_time", "default_delivery_time"), ("signatory_prepared", "signatory_name")):
            if not base.get(k) and prof.get(pk):
                base[k] = prof[pk]
    old_t = base.get("totals") or {}
    dtype = fields.get("overall_discount_type", old_t.get("overall_discount_type", "amount"))
    dval = fields.get("overall_discount_value", old_t.get("overall_discount_value", 0))
    vat_mode = fields.get("vat_mode") or base.get("vat_mode") or prof.get("default_vat_mode") or "exclude"
    base["vat_mode"] = vat_mode
    if "branch_code" in fields:
        base["branch_code"] = branches.normalize_branch_code(fields.get("branch_code"))
    elif not base.get("branch_code"):
        base["branch_code"] = branches.DEFAULT_BRANCH_CODE
    await companies.ensure_loaded()
    if "company_id" in fields or (is_new and not base.get("company_id")):
        req_cid = str(fields.get("company_id") or "").strip().upper() or None
        comp = companies.resolve_company(req_cid, base.get("branch_code"))
        base["company_id"] = comp["company_id"]
        base["company_snapshot"] = companies.company_snapshot(comp)
    base["totals"] = compute_totals(items, dtype, dval, str(vat_mode))
    return base


async def _lock(conn: Any) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("uo24:quote",))


def _next_no(latest: dict[str, dict[str, Any]], issue: str, comp: dict[str, Any] | None = None) -> tuple[str, str]:
    d = date.fromisoformat(issue)
    prefix = companies.doc_prefix_str(comp, f"QT-{d.strftime('%y%m%d')}-")
    nums = [int(str(q["quote_no"])[len(prefix):]) for q in latest.values()
            if str(q.get("quote_no") or "").startswith(prefix) and str(q["quote_no"])[len(prefix):].isdigit()]
    ids = [int(k[3:]) for k in latest if k.startswith("QID") and k[3:].isdigit()]
    return prefix + f"{(max(nums) + 1 if nums else 1):04d}", f"QID{(max(ids) + 1 if ids else 1):05d}"


async def create_quote(fields: dict[str, Any], actor: dict[str, Any], source_id: str | None = None) -> dict[str, Any]:
    state = await _build(fields, None)
    now = _now()
    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await _lock(conn)
            latest = _latest_map(await db._rows_of_type(QUOTE_EVENT, conn))
            no, qid = _next_no(latest, state["issue_date"], state.get("company_snapshot"))
            state.update({"quote_id": qid, "quote_no": no, "status": "draft", "created_at": now,
                          "created_by": actor.get("username"), "share_token": None, "share_revoked": False,
                          "deleted": False, "duplicated_from": source_id,
                          "last_event": "duplicate" if source_id else "create",
                          "updated_at": now, "updated_by": actor.get("username")})
            await db._uo21_append(conn, QUOTE_EVENT, state, actor, None)
    return state


async def _mutate(quote_id: str, actor: dict[str, Any], fn: Any) -> dict[str, Any]:
    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await _lock(conn)
            latest = _latest_map(await db._rows_of_type(QUOTE_EVENT, conn))
            cur = latest.get(str(quote_id or "").strip().upper())
            if not cur or cur.get("deleted"):
                raise QuoteError("ไม่พบใบเสนอราคานี้", 404)
            state = dict(cur)
            fn(state)
            state["updated_at"] = _now()
            state["updated_by"] = actor.get("username")
            await db._uo21_append(conn, QUOTE_EVENT, state, actor, None)
    return state


async def get_quote(quote_id: str) -> dict[str, Any]:
    q = (await latest_quotes()).get(str(quote_id or "").strip().upper())
    if not q or q.get("deleted"):
        raise QuoteError("ไม่พบใบเสนอราคานี้", 404)
    return q


async def update_quote(quote_id: str, fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    cur = await get_quote(quote_id)
    built = await _build(fields, cur)

    def fn(state: dict[str, Any]) -> None:
        keep = {"quote_id", "quote_no", "status", "created_at", "created_by", "share_token", "share_revoked",
                "deleted", "duplicated_from"}
        for k, v in built.items():
            if k not in keep and not k.startswith("_"):
                state[k] = v
        state["last_event"] = "update"
    return await _mutate(quote_id, actor, fn)


async def set_status(quote_id: str, status: str, actor: dict[str, Any]) -> dict[str, Any]:
    if status not in QUOTE_STATUSES:
        raise QuoteError("สถานะไม่ถูกต้อง")

    def fn(state: dict[str, Any]) -> None:
        state["status_from"] = state.get("status")
        state["status"] = status
        state["last_event"] = "status"
    return await _mutate(quote_id, actor, fn)


async def delete_quote(quote_id: str, actor: dict[str, Any]) -> dict[str, Any]:
    def fn(state: dict[str, Any]) -> None:
        state["deleted"] = True
        state["share_revoked"] = True
        state["last_event"] = "delete"
    return await _mutate(quote_id, actor, fn)


async def share_quote(quote_id: str, action: str, actor: dict[str, Any]) -> dict[str, Any]:
    if action not in ("create", "rotate", "revoke"):
        raise QuoteError("คำสั่งลิงก์ไม่ถูกต้อง")

    def fn(state: dict[str, Any]) -> None:
        if action == "revoke":
            state["share_revoked"] = True
        elif not (action == "create" and state.get("share_token") and not state.get("share_revoked")):
            state["share_token"] = secrets.token_urlsafe(24)
            state["share_revoked"] = False
        state["last_event"] = "share_" + action
    return await _mutate(quote_id, actor, fn)


async def duplicate_quote(quote_id: str, actor: dict[str, Any]) -> dict[str, Any]:
    src = await get_quote(quote_id)
    fields: dict[str, Any] = {k: src.get(k) for k in (
        "customer", "customer_id", "reference", "payment_terms", "delivery_time", "notes",
        "signatory_prepared", "signatory_approved", "signatory_customer", "vat_mode")}
    fields["items"] = src.get("items") or []
    t = src.get("totals") or {}
    fields["overall_discount_type"] = t.get("overall_discount_type", "amount")
    fields["overall_discount_value"] = t.get("overall_discount_value", 0)
    fields["issue_date"] = bkk_today().isoformat()
    if src.get("issue_date") and src.get("valid_until"):
        try:
            span = (date.fromisoformat(src["valid_until"]) - date.fromisoformat(src["issue_date"])).days
            fields["validity_days"] = max(0, span)
        except ValueError:
            pass
    return await create_quote(fields, actor, source_id=src.get("quote_id"))


async def find_by_token(token: str) -> dict[str, Any] | None:
    tok = str(token or "")
    if not tok or len(tok) > 100:
        return None
    for q in (await latest_quotes()).values():
        stored = str(q.get("share_token") or "")
        if stored and secrets.compare_digest(stored, tok) and not q.get("share_revoked") and not q.get("deleted"):
            return q
    return None


async def list_quotes(status: str | None = None, q: str | None = None) -> list[dict[str, Any]]:
    rows = [view(x) for x in (await latest_quotes()).values() if not x.get("deleted")]
    if status and status != "all":
        rows = [r for r in rows if r["status"] == status]
    if q and q.strip():
        t = q.strip().lower()
        def hay(r: dict[str, Any]) -> str:
            c = r.get("customer") or {}
            parts = [r.get("quote_no"), r.get("reference"), c.get("company_name"), c.get("project_name"),
                     c.get("contact_name")]
            for i in r.get("items") or []:
                parts += [i.get("sku"), i.get("name")]
            return " ".join(str(p or "") for p in parts).lower()
        rows = [r for r in rows if t in hay(r)]
    rows.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("quote_id"))), reverse=True)
    return rows


async def quote_catalog(search: str | None, limit: int = 30,
                        warehouse_ids: list[int] | None = None) -> list[dict[str, Any]]:
    s = (search or "").strip()[:100]
    like = "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    params: dict[str, Any] = {"q": s, "like": like, "limit": max(1, min(int(limit or 30), 100))}
    if warehouse_ids is None:
        avail_sql = (
            "COALESCE((SELECT SUM(i.available_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id "
            "WHERE i.product_id = p.id AND w.is_active), 0) AS available_qty"
        )
    elif not warehouse_ids:
        avail_sql = "0 AS available_qty"
    else:
        params["wh_ids"] = list(warehouse_ids)
        avail_sql = (
            "COALESCE((SELECT SUM(i.available_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id "
            "WHERE i.product_id = p.id AND w.is_active AND i.warehouse_id = ANY(%(wh_ids)s)), 0) AS available_qty"
        )
    rows = await db.fetch_all(
        f"""
        SELECT p.id, p.sku, p.name, p.brand, p.unit, p.sale_price,
               (SELECT COALESCE(pi.image_url, pi.thumbnail_url) FROM product_images pi WHERE pi.product_id = p.id
                ORDER BY pi.is_primary DESC, pi.sort_order ASC, pi.id ASC LIMIT 1) AS image_url,
               {avail_sql}
        FROM products p
        WHERE p.is_active AND (%(q)s = '' OR p.sku ILIKE %(like)s ESCAPE '\\' OR p.name ILIKE %(like)s ESCAPE '\\'
              OR COALESCE(p.brand, '') ILIKE %(like)s ESCAPE '\\' OR p.barcode = %(q)s
              OR COALESCE(p.search_keywords, '') ILIKE %(like)s ESCAPE '\\')
        ORDER BY p.sku ASC LIMIT %(limit)s
        """,
        params,
    )
    return [{"id": r["id"], "sku": r["sku"], "name": r["name"], "brand": r.get("brand"),
             "unit": r.get("unit") or "ชิ้น", "sale_price": float(r.get("sale_price") or 0),
             "image_url": r.get("image_url"), "available_qty": int(r.get("available_qty") or 0)} for r in rows]
