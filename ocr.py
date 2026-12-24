"""UO-20: AI Vision / OCR for receipts, bank slips, tax invoices, delivery notes and POs.

Calls Gemini (generateContent) or OpenAI (chat completions, vision) over HTTPS with httpx.
All parsing / normalisation is pure and unit-testable; the HTTP client is injectable so tests never
reach a real external API. API keys are only sent in request headers and are never logged.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app import storage

log = logging.getLogger(__name__)

OCR_TIMEOUT_SECONDS = 45.0
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
ALLOWED_MIME = ("image/jpeg", "image/png", "image/webp")

DOC_TYPES = ("receipt", "bank_slip", "tax_invoice", "delivery_note", "po", "packing_slip", "other")
DOC_TYPE_TH = {
    "receipt": "ใบเสร็จรับเงิน", "bank_slip": "สลิปโอนเงิน", "tax_invoice": "ใบกำกับภาษี",
    "delivery_note": "ใบส่งของ", "po": "ใบสั่งซื้อ (PO)", "packing_slip": "ใบแพ็กสินค้า", "other": "เอกสารอื่น ๆ",
}
DIRECTIONS = ("income", "expense", "unknown")
DIRECTION_TH = {"income": "รายรับ", "expense": "รายจ่าย", "unknown": "ยังไม่ระบุ"}
CONFIDENCE_TH = {"high": "สูง", "medium": "ปานกลาง", "low": "ต่ำ"}

UNCONFIGURED_MSG = ("⚠️ ยังไม่ได้ตั้งค่า AI สำหรับอ่านเอกสาร: กรุณาให้ผู้ดูแลระบบเพิ่ม GEMINI_API_KEY หรือ OPENAI_API_KEY "
                   "ใน Render > Environment Variables แล้วรอให้ระบบ deploy ใหม่ "
                   "(ระหว่างนี้ยังกรอก/แก้ไขข้อมูลเอกสารเองได้ที่หน้าเว็บ /admin/ocr)")

_THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")

PROMPT = """You are an OCR engine for Thai business documents (receipts, bank transfer slips, tax invoices,
delivery notes, purchase orders, packing slips). Read the image and return ONLY one JSON object, no markdown,
with exactly these keys:
{
 "doc_type": "receipt|bank_slip|tax_invoice|delivery_note|po|packing_slip|other",
 "ref_no": "document / invoice / receipt / PO number as printed, or null",
 "doc_date": "date as printed (keep Thai Buddhist year if printed, e.g. 24/12/2569), or null",
 "party_name": "vendor / customer / payer / receiver name, or null",
 "bank_name": "bank name for transfer slips, or null",
 "bank_ref": "bank transaction reference for transfer slips, or null",
 "direction": "income|expense|unknown  (income = money received by our company, expense = money we paid)",
 "line_items": [{"description": "...", "raw_code": "product code / SKU / barcode printed or null",
                 "qty": number, "unit": "...", "unit_price": number, "amount": number}],
 "subtotal": number or null, "vat": number or null, "total": number or null,
 "currency": "THB",
 "notes": "short note or null",
 "confidence": "high|medium|low"
}
Use numbers without thousands separators. If a field is unreadable use null. Do not invent values."""

_DOC_TYPE_ALIASES = {
    "receipt": "receipt", "ใบเสร็จ": "receipt", "ใบเสร็จรับเงิน": "receipt", "tax receipt": "receipt",
    "bank_slip": "bank_slip", "bank slip": "bank_slip", "slip": "bank_slip", "transfer slip": "bank_slip",
    "สลิป": "bank_slip", "สลิปโอนเงิน": "bank_slip", "หลักฐานการโอน": "bank_slip",
    "tax_invoice": "tax_invoice", "tax invoice": "tax_invoice", "invoice": "tax_invoice",
    "ใบกำกับภาษี": "tax_invoice", "ใบกำกับภาษี/ใบเสร็จรับเงิน": "tax_invoice",
    "delivery_note": "delivery_note", "delivery note": "delivery_note", "delivery order": "delivery_note",
    "ใบส่งของ": "delivery_note", "ใบส่งสินค้า": "delivery_note",
    "po": "po", "purchase_order": "po", "purchase order": "po", "ใบสั่งซื้อ": "po",
    "packing_slip": "packing_slip", "packing slip": "packing_slip", "packing list": "packing_slip",
    "ใบแพ็กสินค้า": "packing_slip", "ใบรายการบรรจุ": "packing_slip",
}
_DIRECTION_ALIASES = {
    "income": "income", "in": "income", "revenue": "income", "received": "income", "รายรับ": "income", "รับเงิน": "income",
    "expense": "expense", "out": "expense", "paid": "expense", "payment": "expense", "รายจ่าย": "expense",
    "จ่ายเงิน": "expense",
}

_THAI_MONTHS = {
    "ม.ค.": 1, "มกราคม": 1, "ก.พ.": 2, "กุมภาพันธ์": 2, "มี.ค.": 3, "มีนาคม": 3, "เม.ย.": 4, "เมษายน": 4,
    "พ.ค.": 5, "พฤษภาคม": 5, "มิ.ย.": 6, "มิถุนายน": 6, "ก.ค.": 7, "กรกฎาคม": 7, "ส.ค.": 8, "สิงหาคม": 8,
    "ก.ย.": 9, "กันยายน": 9, "ต.ค.": 10, "ตุลาคม": 10, "พ.ย.": 11, "พฤศจิกายน": 11, "ธ.ค.": 12, "ธันวาคม": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
    "nov": 11, "dec": 12,
}


class OcrError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ------------------------------------------------------------------ pure helpers
def _txt(v: Any, n: int = 200) -> str | None:
    if v is None or isinstance(v, (dict, list, bool)):
        return None
    s = " ".join(str(v).split())
    if not s or s.lower() in ("null", "none", "n/a", "-", "nil"):
        return None
    return s[:n]


def to_number(v: Any) -> float | None:
    """'1,234.50', '฿1,234', '๑๒๓', 12 -> float (2 decimals max kept), invalid -> None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return round(f, 4) if f == f and abs(f) < 1e12 else None
    s = str(v).translate(_THAI_DIGITS)
    s = re.sub(r"[^0-9.\-]", "", s.replace(",", ""))
    if not s or s in ("-", ".", "-."):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    f = float(d)
    return round(f, 4) if abs(f) < 1e12 else None


def _fix_year(y: int) -> int:
    if y < 100:
        y += 2000 if y < 70 else 1900
    if y >= 2400:
        y -= 543
    return y


def normalize_date(v: Any) -> str | None:
    """Return YYYY-MM-DD (Gregorian). Buddhist Era years (>= 2400, or Thai 2-digit BE) are converted."""
    if v is None or isinstance(v, (dict, list, bool)):
        return None
    s = " ".join(str(v).translate(_THAI_DIGITS).split())
    if not s:
        return None
    m = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m and int(m.group(2)) <= 12:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.search(r"(\d{1,2})[-/.\s]*(\d{1,2}|[^\d\s/]+)[-/.\s,]*(\d{2,4})", s)
        if not m:
            return None
        d = int(m.group(1))
        mt = m.group(2)
        if mt.isdigit():
            mo = int(mt)
        else:
            key = mt.lower().rstrip(".") + ("." if "." in mt or len(mt) <= 4 else "")
            mo = _THAI_MONTHS.get(mt) or _THAI_MONTHS.get(mt.lower()[:3]) or _THAI_MONTHS.get(key) or 0
        yr = m.group(3)
        y = int(yr)
        if len(yr) == 2:
            # Thai slips often print 2-digit BE years (69 = 2569); assume BE when 40..99
            y = y + 2500 - 543 if y >= 40 else y + 2000
    y = _fix_year(y)
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def normalize_doc_type(v: Any) -> str:
    s = (_txt(v, 60) or "").lower().replace("-", "_")
    if s in DOC_TYPES:
        return s
    if s in _DOC_TYPE_ALIASES:
        return _DOC_TYPE_ALIASES[s]
    for k, val in _DOC_TYPE_ALIASES.items():
        if k in s:
            return val
    return "other"


def normalize_direction(v: Any) -> str:
    s = (_txt(v, 40) or "").lower()
    return _DIRECTION_ALIASES.get(s, "unknown")


def strip_fences(text: str) -> str:
    s = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.*?)\s*```", s, re.DOTALL | re.IGNORECASE)
    if m:
        s = m.group(1).strip()
    if not s.startswith("{"):
        a, b = s.find("{"), s.rfind("}")
        if a != -1 and b > a:
            s = s[a:b + 1]
    return s


def parse_ai_json(text: Any) -> dict[str, Any] | None:
    if isinstance(text, dict):
        return text
    if not isinstance(text, str):
        return None
    s = strip_fences(text)
    try:
        d = json.loads(s)
    except Exception:
        # trailing commas are a common model mistake
        try:
            d = json.loads(re.sub(r",\s*([}\]])", r"\1", s))
        except Exception:
            return None
    if isinstance(d, list) and d and isinstance(d[0], dict):
        d = d[0]
    return d if isinstance(d, dict) else None


def empty_extracted(doc_type_hint: str | None = None) -> dict[str, Any]:
    return {
        "doc_type": normalize_doc_type(doc_type_hint) if doc_type_hint else "other",
        "ref_no": None, "doc_date": None, "party_name": None, "bank_name": None, "bank_ref": None,
        "direction": "unknown", "line_items": [], "subtotal": None, "vat": None, "total": None,
        "currency": "THB", "notes": None, "confidence": "low", "warnings": [],
    }


def normalize_extracted(raw: Any, doc_type_hint: str | None = None) -> dict[str, Any]:
    """Coerce any AI JSON into the strict schema and add Thai consistency warnings."""
    out = empty_extracted(doc_type_hint)
    warnings: list[str] = []
    if not isinstance(raw, dict):
        warnings.append("AI ตอบกลับมาในรูปแบบที่อ่านไม่ได้ กรุณากรอกข้อมูลเองหรือสแกนใหม่")
        out["warnings"] = warnings
        return out
    dt = normalize_doc_type(raw.get("doc_type"))
    if dt == "other" and doc_type_hint:
        dt = normalize_doc_type(doc_type_hint)
    out["doc_type"] = dt
    out["ref_no"] = _txt(raw.get("ref_no") or raw.get("invoice_no") or raw.get("document_no"), 64)
    raw_date = raw.get("doc_date") or raw.get("date")
    out["doc_date"] = normalize_date(raw_date)
    if raw_date and not out["doc_date"]:
        warnings.append(f"อ่านวันที่ไม่ได้ ({_txt(raw_date, 40)}) กรุณาตรวจสอบและกรอกวันที่เอง")
    out["party_name"] = _txt(raw.get("party_name") or raw.get("vendor") or raw.get("customer"), 200)
    out["bank_name"] = _txt(raw.get("bank_name"), 100)
    out["bank_ref"] = _txt(raw.get("bank_ref") or raw.get("transaction_ref"), 100)
    out["direction"] = normalize_direction(raw.get("direction"))
    items = raw.get("line_items") or raw.get("items") or []
    if isinstance(items, dict):
        items = [items]
    clean_items = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            if isinstance(it, str) and it.strip():
                it = {"description": it}
            else:
                continue
        desc = _txt(it.get("description") or it.get("name"), 200)
        code = _txt(it.get("raw_code") or it.get("sku") or it.get("code"), 64)
        if not desc and not code:
            continue
        qty = to_number(it.get("qty") if it.get("qty") is not None else it.get("quantity"))
        price = to_number(it.get("unit_price") if it.get("unit_price") is not None else it.get("price"))
        amount = to_number(it.get("amount") if it.get("amount") is not None else it.get("total"))
        if amount is None and qty is not None and price is not None:
            amount = round(qty * price, 2)
        clean_items.append({
            "description": desc or code, "raw_code": code, "matched_sku": None, "matched_product_id": None,
            "match_type": None, "qty": qty, "unit": _txt(it.get("unit"), 30), "unit_price": price, "amount": amount,
        })
        if len(clean_items) >= 50:
            break
    out["line_items"] = clean_items
    for k in ("subtotal", "vat", "total"):
        out[k] = to_number(raw.get(k) if raw.get(k) is not None else raw.get(k + "_amount"))
    cur = (_txt(raw.get("currency"), 10) or "THB").upper()
    out["currency"] = {"บาท": "THB", "BAHT": "THB", "฿": "THB"}.get(cur, cur)[:10]
    out["notes"] = _txt(raw.get("notes") or raw.get("note"), 500)
    conf = (_txt(raw.get("confidence"), 20) or "").lower()
    out["confidence"] = conf if conf in ("high", "medium", "low") else "medium"
    out["warnings"] = warnings
    return check_consistency(out)


def check_consistency(ex: dict[str, Any]) -> dict[str, Any]:
    """Recompute Thai warnings for sums / missing fields (also after manual edits)."""
    warnings = [w for w in (ex.get("warnings") or []) if not any(
        key in w for key in ("ไม่ตรง", "ไม่พบเลขที่เอกสาร", "ไม่พบยอดรวม", "ความมั่นใจ", "ยังไม่ระบุประเภท"))]
    items = ex.get("line_items") or []
    amounts = [i.get("amount") for i in items if isinstance(i, dict) and i.get("amount") is not None]
    sub, vat, total = ex.get("subtotal"), ex.get("vat"), ex.get("total")
    tol = 0.05
    if amounts and sub is not None and abs(sum(amounts) - float(sub)) > tol:
        warnings.append(f"ยอดรวมรายการสินค้า ({sum(amounts):,.2f}) ไม่ตรงกับยอดก่อนภาษี ({float(sub):,.2f})")
    elif amounts and sub is None and total is not None and vat in (None, 0) and abs(sum(amounts) - float(total)) > tol:
        warnings.append(f"ยอดรวมรายการสินค้า ({sum(amounts):,.2f}) ไม่ตรงกับยอดรวม ({float(total):,.2f})")
    if sub is not None and total is not None and abs(float(sub) + float(vat or 0) - float(total)) > tol:
        warnings.append(f"ยอดก่อนภาษี + VAT ({float(sub) + float(vat or 0):,.2f}) ไม่ตรงกับยอดรวม ({float(total):,.2f})")
    for i in items:
        if isinstance(i, dict) and None not in (i.get("qty"), i.get("unit_price"), i.get("amount")):
            if abs(float(i["qty"]) * float(i["unit_price"]) - float(i["amount"])) > max(tol, 0.01 * abs(float(i["amount"]))):
                warnings.append(f"รายการ '{_txt(i.get('description'), 40)}': จำนวน × ราคาต่อหน่วย ไม่ตรงกับจำนวนเงิน")
    if not ex.get("ref_no"):
        warnings.append("ไม่พบเลขที่เอกสาร กรุณาตรวจสอบและกรอกเอง")
    if total is None and ex.get("doc_type") != "delivery_note":
        warnings.append("ไม่พบยอดรวมในเอกสาร")
    if ex.get("direction") == "unknown" and ex.get("doc_type") in ("receipt", "bank_slip", "tax_invoice"):
        warnings.append("ยังไม่ระบุประเภท รายรับ/รายจ่าย กรุณาเลือกก่อนบันทึกบัญชี")
    if ex.get("confidence") == "low":
        warnings.append("AI มีความมั่นใจต่ำ กรุณาตรวจสอบทุกช่องอย่างละเอียด")
    seen: list[str] = []
    for w in warnings:
        if w not in seen:
            seen.append(w)
    ex["warnings"] = seen[:15]
    return ex


# ------------------------------------------------------------------ SKU matching
def _norm_code(s: Any) -> str:
    return re.sub(r"[\s\-_/.]", "", str(s or "")).upper()


def match_line_items(items: list[dict[str, Any]], products: list[dict[str, Any]]) -> list[str]:
    """Fill matched_sku / matched_product_id / match_type in place. Never fabricates a SKU.
    Order: exact barcode -> exact SKU (case/space-insensitive) -> code inside description -> unambiguous name."""
    warnings: list[str] = []
    active = [p for p in products if p.get("is_active", True)]
    by_barcode = {str(p["barcode"]).strip(): p for p in active if p.get("barcode")}
    by_sku = {_norm_code(p["sku"]): p for p in active if p.get("sku")}
    for it in items or []:
        it["matched_sku"], it["matched_product_id"], it["match_type"] = None, None, None
        code = (it.get("raw_code") or "").strip()
        desc = (it.get("description") or "").strip()
        hit, how = None, None
        if code and code in by_barcode:
            hit, how = by_barcode[code], "barcode"
        elif code and _norm_code(code) in by_sku:
            hit, how = by_sku[_norm_code(code)], "sku"
        elif desc and desc in by_barcode:
            hit, how = by_barcode[desc], "barcode"
        else:
            hay = _norm_code(f"{code} {desc}")
            cands = [p for k, p in by_sku.items() if len(k) >= 3 and k in hay]
            if len(cands) == 1:
                hit, how = cands[0], "fuzzy"
            elif not cands and len(desc) >= 3:
                dl = desc.lower()
                exact_name = [p for p in active if str(p.get("name") or "").strip().lower() == dl]
                if len(exact_name) == 1:
                    hit, how = exact_name[0], "name"
                else:
                    part = [p for p in active if dl in str(p.get("name") or "").lower()
                            or (len(str(p.get("name") or "")) >= 4 and str(p.get("name")).lower() in dl)]
                    if len(part) == 1:
                        hit, how = part[0], "fuzzy"
        if hit:
            it["matched_sku"], it["matched_product_id"], it["match_type"] = hit["sku"], int(hit["id"]), how
            if how in ("fuzzy", "name"):
                warnings.append(f"จับคู่ '{_txt(desc or code, 40)}' กับ {hit['sku']} แบบใกล้เคียง กรุณาตรวจสอบรหัสสินค้า")
        elif code or desc:
            warnings.append(f"ไม่พบสินค้าในระบบที่ตรงกับ '{_txt(code or desc, 40)}' (ยังไม่จับคู่ SKU)")
    return warnings


# ------------------------------------------------------------------ provider calls
def _gemini_text(body: dict[str, Any]) -> str | None:
    try:
        parts = body["candidates"][0]["content"]["parts"]
        return "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
    except Exception:
        return None


def _openai_text(body: dict[str, Any]) -> str | None:
    try:
        c = body["choices"][0]["message"]["content"]
        if isinstance(c, list):
            return "".join(str(p.get("text") or "") for p in c if isinstance(p, dict))
        return str(c) if c is not None else None
    except Exception:
        return None


DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
OCR_RETRY_STATUSES = (503, 429)
OCR_RETRY_DELAYS = (0.8, 1.6)


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


# ------------------------------------------------------------------ UO-26: deterministic expense category classifier
EXPENSE_CATEGORIES = ("fuel", "toll", "parking", "food", "lodging", "travel", "supplies", "other")
EXPENSE_CATEGORY_TH = {
    "fuel": "ค่าน้ำมัน",
    "toll": "ค่าทางด่วน",
    "parking": "ค่าจอดรถ",
    "food": "ค่าอาหารและเครื่องดื่ม",
    "lodging": "ค่าที่พัก",
    "travel": "ค่าเดินทางอื่น ๆ",
    "supplies": "ค่าอุปกรณ์/สำนักงาน",
    "other": "ค่าใช้จ่ายอื่น ๆ",
}
EXPENSE_CATEGORY_EMOJI = {
    "fuel": "⛽",
    "toll": "🛣️",
    "parking": "🅿️",
    "food": "🍜",
    "lodging": "🏨",
    "travel": "🚕",
    "supplies": "📎",
    "other": "📦",
}

_EXPENSE_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("fuel", (
        "ptt", "ปตท", "bangchak", "บางจาก", "shell", "เชลล์", "esso", "เอสโซ่",
        "caltex", "คาลเท็กซ์", "ptg", "susco", "ซัสโก้", "ดีเซล", "เบนซิน",
        "แก๊สโซฮอล์", "แก๊สโซฮอล", "gasohol", "diesel", "e20", "e85", "fuel",
        "petrol", "น้ำมัน", "ปั๊ม", "or station", "bcp",
    )),
    ("toll", (
        "ทางด่วน", "easy pass", "easypass", "m-flow", "mflow", "exat",
        "การทางพิเศษ", "tollway", "toll", "มอเตอร์เวย์", "motorway", "ด่านเก็บเงิน", "ด่าน",
    )),
    ("parking", (
        "จอดรถ", "parking", "ค่าจอด", "ที่จอดรถ",
    )),
    ("lodging", (
        "โรงแรม", "hotel", "resort", "รีสอร์ท", "ที่พัก", "ห้องพัก",
        "booking.com", "booking", "agoda", "airbnb", "hostel",
    )),
    ("food", (
        "อาหารและเครื่องดื่ม", "อาหาร", "เครื่องดื่ม", "ร้านอาหาร", "กาแฟ", "coffee",
        "cafe", "คาเฟ่", "restaurant", "7-eleven", "เซเว่น", "amazon", "อเมซอน",
        "starbucks", "สตาร์บัคส์", "kfc", "mcdonald", "bakery", "เบเกอรี่",
        "ก๋วยเตี๋ยว", "ชาไข่มุก", "อาหารกลางวัน", "อาหารเย็น",
    )),
    ("travel", (
        "taxi", "แท็กซี่", "grab", "แกร็บ", "bolt", "bts", "mrt",
        "ตั๋วเครื่องบิน", "flight", "airline", "การบิน", "airasia", "nokair",
        "รถไฟ", "ค่าเดินทาง", "ค่าโดยสาร",
    )),
    ("supplies", (
        "อุปกรณ์", "เครื่องเขียน", "กระดาษ", "หมึก", "officemate", "ออฟฟิศเมท",
        "homepro", "โฮมโปร", "ไทวัสดุ", "thaiwatsadu", "ไบร์ท", "stationery",
        "office", "สำนักงาน", "printer", "ปริ้นเตอร์", "ปากกา", "แฟ้ม",
    )),
)


def _kw_in_text(hay: str, kw: str) -> bool:
    if kw.isascii() and kw.isalnum() and len(kw) <= 4:
        return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", hay) is not None
    return kw in hay


def classify_expense_category(extracted: dict[str, Any] | None) -> str:
    """Deterministically map OCR extracted receipt fields to an expense category."""
    if not isinstance(extracted, dict):
        return "other"
    parts: list[str] = [
        str(extracted.get("party_name") or ""),
        str(extracted.get("merchant") or ""),
        str(extracted.get("description") or ""),
        str(extracted.get("note") or ""),
        str(extracted.get("ref_no") or ""),
    ]
    for it in (extracted.get("line_items") or []):
        if isinstance(it, dict):
            parts.append(str(it.get("description") or ""))
            parts.append(str(it.get("raw_code") or ""))
    hay = " ".join(p for p in parts if p).lower()
    if not hay.strip():
        return "other"
    for cat, keywords in _EXPENSE_CATEGORY_RULES:
        for kw in keywords:
            if _kw_in_text(hay, kw):
                return cat
    return "other"


def summarize_expense_items(extracted: dict[str, Any] | None) -> str:
    """Build a short human-readable description of what the receipt expense is."""
    if not isinstance(extracted, dict):
        return ""
    descs: list[str] = []
    for it in (extracted.get("line_items") or []):
        if not isinstance(it, dict):
            continue
        d = _txt(it.get("description") or it.get("raw_code"), 80)
        if d and d not in descs:
            descs.append(d)
        if len(descs) >= 3:
            break
    if descs:
        return _txt(", ".join(descs), 200) or ""
    return _txt(extracted.get("note") or extracted.get("party_name"), 200) or ""


async def call_provider(settings: Any, provider: str, data: bytes, mime: str,
                        client: httpx.AsyncClient | None = None) -> tuple[str | None, str | None]:
    """Return (text, error_th). Retries briefly on transient 503/429. Never raises; never includes keys in errors."""
    b64 = base64.b64encode(data).decode("ascii")
    if provider == "gemini":
        model = re.sub(r"[^A-Za-z0-9._-]", "", settings.gemini_model or DEFAULT_GEMINI_MODEL) or DEFAULT_GEMINI_MODEL
        url = GEMINI_URL.format(model=model)
        headers = {"x-goog-api-key": settings.gemini_api_key.strip(), "Content-Type": "application/json"}
        payload = {
            "contents": [{"role": "user", "parts": [
                {"text": PROMPT}, {"inline_data": {"mime_type": mime, "data": b64}}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0},
        }
    else:
        url = OPENAI_URL
        headers = {"Authorization": f"Bearer {settings.openai_api_key.strip()}", "Content-Type": "application/json"}
        payload = {
            "model": settings.openai_model or "gpt-4o-mini",
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}]}],
        }
    own = client is None
    c = client or httpx.AsyncClient(timeout=OCR_TIMEOUT_SECONDS)
    resp: httpx.Response | None = None
    max_attempts = len(OCR_RETRY_DELAYS) + 1
    try:
        for attempt in range(max_attempts):
            try:
                resp = await c.post(url, json=payload, headers=headers, timeout=OCR_TIMEOUT_SECONDS)
            except httpx.TimeoutException:
                return None, "AI ใช้เวลาตอบนานเกินไป กรุณาลองใหม่ หรือกรอกข้อมูลเอง"
            except httpx.HTTPError:
                return None, "เชื่อมต่อบริการ AI ไม่สำเร็จ กรุณาลองใหม่ หรือกรอกข้อมูลเอง"
            if resp.status_code in OCR_RETRY_STATUSES and attempt < len(OCR_RETRY_DELAYS):
                log.warning("ocr provider %s transient status=%s (attempt %d/%d), retrying",
                            provider, resp.status_code, attempt + 1, max_attempts)
                await _sleep(OCR_RETRY_DELAYS[attempt])
                continue
            break
    finally:
        if own:
            await c.aclose()
    assert resp is not None
    if resp.status_code in (401, 403):
        return None, "บริการ AI ปฏิเสธ API Key กรุณาตรวจสอบ GEMINI_API_KEY / OPENAI_API_KEY บน Render"
    if resp.status_code == 429:
        return None, "บริการ AI ถูกเรียกใช้เกินโควตาชั่วคราว (รหัส 429) หลังลองซ้ำอัตโนมัติแล้ว กรุณารอสักครู่แล้วลองใหม่ หรือกรอกข้อมูลเอง"
    if resp.status_code == 503:
        return None, "บริการ AI ไม่ว่างชั่วคราว (รหัส 503) หลังลองซ้ำอัตโนมัติแล้ว กรุณารอสักครู่แล้วลองใหม่ หรือกรอกข้อมูลเอง"
    if resp.status_code == 404:
        return None, "ไม่พบโมเดล AI ที่ตั้งค่าไว้ กรุณาตรวจสอบ GEMINI_MODEL / OPENAI_MODEL บน Render"
    if not (200 <= resp.status_code < 300):
        log.warning("ocr provider %s failed: status=%s", provider, resp.status_code)
        return None, f"บริการ AI ตอบกลับผิดพลาด (รหัส {resp.status_code}) กรุณาลองใหม่ หรือกรอกข้อมูลเอง"
    try:
        body = resp.json()
    except Exception:
        return None, "อ่านคำตอบจากบริการ AI ไม่ได้ กรุณากรอกข้อมูลเอง"
    text = _gemini_text(body) if provider == "gemini" else _openai_text(body)
    return text, None


async def analyze_image(settings: Any, data: bytes, mime: str | None = None, *,
                        doc_type_hint: str | None = None,
                        client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Run OCR on image bytes. Always returns a dict:
    {ok, configured, provider, extracted, error}. Never raises for provider problems."""
    detected = storage.detect_image_type(data)
    if not detected:
        raise OcrError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    mime = detected[0]
    provider = settings.effective_ocr_provider
    if not provider:
        ex = empty_extracted(doc_type_hint)
        ex["warnings"] = ["ยังไม่ได้ตั้งค่า AI จึงยังไม่ได้อ่านเอกสารอัตโนมัติ กรุณากรอกข้อมูลเอง"]
        return {"ok": False, "configured": False, "provider": None, "extracted": ex, "error": UNCONFIGURED_MSG}
    text, err = await call_provider(settings, provider, data, mime, client=client)
    if err:
        ex = empty_extracted(doc_type_hint)
        ex["warnings"] = [err]
        return {"ok": False, "configured": True, "provider": provider, "extracted": ex, "error": err}
    parsed = parse_ai_json(text)
    ex = normalize_extracted(parsed, doc_type_hint)
    return {"ok": parsed is not None, "configured": True, "provider": provider, "extracted": ex,
            "error": None if parsed is not None else "AI ตอบกลับมาในรูปแบบที่อ่านไม่ได้ กรุณากรอกข้อมูลเอง"}
