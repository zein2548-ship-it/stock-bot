"""UO-57: AI Personal Secretary (เลขาส่วนตัว AI) for LINE & Web Admin.

Zero SQL migrations: all drafts, reminders, personal notes, LINE group configs/messages,
and receipt logs are persisted in chatbot_logs using dedicated response_type tags.
All queries respect user permissions, branch visibility, and warehouse visibility.
Cost prices are NEVER exposed unless explicitly permitted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx

from app import branches, db, esign, ocr, permissions, quotes, sales_suite, storage

log = logging.getLogger(__name__)

BKK_TZ = timezone(timedelta(hours=7))

# chatbot_logs response_type tags
QUOTE_DRAFT_EVENT = "sec_quote_draft"
REMINDER_EVENT = "sec_reminder"
REMINDER_SENT_EVENT = "sec_reminder_sent"
NOTE_EVENT = "sec_note"
GROUP_CFG_EVENT = "sec_group_cfg"
GROUP_MSG_EVENT = "sec_group_msg"
RECEIPT_EVENT = "sec_receipt"
RECEIPT_PENDING_EVENT = "sec_pending_receipt"

THAI_MONTHS = {
    "ม.ค.": 1, "มค": 1, "มกราคม": 1, "มกรา": 1,
    "ก.พ.": 2, "กพ": 2, "กุมภาพันธ์": 2, "กุมภา": 2,
    "มี.ค.": 3, "มีค": 3, "มีนาคม": 3, "มีนา": 3,
    "เม.ย.": 4, "เมย": 4, "เมษายน": 4, "เมษา": 4,
    "พ.ค.": 5, "พค": 5, "พฤษภาคม": 5, "พฤษภา": 5,
    "มิ.ย.": 6, "มิย": 6, "มิถุนายน": 6, "มิถุนา": 6,
    "ก.ค.": 7, "กค": 7, "กรกฎาคม": 7, "กรกฎา": 7,
    "ส.ค.": 8, "สค": 8, "สิงหาคม": 8, "สิงหา": 8,
    "ก.ย.": 9, "กย": 9, "กันยายน": 9, "กันยา": 9,
    "ต.ค.": 10, "ตค": 10, "ตุลาคม": 10, "ตุลา": 10,
    "พ.ย.": 11, "พย": 11, "พฤศจิกายน": 11, "พฤศจิกา": 11,
    "ธ.ค.": 12, "ธค": 12, "ธันวาคม": 12, "ธันวา": 12,
}

URL_RE = re.compile(r'https?://[^\s<>"\'\)]+', re.I)


class SecretaryError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now_bkk() -> datetime:
    return datetime.now(BKK_TZ)


def _now_iso() -> str:
    return _now_bkk().isoformat(timespec="seconds")


def _clean_text(v: Any, limit: int = 300) -> str:
    return re.sub(r"[\r\n\t]+", " ", str(v or "")).strip()[:limit]


def _money(v: Any) -> float:
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _fmt_money(v: Any) -> str:
    return f"{_money(v):,.2f}"


# ------------------------------------------------------------------ Gemini JSON helper (mockable in tests)
async def call_gemini_text(
    prompt: str,
    settings: Any,
    *,
    system_prompt: str = "",
    json_mode: bool = False,
    timeout: float = 15.0,
) -> str | None:
    """Call Gemini REST API with existing GEMINI_API_KEY / GEMINI_MODEL. Returns text or None."""
    api_key = str(getattr(settings, "gemini_api_key", "") or "").strip()
    if not api_key:
        return None
    model = str(getattr(settings, "gemini_model", "") or "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    model = re.sub(r"[^A-Za-z0-9._-]", "", model)[:80] or "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen_cfg: dict[str, Any] = {"temperature": 0.1, "maxOutputTokens": 1024}
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"
    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }
    if system_prompt:
        body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=body, headers=headers)
        if resp.status_code != 200:
            log.warning("secretary gemini HTTP %s", resp.status_code)
            return None
        data = resp.json()
        cands = data.get("candidates") or []
        if not cands:
            return None
        parts = ((cands[0].get("content") or {}).get("parts") or [])
        texts = [str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text")]
        return "".join(texts).strip() or None
    except Exception:
        log.warning("secretary gemini call failed", exc_info=True)
        return None


def _parse_json_blob(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    m = re.search(r"\{[\s\S]*\}", s)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
        return d if isinstance(d, dict) else None
    except Exception:
        return None


# ==================================================================
# 1. AGENTIC QUOTATION BY NATURAL THAI TEXT
# ==================================================================
_QUOTE_SYSTEM_PROMPT = (
    "คุณเป็นผู้ช่วยแยกข้อมูลเพื่อสร้างใบเสนอราคาจากข้อความภาษาไทย\n"
    "ตอบเป็น JSON เท่านั้น ตามโครงสร้างนี้:\n"
    "{\n"
    '  "customer_name": "ชื่อลูกค้า/ร้าน/บริษัท หรือ empty string",\n'
    '  "items": [{"query": "ชื่อสินค้าหรือรหัสสินค้า", "qty": 1, "unit_price": null, "discount_pct": 0}],\n'
    '  "discount_pct": 0,\n'
    '  "discount_amount": 0,\n'
    '  "vat_mode": "exclude",\n'
    '  "notes": ""\n'
    "}\n"
    "กฎ:\n"
    "- แยกชื่อร้าน/ลูกค้าออกจากชื่อสินค้าให้ชัด เช่น 'ทำใบเสนอราคา ร้านกาแฟบ้านสวน รอนด้า 5 ชุด ลด 5%' -> "
    'customer_name="ร้านกาแฟบ้านสวน", items=[{"query":"รอนด้า","qty":5}], discount_pct=5\n'
    "- ถ้าระบุ 'รวม vat' หรือ 'รวมแวท' ให้ vat_mode='include', ถ้า 'ไม่รวม vat' ให้ 'exclude', ถ้า 'ไม่มี vat' ให้ 'none'\n"
    "- ห้ามเดาราคาเอง ถ้าผู้ใช้ไม่ได้บอกราคาต่อหน่วยให้ใส่ unit_price: null\n"
    "- ชื่อลูกค้าต้องไม่รวมชื่อสินค้า รุ่นสินค้า แบรนด์ หรือรหัส SKU "
    "เช่น 'ทำใบเสนอราคา บจก.ภูมิใจ ไฮเฟล 1 ชุด' ถ้าไฮเฟลเป็นรุ่นของสินค้า ให้ customer_name='บจก.ภูมิใจ' "
    "และใส่ไฮเฟลไว้ใน items เท่านั้น\n"
    "- ถ้าชื่อลูกค้าตรงกับลูกค้าในระบบ ให้ใช้ชื่อลูกค้านั้นโดยไม่ต่อท้ายด้วยชื่อสินค้า\n"
)


def _fallback_parse_quote_text(text: str) -> dict[str, Any]:
    """Deterministic Thai parser fallback when Gemini is unavailable."""
    raw = str(text or "").strip()
    # Strip leading trigger phrases
    body = re.sub(
        r"^(?:ช่วย)?(?:สร้าง|ทำ|ออก|ร่าง)(?:ใบเสนอราคา|ใบเสนอ|quote|qt)(?:ให้)?\s*",
        "",
        raw,
        flags=re.I,
    ).strip()

    # Extract VAT mode
    vat_mode = "exclude"
    if re.search(r"รวม\s*(?:vat|แวท|ภาษี)", body, re.I):
        vat_mode = "include"
        body = re.sub(r"รวม\s*(?:vat|แวท|ภาษี)", "", body, flags=re.I)
    elif re.search(r"(?:ไม่คิด|ไม่มี|งด)\s*(?:vat|แวท|ภาษี)", body, re.I):
        vat_mode = "none"
        body = re.sub(r"(?:ไม่คิด|ไม่มี|งด)\s*(?:vat|แวท|ภาษี)", "", body, flags=re.I)

    # Extract overall discount % or amount
    discount_pct = 0.0
    discount_amount = 0.0
    m_dp = re.search(r"(?:ส่วนลด|ลด)\s*(\d+(?:\.\d+)?)\s*%", body)
    if m_dp:
        discount_pct = float(m_dp.group(1))
        body = (body[:m_dp.start()] + " " + body[m_dp.end():]).strip()
    else:
        m_da = re.search(r"(?:ส่วนลด|ลด)\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*(?:บาท)?", body)
        if m_da:
            discount_amount = float(m_da.group(1).replace(",", ""))
            body = (body[:m_da.start()] + " " + body[m_da.end():]).strip()

    # Try to find customer prefix: ร้าน..., บริษัท..., บจก...., คุณ..., ลูกค้า...
    customer_name = ""
    rest = body
    m_cust = re.match(
        r"^(?:ให้\s*)?(?:ลูกค้า\s*)?((?:ร้าน|บริษัท|บจก\.?|หจก\.?|คุณ|โครงการ)\S+(?:\s+\S+)?)(?:\s+(.*))?$",
        body,
    )
    if m_cust:
        cand_cust = m_cust.group(1).strip()
        cand_rest = (m_cust.group(2) or "").strip()
        # Check if cand_cust swallowed a qty number
        if re.search(r"\d+\s*(?:ชุด|ชิ้น|กล่อง|อัน|ใบ|ตัว|ตร\.?ม\.?|แพ็ค|ลัง)", cand_cust):
            m_c1 = re.match(r"^(?:ให้\s*)?(?:ลูกค้า\s*)?((?:ร้าน|บริษัท|บจก\.?|หจก\.?|คุณ|โครงการ)\S+)(?:\s+(.*))?$", body)
            if m_c1:
                customer_name = m_c1.group(1).strip()
                rest = (m_c1.group(2) or "").strip()
        else:
            customer_name = cand_cust
            rest = cand_rest

    # Parse items: "<product> <qty> [unit]" separated by comma, และ, +, /
    items: list[dict[str, Any]] = []
    chunks = [c.strip() for c in re.split(r"[,\n+]|\s+และ\s+", rest) if c.strip()]
    for ch in chunks:
        # Match "<name> <qty> <unit?>" or "<name> x <qty>"
        m_it = re.match(
            r"^(.+?)\s+(?:x\s*|จำนวน\s*)?(\d+(?:\.\d+)?)\s*(?:ชุด|ชิ้น|กล่อง|อัน|ใบ|ตัว|ตร\.?ม\.?|แพ็ค|ลัง|เมตร|เส้น|ถุง|ถัง|แกลลอน|เครื่อง|คู่)?(?:\s*@\s*(\d+(?:,\d{3})*(?:\.\d+)?))?$",
            ch,
            re.I,
        )
        if m_it:
            q_txt = m_it.group(1).strip()
            qty = float(m_it.group(2))
            up = float(m_it.group(3).replace(",", "")) if m_it.group(3) else None
            # If customer_name wasn't found and q_txt has 2+ words, see if first token is customer
            if not customer_name and " " in q_txt:
                parts = q_txt.split(None, 1)
                if len(parts) == 2 and len(parts[0]) >= 3:
                    customer_name = parts[0]
                    q_txt = parts[1]
            items.append({"query": q_txt, "qty": qty, "unit_price": up, "discount_pct": 0.0})
        elif ch:
            items.append({"query": ch, "qty": 1.0, "unit_price": None, "discount_pct": 0.0})

    return {
        "customer_name": customer_name,
        "items": items,
        "discount_pct": discount_pct,
        "discount_amount": discount_amount,
        "vat_mode": vat_mode,
        "notes": "",
    }


async def extract_quote_intent(text: str, settings: Any) -> dict[str, Any]:
    """Extract customer, items, discount, VAT from natural Thai text via Gemini with local fallback."""
    raw_resp = await call_gemini_text(
        f"ข้อความลูกค้า/พนักงาน: {text}",
        settings,
        system_prompt=_QUOTE_SYSTEM_PROMPT,
        json_mode=True,
    )
    parsed = _parse_json_blob(raw_resp)
    if parsed and isinstance(parsed.get("items"), list) and parsed["items"]:
        clean_items = []
        for it in parsed["items"][:20]:
            if not isinstance(it, dict):
                continue
            q = _clean_text(it.get("query") or it.get("name") or "", 160)
            if not q:
                continue
            try:
                qty = float(it.get("qty") or 1)
            except (TypeError, ValueError):
                qty = 1.0
            if qty <= 0:
                qty = 1.0
            up = None
            if it.get("unit_price") not in (None, "", 0, "0"):
                try:
                    up = float(it["unit_price"])
                except (TypeError, ValueError):
                    up = None
            try:
                dp = float(it.get("discount_pct") or 0)
            except (TypeError, ValueError):
                dp = 0.0
            clean_items.append({"query": q, "qty": qty, "unit_price": up, "discount_pct": max(0.0, min(100.0, dp))})
        if clean_items:
            vm = str(parsed.get("vat_mode") or "exclude").lower()
            if vm not in ("exclude", "include", "none"):
                vm = "exclude"
            return {
                "customer_name": _clean_text(parsed.get("customer_name") or "", 160),
                "items": clean_items,
                "discount_pct": max(0.0, min(100.0, _money(parsed.get("discount_pct")))),
                "discount_amount": max(0.0, _money(parsed.get("discount_amount"))),
                "vat_mode": vm,
                "notes": _clean_text(parsed.get("notes") or "", 400),
                "via": "gemini",
            }
    fb = _fallback_parse_quote_text(text)
    fb["via"] = "fallback"
    return fb


async def _load_active_products() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT p.id, p.sku, p.name, p.brand, c.name AS category, p.unit, p.sale_price,
               (SELECT pi.image_url FROM product_images pi
                WHERE pi.product_id = p.id
                ORDER BY pi.is_primary DESC, pi.sort_order ASC, pi.id ASC LIMIT 1) AS primary_image_url
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        WHERE p.is_active = TRUE
        ORDER BY p.id ASC
        """
    )
    out = []
    for r in rows or []:
        d = dict(r)
        d["image_url"] = d.get("primary_image_url") or None
        d.pop("primary_image_url", None)
        # Never carry cost_price in quotation drafting
        d.pop("cost_price", None)
        out.append(d)
    return out


def _score_product_match(query: str, prod: dict[str, Any]) -> int:
    q = query.strip().lower()
    if not q:
        return 0
    sku = str(prod.get("sku") or "").strip().lower()
    name = str(prod.get("name") or "").strip().lower()
    brand = str(prod.get("brand") or "").strip().lower()
    combined = f"{sku} {name} {brand}".strip()
    if sku and q == sku:
        return 100
    if name and q == name:
        return 95
    if sku and q in sku:
        return 85
    if name and q in name:
        return 80
    if combined and q in combined:
        return 70
    tokens = [t for t in re.split(r"[\s\-_/]+", q) if len(t) >= 2]
    if not tokens:
        return 0
    hits = sum(1 for t in tokens if t in combined)
    if hits == 0:
        return 0
    return int(60 * hits / len(tokens))



_PRODUCT_STOP = {
    "รุ่น", "ขนาด", "สี", "แบบ", "ชุด", "ชิ้น", "กล่อง", "อัน", "ใบ", "ตัว", "ถุง",
    "และ", "the", "for", "with",
}


def _product_terms(products: list[dict[str, Any]], items: list[dict[str, Any]] | None = None) -> set[str]:
    terms: set[str] = set()

    def add(value: Any) -> None:
        text = str(value or "").strip().lower()
        if len(text) < 2 or text in _PRODUCT_STOP:
            return
        terms.add(text)
        if text.startswith("รุ่น") and len(text) > len("รุ่น"):
            terms.add(text[len("รุ่น"):])

    for p in products or []:
        add(p.get("sku"))
        add(p.get("brand"))
        for tok in re.split(r"[\s\-_/(),]+", str(p.get("name") or "")):
            add(tok)
    for it in items or []:
        add(it.get("sku"))
        add(it.get("brand"))
        add(it.get("query"))
        for tok in re.split(r"[\s\-_/(),]+", str(it.get("name") or "")):
            add(tok)
    return terms


def _token_is_product(token: str, terms: set[str]) -> bool:
    t = token.strip().lower().strip(".,:;()[]")
    if len(t) < 2 or t in _PRODUCT_STOP:
        return False
    if t in terms:
        return True
    if t.startswith("รุ่น") and t[len("รุ่น"):] in terms:
        return True
    return False


async def _visible_ar_names(user: dict[str, Any]) -> list[str]:
    names: list[str] = []
    try:
        await branches.ensure_loaded()
        vis = branches.visible_branch_codes(user)
        snap = await db.ar_snapshot()
        raw = snap.get("customers") or []
        custs = list(raw.values()) if isinstance(raw, dict) else list(raw)
        for c in custs:
            if not isinstance(c, dict) or c.get("deleted") or c.get("is_active") is False:
                continue
            bcode = branches.normalize_branch_code(c.get("branch_code"))
            if vis is not None and bcode not in vis:
                continue
            for key in ("company_name", "name", "project_name", "contact_name"):
                val = str(c.get(key) or "").strip()
                if val:
                    names.append(val)
    except Exception:
        log.debug("customer list skipped", exc_info=True)
    return names


async def refine_customer_name(
    customer_name: str,
    user: dict[str, Any],
    products: list[dict[str, Any]],
    items: list[dict[str, Any]] | None = None,
) -> str:
    """Drop product/model/SKU/brand tokens that leaked into the customer name."""
    name = _clean_text(customer_name, 160)
    if not name:
        return name
    ar_names = await _visible_ar_names(user)
    folded = {n.casefold(): n for n in ar_names}
    if name.casefold() in folded:
        return folded[name.casefold()]

    tokens = name.split()
    best_prefix = ""
    for i in range(len(tokens) - 1, 0, -1):
        prefix = " ".join(tokens[:i])
        if prefix.casefold() in folded:
            best_prefix = folded[prefix.casefold()]
            break
    if not best_prefix:
        low = name.casefold()
        for ar in sorted(ar_names, key=len, reverse=True):
            al = ar.casefold()
            if al and low.startswith(al) and len(name) > len(ar) and name[len(ar)].isspace():
                best_prefix = ar
                break
    if best_prefix:
        return best_prefix

    terms = _product_terms(products, items)
    cut = None
    for i, tok in enumerate(tokens):
        if i == 0:
            continue
        if _token_is_product(tok, terms):
            cut = i
            break
    if cut is not None:
        return " ".join(tokens[:cut]).strip()
    return name


async def match_customer_for_draft(customer_name: str, user: dict[str, Any]) -> dict[str, Any]:
    """Match customer against existing AR/project customers (branch-scoped), or return new customer dict."""
    name = _clean_text(customer_name, 160)
    if not name:
        return {"name": "ลูกค้าทั่วไป", "matched_existing": False}
    try:
        await branches.ensure_loaded()
        vis = branches.visible_branch_codes(user)
        snap = await db.ar_snapshot()
        raw_custs = snap.get("customers") or []
        custs = list(raw_custs.values()) if isinstance(raw_custs, dict) else list(raw_custs)
        q_low = name.lower()
        best = None
        best_score = 0
        for c in custs:
            if not isinstance(c, dict) or c.get("deleted") or c.get("is_active") is False:
                continue
            bcode = branches.normalize_branch_code(c.get("branch_code"))
            if vis is not None and bcode not in vis:
                continue
            score = 0
            for key in ("company_name", "name", "project_name", "contact_name"):
                clow = str(c.get(key) or "").strip().lower()
                if not clow:
                    continue
                if q_low == clow:
                    score = max(score, 100)
                elif q_low in clow or clow in q_low:
                    score = max(score, 80)
            if score > best_score:
                best_score = score
                best = c
        if best and best_score >= 80:
            cname = quotes.customer_name(best) or name
            return {
                "customer_id": best.get("customer_id"),
                "name": cname,
                "company_name": best.get("company_name") or cname,
                "project_name": best.get("project_name") or "",
                "contact_name": best.get("contact_name") or "",
                "email": best.get("email") or "",
                "address": best.get("address") or "",
                "phone": best.get("phone") or "",
                "tax_id": best.get("tax_id") or "",
                "matched_existing": True,
            }
    except Exception:
        log.debug("customer match skipped", exc_info=True)
    return {"name": name, "matched_existing": False}


async def _load_quote_drafts() -> dict[str, dict[str, Any]]:
    rows = await db._rows_of_type(QUOTE_DRAFT_EVENT)
    return {str(d["draft_id"]).upper(): d for d in rows if isinstance(d, dict) and d.get("draft_id")}


async def _save_quote_draft(draft: dict[str, Any], user: dict[str, Any], line_user_id: str | None) -> None:
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (int(user["id"]), line_user_id, json.dumps(draft, ensure_ascii=False), QUOTE_DRAFT_EVENT),
    )



_QTY_ONLY = re.compile(
    r"^\d+(?:\.\d+)?\s*(?:ชุด|ชิ้น|กล่อง|อัน|ใบ|ตัว|ถุง|แพ็ค|ลัง)?$",
    re.I,
)


def _recover_product_from_customer(
    original: str,
    cleaned: str,
    raw_items: list[dict[str, Any]],
    products: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """If the customer swallowed a product/model, put that text back on a weak item query."""
    orig = _clean_text(original, 160)
    clean = _clean_text(cleaned, 160)
    if not orig or not clean or orig.casefold() == clean.casefold():
        return raw_items
    if not orig.casefold().startswith(clean.casefold()):
        return raw_items
    stripped = orig[len(clean):].strip(" -–")
    if not stripped:
        return raw_items
    terms = _product_terms(products, raw_items)
    if not any(_token_is_product(tok, terms) for tok in stripped.split()):
        return raw_items

    def weak(query: str) -> bool:
        q = (query or "").strip()
        if not q or _QTY_ONLY.match(q):
            return True
        best = 0
        for p in products:
            best = max(best, _score_product_match(q, p))
        return best < 40

    items = [dict(it) for it in raw_items if isinstance(it, dict)]
    if not items:
        qty = 1.0
        m = re.match(r"^(\d+(?:\.\d+)?)", stripped)
        return [{"query": stripped, "qty": qty, "unit_price": None, "discount_pct": 0.0}]
    changed = False
    for it in items:
        q = str(it.get("query") or "").strip()
        if not weak(q):
            continue
        m = re.match(r"^(\d+(?:\.\d+)?)\s*(?:ชุด|ชิ้น|กล่อง|อัน|ใบ|ตัว|ถุง|แพ็ค|ลัง)?$", q)
        if m:
            try:
                it["qty"] = float(m.group(1))
            except (TypeError, ValueError):
                pass
        it["query"] = stripped
        changed = True
        break
    return items if changed else raw_items


async def create_quote_draft(
    text: str,
    user: dict[str, Any],
    line_user_id: str | None,
    settings: Any,
    *,
    branch_code: str | None = None,
) -> dict[str, Any]:
    """Parse natural Thai text into a DRAFT quotation (never writes a real quote until confirmed)."""
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    if not permissions.can(user, "quote.use"):
        raise SecretaryError("⛔ บัญชีของคุณไม่มีสิทธิ์สร้างใบเสนอราคา (ต้องเปิดสิทธิ์ quote.use)", 403)

    bcode = branches.normalize_branch_code(branch_code) if branch_code else branches.default_branch_for_user(user, require_edit=True)
    if not bcode or not branches.can_branch(user, bcode, "edit"):
        raise SecretaryError("⛔ คุณไม่มีสิทธิ์สร้างใบเสนอราคาในสาขานี้ กรุณาเลือกสาขาที่มีสิทธิ์แก้ไข", 403)

    extracted = await extract_quote_intent(text, settings)
    raw_items = extracted.get("items") or []
    if not raw_items:
        raise SecretaryError(
            "ยังไม่พบรายการสินค้าครับ ลองพิมพ์เช่น:\n"
            "ทำใบเสนอราคา ร้านกาแฟบ้านสวน รอนด้า 5 ชุด ลด 5%"
        )

    products = await _load_active_products()
    raw_customer = extracted.get("customer_name") or ""
    cleaned_customer = await refine_customer_name(
        raw_customer, user, products, list(raw_items)
    )
    raw_items = _recover_product_from_customer(raw_customer, cleaned_customer, raw_items, products)
    matched_items: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    unmatched: list[str] = []

    for ri in raw_items:
        q = str(ri.get("query") or "").strip()
        qty = float(ri.get("qty") or 1)
        override_price = ri.get("unit_price")
        disc_pct = float(ri.get("discount_pct") or 0)

        scored = []
        for p in products:
            sc = _score_product_match(q, p)
            if sc >= 40:
                scored.append((sc, p))
        scored.sort(key=lambda x: (-x[0], int(x[1]["id"])))

        if not scored:
            unmatched.append(q)
            continue

        top_score, top_prod = scored[0]
        # Ambiguous if multiple close matches and not an exact SKU/name match
        close = [p for sc, p in scored if sc >= top_score - 5 and top_score < 95]
        if len(close) > 1:
            ambiguous.append({
                "query": q,
                "qty": qty,
                "candidates": [
                    {
                        "id": p["id"],
                        "sku": p["sku"],
                        "name": p["name"],
                        "sale_price": _money(p.get("sale_price")),
                        "unit": p.get("unit") or "ชิ้น",
                        "image_url": p.get("image_url"),
                    }
                    for p in close[:5]
                ],
            })
            # Still pre-select top candidate in draft so user can either confirm or pick another
        unit_price = _money(override_price) if override_price is not None else _money(top_prod.get("sale_price"))
        matched_items.append({
            "product_id": int(top_prod["id"]),
            "sku": top_prod.get("sku"),
            "name": top_prod.get("name"),
            "brand": top_prod.get("brand"),
            "unit": top_prod.get("unit") or "ชิ้น",
            "qty": qty,
            "unit_price": unit_price,
            "discount_type": "percent" if disc_pct > 0 else "amount",
            "discount_value": disc_pct if disc_pct > 0 else 0.0,
            "image_url": top_prod.get("image_url"),
        })

    if not matched_items:
        raise SecretaryError(
            f"ไม่พบสินค้าที่ตรงกับ: {', '.join(unmatched)}\n"
            "ลองระบุชื่อสินค้าหรือรหัส SKU ให้ชัดขึ้นครับ"
        )

    cleaned = quotes.clean_items(matched_items)
    dtype = "percent" if extracted.get("discount_pct", 0) > 0 else "amount"
    dval = extracted.get("discount_pct", 0) if dtype == "percent" else extracted.get("discount_amount", 0)
    vat_mode = extracted.get("vat_mode") or "exclude"
    totals = quotes.compute_totals(cleaned, dtype, dval, vat_mode)
    customer_name = cleaned_customer
    if matched_items:
        customer_name = await refine_customer_name(
            cleaned_customer, user, products, matched_items + list(raw_items)
        )
    customer = await match_customer_for_draft(customer_name, user)

    draft_id = "QD" + secrets.token_hex(3).upper()
    draft: dict[str, Any] = {
        "draft_id": draft_id,
        "status": "pending",
        "user_id": int(user["id"]),
        "username": user.get("username"),
        "line_user_id": line_user_id,
        "branch_code": bcode,
        "branch_label": branches.branch_label(bcode),
        "customer": customer,
        "items": cleaned,
        "discount_type": dtype,
        "discount_value": float(dval or 0),
        "vat_mode": vat_mode,
        "notes": extracted.get("notes") or "",
        "subtotal": totals["subtotal"],
        "discount_amount": totals["overall_discount_amount"],
        "vat_amount": totals["vat_amount"],
        "grand_total": totals["grand_total"],
        "ambiguous": ambiguous,
        "unmatched": unmatched,
        "raw_text": _clean_text(text, 500),
        "via": extracted.get("via") or "fallback",
        "created_at": _now_iso(),
        "quote_id": None,
        "quote_no": None,
    }
    await _save_quote_draft(draft, user, line_user_id)
    return draft


async def get_quote_draft(draft_id: str) -> dict[str, Any] | None:
    drafts = await _load_quote_drafts()
    return drafts.get(str(draft_id or "").strip().upper())


async def confirm_quote_draft(
    draft_id: str,
    user: dict[str, Any],
    line_user_id: str | None,
) -> dict[str, Any]:
    """Confirm a pending quote draft and create the real quotation via quotes.create_quote."""
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    if not permissions.can(user, "quote.use"):
        raise SecretaryError("⛔ บัญชีของคุณไม่มีสิทธิ์สร้างใบเสนอราคา", 403)
    draft = await get_quote_draft(draft_id)
    if not draft:
        raise SecretaryError("ไม่พบร่างใบเสนอราคานี้แล้ว กรุณาสั่งสร้างใหม่ครับ", 404)
    if int(draft.get("user_id") or 0) != int(user["id"]) and user.get("role") != "admin":
        raise SecretaryError("⛔ คุณไม่สามารถยืนยันร่างใบเสนอราคาของผู้อื่นได้", 403)
    if draft.get("status") == "confirmed" and draft.get("quote_id"):
        return await quotes.get_quote(str(draft["quote_id"]))
    if draft.get("status") != "pending":
        raise SecretaryError("ร่างใบเสนอราคานี้ถูกยกเลิกหรือดำเนินการไปแล้วครับ")

    bcode = branches.normalize_branch_code(draft.get("branch_code"))
    if not branches.can_branch(user, bcode, "edit"):
        raise SecretaryError("⛔ คุณไม่มีสิทธิ์สร้างใบเสนอราคาในสาขานี้", 403)

    dc = draft.get("customer") or {}
    if not isinstance(dc, dict):
        dc = {}
    customer = esign.customer_from_draft(dc)
    fields: dict[str, Any] = {
        "customer": customer,
        "items": draft.get("items") or [],
        "overall_discount_type": draft.get("discount_type") or "amount",
        "overall_discount_value": draft.get("discount_value") or 0,
        "vat_mode": draft.get("vat_mode") or "exclude",
        "branch_code": bcode,
    }
    if draft.get("notes"):
        fields["notes"] = draft["notes"]
    if draft.get("payment_terms"):
        fields["payment_terms"] = draft["payment_terms"]
    if dc.get("customer_id"):
        fields["customer_id"] = str(dc["customer_id"])
    created = await quotes.create_quote(fields, user)
    updated_draft = dict(draft)
    updated_draft["status"] = "confirmed"
    updated_draft["quote_id"] = created.get("quote_id")
    updated_draft["quote_no"] = created.get("quote_no")
    updated_draft["confirmed_at"] = _now_iso()
    await _save_quote_draft(updated_draft, user, line_user_id)
    return created



def draft_public(draft: dict[str, Any]) -> dict[str, Any]:
    """Draft fields safe to show in the edit form. Never includes cost."""
    cust = draft.get("customer") if isinstance(draft.get("customer"), dict) else {}
    items = []
    for it in draft.get("items") or []:
        if not isinstance(it, dict):
            continue
        items.append({
            "product_id": it.get("product_id"),
            "sku": it.get("sku"),
            "name": it.get("name"),
            "brand": it.get("brand"),
            "unit": it.get("unit"),
            "qty": it.get("qty"),
            "unit_price": it.get("unit_price"),
            "discount_type": it.get("discount_type") or "percent",
            "discount_value": it.get("discount_value") or 0,
            "line_total": it.get("line_total"),
            "image_url": it.get("image_url"),
        })
    return {
        "draft_id": draft.get("draft_id"),
        "status": draft.get("status"),
        "branch_code": draft.get("branch_code"),
        "branch_label": draft.get("branch_label"),
        "customer": {
            "customer_id": cust.get("customer_id") or draft.get("customer_id"),
            "name": cust.get("name") or cust.get("company_name") or "",
            "company_name": cust.get("company_name") or cust.get("name") or "",
            "project_name": cust.get("project_name") or "",
            "contact_name": cust.get("contact_name") or "",
            "phone": cust.get("phone") or "",
            "email": cust.get("email") or "",
            "address": cust.get("address") or "",
            "tax_id": cust.get("tax_id") or "",
        },
        "items": items,
        "discount_type": draft.get("discount_type") or "amount",
        "discount_value": draft.get("discount_value") or 0,
        "vat_mode": draft.get("vat_mode") or "exclude",
        "payment_terms": draft.get("payment_terms") or "",
        "notes": draft.get("notes") or "",
        "subtotal": draft.get("subtotal"),
        "discount_amount": draft.get("discount_amount"),
        "vat_amount": draft.get("vat_amount"),
        "grand_total": draft.get("grand_total"),
        "quote_id": draft.get("quote_id"),
        "quote_no": draft.get("quote_no"),
    }


def _draft_owner_ok(draft: dict[str, Any], user: dict[str, Any]) -> None:
    if int(draft.get("user_id") or 0) != int(user["id"]) and user.get("role") != "admin":
        raise SecretaryError("⛔ ไม่มีสิทธิ์แก้ไขร่างนี้", 403)


async def update_quote_draft(draft_id: str, fields: dict[str, Any], user: dict[str, Any],
                             line_user_id: str | None) -> dict[str, Any]:
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    if not permissions.can(user, "quote.use"):
        raise SecretaryError("⛔ บัญชีของคุณไม่มีสิทธิ์สร้างใบเสนอราคา", 403)
    draft = await get_quote_draft(draft_id)
    if not draft:
        raise SecretaryError("ไม่พบร่างใบเสนอราคานี้ครับ", 404)
    _draft_owner_ok(draft, user)
    if draft.get("status") != "pending":
        raise SecretaryError("ร่างนี้ยืนยันหรือยกเลิกไปแล้ว แก้ไขไม่ได้ครับ")
    bcode = branches.normalize_branch_code(draft.get("branch_code"))
    if not branches.can_branch(user, bcode, "edit"):
        raise SecretaryError("⛔ คุณไม่มีสิทธิ์แก้ไขใบเสนอราคาในสาขานี้", 403)

    products = {int(p["id"]): p for p in await _load_active_products()}
    raw_items = fields.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise SecretaryError("กรุณาคงรายการสินค้าอย่างน้อย 1 รายการ")
    built = []
    for raw in raw_items[:50]:
        if not isinstance(raw, dict):
            continue
        try:
            pid = int(raw.get("product_id"))
        except (TypeError, ValueError):
            raise SecretaryError("รายการสินค้าไม่ถูกต้อง") from None
        prod = products.get(pid)
        if not prod:
            raise SecretaryError("ไม่พบสินค้าบางรายการ หรือสินค้าถูกปิดใช้งาน")
        try:
            qty = float(raw.get("qty") or 0)
        except (TypeError, ValueError):
            raise SecretaryError("จำนวนไม่ถูกต้อง") from None
        if qty <= 0:
            raise SecretaryError("จำนวนต้องมากกว่า 0")
        dtype = str(raw.get("discount_type") or "percent")
        if dtype not in ("percent", "amount"):
            dtype = "percent"
        try:
            dval = float(raw.get("discount_value") or 0)
        except (TypeError, ValueError):
            dval = 0.0
        price = prod.get("sale_price")
        if raw.get("unit_price") not in (None, ""):
            try:
                price = float(raw.get("unit_price"))
            except (TypeError, ValueError):
                price = prod.get("sale_price")
        built.append({
            "product_id": pid,
            "sku": prod.get("sku"),
            "name": prod.get("name"),
            "brand": prod.get("brand"),
            "unit": prod.get("unit") or "ชิ้น",
            "qty": qty,
            "unit_price": _money(price),
            "discount_type": dtype,
            "discount_value": max(0.0, dval),
            "image_url": prod.get("image_url"),
        })
    cleaned = quotes.clean_items(built)
    dtype = str(fields.get("discount_type") or draft.get("discount_type") or "percent")
    if dtype not in ("percent", "amount"):
        dtype = "percent"
    try:
        dval = float(fields.get("discount_value") if fields.get("discount_value") is not None else draft.get("discount_value") or 0)
    except (TypeError, ValueError):
        dval = 0.0
    vat = str(fields.get("vat_mode") or draft.get("vat_mode") or "exclude")
    if vat not in ("exclude", "include", "none"):
        raise SecretaryError("รูปแบบ VAT ไม่ถูกต้อง")
    totals = quotes.compute_totals(cleaned, dtype, dval, vat)

    cust_in = fields.get("customer") if isinstance(fields.get("customer"), dict) else {}
    customer = dict(draft.get("customer") or {})
    for key in ("company_name", "project_name", "contact_name", "phone", "email", "address", "tax_id", "customer_id"):
        if key in cust_in:
            customer[key] = _clean_text(cust_in.get(key) or "", 300) or None
    if cust_in.get("company_name") or cust_in.get("name"):
        customer["name"] = _clean_text(cust_in.get("company_name") or cust_in.get("name") or "", 200)
        customer["company_name"] = customer["name"]
    if not customer.get("customer_id"):
        customer.pop("customer_id", None)

    updated = dict(draft)
    updated.update({
        "customer": customer,
        "items": cleaned,
        "discount_type": dtype,
        "discount_value": dval,
        "vat_mode": vat,
        "notes": _clean_text(fields.get("notes") if "notes" in fields else draft.get("notes") or "", 500),
        "payment_terms": _clean_text(fields.get("payment_terms") if "payment_terms" in fields else draft.get("payment_terms") or "", 500),
        "subtotal": totals["subtotal"],
        "discount_amount": totals["overall_discount_amount"],
        "vat_amount": totals["vat_amount"],
        "grand_total": totals["grand_total"],
        "updated_at": _now_iso(),
        "ambiguous": [],
    })
    await _save_quote_draft(updated, user, line_user_id)
    return updated


async def cancel_quote_draft(draft_id: str, user: dict[str, Any], line_user_id: str | None) -> dict[str, Any]:
    draft = await get_quote_draft(draft_id)
    if not draft:
        raise SecretaryError("ไม่พบร่างใบเสนอราคานี้ครับ", 404)
    if int(draft.get("user_id") or 0) != int(user["id"]) and user.get("role") != "admin":
        raise SecretaryError("⛔ คุณไม่สามารถยกเลิกร่างใบเสนอราคาของผู้อื่นได้", 403)
    updated = dict(draft)
    updated["status"] = "cancelled"
    updated["cancelled_at"] = _now_iso()
    await _save_quote_draft(updated, user, line_user_id)
    return updated


async def swap_draft_product(
    draft_id: str,
    old_query: str,
    product_id: int,
    user: dict[str, Any],
    line_user_id: str | None,
) -> dict[str, Any]:
    """Replace an ambiguous item in a pending draft with the user's chosen product_id."""
    draft = await get_quote_draft(draft_id)
    if not draft or draft.get("status") != "pending":
        raise SecretaryError("ไม่พบร่างใบเสนอราคาที่รออยู่ครับ", 404)
    if int(draft.get("user_id") or 0) != int(user["id"]) and user.get("role") != "admin":
        raise SecretaryError("⛔ ไม่มีสิทธิ์แก้ไขร่างนี้", 403)
    products = await _load_active_products()
    chosen = next((p for p in products if int(p["id"]) == int(product_id)), None)
    if not chosen:
        raise SecretaryError("ไม่พบสินค้าที่เลือกครับ", 404)

    items = [dict(it) for it in (draft.get("items") or [])]
    # Replace first item matching ambiguous query or index 0
    replaced = False
    amb = list(draft.get("ambiguous") or [])
    new_amb = []
    for a in amb:
        if str(a.get("query") or "") == old_query and not replaced:
            cand_ids = {int(c["id"]) for c in (a.get("candidates") or [])}
            for idx, it in enumerate(items):
                if int(it.get("product_id") or 0) in cand_ids:
                    items[idx]["product_id"] = int(chosen["id"])
                    items[idx]["sku"] = chosen.get("sku")
                    items[idx]["name"] = chosen.get("name")
                    items[idx]["brand"] = chosen.get("brand")
                    items[idx]["unit"] = chosen.get("unit") or "ชิ้น"
                    items[idx]["unit_price"] = _money(chosen.get("sale_price"))
                    items[idx]["image_url"] = chosen.get("image_url")
                    replaced = True
                    break
        else:
            new_amb.append(a)
    if not replaced and items:
        items[0]["product_id"] = int(chosen["id"])
        items[0]["sku"] = chosen.get("sku")
        items[0]["name"] = chosen.get("name")
        items[0]["unit_price"] = _money(chosen.get("sale_price"))
        items[0]["image_url"] = chosen.get("image_url")

    cleaned = quotes.clean_items(items)
    totals = quotes.compute_totals(cleaned, draft.get("discount_type") or "amount", draft.get("discount_value") or 0, draft.get("vat_mode") or "exclude")
    updated = dict(draft)
    updated["items"] = cleaned
    updated["ambiguous"] = new_amb
    updated.update({
        "subtotal": totals["subtotal"],
        "discount_amount": totals["overall_discount_amount"],
        "vat_amount": totals["vat_amount"],
        "grand_total": totals["grand_total"],
    })
    await _save_quote_draft(updated, user, line_user_id)
    return updated


# ==================================================================
# 2. RECEIPTS (เก็บบิล) - REUSE GEMINI OCR & EXPENSES
# ==================================================================
async def set_pending_receipt(user_id: int, line_user_id: str) -> None:
    payload = {"active": True, "user_id": int(user_id), "line_user_id": line_user_id, "at": _now_iso()}
    await db.log_chat(json.dumps(payload, ensure_ascii=False), int(user_id), line_user_id, None, RECEIPT_PENDING_EVENT)


async def clear_pending_receipt(user_id: int, line_user_id: str) -> None:
    payload = {"active": False, "user_id": int(user_id), "line_user_id": line_user_id, "at": _now_iso()}
    await db.log_chat(json.dumps(payload, ensure_ascii=False), int(user_id), line_user_id, None, RECEIPT_PENDING_EVENT)


async def get_pending_receipt(user_id: int, line_user_id: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT raw_query FROM chatbot_logs WHERE response_type = %s AND user_id = %s AND line_user_id = %s ORDER BY id DESC LIMIT 1",
        (RECEIPT_PENDING_EVENT, int(user_id), str(line_user_id)),
    )
    if not row:
        return None
    try:
        d = json.loads(row.get("raw_query") or "{}")
    except Exception:
        return None
    if not isinstance(d, dict) or not d.get("active"):
        return None
    try:
        at = datetime.fromisoformat(str(d.get("at") or ""))
        if at.tzinfo is None:
            at = at.replace(tzinfo=BKK_TZ)
        if _now_bkk() - at > timedelta(minutes=15):
            return None
    except Exception:
        pass
    return d


RECEIPT_MIGRATION_EVENT = "sec_receipt_migration"


def _receipt_category_key(value: Any) -> str:
    c = str(value or "").strip()
    if c.lower() in db.EXPENSE_CATEGORIES:
        return c.lower()
    for k, th in db.EXPENSE_CATEGORY_TH.items():
        if c == th:
            return k
    return "other"


def _safe_receipt_date(value: Any) -> str:
    s = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return _now_bkk().date().isoformat()


def _claim_to_receipt(c: dict[str, Any]) -> dict[str, Any]:
    d = str(c.get("expense_date") or "")[:10]
    cat = str(c.get("category") or "other")
    return {
        "receipt_id": c.get("legacy_receipt_id") or c.get("claim_id"),
        "claim_id": c.get("claim_id"),
        "user_id": c.get("user_id"),
        "username": c.get("username"),
        "branch_code": c.get("branch_code"),
        "vendor": c.get("merchant") or "ร้านค้า",
        "category": db.EXPENSE_CATEGORY_TH.get(cat, cat),
        "category_key": cat,
        "amount": _money(c.get("total")),
        "doc_date": d,
        "month": d[:7],
        "summary": c.get("description") or c.get("note") or "",
        "image_url": c.get("image_url"),
        "status": c.get("status"),
        "status_th": db.EXPENSE_STATUS_TH.get(str(c.get("status") or ""), c.get("status")),
        "created_at": c.get("created_at"),
    }


async def migrate_legacy_receipts() -> int:
    """One-time, idempotent move of old เก็บบิล records (sec_receipt) into draft expense claims."""
    done = await db.fetch_one(
        "SELECT id FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 1", (RECEIPT_MIGRATION_EVENT,)
    )
    if done:
        return 0
    rows = await db._rows_of_type(RECEIPT_EVENT)
    migrated = {str(c.get("legacy_receipt_id")) for c in (await db._expense_latest()).values() if c.get("legacy_receipt_id")}
    count = 0
    users: dict[int, dict[str, Any] | None] = {}
    for r in rows:
        if not isinstance(r, dict) or not r.get("receipt_id"):
            continue
        rid = str(r["receipt_id"])
        if rid in migrated:
            continue
        try:
            uid = int(r.get("user_id"))
        except (TypeError, ValueError):
            continue
        if uid not in users:
            users[uid] = await db.get_user_by_id(uid)
        owner = users[uid] or {"id": uid, "username": r.get("username") or "", "role": "staff", "is_active": True}
        actor = dict(owner)
        actor["is_active"] = True
        try:
            await db.create_expense_claim({
                "as_draft": True,
                "total": _money(r.get("amount")),
                "expense_date": _safe_receipt_date(r.get("doc_date")),
                "category": _receipt_category_key(r.get("category")),
                "merchant": r.get("vendor"),
                "description": r.get("summary"),
                "image_url": r.get("image_url"),
                "branch_code": r.get("branch_code"),
                "legacy_receipt_id": rid,
                "source": "legacy_receipt",
                "note": f"ย้ายจากเก็บบิลเดิม {rid}",
            }, actor)
            migrated.add(rid)
            count += 1
        except Exception:
            log.warning("legacy receipt %s migration failed", rid, exc_info=True)
            return count
    await db.log_chat(json.dumps({"done": True, "migrated": count, "at": _now_iso()}, ensure_ascii=False),
                      None, None, None, RECEIPT_MIGRATION_EVENT)
    return count


async def process_receipt_image(
    data: bytes,
    user: dict[str, Any],
    line_user_id: str | None,
    settings: Any,
) -> dict[str, Any]:
    """OCR a receipt photo and save it as a DRAFT expense claim for this user (branch = user's default)."""
    await branches.ensure_loaded()
    detected = storage.detect_image_type(data)
    if not detected:
        raise SecretaryError("ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
    mime, _ext = detected

    rec_id = "RC" + secrets.token_hex(3).upper()
    image_url = None
    if getattr(settings, "storage_upload_enabled", False):
        try:
            image_url, _path = await storage.upload_ocr_image(settings, rec_id, data)
        except Exception:
            log.warning("receipt image upload failed, continuing with OCR")

    extracted: dict[str, Any] = {}
    try:
        ocr_res = await ocr.analyze_image(settings, data, mime, doc_type_hint="receipt")
        if isinstance(ocr_res, dict):
            extracted = ocr_res.get("extracted") or ocr_res
    except Exception:
        log.warning("receipt OCR failed, recording minimal receipt", exc_info=True)

    category = _receipt_category_key(ocr.classify_expense_category(extracted) if extracted else "other")
    summary = ocr.summarize_expense_items(extracted) if extracted else ""
    vendor = _clean_text(
        extracted.get("party_name") or extracted.get("vendor_name") or extracted.get("merchant")
        or extracted.get("counterparty") or "ร้านค้า", 140)
    total = _money(extracted.get("total") or extracted.get("grand_total") or extracted.get("total_amount")
                   or extracted.get("amount") or 0)
    doc_date = _safe_receipt_date(extracted.get("doc_date"))
    bcode = branches.default_branch_for_user(user) or branches.DEFAULT_BRANCH_CODE

    try:
        await migrate_legacy_receipts()
    except Exception:
        log.warning("legacy receipt migration skipped", exc_info=True)
    claim = await db.create_expense_claim({
        "as_draft": True,
        "total": total,
        "expense_date": doc_date,
        "category": category,
        "merchant": vendor,
        "description": _clean_text(summary, 240),
        "ref_no": extracted.get("ref_no"),
        "subtotal": extracted.get("subtotal") if _money(extracted.get("subtotal")) > 0 else None,
        "vat": extracted.get("vat") if _money(extracted.get("vat")) > 0 else None,
        "image_url": image_url,
        "branch_code": bcode,
        "source": "secretary_receipt",
    }, user, line_user_id=line_user_id)
    if line_user_id:
        await clear_pending_receipt(int(user["id"]), line_user_id)
    rec = _claim_to_receipt(claim)
    rec["receipt_id"] = rec_id
    rec["claim"] = claim
    return rec


async def list_receipts(user: dict[str, Any], *, month: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    """Receipts = expense claims (own claims; admin sees everyone), plus legacy records not yet migrated."""
    try:
        await migrate_legacy_receipts()
    except Exception:
        log.warning("legacy receipt migration skipped", exc_info=True)
    is_admin = user.get("role") == "admin"
    uid = int(user["id"])
    claims = list((await db._expense_latest()).values())
    out: list[dict[str, Any]] = []
    migrated: set[str] = set()
    for c in claims:
        if c.get("legacy_receipt_id"):
            migrated.add(str(c["legacy_receipt_id"]))
        if c.get("status") == "cancelled":
            continue
        if not is_admin and int(c.get("user_id") or 0) != uid:
            continue
        rec = _claim_to_receipt(c)
        if month and rec["month"] != month:
            continue
        out.append(rec)
    for d in await db._rows_of_type(RECEIPT_EVENT):
        if not isinstance(d, dict) or not d.get("receipt_id") or str(d["receipt_id"]) in migrated:
            continue
        if not is_admin and int(d.get("user_id") or 0) != uid:
            continue
        if month and str(d.get("month") or "") != month:
            continue
        legacy = dict(d)
        legacy["status"] = "legacy"
        legacy["status_th"] = "บิลเดิม"
        legacy["category"] = db.EXPENSE_CATEGORY_TH.get(_receipt_category_key(d.get("category")), d.get("category"))
        out.append(legacy)
    out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return out[:limit]


async def get_receipts_summary(user: dict[str, Any], *, month: str | None = None) -> dict[str, Any]:
    target_month = month or _now_bkk().strftime("%Y-%m")
    recs = await list_receipts(user, month=target_month, limit=500)
    by_cat: dict[str, dict[str, Any]] = {}
    total = 0.0
    for r in recs:
        cat = str(r.get("category") or "ค่าใช้จ่ายอื่น ๆ")
        amt = _money(r.get("amount"))
        total += amt
        b = by_cat.setdefault(cat, {"category": cat, "count": 0, "total": 0.0})
        b["count"] += 1
        b["total"] = round(b["total"] + amt, 2)
    cats = sorted(by_cat.values(), key=lambda x: -x["total"])
    return {"month": target_month, "count": len(recs), "total": round(total, 2), "by_category": cats, "recent": recs[:8]}


# ==================================================================
# 3. REMINDERS (ตั้งเตือน) - NATURAL THAI PARSING + CRON DELIVERY
# ==================================================================
def parse_thai_reminder_local(text: str, now_bkk: datetime | None = None) -> dict[str, Any] | None:
    """Deterministic Thai reminder parser for common patterns."""
    now = now_bkk or _now_bkk()
    raw = str(text or "").strip()
    body = re.sub(r"^(?:ตั้งเตือน|เตือนฉัน|เตือนด้วย|ช่วยเตือน|remind\s*me|remind)\s*", "", raw, flags=re.I).strip()
    if not body:
        return None

    # 1. Relative: อีก N นาที / ชั่วโมง
    m_rel = re.search(r"อีก\s*(\d+)\s*(นาที|ชั่วโมง|ชม\.?|วัน)", body)
    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2)
        if unit == "นาที":
            due = now + timedelta(minutes=val)
        elif unit.startswith("ช"):
            due = now + timedelta(hours=val)
        else:
            due = now + timedelta(days=val)
        task = (body[:m_rel.start()] + " " + body[m_rel.end():]).strip(" -:")
        return {"due_at": due.replace(second=0, microsecond=0), "text": task or body}

    # Determine date offset
    target_date = now.date()
    span_removed = body

    if "มะรืนนี้" in span_removed or "มะรืน" in span_removed:
        target_date = now.date() + timedelta(days=2)
        span_removed = re.sub(r"มะรืนนี้|มะรืน", "", span_removed).strip()
    elif "พรุ่งนี้" in span_removed:
        target_date = now.date() + timedelta(days=1)
        span_removed = span_removed.replace("พรุ่งนี้", "").strip()
    elif "วันนี้" in span_removed:
        target_date = now.date()
        span_removed = span_removed.replace("วันนี้", "").strip()
    else:
        # Check DD/MM/YYYY or DD/MM
        m_dmy = re.search(r"(?:วันที่\s*)?(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", span_removed)
        if m_dmy:
            dd, mm = int(m_dmy.group(1)), int(m_dmy.group(2))
            yy = int(m_dmy.group(3)) if m_dmy.group(3) else now.year
            if yy > 2400:
                yy -= 543
            elif yy < 100:
                yy += 2000
            try:
                target_date = date(yy, mm, dd)
                span_removed = (span_removed[:m_dmy.start()] + " " + span_removed[m_dmy.end():]).strip()
            except ValueError:
                pass
        else:
            # Check วันที่ D <Thai month>
            m_th = re.search(r"(?:วันที่\s*)?(\d{1,2})\s*(" + "|".join(re.escape(k) for k in THAI_MONTHS) + r")(?:\s*(\d{4})(?!\s*[:\.]))?", span_removed)
            if m_th:
                dd = int(m_th.group(1))
                mm = THAI_MONTHS[m_th.group(2)]
                yy = int(m_th.group(3)) if m_th.group(3) else now.year
                if yy > 2400:
                    yy -= 543
                elif yy < 100:
                    yy += 2000
                try:
                    target_date = date(yy, mm, dd)
                    if not m_th.group(3) and target_date < now.date():
                        target_date = date(yy + 1, mm, dd)
                    span_removed = (span_removed[:m_th.start()] + " " + span_removed[m_th.end():]).strip()
                except ValueError:
                    pass

    # Determine time
    hh, mi = 9, 0
    found_time = False
    # HH:MM or HH.MM น.
    m_hm = re.search(r"(?:เวลา\s*|ตอน\s*)?(\d{1,2})[:\.](\d{2})\s*(?:น\.?)?", span_removed)
    if m_hm:
        hh, mi = int(m_hm.group(1)), int(m_hm.group(2))
        found_time = True
        span_removed = (span_removed[:m_hm.start()] + " " + span_removed[m_hm.end():]).strip()
    else:
        # บ่าย X โมง
        m_pm = re.search(r"(?:ตอน\s*)?บ่าย\s*(\d{1,2})?\s*(?:โมง)?(?:ครึ่ง)?", span_removed)
        if m_pm:
            raw_h = int(m_pm.group(1)) if m_pm.group(1) else 1
            hh = raw_h + 12 if raw_h < 12 else raw_h
            mi = 30 if "ครึ่ง" in m_pm.group(0) else 0
            found_time = True
            span_removed = (span_removed[:m_pm.start()] + " " + span_removed[m_pm.end():]).strip()
        else:
            # X โมง (เช้า/เย็น) / X ทุ่ม / เที่ยง
            m_m = re.search(r"(?:ตอน\s*)?(\d{1,2})\s*โมง(?:\s*(เช้า|เย็น))?(?:ครึ่ง)?", span_removed)
            if m_m:
                hh = int(m_m.group(1))
                period = m_m.group(2) or ""
                if period == "เย็น" and hh < 12:
                    hh += 12
                mi = 30 if "ครึ่ง" in m_m.group(0) else 0
                found_time = True
                span_removed = (span_removed[:m_m.start()] + " " + span_removed[m_m.end():]).strip()
            else:
                m_thum = re.search(r"(?:ตอน\s*)?(\d{1,2})\s*ทุ่ม(?:ครึ่ง)?", span_removed)
                if m_thum:
                    hh = min(23, int(m_thum.group(1)) + 18)
                    mi = 30 if "ครึ่ง" in m_thum.group(0) else 0
                    found_time = True
                    span_removed = (span_removed[:m_thum.start()] + " " + span_removed[m_thum.end():]).strip()
                elif "เที่ยง" in span_removed:
                    hh, mi = 12, 0
                    found_time = True
                    span_removed = span_removed.replace("เที่ยง", "").strip()

    if not found_time and target_date == now.date():
        # No time & no future date found -> default 1 hour from now if text exists
        return None

    hh = max(0, min(23, hh))
    mi = max(0, min(59, mi))
    due = datetime(target_date.year, target_date.month, target_date.day, hh, mi, 0, tzinfo=BKK_TZ)
    task = re.sub(r"\s+", " ", span_removed).strip(" -:")
    return {"due_at": due, "text": task or body}


async def parse_thai_reminder(text: str, settings: Any = None, now_bkk: datetime | None = None) -> dict[str, Any]:
    now = now_bkk or _now_bkk()
    local = parse_thai_reminder_local(text, now)
    if local:
        return local
    # Fallback to Gemini if available
    if settings is not None:
        prompt = (
            f"วันเวลาปัจจุบัน (UTC+7): {now.isoformat(timespec='minutes')}\n"
            f"ข้อความตั้งเตือน: {text}\n"
            'ตอบเป็น JSON เท่านั้น: {"due_at": "YYYY-MM-DDTHH:MM:00+07:00", "text": "เรื่องที่ต้องเตือน"}'
        )
        res = _parse_json_blob(await call_gemini_text(prompt, settings, json_mode=True))
        if res and res.get("due_at"):
            try:
                dt = datetime.fromisoformat(str(res["due_at"]))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=BKK_TZ)
                return {"due_at": dt, "text": _clean_text(res.get("text") or text, 240)}
            except Exception:
                pass
    raise SecretaryError(
        "ยังไม่เข้าใจเวลาที่ต้องการเตือนครับ ลองพิมพ์เช่น:\n"
        "• ตั้งเตือน พรุ่งนี้ 9 โมง โทรหาลูกค้าบ้านสวน\n"
        "• ตั้งเตือน อีก 30 นาที ส่งใบเสนอราคา\n"
        "• ตั้งเตือน วันที่ 5 ม.ค. 14:30 ประชุมทีม"
    )


async def _load_all_reminders(conn: Any = None) -> dict[str, dict[str, Any]]:
    rows = await db._rows_of_type(REMINDER_EVENT, conn)
    return {str(d["reminder_id"]).upper(): d for d in rows if isinstance(d, dict) and d.get("reminder_id")}


async def create_reminder(
    text: str,
    user: dict[str, Any],
    line_user_id: str | None,
    settings: Any = None,
    *,
    due_at_override: datetime | None = None,
    task_override: str | None = None,
) -> dict[str, Any]:
    if due_at_override is not None:
        due_dt = due_at_override
        task = _clean_text(task_override or text, 240)
    else:
        parsed = await parse_thai_reminder(text, settings=settings)
        due_dt = parsed["due_at"]
        task = _clean_text(parsed["text"], 240)

    rem_id = "RM" + secrets.token_hex(3).upper()
    rec = {
        "reminder_id": rem_id,
        "user_id": int(user["id"]),
        "username": user.get("username"),
        "line_user_id": line_user_id or user.get("line_user_id"),
        "text": task,
        "due_at": due_dt.isoformat(timespec="seconds"),
        "status": "pending",
        "created_at": _now_iso(),
    }
    await db.log_chat(json.dumps(rec, ensure_ascii=False), int(user["id"]), rec["line_user_id"], None, REMINDER_EVENT)
    return rec


async def list_reminders(user: dict[str, Any], *, status: str | None = "pending", limit: int = 50) -> list[dict[str, Any]]:
    latest = await _load_all_reminders()
    uid = int(user["id"])
    is_admin = user.get("role") == "admin"
    out = []
    for d in latest.values():
        if not is_admin and int(d.get("user_id") or 0) != uid:
            continue
        if status and d.get("status") != status:
            continue
        out.append(d)
    out.sort(key=lambda x: str(x.get("due_at") or ""))
    return out[:limit]


async def cancel_reminder(reminder_id: str, user: dict[str, Any]) -> dict[str, Any]:
    latest = await _load_all_reminders()
    cur = latest.get(str(reminder_id or "").strip().upper())
    if not cur:
        raise SecretaryError("ไม่พบรายการเตือนนี้ครับ", 404)
    if int(cur.get("user_id") or 0) != int(user["id"]) and user.get("role") != "admin":
        raise SecretaryError("⛔ ไม่มีสิทธิ์ลบรายการเตือนของผู้อื่น", 403)
    updated = dict(cur)
    updated["status"] = "cancelled"
    updated["cancelled_at"] = _now_iso()
    await db.log_chat(json.dumps(updated, ensure_ascii=False), int(user["id"]), user.get("line_user_id"), None, REMINDER_EVENT)
    return updated


async def run_due_reminders(line_client: Any, *, trigger: str = "cron", now_bkk: datetime | None = None) -> dict[str, Any]:
    """Idempotently deliver due reminders via LINE push (guarded by pg_advisory_xact_lock)."""
    now = now_bkk or _now_bkk()
    sent_count = 0
    skipped = 0
    errors = 0
    due_list: list[dict[str, Any]] = []

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('sec_reminders_cron'))")
            latest = await _load_all_reminders(conn)
            cur_sent = await conn.execute(
                "SELECT raw_query FROM chatbot_logs WHERE response_type = %s",
                (REMINDER_SENT_EVENT,),
            )
            sent_rows = await cur_sent.fetchall()
            already_sent = {str(r["raw_query"] or "").strip().upper() for r in sent_rows}

            for rid, d in latest.items():
                if d.get("status") != "pending" or rid in already_sent:
                    continue
                try:
                    due_dt = datetime.fromisoformat(str(d.get("due_at") or ""))
                    if due_dt.tzinfo is None:
                        due_dt = due_dt.replace(tzinfo=BKK_TZ)
                except Exception:
                    continue
                if due_dt <= now:
                    due_list.append(d)
                    # Mark sent inside lock so concurrent cron runs never double-send
                    await conn.execute(
                        "INSERT INTO chatbot_logs (raw_query, user_id, line_user_id, response_type) VALUES (%s, %s, %s, %s)",
                        (rid, d.get("user_id"), d.get("line_user_id"), REMINDER_SENT_EVENT),
                    )
                    upd = dict(d)
                    upd["status"] = "sent"
                    upd["sent_at"] = now.isoformat(timespec="seconds")
                    await conn.execute(
                        "INSERT INTO chatbot_logs (raw_query, user_id, line_user_id, response_type) VALUES (%s, %s, %s, %s)",
                        (json.dumps(upd, ensure_ascii=False), d.get("user_id"), d.get("line_user_id"), REMINDER_EVENT),
                    )

    for d in due_list:
        lid = d.get("line_user_id")
        if not lid or line_client is None:
            skipped += 1
            continue
        msg_txt = f"⏰ แจ้งเตือนจากเลขาส่วนตัว\n📌 {d.get('text')}\n🕒 กำหนดเวลา: {str(d.get('due_at') or '')[:16].replace('T', ' ')} น."
        try:
            ok = await line_client.push_message(str(lid), [{"type": "text", "text": msg_txt}])
            if ok:
                sent_count += 1
            else:
                errors += 1
        except Exception:
            errors += 1
            log.warning("reminder LINE push failed for %s", d.get("reminder_id"))

    return {"ok": True, "trigger": trigger, "due": len(due_list), "sent": sent_count, "skipped": skipped, "errors": errors}


# ==================================================================
# 4. PERSONAL NOTES / MEMORY (ให้จำ)
# ==================================================================
async def _load_all_notes() -> dict[str, dict[str, Any]]:
    rows = await db._rows_of_type(NOTE_EVENT)
    return {str(d["note_id"]).upper(): d for d in rows if isinstance(d, dict) and d.get("note_id")}


async def add_note(user: dict[str, Any], text: str, line_user_id: str | None = None) -> dict[str, Any]:
    clean = _clean_text(text, 400)
    if not clean:
        raise SecretaryError("กรุณาระบุข้อความที่ต้องการให้จำ เช่น: จำไว้ว่า ร้านบ้านสวนชอบสีเขียว")
    nid = "NT" + secrets.token_hex(3).upper()
    rec = {
        "note_id": nid,
        "user_id": int(user["id"]),
        "username": user.get("username"),
        "text": clean,
        "deleted": False,
        "created_at": _now_iso(),
    }
    await db.log_chat(json.dumps(rec, ensure_ascii=False), int(user["id"]), line_user_id, None, NOTE_EVENT)
    return rec


async def list_notes(user: dict[str, Any], *, limit: int = 50) -> list[dict[str, Any]]:
    latest = await _load_all_notes()
    uid = int(user["id"])
    out = [d for d in latest.values() if not d.get("deleted") and int(d.get("user_id") or 0) == uid]
    out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return out[:limit]


async def delete_note(user: dict[str, Any], note_id: str) -> dict[str, Any]:
    latest = await _load_all_notes()
    cur = latest.get(str(note_id or "").strip().upper())
    if not cur or cur.get("deleted"):
        raise SecretaryError("ไม่พบบันทึกความจำนี้ครับ", 404)
    if int(cur.get("user_id") or 0) != int(user["id"]) and user.get("role") != "admin":
        raise SecretaryError("⛔ ไม่มีสิทธิ์ลบบันทึกของผู้อื่น", 403)
    upd = dict(cur)
    upd["deleted"] = True
    upd["deleted_at"] = _now_iso()
    await db.log_chat(json.dumps(upd, ensure_ascii=False), int(user["id"]), user.get("line_user_id"), None, NOTE_EVENT)
    return upd


async def get_notes_for_ai(user_id: int, *, limit: int = 20) -> list[str]:
    """Return active personal notes for injection into AI assistant context."""
    try:
        latest = await _load_all_notes()
        notes = [d for d in latest.values() if not d.get("deleted") and int(d.get("user_id") or 0) == int(user_id)]
        notes.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return [str(n["text"]) for n in notes[:limit] if n.get("text")]
    except Exception:
        return []


# ==================================================================
# 5. LINE WORK GROUPS (กลุ่มงาน)
# ==================================================================
async def _load_group_configs() -> dict[str, dict[str, Any]]:
    rows = await db._rows_of_type(GROUP_CFG_EVENT)
    return {str(d["group_id"]): d for d in rows if isinstance(d, dict) and d.get("group_id")}


async def is_group_enabled(group_id: str) -> bool:
    if not group_id:
        return False
    cfgs = await _load_group_configs()
    c = cfgs.get(str(group_id))
    return bool(c and c.get("enabled"))


async def set_group_enabled(
    group_id: str,
    enabled: bool,
    actor: dict[str, Any],
    *,
    group_name: str | None = None,
) -> dict[str, Any]:
    if actor.get("role") != "admin":
        raise SecretaryError("⛔ เปิด/ปิดการเก็บข้อความกลุ่มงานได้เฉพาะแอดมิน (admin) เท่านั้น", 403)
    gid = str(group_id or "").strip()
    if not gid:
        raise SecretaryError("ไม่พบรหัสกลุ่ม LINE")
    cfgs = await _load_group_configs()
    prev = cfgs.get(gid) or {}
    rec = {
        "group_id": gid,
        "group_name": _clean_text(group_name or prev.get("group_name") or f"กลุ่ม {gid[:8]}", 120),
        "enabled": bool(enabled),
        "updated_by": actor.get("username"),
        "updated_at": _now_iso(),
    }
    await db.log_chat(json.dumps(rec, ensure_ascii=False), int(actor["id"]), actor.get("line_user_id"), None, GROUP_CFG_EVENT)
    return rec


async def list_groups() -> list[dict[str, Any]]:
    cfgs = await _load_group_configs()
    out = list(cfgs.values())
    out.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    return out


_GROUP_PROFILE_CACHE: dict[tuple[str, str], tuple[float, str | None]] = {}
_PROFILE_TTL = 6 * 3600
_PROFILE_FAIL_TTL = 300


def _short_line_user(line_user_id: str | None) -> str:
    return str(line_user_id)[:10] if line_user_id else "สมาชิก"


def _unknown_group_sender(name: Any, line_user_id: str | None) -> bool:
    value = str(name or "").strip()
    if not value or value == "สมาชิก":
        return True
    if line_user_id:
        uid = str(line_user_id)
        return value in (uid, uid[:8], uid[:10]) and bool(
            re.fullmatch(r"U[0-9A-Za-z_-]{10,}", uid)
        )
    return False


async def group_member_display_name(
    group_id: str,
    line_user_id: str | None,
    *,
    line: Any = None,
    settings: Any = None,
) -> str | None:
    """Resolve a LINE group member's display name, caching successes and failures."""
    if not group_id or not line_user_id:
        return None
    key = (str(group_id), str(line_user_id))
    now = time.monotonic()
    cached = _GROUP_PROFILE_CACHE.get(key)
    if cached and cached[0] > now:
        return cached[1]

    getter = getattr(line, "get_group_member_profile", None) if line is not None else None
    token = str(getattr(settings, "line_channel_access_token", "") or "") if settings is not None else ""
    if not callable(getter) and (line is not None or not token):
        return None

    name = None
    try:
        if callable(getter):
            raw = await getter(str(group_id), str(line_user_id))
        else:
            from urllib.parse import quote

            url = (
                "https://api.line.me/v2/bot/group/"
                f"{quote(str(group_id), safe='')}/member/{quote(str(line_user_id), safe='')}"
            )
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
                raw = resp.json().get("displayName") if resp.status_code == 200 else None
        if isinstance(raw, str) and raw.strip():
            name = _clean_text(raw, 80)
    except Exception as exc:
        log.info("LINE group member profile unavailable: %s", type(exc).__name__)

    if len(_GROUP_PROFILE_CACHE) >= 2000:
        for k in list(_GROUP_PROFILE_CACHE):
            if _GROUP_PROFILE_CACHE[k][0] <= now:
                _GROUP_PROFILE_CACHE.pop(k, None)
        if len(_GROUP_PROFILE_CACHE) >= 2000:
            _GROUP_PROFILE_CACHE.pop(next(iter(_GROUP_PROFILE_CACHE)), None)
    _GROUP_PROFILE_CACHE[key] = (
        time.monotonic() + (_PROFILE_TTL if name else _PROFILE_FAIL_TTL),
        name,
    )
    return name


_LINK_DATE = r"(?:\d{1,2}/\d{1,2}/\d{4})"
_LINK_RANGE_RE = re.compile(rf"({_LINK_DATE})\s*[-–—]\s*({_LINK_DATE})")
_LINK_DATE_RE = re.compile(rf"^({_LINK_DATE})(?:-({_LINK_DATE}))?$")
_LINK_RELATIVE_DATES = ("วันนี้", "เมื่อวานนี้", "เมื่อวาน", "สัปดาห์นี้", "เดือนนี้")


def _parse_link_date(value: str) -> date:
    day, month, year = (int(p) for p in value.split("/"))
    if year >= 2400:
        year -= 543
    try:
        return date(year, month, day)
    except ValueError:
        raise SecretaryError(f"วันที่ {value} ไม่ถูกต้องครับ กรุณาใช้รูปแบบ วัน/เดือน/ปี เช่น 01/01/2570") from None


def _link_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BKK_TZ)
    return dt.astimezone(BKK_TZ)


def _format_link_date(d: date | datetime) -> str:
    return f"{d.day:02d}/{d.month:02d}/{(d.year + 543) % 100:02d}"


def parse_group_link_query(query: str = "", now: datetime | None = None) -> dict[str, Any]:
    current = _link_datetime(now) if now is not None else _now_bkk()
    assert current is not None
    today = current.date()
    q = str(query or "").strip()
    q = q.translate(str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789"))
    q = _LINK_RANGE_RE.sub(lambda m: f"{m.group(1)}-{m.group(2)}", q)
    tokens = re.findall(r'จาก["“][^"”]*["”]|["“][^"”]*["”]|\S+', q)

    words: list[str] = []
    periods: list[tuple[date, date]] = []
    date_labels: list[str] = []

    def date_filter(token: str) -> tuple[date, date, str] | None:
        t = token[len("วันที่"):] if token.startswith("วันที่") and len(token) > len("วันที่") else token
        if t == "วันนี้":
            return today, today, t
        if t in ("เมื่อวาน", "เมื่อวานนี้"):
            d = today - timedelta(days=1)
            return d, d, "เมื่อวาน"
        if t == "สัปดาห์นี้":
            start = today - timedelta(days=today.weekday())
            return start, start + timedelta(days=6), t
        if t == "เดือนนี้":
            start = today.replace(day=1)
            nxt = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
            return start, nxt - timedelta(days=1), t
        m = _LINK_DATE_RE.fullmatch(t)
        if m:
            start = _parse_link_date(m.group(1))
            end = _parse_link_date(m.group(2)) if m.group(2) else start
            if end < start:
                raise SecretaryError("ช่วงวันที่ไม่ถูกต้องครับ วันที่เริ่มต้นต้องไม่มากกว่าวันที่สิ้นสุด")
            label = _format_link_date(start)
            if m.group(2):
                label += "-" + _format_link_date(end)
            return start, end, label
        return None

    # Extract dates first so a following date terminates the sender name.
    for i, token in enumerate(tokens):
        if token == "วันที่" and i + 1 < len(tokens):
            try:
                following = date_filter(tokens[i + 1])
            except SecretaryError:
                following = None
            if following:
                continue
        parsed_date = date_filter(token)
        if parsed_date:
            # "จาก 01/01/2027" introduces a date, not a sender.
            if words and words[-1] == "จาก":
                words.pop()
            start, end, label = parsed_date
            periods.append((start, end))
            if label not in date_labels:
                date_labels.append(label)
        else:
            words.append(token)

    sender = ""
    keywords: list[str] = []
    i = 0

    def unquote(s: str) -> str:
        if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "“" and s[-1] == "”")):
            return s[1:-1].strip()
        return s

    remaining_sender_tail: list[str] = []
    sender_index = -1
    while i < len(words):
        word = words[i]
        if word == "จาก" or (word.startswith("จาก") and not sender):
            if sender:
                keywords.append(unquote(word))
                i += 1
                continue
            attached = word[len("จาก"):]
            if attached:
                sender_raw = attached
            else:
                i += 1
                sender_raw = words[i] if i < len(words) else ""
            sender = unquote(sender_raw).lstrip("@").strip()
            if not sender:
                raise SecretaryError("กรุณาระบุชื่อผู้ส่งหลังคำว่า 'จาก' เช่น หาลิงก์ drive จาก Aor")
            quoted = sender_raw != unquote(sender_raw)
            if not quoted:
                sender_index = len(keywords)
                remaining_sender_tail = [unquote(w) for w in words[i + 1:]]
        else:
            keywords.append(unquote(word))
        i += 1

    start_date = max((p[0] for p in periods), default=None)
    end_date = min((p[1] for p in periods), default=None)
    filters: list[str] = []
    keyword = " ".join(k for k in keywords if k)
    if keyword:
        filters.append(f"คำค้น: {keyword}")
    if sender:
        filters.append(f"ผู้ส่ง: {sender}")
    if date_labels:
        filters.append("วันที่: " + ", ".join(date_labels))
    return {
        "keyword": keyword,
        "sender": sender,
        "start": start_date,
        "end": end_date,
        "filters": filters,
        "bare": not q,
        "_sender_tail": remaining_sender_tail,
        "_sender_index": sender_index,
        "_keywords": keywords,
    }


def _link_snippet(text: str, keyword: str, limit: int = 110) -> str:
    cleaned = _clean_text(URL_RE.sub(" ", text or ""), 1000)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= limit:
        return cleaned
    pos = -1
    low = cleaned.lower()
    for term in ([keyword] if keyword else []) + keyword.split():
        pos = low.find(term.lower())
        if pos >= 0:
            break
    if pos < 0:
        return cleaned[:limit].rstrip() + "…"
    start = max(0, pos - 30)
    end = min(len(cleaned), start + limit)
    start = max(0, end - limit)
    return ("…" if start else "") + cleaned[start:end].strip() + ("…" if end < len(cleaned) else "")


def _describe_link_filters(filters: dict[str, Any]) -> str:
    return " · ".join(filters.get("filters") or []) or "ไม่มีตัวกรอง (ค้นหาลิงก์ทั้งหมดในกลุ่ม)"


async def record_group_message(
    group_id: str,
    line_user_id: str | None,
    sender_name: str,
    text: str,
    *,
    line: Any = None,
    settings: Any = None,
    username: str | None = None,
) -> bool:
    """Store a LINE group message ONLY if an admin has enabled that group."""
    if not group_id or not text or not await is_group_enabled(group_id):
        return False
    account_name = _clean_text(sender_name or "", 80)
    display = await group_member_display_name(group_id, line_user_id, line=line, settings=settings)
    if not display:
        display = (_short_line_user(line_user_id) if _unknown_group_sender(account_name, line_user_id)
                   else account_name)
    links = URL_RE.findall(text)[:10]
    rec = {
        "group_id": str(group_id),
        "line_user_id": line_user_id,
        "sender": _clean_text(display or "สมาชิก", 80),
        "text": _clean_text(text, 800),
        "links": links,
        "ts": _now_iso(),
    }
    if username:
        rec["username"] = _clean_text(username, 80)
    if account_name and account_name != display and not _unknown_group_sender(account_name, line_user_id):
        rec["account_name"] = account_name

    # db.log_chat stores at most 2,000 characters; keep the JSON valid within that limit.
    def dump() -> str:
        return json.dumps(rec, ensure_ascii=False)

    while len(dump()) > 2000:
        excess = len(dump()) - 2000
        if len(rec["text"]) > 160:
            rec["text"] = rec["text"][:max(160, len(rec["text"]) - excess)]
        elif len(rec["links"]) > 1:
            rec["links"].pop()
        elif rec["text"]:
            rec["text"] = rec["text"][:max(0, len(rec["text"]) - excess)]
        elif rec.get("account_name") or rec.get("username"):
            rec.pop("account_name", None)
            rec.pop("username", None)
        elif rec["links"]:
            rec["links"] = []
        else:
            break
    await db.log_chat(dump(), None, line_user_id, None, GROUP_MSG_EVENT)
    return True


async def get_group_messages(group_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = await db._rows_of_type(GROUP_MSG_EVENT)
    msgs = [d for d in rows if isinstance(d, dict) and str(d.get("group_id") or "") == str(group_id)]
    return msgs[-limit:]


async def summarize_group(group_id: str, settings: Any, *, limit: int = 50) -> dict[str, Any]:
    if not await is_group_enabled(group_id):
        return {
            "enabled": False,
            "summary": "กลุ่มนี้ยังไม่ได้เปิดการเก็บแชทครับ ให้แอดมินพิมพ์ 'เปิดกลุ่มงาน' ในกลุ่มนี้ก่อน",
            "links": [],
            "count": 0,
        }
    msgs = await get_group_messages(group_id, limit=limit)
    if not msgs:
        return {"enabled": True, "summary": "ยังไม่มีข้อความที่บันทึกไว้ในกลุ่มนี้ครับ", "links": [], "count": 0}

    links: list[str] = []
    lines = []
    for m in msgs:
        lines.append(f"[{str(m.get('ts') or '')[11:16]}] {m.get('sender')}: {m.get('text')}")
        for u in m.get("links") or []:
            if u not in links:
                links.append(u)

    transcript = "\n".join(lines[-40:])
    ai_summary = await call_gemini_text(
        f"ช่วยสรุปแชทกลุ่มงานนี้เป็นภาษาไทยแบบกระชับ แยกเป็น:\n1) ประเด็นสำคัญ\n2) งานที่ต้องทำต่อ\n\n{transcript}",
        settings,
    )
    if not ai_summary:
        # Clean deterministic fallback
        recent_preview = "\n".join(f"• {m.get('sender')}: {str(m.get('text') or '')[:90]}" for m in msgs[-8:])
        ai_summary = f"สรุปข้อความล่าสุด {len(msgs)} ข้อความ:\n{recent_preview}"
    return {"enabled": True, "summary": ai_summary, "links": links[:10], "count": len(msgs)}


async def search_group_links(
    group_id: str,
    query: str = "",
    *,
    settings: Any = None,
    now: datetime | None = None,
    filters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    f = filters if filters is not None else parse_group_link_query(query, now=now)
    rows = await db.fetch_all(
        "SELECT id, created_at, raw_query FROM chatbot_logs "
        "WHERE response_type=%s AND strpos(raw_query, %s) > 0 ORDER BY id DESC",
        (GROUP_MSG_EVENT, json.dumps({"group_id": str(group_id)}, ensure_ascii=False)[1:-1]),
    )
    msgs: list[dict[str, Any]] = []
    for row in rows:
        try:
            d = json.loads(row["raw_query"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(d, dict) and str(d.get("group_id") or "") == str(group_id):
            if not d.get("ts") and row.get("created_at"):
                d["ts"] = row["created_at"]
            msgs.append(d)

    # At most the latest 2,000 stored messages in this group.
    msgs = msgs[:2000]
    link_msgs = [m for m in msgs if m.get("links")]
    uids = list({str(m["line_user_id"]) for m in link_msgs if m.get("line_user_id")})
    users: dict[str, dict[str, Any]] = {}
    if uids:
        user_rows = await db.fetch_all(
            "SELECT line_user_id, username, full_name FROM users WHERE line_user_id = ANY(%s)",
            (uids,),
        )
        users = {str(u["line_user_id"]): u for u in user_rows}

    known: dict[str, str] = {}
    for m in msgs:
        uid = str(m.get("line_user_id") or "")
        name = str(m.get("sender") or "")
        if uid and not _unknown_group_sender(name, uid):
            known.setdefault(uid, name)

    # Resolve legacy messages that were stored before display names were captured.
    missing: list[str] = []
    for m in link_msgs:
        uid = str(m.get("line_user_id") or "")
        if uid and _unknown_group_sender(m.get("sender"), uid) and uid not in missing:
            missing.append(uid)

    resolved: dict[str, str] = {}

    async def resolve(uid: str) -> None:
        if uid in resolved or not uid:
            return
        if known.get(uid):
            resolved[uid] = known[uid]
            return
        u = users.get(uid) or {}
        account = u.get("full_name") or u.get("username")
        profile = await group_member_display_name(group_id, uid, settings=settings)
        resolved[uid] = profile or str(account or _short_line_user(uid))

    # Fetch legacy profiles concurrently, with a bounded number of requests.
    sem = asyncio.Semaphore(5)

    async def bounded(uid: str) -> None:
        async with sem:
            await resolve(uid)

    await asyncio.gather(*(bounded(uid) for uid in missing[:20]))

    def sender_info(m: dict[str, Any]) -> tuple[str, list[str]]:
        uid = str(m.get("line_user_id") or "")
        stored = str(m.get("sender") or "")
        u = users.get(uid) or {}
        display = stored
        if _unknown_group_sender(stored, uid):
            display = resolved.get(uid) or str(u.get("full_name") or u.get("username") or _short_line_user(uid))
        aliases = [stored, display, str(m.get("username") or ""), str(m.get("account_name") or ""),
                   str(u.get("username") or ""), str(u.get("full_name") or "")]
        return display, [a.casefold() for a in aliases if a]

    prepared = [(m, *sender_info(m)) for m in link_msgs]

    sender = str(f.get("sender") or "")
    keyword = str(f.get("keyword") or "")
    # Support unquoted multi-word names when the stored names confirm the longer match.
    tail = f.get("_sender_tail") or []
    if sender and tail:
        all_aliases = [a for _, _, aliases in prepared for a in aliases]
        for count in range(len(tail), 0, -1):
            candidate = " ".join([sender, *tail[:count]])
            if any(candidate.casefold() in a for a in all_aliases):
                sender = candidate
                idx = int(f.get("_sender_index", 0))
                kw = list(f.get("_keywords") or [])
                keyword = " ".join(kw[:idx] + kw[idx + count:])
                f["sender"] = sender
                f["keyword"] = keyword
                f["filters"] = [
                    *([f"คำค้น: {keyword}"] if keyword else []),
                    f"ผู้ส่ง: {sender}",
                    *[x for x in f.get("filters", []) if x.startswith("วันที่:")],
                ]
                break

    limit = 10 if f.get("bare") else 15
    terms = keyword.casefold().split()
    candidates: list[tuple[datetime, int, dict[str, Any]]] = []
    order = 0
    for m, display, aliases in prepared:
        dt = _link_datetime(m.get("ts"))
        if f.get("start") is not None or f.get("end") is not None:
            if dt is None:
                continue
            if f.get("start") is not None and dt.date() < f["start"]:
                continue
            if f.get("end") is not None and dt.date() > f["end"]:
                continue
        if sender and not any(sender.casefold() in a for a in aliases):
            continue
        text = str(m.get("text") or "")
        links = [str(u) for u in (m.get("links") or []) if u]
        hay = (text + " " + " ".join(links)).casefold()
        if terms and not all(t in hay for t in terms):
            continue
        for url in links:
            order -= 1
            candidates.append((
                dt or datetime.min.replace(tzinfo=timezone.utc),
                order,
                {"url": url, "sender": display, "ts": dt.isoformat() if dt else "",
                 "context": _link_snippet(text, keyword)},
            ))
    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
    return [c[2] for c in candidates[:limit]]


def format_group_links(found: list[dict[str, Any]], filters: dict[str, Any]) -> list[str]:
    if not found:
        return [f"ไม่พบลิงก์ที่ตรงกันในกลุ่มนี้ครับ\nตัวกรองที่ใช้: {_describe_link_filters(filters)}"]
    blocks = [f"🔗 ลิงก์ที่พบ {len(found)} รายการ"]
    for i, x in enumerate(found, 1):
        dt = _link_datetime(x.get("ts"))
        when = f"{_format_link_date(dt)} {dt:%H:%M}" if dt else "ไม่ทราบวันที่"
        lines = [f"{i}) {when} · {x.get('sender') or 'สมาชิก'}"]
        if x.get("context"):
            lines.append(f'   "{x["context"]}"')
        lines.append(f"   {x['url']}")
        blocks.append("\n".join(lines))

    messages: list[str] = []
    current = ""
    for block in blocks:
        joined = current + ("\n\n" if current else "") + block
        if len(joined.encode("utf-16-le")) // 2 > 4800 and current:
            messages.append(current)
            current = block
        else:
            current = joined
    if current:
        messages.append(current)
    return messages[:5]


# ==================================================================
# 6. PENDING TASKS (งานค้าง), MORNING SUMMARY (สรุปเช้า), WEEKLY REPORT
# ==================================================================
async def get_pending_tasks(user: dict[str, Any]) -> dict[str, Any]:
    """Pending quotations unsigned, AR overdue, pending shipments, pending reminders (permission & branch scoped)."""
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    vis = branches.visible_branch_codes(user)
    is_admin = user.get("role") == "admin"
    uname = str(user.get("username") or "")

    unsigned_docs: list[dict[str, Any]] = []
    if permissions.can(user, "quote.use") or is_admin:
        docs = await esign.list_docs(user=user, limit=50)
        for d in docs:
            if d.get("status") != esign.STATUS_COMPLETE:
                if is_admin or d.get("owner_username") == uname or int(d.get("owner_user_id") or 0) == int(user["id"]):
                    unsigned_docs.append({
                        "doc_id": d.get("doc_id"),
                        "title": d.get("title"),
                        "status": d.get("status"),
                        "customer": d.get("customer_name"),
                    })

    ar_overdue: list[dict[str, Any]] = []
    if permissions.can(user, "ar.view") or is_admin:
        try:
            snap = await db.ar_snapshot()
            today = _now_bkk().date().isoformat()
            for inv in (snap.get("invoices") or {}).values():
                if inv.get("deleted") or inv.get("status") in ("paid", "cancelled"):
                    continue
                bcode = branches.normalize_branch_code(inv.get("branch_code"))
                if vis is not None and bcode not in vis:
                    continue
                due = str(inv.get("due_date") or "")
                bal = _money(inv.get("balance") if inv.get("balance") is not None else inv.get("amount"))
                if bal > 0 and due and due <= today:
                    ar_overdue.append({
                        "invoice_no": inv.get("invoice_no") or inv.get("invoice_id"),
                        "customer": inv.get("customer_name") or "-",
                        "balance": bal,
                        "due_date": due,
                    })
        except Exception:
            log.debug("ar_snapshot skipped in pending tasks", exc_info=True)

    pending_shipments: list[dict[str, Any]] = []
    if permissions.can(user, "logistics.view") or permissions.can(user, "logistics.manage") or is_admin:
        try:
            ships, _counts = await db.list_shipments()
            for sh in ships:
                if sh.get("status") in ("delivered", "cancelled"):
                    continue
                bcode = branches.normalize_branch_code(sh.get("branch_code"))
                if vis is not None and bcode not in vis:
                    continue
                pending_shipments.append({
                    "ref": sh.get("doc_no") or sh.get("shipment_id"),
                    "customer": sh.get("customer_name") or "-",
                    "status": sh.get("status"),
                })
        except Exception:
            log.debug("list_shipments skipped in pending tasks", exc_info=True)

    reminders = await list_reminders(user, status="pending", limit=15)

    return {
        "unsigned_docs": unsigned_docs[:10],
        "ar_overdue": ar_overdue[:10],
        "pending_shipments": pending_shipments[:10],
        "reminders": reminders[:10],
        "total_count": len(unsigned_docs) + len(ar_overdue) + len(pending_shipments) + len(reminders),
    }


async def get_morning_summary(user: dict[str, Any]) -> dict[str, Any]:
    """Personal morning briefing (reply-based, 0 push quota)."""
    await permissions.ensure_loaded()
    today_str = _now_bkk().date().isoformat()
    tasks = await get_pending_tasks(user)
    today_rems = [r for r in tasks["reminders"] if str(r.get("due_at") or "").startswith(today_str)]

    today_trips: list[dict[str, Any]] = []
    if permissions.can(user, "trips.own") or permissions.can(user, "trips.view_all"):
        try:
            trips = await sales_suite.list_trip_plans(start_date=today_str, end_date=today_str, user_id=int(user["id"]))
            today_trips = [{"customer": t.get("customer_name"), "province": t.get("province"), "time": t.get("visit_time")} for t in (trips or [])[:5]]
        except Exception:
            log.debug("trips skipped in morning summary", exc_info=True)

    active_promos: list[dict[str, Any]] = []
    if permissions.can(user, "promo.view"):
        try:
            promos = await sales_suite.list_promotions(active_only=True)
            active_promos = [{"title": p.get("title") or p.get("product_name"), "price": p.get("promo_price")} for p in (promos or [])[:5]]
        except Exception:
            log.debug("promos skipped in morning summary", exc_info=True)

    return {
        "date": today_str,
        "user_name": user.get("full_name") or user.get("username"),
        "today_trips": today_trips,
        "today_reminders": today_rems,
        "pending_total": tasks["total_count"],
        "unsigned_count": len(tasks["unsigned_docs"]),
        "ar_overdue_count": len(tasks["ar_overdue"]),
        "shipments_count": len(tasks["pending_shipments"]),
        "active_promos": active_promos,
    }


async def get_weekly_report(user: dict[str, Any]) -> dict[str, Any]:
    """7-day personal/team summary (permission & branch scoped)."""
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    vis = branches.visible_branch_codes(user)
    today = _now_bkk().date()
    start = today - timedelta(days=6)
    start_iso = start.isoformat()

    # Sales from stock outflows in last 7 days
    sales_total = 0.0
    sales_count = 0
    try:
        rows = await db.fetch_all(
            """
            SELECT COALESCE(SUM(ABS(sm.qty_change) * COALESCE(p.sale_price, 0)), 0) AS total,
                   COUNT(*) AS cnt
            FROM stock_movements sm
            JOIN products p ON p.id = sm.product_id
            WHERE sm.movement_type = 'OUT'
              AND sm.created_at >= %s::date
              AND (%s OR sm.created_by = %s)
            """,
            (start_iso, user.get("role") == "admin", int(user["id"])),
        )
        if rows:
            sales_total = _money(rows[0].get("total"))
            sales_count = int(rows[0].get("cnt") or 0)
    except Exception:
        log.debug("weekly sales query skipped", exc_info=True)

    # Quotations in last 7 days
    q_count = 0
    q_total = 0.0
    if permissions.can(user, "quote.use") or user.get("role") == "admin":
        try:
            all_q = await quotes.latest_quotes()
            for q in all_q.values():
                if q.get("deleted"):
                    continue
                bcode = branches.normalize_branch_code(q.get("branch_code"))
                if vis is not None and bcode not in vis:
                    continue
                if str(q.get("issue_date") or "") >= start_iso:
                    q_count += 1
                    q_total += _money(quotes.quote_totals(q).get("grand_total"))
        except Exception:
            pass

    # Signed docs in last 7 days
    signed_docs = [d for d in await esign.list_docs(user=user, status=esign.STATUS_COMPLETE, limit=100) if str(d.get("updated_at") or "")[:10] >= start_iso]

    # Receipts in last 7 days
    recs = [r for r in await list_receipts(user, limit=200) if str(r.get("created_at") or "")[:10] >= start_iso]
    rec_total = sum(_money(r.get("amount")) for r in recs)

    return {
        "start_date": start_iso,
        "end_date": today.isoformat(),
        "sales_total": round(sales_total, 2),
        "sales_count": sales_count,
        "quotes_count": q_count,
        "quotes_total": round(q_total, 2),
        "signed_count": len(signed_docs),
        "receipts_count": len(recs),
        "receipts_total": round(rec_total, 2),
    }


# ==================================================================
# 7. PROMO SUGGESTIONS (จัดโปรสินค้า), FILE SEARCH (หาไฟล์),
#    APPROVED FILES (ไฟล์ที่อนุมัติ), CUSTOMER CARE (ดูแลลูกค้า)
# ==================================================================
async def get_promo_suggestions(user: dict[str, Any], *, base_url: str = "", limit: int = 6) -> dict[str, Any]:
    """Suggest slow-moving / high-stock products as promo candidates."""
    rows = await db.fetch_all(
        """
        SELECT p.id, p.sku, p.name, c.name AS category, p.sale_price, p.unit,
               COALESCE(SUM(s.on_hand_qty), 0) AS total_stock,
               COALESCE((
                   SELECT SUM(ABS(sm.qty_change))
                   FROM stock_movements sm
                   WHERE sm.product_id = p.id AND sm.movement_type = 'OUT'
                     AND sm.created_at >= NOW() - INTERVAL '30 days'
               ), 0) AS sold_30d
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        LEFT JOIN inventory s ON s.product_id = p.id
        WHERE p.is_active = TRUE
        GROUP BY p.id, c.name
        HAVING COALESCE(SUM(s.on_hand_qty), 0) > 0
        ORDER BY sold_30d ASC, total_stock DESC
        LIMIT %s
        """,
        (limit,),
    )
    items = []
    for r in rows or []:
        stock = float(r.get("total_stock") or 0)
        sold = float(r.get("sold_30d") or 0)
        price = _money(r.get("sale_price"))
        items.append({
            "sku": r.get("sku"),
            "name": r.get("name"),
            "stock": stock,
            "unit": r.get("unit") or "ชิ้น",
            "sold_30d": sold,
            "sale_price": price,
            "suggested_promo": round(price * 0.9, 2) if price > 0 else 0,
        })
    base = (base_url or "").rstrip("/")
    return {
        "items": items,
        "promo_admin_url": f"{base}/admin/promotions" if base else "/admin/promotions",
    }


async def search_files(user: dict[str, Any], query: str, *, base_url: str = "") -> list[dict[str, Any]]:
    """Natural-text search across quotations, signed docs, receipts, and product images."""
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    vis = branches.visible_branch_codes(user)
    q = (query or "").strip().lower()
    base = (base_url or "").rstrip("/")
    results: list[dict[str, Any]] = []

    # 1. Signed / E-sign docs
    for d in await esign.list_docs(user=user, query=q, limit=15):
        results.append({
            "kind": "เอกสารเซ็นชื่อ",
            "title": d.get("title") or d.get("doc_id"),
            "meta": f"{d.get('status')} · {d.get('customer_name')}",
            "url": esign.customer_sign_url(d, base),
        })

    # 2. Quotations
    if permissions.can(user, "quote.use") or user.get("role") == "admin":
        try:
            all_q = await quotes.latest_quotes()
            for qobj in sorted(all_q.values(), key=lambda x: str(x.get("updated_at") or ""), reverse=True):
                if qobj.get("deleted"):
                    continue
                bcode = branches.normalize_branch_code(qobj.get("branch_code"))
                if vis is not None and bcode not in vis:
                    continue
                cust_name = quotes.customer_name(qobj.get("customer"))
                hay = f"{qobj.get('quote_no')} {cust_name} {qobj.get('notes')}".lower()
                if q and q not in hay:
                    continue
                tok = qobj.get("share_token")
                url = f"{base}/q/{tok}" if (base and tok) else f"{base}/admin/quote" if base else "/admin/quote"
                results.append({
                    "kind": "ใบเสนอราคา",
                    "title": f"{qobj.get('quote_no')} - {cust_name}",
                    "meta": f"฿{_fmt_money(quotes.quote_totals(qobj).get('grand_total'))} · {qobj.get('issue_date')}",
                    "url": url,
                })
                if len(results) >= 12:
                    break
        except Exception:
            pass

    # 3. Receipts
    for r in await list_receipts(user, limit=50):
        hay = f"{r.get('vendor')} {r.get('category')} {r.get('summary')} {r.get('month')}".lower()
        if q and q not in hay:
            continue
        if r.get("image_url"):
            results.append({
                "kind": "บิล/ใบเสร็จ",
                "title": f"{r.get('vendor')} ({r.get('category')})",
                "meta": f"฿{_fmt_money(r.get('amount'))} · {r.get('doc_date')}",
                "url": r["image_url"],
            })

    # 4. Product images
    if q:
        prods = await _load_active_products()
        for p in prods:
            if not p.get("image_url"):
                continue
            hay = f"{p.get('sku')} {p.get('name')} {p.get('brand')}".lower()
            if q in hay:
                results.append({
                    "kind": "รูปสินค้า",
                    "title": f"{p.get('sku')} {p.get('name')}",
                    "meta": f"฿{_fmt_money(p.get('sale_price'))}",
                    "url": p["image_url"],
                })
                if len(results) >= 18:
                    break

    return results[:12]


async def list_approved_files(user: dict[str, Any], *, base_url: str = "") -> list[dict[str, Any]]:
    """List fully signed (เซ็นครบ) e-sign documents & approved quotations."""
    base = (base_url or "").rstrip("/")
    out: list[dict[str, Any]] = []
    signed = await esign.list_docs(user=user, status=esign.STATUS_COMPLETE, limit=20)
    for d in signed:
        out.append({
            "kind": "เซ็นครบ 2 ฝ่าย",
            "title": d.get("title") or d.get("doc_id"),
            "meta": f"{d.get('customer_name')} · {str(d.get('updated_at') or '')[:10]}",
            "url": esign.customer_sign_url(d, base),
        })
    return out[:15]


async def get_customer_care(user: dict[str, Any], *, inactive_days: int = 30) -> dict[str, Any]:
    """Identify overdue AR customers and inactive customers (no quote/invoice in N days) + follow-up draft."""
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    vis = branches.visible_branch_codes(user)
    today = _now_bkk().date()
    cutoff = (today - timedelta(days=inactive_days)).isoformat()

    overdue: list[dict[str, Any]] = []
    inactive: list[dict[str, Any]] = []
    last_activity: dict[str, str] = {}

    # Track last quote date per customer name
    try:
        all_q = await quotes.latest_quotes()
        for q in all_q.values():
            if q.get("deleted"):
                continue
            bcode = branches.normalize_branch_code(q.get("branch_code"))
            if vis is not None and bcode not in vis:
                continue
            cname = quotes.customer_name(q.get("customer"))
            idate = str(q.get("issue_date") or "")
            if cname and idate and idate > last_activity.get(cname.lower(), ""):
                last_activity[cname.lower()] = idate
    except Exception:
        pass

    if permissions.can(user, "ar.view") or user.get("role") == "admin":
        try:
            snap = await db.ar_snapshot()
            today_iso = today.isoformat()
            for inv in (snap.get("invoices") or {}).values():
                if inv.get("deleted"):
                    continue
                bcode = branches.normalize_branch_code(inv.get("branch_code"))
                if vis is not None and bcode not in vis:
                    continue
                cname = str(inv.get("customer_name") or "").strip()
                idate = str(inv.get("issue_date") or inv.get("created_at") or "")[:10]
                if cname and idate and idate > last_activity.get(cname.lower(), ""):
                    last_activity[cname.lower()] = idate
                bal = _money(inv.get("balance") if inv.get("balance") is not None else inv.get("amount"))
                due = str(inv.get("due_date") or "")
                if inv.get("status") not in ("paid", "cancelled") and bal > 0 and due and due < today_iso:
                    overdue.append({
                        "customer": cname or "-",
                        "invoice_no": inv.get("invoice_no") or inv.get("invoice_id"),
                        "balance": bal,
                        "due_date": due,
                    })

            for cust in (snap.get("customers") or {}).values():
                if cust.get("deleted"):
                    continue
                bcode = branches.normalize_branch_code(cust.get("branch_code"))
                if vis is not None and bcode not in vis:
                    continue
                cname = str(cust.get("name") or "").strip()
                if not cname:
                    continue
                la = last_activity.get(cname.lower(), "")
                if not la or la < cutoff:
                    inactive.append({"customer": cname, "last_activity": la or "ยังไม่มีประวัติ", "phone": cust.get("phone") or "-"})
        except Exception:
            log.debug("ar_snapshot skipped in customer care", exc_info=True)

    # Draft suggested Thai follow-up message (never auto-sent)
    sample_target = (overdue[0]["customer"] if overdue else (inactive[0]["customer"] if inactive else "คุณลูกค้า"))
    if overdue:
        draft_msg = (
            f"สวัสดีครับ {sample_target} ขออนุญาตแจ้งเตือนยอดค้างชำระบิล {overdue[0]['invoice_no']} "
            f"จำนวน {_fmt_money(overdue[0]['balance'])} บาท (ครบกำหนด {overdue[0]['due_date']}) "
            f"หากชำระแล้วขออภัยและรบกวนส่งสลิปได้เลยนะครับ ขอบคุณมากครับ"
        )
    else:
        draft_msg = (
            f"สวัสดีครับ {sample_target} ช่วงนี้มีโปรโมชั่นสินค้าใหม่และราคาพิเศษสำหรับลูกค้าประจำ "
            f"หากต้องการให้ทำใบเสนอราคาหรือเช็กสต็อกสินค้าตัวไหน แจ้งได้เลยนะครับ"
        )

    return {
        "inactive_days": inactive_days,
        "overdue": overdue[:8],
        "inactive": inactive[:8],
        "suggested_draft": draft_msg,
    }


# ==================================================================
# 8. PERMISSION-FILTERED SECRETARY MENU ITEMS
# ==================================================================
def build_secretary_shortcuts(user: dict[str, Any], *, base_url: str = "") -> list[dict[str, str]]:
    """Return permission-filtered shortcut buttons for the เลขา Flex grid."""
    is_admin = user.get("role") == "admin"
    items: list[dict[str, str]] = []

    if is_admin or permissions.can(user, "quote.use"):
        items.append({"icon": "📄", "label": "ใบเสนอราคา", "sub": "สั่งทำใบเสนอราคา", "text": "วิธีทำใบเสนอราคา"})
        items.append({"icon": "✍️", "label": "เซ็นเอกสาร", "sub": "แนบสัญญา/ส่งเซ็น", "text": "เซ็นเอกสาร"})

    if is_admin or permissions.can(user, "ocr.manage") or permissions.can(user, "expenses.use"):
        items.append({"icon": "🧾", "label": "เก็บบิล/เบิกค่าใช้จ่าย", "sub": "ส่งรูปบิล สร้างฉบับร่างเบิก", "text": "เก็บบิล"})

    if is_admin or permissions.can(user, "expenses.use"):
        items.append({"icon": "💰", "label": "ค่าใช้จ่าย", "sub": "ดูบิลเดือนนี้", "text": "ดูบิล"})

    items.append({"icon": "⏰", "label": "ตั้งเตือน", "sub": "เตือนนัด/โทรลูกค้า", "text": "รายการเตือน"})
    items.append({"icon": "💡", "label": "ให้จำ", "sub": "ความจำส่วนตัว", "text": "ความจำของฉัน"})
    items.append({"icon": "☀️", "label": "สรุปเช้า", "sub": "สรุปงานวันนี้", "text": "สรุปเช้า"})
    items.append({"icon": "✅", "label": "งานค้าง", "sub": "ใบเซ็น/ลูกหนี้/ส่งของ", "text": "งานค้าง"})
    items.append({"icon": "📊", "label": "รายงานสัปดาห์", "sub": "สรุป 7 วันล่าสุด", "text": "รายงานสัปดาห์"})

    if is_admin or permissions.can(user, "promo.view") or permissions.can(user, "promo.manage"):
        items.append({"icon": "🔥", "label": "จัดโปรสินค้า", "sub": "สินค้าควรจัดโปร", "text": "จัดโปรสินค้า"})

    items.append({"icon": "🔍", "label": "หาไฟล์", "sub": "ค้นบิล/สัญญา/รูป", "text": "หาไฟล์"})
    items.append({"icon": "📁", "label": "ไฟล์ที่อนุมัติ", "sub": "เอกสารเซ็นครบ", "text": "ไฟล์ที่อนุมัติ"})

    if is_admin or permissions.can(user, "ar.view") or permissions.can(user, "quote.use"):
        items.append({"icon": "🤝", "label": "ดูแลลูกค้า", "sub": "ลูกค้าห่างหาย/ค้างชำระ", "text": "ดูแลลูกค้า"})

    items.append({"icon": "👥", "label": "กลุ่มงาน", "sub": "สรุปแชท/หาลิงก์", "text": "วิธีใช้กลุ่มงาน"})

    if is_admin or permissions.can(user, "pos.sell"):
        items.append({"icon": "🧾", "label": "ขายหน้าร้าน POS", "sub": "ขายเงินสด/พิมพ์ใบเสร็จ", "text": "ขายหน้าร้าน"})
        items.append({"icon": "💵", "label": "สรุปขายหน้าร้าน", "sub": "ยอดขายเงินสดวันนี้", "text": "สรุปขายหน้าร้าน"})

    if is_admin or permissions.can(user, "chat.archive.view"):
        items.append({"icon": "🗂️", "label": "คลังแชท", "sub": "ค้นแชท/รูป/ไฟล์", "text": "คลังแชท"})

    if is_admin or permissions.can(user, "ai.assistant"):
        items.append({"icon": "🤖", "label": "ถาม AI", "sub": "ถามสต็อก/ยอดขาย", "text": "ถาม วันนี้มีสินค้าใกล้หมดไหม"})

    return items


# ==================================================================
# 9. LINE COMMAND ROUTER & FILE/IMAGE HANDLERS
# ==================================================================


def _created_quote_edit_messages(q: dict[str, Any], user: dict[str, Any], base: str) -> list[dict[str, Any]]:
    from app import flex
    if not base.startswith("https://") or not q.get("quote_id"):
        return []
    if not (user.get("role") == "admin" or permissions.can(user, "quote.use")):
        return []
    url = base.rstrip("/") + "/admin/quote?id=" + str(q["quote_id"])
    return [flex.secretary_info_card(
        "✏️ แก้ไขใบเสนอราคา",
        str(q.get("quote_no") or ""),
        ["เปิดฟอร์มใบเสนอราคาเพื่อแก้ไขข้อมูลหลังสร้างแล้ว"],
        uri_buttons=[("✏️ แก้ไขในฟอร์ม", url)],
    )]


def _draft_edit_url(base: str, draft: dict[str, Any]) -> str | None:
    did = str(draft.get("draft_id") or "")
    if base.startswith("https://") and did:
        return base.rstrip("/") + "/my/quote-draft/" + did
    return None


async def try_handle_line_text(
    text: str,
    user: dict[str, Any],
    line_user_id: str | None,
    settings: Any,
    *,
    base_url: str = "",
    group_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """Handle all AI Personal Secretary LINE commands. Returns list of LINE messages or None if not matched."""
    from app import flex

    raw = str(text or "").strip()
    if not raw:
        return None
    low = raw.lower()
    base = (base_url or "").rstrip("/")

    # Group-only admin toggle & summary commands
    if group_id:
        if raw in ("เปิดกลุ่มงาน", "เปิดเก็บแชทกลุ่ม", "เปิดคลังแชท"):
            try:
                from app import chat_archive
                cfg = await set_group_enabled(group_id, True, user)
                await chat_archive.save_group_config(
                    group_id,
                    {"enabled": True, "group_name": cfg["group_name"]},
                    user,
                    send_pdpa_push=False,
                )
                return [flex.text_message(
                    f"✅ เปิดการเก็บข้อความ สรุปแชท และคลังแชทสำหรับ {cfg['group_name']} แล้วครับ\n"
                    f"พิมพ์ 'สรุปกลุ่ม' หรือ 'หาลิงก์ <คำค้น>' ได้เลย\n\n"
                    f"{chat_archive.PDPA_NOTICE_TH}"
                )]
            except SecretaryError as exc:
                return [flex.text_message(exc.message)]
        if raw in ("ปิดกลุ่มงาน", "ปิดเก็บแชทกลุ่ม", "ปิดคลังแชท"):
            try:
                from app import chat_archive
                cfg = await set_group_enabled(group_id, False, user)
                await chat_archive.save_group_config(
                    group_id,
                    {"enabled": False, "group_name": cfg["group_name"]},
                    user,
                    send_pdpa_push=False,
                )
                return [flex.text_message(f"🔕 ปิดการเก็บข้อความและคลังแชทสำหรับ {cfg['group_name']} แล้วครับ")]
            except SecretaryError as exc:
                return [flex.text_message(exc.message)]
        if raw in ("สรุปกลุ่ม", "สรุปแชท", "สรุปแชทกลุ่ม"):
            res = await summarize_group(group_id, settings)
            lines = [res["summary"]]
            if res["links"]:
                lines.append("🔗 ลิงก์ที่พบ:\n" + "\n".join(res["links"][:5]))
            return [flex.text_message("\n\n".join(lines)[:4500])]
        if raw.startswith("หาลิงก์"):
            q = raw[len("หาลิงก์"):].strip()
            try:
                filters = parse_group_link_query(q)
                found = await search_group_links(group_id, q, settings=settings, filters=filters)
            except SecretaryError as exc:
                return [flex.text_message(exc.message)]
            return [flex.text_message(part) for part in format_group_links(found, filters)]

    # Helper to check ai.secretary permission
    async def _require_sec() -> list[dict[str, Any]] | None:
        await permissions.ensure_loaded()
        if user.get("role") == "admin" or permissions.can(user, "ai.secretary"):
            return None
        return [flex.text_message("⛔ บัญชีนี้ยังไม่ได้เปิดสิทธิ์ 'เลขาส่วนตัว AI' (ai.secretary) กรุณาให้ผู้ดูแลระบบเปิดสิทธิ์ที่หน้า 🔐 สิทธิ์การใช้งาน")]

    # 0a. POS cash sale & daily close commands
    if raw in ("ขายหน้าร้าน", "pos", "POS", "เปิด POS", "เปิด pos", "เครื่องคิดเงิน"):
        await permissions.ensure_loaded()
        if user.get("role") != "admin" and not permissions.can(user, "pos.sell"):
            return [flex.text_message("⛔ บัญชีนี้ยังไม่ได้เปิดสิทธิ์ 'ขายหน้าร้าน POS' (pos.sell)")]
        pos_url = f"{base}/pos" if base.startswith("https://") else None
        list_url = f"{base}/admin/pos" if base.startswith("https://") else None
        if pos_url:
            btns = [("🧾 เปิดหน้าขายหน้าร้าน POS", pos_url)]
            if list_url:
                btns.append(("📋 รายการใบเสร็จ & ปิดยอด", list_url))
            return [flex.secretary_info_card(
                "🧾 ขายหน้าร้าน POS (เงินสด)",
                "ออกใบเสร็จรับเงิน / ใบกำกับภาษีอย่างย่อ และตัดสต็อกอัตโนมัติ",
                [
                    "สแกนบาร์โค้ดหรือค้นหาสินค้า ตัดสต็อกทันทีตามคลังที่เลือก",
                    "รองรับพิมพ์ใบเสร็จ 80mm / 58mm, PDF และ QR ขอใบกำกับเต็มรูปออนไลน์",
                ],
                uri_buttons=btns,
            )]
        return [flex.text_message("🧾 เปิดหน้าขายหน้าร้าน POS ได้ที่ /pos ครับ")]

    if raw in ("สรุปขายหน้าร้าน", "ปิดยอดขายหน้าร้าน", "ยอดขายหน้าร้านวันนี้", "สรุป POS", "สรุป pos"):
        await permissions.ensure_loaded()
        if user.get("role") != "admin" and not permissions.can(user, "pos.sell"):
            return [flex.text_message("⛔ บัญชีนี้ไม่มีสิทธิ์ดูสรุปขายหน้าร้าน (pos.sell)")]
        from app import pos
        summ = await pos.daily_close_summary(user)
        lines = [
            f"วันที่: {summ['date']}",
            f"ยอดขายเงินสดสุทธิ: ฿{summ['total_cash']:,.2f} ({summ['active_count']} บิล)",
            f"มูลค่าก่อน VAT: ฿{summ['vat_base']:,.2f} · VAT 7%: ฿{summ['vat_amount']:,.2f}",
        ]
        if summ["void_count"]:
            lines.append(f"บิลยกเลิก: {summ['void_count']} บิล (฿{summ['void_amount']:,.2f})")
        for br in summ["by_branch"][:5]:
            lines.append(f"• สาขา {br['branch_label']}: ฿{br['total']:,.2f} ({br['count']} บิล)")
        for cs in summ["by_cashier"][:5]:
            lines.append(f"• แคชเชียร์ {cs['cashier']}: ฿{cs['total']:,.2f} ({cs['count']} บิล)")
        uri_btns = [("📋 ดูรายการใบเสร็จ POS", f"{base}/admin/pos")] if base.startswith("https://") else None
        return [flex.secretary_info_card(
            "💵 สรุปยอดขายหน้าร้านวันนี้",
            f"เงินสดสุทธิ ฿{summ['total_cash']:,.2f}",
            lines,
            uri_buttons=uri_btns,
        )]

    # 0. Chat archive shortcut: คลังแชท
    if raw in ("คลังแชท", "ค้นหาคลังแชท", "chat archive"):
        await permissions.ensure_loaded()
        if user.get("role") != "admin" and not permissions.can(user, "chat.archive.view"):
            return [flex.text_message("⛔ บัญชีนี้ยังไม่ได้เปิดสิทธิ์ 'ดูและค้นหาคลังแชท LINE' (chat.archive.view)")]
        arch_url = f"{base}/admin/chat-archive" if base.startswith("https://") else None
        if arch_url:
            return [flex.secretary_info_card(
                "🗂️ คลังแชท LINE",
                "ค้นหาข้อความ รูปภาพ และไฟล์แนบที่บันทึกไว้",
                [
                    "กรองตามกลุ่ม ผู้ส่ง ช่วงวันที่ ประเภทไฟล์ และคำค้นได้",
                    "รูปภาพและไฟล์แนบเปิดดูผ่านลิงก์ปลอดภัยที่ตรวจสอบสิทธิ์ทุกครั้ง",
                ],
                uri_buttons=[("🗂️ เปิดคลังแชท", arch_url)],
            )]
        return [flex.text_message("🗂️ เปิดหน้าคลังแชทได้ที่ /admin/chat-archive ครับ")]

    # 1. Main secretary menu: เลขา / เลขาส่วนตัว
    if raw in ("เลขา", "เลขาส่วนตัว", "เมนูเลขา", "ai เลขา"):
        deny = await _require_sec()
        if deny:
            return deny
        await permissions.ensure_loaded()
        shortcuts = build_secretary_shortcuts(user, base_url=base)
        web_url = f"{base}/admin/secretary" if base else None
        return [flex.secretary_menu_card(user, shortcuts, web_url=web_url)]

    # 2. Agentic Quotation commands
    if raw == "วิธีทำใบเสนอราคา":
        return [flex.text_message(
            "📝 วิธีสั่งทำใบเสนอราคาด้วยภาษาพูดธรรมดา:\n"
            "พิมพ์เช่น:\n"
            "• ทำใบเสนอราคา ร้านกาแฟบ้านสวน รอนด้า 5 ชุด ลด 5%\n"
            "• สร้างใบเสนอราคา บจก.ตัวอย่าง รหัสสินค้า 10 กล่อง รวม vat\n\n"
            "ระบบจะดึงรูปสินค้าและราคาขายจากบอทมาทำร่างให้ดูก่อน แล้วกด ✅ ยืนยันสร้าง ครับ"
        )]

    if re.match(r"^(?:ช่วย)?(?:ทำ|ออก|ร่าง)ใบเสนอราคา\s+.+", raw) or (re.match(r"^(?:ช่วย)?สร้างใบเสนอราคา\s+.+", raw) and re.search(r"\d", raw)):
        deny = await _require_sec()
        if deny:
            return deny
        try:
            draft = await create_quote_draft(raw, user, line_user_id, settings)
            return [flex.quote_draft_preview_card(draft, edit_url=_draft_edit_url(base, draft))]
        except SecretaryError as exc:
            return [flex.text_message("⚠️ " + exc.message)]

    m_pick = re.match(r"^เลือกสินค้าร่าง\s+(QD[A-Z0-9]+)\s+(\d+)\s+(.+)$", raw, re.I)
    if m_pick:
        try:
            draft = await swap_draft_product(m_pick.group(1), m_pick.group(3).strip(), int(m_pick.group(2)), user, line_user_id)
            return [flex.quote_draft_preview_card(draft, edit_url=_draft_edit_url(base, draft))]
        except SecretaryError as exc:
            return [flex.text_message("⚠️ " + exc.message)]

    m_conf = re.match(r"^ยืนยันใบเสนอราคา\s+(QD[A-Z0-9]+)$", raw, re.I)
    if m_conf:
        try:
            q = await confirm_quote_draft(m_conf.group(1), user, line_user_id)
            doc = await esign.get_or_create_for_quote(q, user)
            cust_url = esign.customer_sign_url(doc, base)
            int_url = esign.internal_sign_url(doc, base)
            return [
                flex.text_message(
                    f"✅ สร้างใบเสนอราคา {q['quote_no']} เรียบร้อยแล้ว!\n"
                    f"ลูกค้า: {quotes.customer_name(q.get('customer')) or '-'}\n"
                    f"ยอดสุทธิ: ฿{_fmt_money(quotes.quote_totals(q).get('grand_total'))}\n"
                    f"ส่งให้ลูกค้าเซ็นพิมพ์: ส่งเซ็น {q['quote_no']}"
                ),
                flex.esign_card(doc, customer_url=cust_url, internal_url=int_url),
            ] + _created_quote_edit_messages(q, user, base)
        except SecretaryError as exc:
            return [flex.text_message("⚠️ " + exc.message)]

    m_canc = re.match(r"^ยกเลิกใบเสนอราคา\s+(QD[A-Z0-9]+)$", raw, re.I)
    if m_canc:
        try:
            await cancel_quote_draft(m_canc.group(1), user, line_user_id)
            return [flex.text_message(f"❌ ยกเลิกร่างใบเสนอราคา {m_canc.group(1).upper()} แล้วครับ")]
        except SecretaryError as exc:
            return [flex.text_message("⚠️ " + exc.message)]

    m_edit = re.match(r"^วิธีแก้ร่าง\s+(QD[A-Z0-9]+)$", raw, re.I)
    if m_edit:
        did = m_edit.group(1).upper()
        url = _draft_edit_url(base, {"draft_id": did})
        if url:
            return [flex.secretary_info_card(
                "✏️ แก้ไขร่างใบเสนอราคา",
                "เปิดฟอร์มเพื่อแก้ลูกค้า รายการสินค้า ส่วนลด และเงื่อนไข",
                ["หรือพิมพ์คำสั่งใหม่ เช่น ทำใบเสนอราคา ร้านกาแฟบ้านสวน รอนด้า 8 ชุด ลด 10%"],
                uri_buttons=[("✏️ แก้ไขในฟอร์ม", url)],
            )]
        return [flex.text_message("✏️ หากต้องการแก้ไข สามารถพิมพ์คำสั่งใหม่ได้เลย เช่น:\nทำใบเสนอราคา ร้านกาแฟบ้านสวน รอนด้า 8 ชุด ลด 10%")]

    # 3. E-Signature commands: ส่งเซ็น <ref>, เซ็น <ref>, เซ็นเอกสาร
    if raw in ("เซ็นเอกสาร", "แนบสัญญา", "ส่งเซ็นเอกสาร"):
        deny = await _require_sec()
        if deny:
            return deny
        if line_user_id:
            await esign.set_pending_upload(int(user["id"]), line_user_id)
        return [flex.text_message(
            "✍️ ระบบเซ็นเอกสาร 2 ฝ่าย\n"
            "• ส่งไฟล์ PDF หรือรูปภาพสัญญาเข้ามาในแชทนี้ได้เลย บอทจะสร้างลิงก์ให้ทั้งลูกค้าและฝั่งเราเซ็นชื่อทันที\n"
            "• หรือถ้าจะส่งเซ็นใบเสนอราคาที่มีอยู่แล้ว พิมพ์: ส่งเซ็น <เลขใบเสนอราคา>\n"
            "• ฝั่งเราเซ็นเอง พิมพ์: เซ็น <เลขใบเสนอราคาหรือรหัสเอกสาร>"
        )]

    m_send_sign = re.match(r"^ส่งเซ็น\s+(\S+)$", raw)
    if m_send_sign:
        deny = await _require_sec()
        if deny:
            return deny
        ref = m_send_sign.group(1).strip().upper()
        doc = await esign.find_by_ref(ref)
        if not doc:
            # Look up quotation by quote_no or quote_id
            all_q = await quotes.latest_quotes()
            found_q = next((q for q in all_q.values() if not q.get("deleted") and (str(q.get("quote_no") or "").upper() == ref or str(q.get("quote_id") or "").upper() == ref)), None)
            if not found_q:
                return [flex.text_message(f"ไม่พบใบเสนอราคาหรือเอกสารรหัส '{ref}' ครับ")]
            await branches.ensure_loaded()
            if not branches.can_branch(user, found_q.get("branch_code"), "view"):
                return [flex.text_message("⛔ คุณไม่มีสิทธิ์เข้าถึงใบเสนอราคาของสาขานี้")]
            doc = await esign.get_or_create_for_quote(found_q, user)
        cust_url = esign.customer_sign_url(doc, base)
        int_url = esign.internal_sign_url(doc, base)
        return [
            flex.esign_card(doc, customer_url=cust_url, internal_url=int_url),
            flex.text_message(f"🔗 ลิงก์สำหรับส่งให้ลูกค้าเซ็นชื่อ (คัดลอกส่งได้เลย):\n{cust_url}"),
        ]

    m_int_sign = re.match(r"^เซ็น\s+(\S+)$", raw)
    if m_int_sign:
        deny = await _require_sec()
        if deny:
            return deny
        ref = m_int_sign.group(1).strip().upper()
        doc = await esign.find_by_ref(ref)
        if not doc:
            all_q = await quotes.latest_quotes()
            found_q = next((q for q in all_q.values() if not q.get("deleted") and (str(q.get("quote_no") or "").upper() == ref or str(q.get("quote_id") or "").upper() == ref)), None)
            if not found_q:
                return [flex.text_message(f"ไม่พบเอกสารรหัส '{ref}' ครับ")]
            doc = await esign.get_or_create_for_quote(found_q, user)
        int_url = esign.internal_sign_url(doc, base)
        cust_url = esign.customer_sign_url(doc, base)
        return [
            flex.esign_card(doc, customer_url=cust_url, internal_url=int_url),
            flex.text_message(f"🖋️ กดลิงก์นี้เพื่อเซ็นชื่อฝั่งเรา:\n{int_url}"),
        ]

    # 4. เก็บบิล / ดูบิล
    if raw in ("เก็บบิล", "เก็บบิลค่าใช้จ่าย", "ส่งบิล", "เก็บบิล/เบิกค่าใช้จ่าย"):
        deny = await _require_sec()
        if deny:
            return deny
        if line_user_id:
            await set_pending_receipt(int(user["id"]), line_user_id)
        return [flex.text_message("🧾 ส่งรูปบิล/ใบเสร็จเข้ามาได้เลยครับ บอทจะอ่านยอดด้วย AI แยกหมวดหมู่ และบันทึกเป็นรายการเบิกค่าใช้จ่ายฉบับร่างให้ตรวจสอบก่อนกดส่งอนุมัติ (ดูสรุปพิมพ์: ดูบิล)")]

    if raw == "ดูบิล" or raw.startswith("ดูบิล "):
        deny = await _require_sec()
        if deny:
            return deny
        m_arg = raw[len("ดูบิล"):].strip()
        month = m_arg if re.match(r"^\d{4}-\d{2}$", m_arg) else None
        s_data = await get_receipts_summary(user, month=month)
        lines = [f"รวมทั้งหมด: {s_data['count']} บิล · ฿{_fmt_money(s_data['total'])}"]
        for c in s_data["by_category"]:
            lines.append(f"• {c['category']}: {c['count']} บิล (฿{_fmt_money(c['total'])})")
        drafts = [r for r in s_data["recent"] if r.get("status") == "draft"]
        if s_data["recent"]:
            lines.append("")
            lines.append("รายการล่าสุด (จากรายการเบิกค่าใช้จ่าย):")
            for r in s_data["recent"][:6]:
                cid = f" {r['claim_id']}" if r.get("claim_id") else ""
                lines.append(f"• {r.get('doc_date')} {r.get('vendor')} ฿{_fmt_money(r.get('amount'))} · {r.get('status_th') or ''}{cid}")
        if not s_data["by_category"]:
            lines.append("ยังไม่มีบิลที่เก็บไว้ในเดือนนี้ พิมพ์ 'เก็บบิล' แล้วส่งรูปได้เลย")
        btns = [("📸 เก็บบิลเพิ่ม", "เก็บบิล")]
        for r in drafts[:2]:
            btns.append((f"📤 ส่งอนุมัติ {str(r['claim_id'])[-4:]}", f"ส่งอนุมัติเบิก {r['claim_id']}"))
        return [flex.secretary_info_card(f"🧾 สรุปบิลเดือน {s_data['month']}", "แยกตามหมวดหมู่อัตโนมัติ", lines, msg_buttons=btns)]

    if raw.startswith("ส่งอนุมัติเบิก"):
        deny = await _require_sec()
        if deny:
            return deny
        cid = raw[len("ส่งอนุมัติเบิก"):].strip().upper()
        if not cid:
            return [flex.text_message("ระบุรหัสรายการเบิกด้วยครับ เช่น ส่งอนุมัติเบิก EX-...")]
        try:
            claim = await db.submit_expense_claim(cid, user, line_user_id=line_user_id)
        except db.ExpenseClaimError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        return [flex.text_message(
            f"✅ ส่งรายการเบิก {claim['claim_id']} เพื่ออนุมัติแล้ว\n"
            f"🏪 {claim.get('merchant') or '-'} · ฿{_money(claim.get('total')):,.2f} · {db.EXPENSE_STATUS_TH.get(claim.get('status'), claim.get('status'))}"
        )]

    # 5. ตั้งเตือน / รายการเตือน / ลบเตือน
    if raw in ("รายการเตือน", "ดูเตือน", "เตือนของฉัน"):
        deny = await _require_sec()
        if deny:
            return deny
        rems = await list_reminders(user, status="pending", limit=15)
        if not rems:
            lines = ["ไม่มีรายการเตือนที่รออยู่", "ตัวอย่าง: ตั้งเตือน พรุ่งนี้ 9 โมง โทรหาลูกค้าบ้านสวน"]
        else:
            lines = [f"• [{r['reminder_id']}] {str(r['due_at'])[:16].replace('T', ' ')} น. — {r['text']}" for r in rems]
        return [flex.secretary_info_card("⏰ รายการตั้งเตือน", "พิมพ์ 'ตั้งเตือน <เวลา> <เรื่อง>' หรือ 'ลบเตือน <รหัส>'", lines)]

    if re.match(r"^(?:ตั้งเตือน|เตือนฉัน|เตือนด้วย|ช่วยเตือน)\s+.+", raw):
        deny = await _require_sec()
        if deny:
            return deny
        try:
            rem = await create_reminder(raw, user, line_user_id, settings=settings)
            return [flex.text_message(
                f"⏰ ตั้งเตือนเรียบร้อยแล้ว! ({rem['reminder_id']})\n"
                f"📌 {rem['text']}\n"
                f"🕒 {str(rem['due_at'])[:16].replace('T', ' ')} น. (UTC+7)"
            )]
        except SecretaryError as exc:
            return [flex.text_message("⚠️ " + exc.message)]

    m_del_rem = re.match(r"^ลบเตือน\s+(RM[A-Z0-9]+)$", raw, re.I)
    if m_del_rem:
        try:
            await cancel_reminder(m_del_rem.group(1), user)
            return [flex.text_message(f"🗑️ ลบรายการเตือน {m_del_rem.group(1).upper()} แล้วครับ")]
        except SecretaryError as exc:
            return [flex.text_message("⚠️ " + exc.message)]

    # 6. ให้จำ / จำไว้ว่า / ความจำของฉัน / ลืม
    if raw in ("ความจำของฉัน", "ดูความจำ", "ให้จำอะไรไว้บ้าง"):
        deny = await _require_sec()
        if deny:
            return deny
        notes = await list_notes(user, limit=20)
        if not notes:
            lines = ["ยังไม่มีบันทึกความจำครับ", "ตัวอย่าง: จำไว้ว่า ร้านกาแฟบ้านสวนชอบสีเขียว"]
        else:
            lines = [f"• [{n['note_id']}] {n['text']}" for n in notes]
        return [flex.secretary_info_card("💡 ความจำส่วนตัวของคุณ", "AI จะนำความจำเหล่านี้ไปใช้ตอบคำถามให้อัตโนมัติ (ลบพิมพ์: ลืม <รหัส>)", lines)]

    m_note = re.match(r"^(?:จำไว้ว่า|ให้จำว่า|ให้จำ|จดไว้ว่า)\s+(.+)$", raw)
    if m_note:
        deny = await _require_sec()
        if deny:
            return deny
        try:
            n = await add_note(user, m_note.group(1), line_user_id)
            return [flex.text_message(f"💡 จำไว้ให้แล้วครับ ({n['note_id']}):\n「{n['text']}」\nครั้งหน้าถาม AI ได้เลยครับ")]
        except SecretaryError as exc:
            return [flex.text_message("⚠️ " + exc.message)]

    m_forget = re.match(r"^ลืม\s+(NT[A-Z0-9]+)$", raw, re.I)
    if m_forget:
        try:
            await delete_note(user, m_forget.group(1))
            return [flex.text_message(f"🗑️ ลบความจำ {m_forget.group(1).upper()} แล้วครับ")]
        except SecretaryError as exc:
            return [flex.text_message("⚠️ " + exc.message)]

    # 7. งานค้าง
    if raw in ("งานค้าง", "เช็คงานค้าง", "เช็กงานค้าง"):
        deny = await _require_sec()
        if deny:
            return deny
        t = await get_pending_tasks(user)
        lines: list[str] = []
        if t["unsigned_docs"]:
            lines.append(f"✍️ เอกสารรอเซ็น ({len(t['unsigned_docs'])})")
            for d in t["unsigned_docs"][:4]:
                lines.append(f"  - {d['doc_id']} {d['customer']} ({d['status']})")
        if t["ar_overdue"]:
            lines.append(f"💳 ลูกหนี้ครบกำหนด/ค้างชำระ ({len(t['ar_overdue'])})")
            for a in t["ar_overdue"][:4]:
                lines.append(f"  - {a['customer']} ฿{_fmt_money(a['balance'])} (ครบ {a['due_date']})")
        if t["pending_shipments"]:
            lines.append(f"📦 งานจัดส่งค้าง ({len(t['pending_shipments'])})")
            for sh in t["pending_shipments"][:4]:
                lines.append(f"  - {sh['ref']} {sh['customer']} ({sh['status']})")
        if t["reminders"]:
            lines.append(f"⏰ เตือนที่รออยู่ ({len(t['reminders'])})")
            for r in t["reminders"][:3]:
                lines.append(f"  - {str(r['due_at'])[5:16].replace('T', ' ')} {r['text']}")
        if not lines:
            lines = ["🎉 เยี่ยมมาก! ตอนนี้ไม่มีงานค้างในระบบครับ"]
        return [flex.secretary_info_card(f"✅ งานค้างของคุณ ({t['total_count']} รายการ)", "กรองตามสาขาและสิทธิ์ของคุณ", lines)]

    # 8. สรุปเช้า
    if raw in ("สรุปเช้า", "สรุปงานเช้า"):
        deny = await _require_sec()
        if deny:
            return deny
        m = await get_morning_summary(user)
        lines = [
            f"📅 วันที่ {m['date']} · คุณ{m['user_name']}",
            f"📌 งานค้างรวม: {m['pending_total']} รายการ (รอเซ็น {m['unsigned_count']}, ลูกหนี้ {m['ar_overdue_count']}, จัดส่ง {m['shipments_count']})",
        ]
        if m["today_reminders"]:
            lines.append("⏰ เตือนวันนี้:")
            for r in m["today_reminders"][:4]:
                lines.append(f"  - {str(r['due_at'])[11:16]} น. {r['text']}")
        if m["today_trips"]:
            lines.append("🚗 แผนเดินทางวันนี้:")
            for tr in m["today_trips"][:4]:
                lines.append(f"  - {tr.get('customer') or '-'} ({tr.get('province') or '-'})")
        if m["active_promos"]:
            lines.append("🔥 โปรโมชั่นวันนี้:")
            for pr in m["active_promos"][:3]:
                lines.append(f"  - {pr['title']} ฿{_fmt_money(pr['price'])}")
        return [flex.secretary_info_card("☀️ สรุปเช้าส่วนตัว", "ตอบกลับทันที (ไม่เสียโควตา Push)", lines, msg_buttons=[("✅ ดูงานค้าง", "งานค้าง"), ("⏰ รายการเตือน", "รายการเตือน")])]

    # 9. รายงานสัปดาห์
    if raw in ("รายงานสัปดาห์", "รายงานสัปดาห์นี้", "สรุปสัปดาห์"):
        deny = await _require_sec()
        if deny:
            return deny
        w = await get_weekly_report(user)
        lines = [
            f"📅 ช่วง {w['start_date']} ถึง {w['end_date']}",
            f"💰 ยอดขาย (ตัดสต็อก): ฿{_fmt_money(w['sales_total'])} ({w['sales_count']} รายการ)",
            f"📄 ใบเสนอราคาที่สร้าง: {w['quotes_count']} ใบ (รวม ฿{_fmt_money(w['quotes_total'])})",
            f"✍️ เอกสารเซ็นครบ 2 ฝ่าย: {w['signed_count']} ฉบับ",
            f"🧾 บิลที่เก็บไว้: {w['receipts_count']} บิล (รวม ฿{_fmt_money(w['receipts_total'])})",
        ]
        return [flex.secretary_info_card("📊 รายงานสรุปรายสัปดาห์", "ข้อมูลจริงจากระบบตามสิทธิ์และสาขาของคุณ", lines)]

    # 10. จัดโปรสินค้า
    if raw in ("จัดโปรสินค้า", "แนะนำจัดโปร", "ตัวไหนควรจัดโปรดี"):
        deny = await _require_sec()
        if deny:
            return deny
        p = await get_promo_suggestions(user, base_url=base)
        lines = []
        for it in p["items"]:
            lines.append(f"• {it['name']} ({it['sku']}) — คงเหลือ {it['stock']:g} {it['unit']} · ขาย 30 วัน: {it['sold_30d']:g} · แนะนำโปร ฿{_fmt_money(it['suggested_promo'])}")
        if not lines:
            lines = ["ยังไม่มีสินค้าคงเหลือที่เข้าเกณฑ์แนะนำจัดโปรครับ"]
        pairs = await get_bundle_pair_suggestions(user, settings)
        can_manage = user.get("role") == "admin" or permissions.can(user, "promo.manage")
        lines.append("")
        lines.append("🧩 คู่แนะนำจัดชุด")
        msg_btns: list[tuple[str, str]] = []
        if not pairs:
            lines.append("ยังไม่พบคู่สินค้าที่แนะนำจัดชุดครับ")
        for i, pr in enumerate(pairs, 1):
            a, b = pr["items"]
            sets = f" · จัดได้ {pr['available_sets']:,} ชุด" if pr.get("available_sets") is not None else ""
            lines.append(
                f"{i}) {a['name']} ({a['sku']}) + {b['name']} ({b['sku']})\n"
                f"   {pr['reason']}\n"
                f"   ปกติรวม ฿{_fmt_money(pr['normal_total'])} → ราคาชุดแนะนำ ฿{_fmt_money(pr['bundle_price'])} "
                f"(ประหยัด ฿{_fmt_money(pr['saving'])} / {pr['saving_pct']:g}%){sets}"
            )
            if can_manage:
                msg_btns.append((f"📦 สร้างโปรชุด {i}", pr["command"]))
        if pairs and can_manage:
            lines.append("กดปุ่มด้านล่าง หรือพิมพ์ เช่น " + pairs[0]["command"])
        elif pairs:
            lines.append("สร้างโปรชุดได้ที่หน้าจัดการโปรโมชั่น (ต้องมีสิทธิ์จัดการโปรโมชั่น)")
        uri_btns = [("🔥 เปิดหน้าจัดการโปรโมชั่น", p["promo_admin_url"])] if p["promo_admin_url"].startswith("https://") else []
        return [flex.secretary_info_card("🔥 แนะนำสินค้าควรจัดโปร", "สินค้าค้างสต็อก + คู่แนะนำจัดชุด", lines,
                                         uri_buttons=uri_btns, msg_buttons=msg_btns or None)]

    if raw.startswith("สร้างโปรชุด"):
        deny = await _require_sec()
        if deny:
            return deny
        try:
            res = await create_bundle_promo_from_command(user, raw)
        except SecretaryError as exc:
            if exc.status_code == 403 and base.startswith("https://"):
                return [flex.secretary_info_card("⛔ สร้างโปรชุดไม่ได้", exc.message, ["สร้างโปรชุดได้ที่หน้าจัดการโปรโมชั่น"],
                                                 uri_buttons=[("🔥 เปิดหน้าจัดการโปรโมชั่น", f"{base}/admin/promotions")])]
            return [flex.text_message(exc.message)]
        except Exception as exc:
            msg = getattr(exc, "message", None) or "สร้างโปรชุดไม่สำเร็จ"
            return [flex.text_message("⚠️ " + str(msg))]
        rec = res["promotion"]
        names = " + ".join(f"{r['name']} ({r['sku']})" for r in res["items"])
        pct = round(res["saving"] / res["normal_total"] * 100, 1) if res["normal_total"] > 0 else 0
        lines = [
            f"รหัสโปร: {rec['promo_id']}",
            f"สินค้า: {names}",
            f"ราคาปกติรวม ฿{_fmt_money(res['normal_total'])}",
            f"ราคาชุด ฿{_fmt_money(res['bundle_price'])} (ประหยัด ฿{_fmt_money(res['saving'])} / {pct:g}%)",
            f"ระยะเวลา: {rec['start_date']} ถึง {rec['end_date']}",
        ]
        uri_btns = [("🔥 เปิดหน้าจัดการโปรโมชั่น", f"{base}/admin/promotions")] if base.startswith("https://") else []
        lines.append("สถานะ: ฉบับร่าง — ยังไม่แสดงให้พนักงานเห็น จนกว่าจะเผยแพร่ที่หน้าโปรโมชั่น")
        return [flex.secretary_info_card("📦 สร้างโปรชุดฉบับร่างแล้ว", "ตรวจสอบ แก้ไข และเผยแพร่ได้ที่หน้าโปรโมชั่น", lines, uri_buttons=uri_btns)]

    # 11. หาไฟล์
    if raw == "หาไฟล์":
        return [flex.text_message("🔍 พิมพ์คำค้นต่อท้ายได้เลยครับ เช่น:\n• หาไฟล์ ร้านกาแฟบ้านสวน\n• หาไฟล์ รอนด้า\n• หาไฟล์ QT-")]
    if raw.startswith("หาไฟล์ "):
        deny = await _require_sec()
        if deny:
            return deny
        q = raw[len("หาไฟล์ "):].strip()
        found = await search_files(user, q, base_url=base)
        if not found:
            return [flex.text_message(f"🔍 ไม่พบไฟล์หรือเอกสารที่ตรงกับ '{q}' ครับ")]
        lines = [f"• [{f['kind']}] {f['title']} ({f['meta']})" for f in found[:8]]
        uri_btns = [(f"{f['kind']}: {f['title'][:22]}", f["url"]) for f in found[:4] if str(f.get("url") or "").startswith("https://")]
        return [flex.secretary_info_card(f"🔍 ผลค้นหาไฟล์: {q}", f"พบ {len(found)} รายการ", lines, uri_buttons=uri_btns)]

    # 12. ไฟล์ที่อนุมัติ
    if raw in ("ไฟล์ที่อนุมัติ", "เอกสารที่เซ็นครบ", "เอกสารอนุมัติแล้ว"):
        deny = await _require_sec()
        if deny:
            return deny
        docs = await list_approved_files(user, base_url=base)
        if not docs:
            lines = ["ยังไม่มีเอกสารที่เซ็นครบ 2 ฝ่ายครับ"]
            uri_btns = []
        else:
            lines = [f"• {d['title']} ({d['meta']})" for d in docs[:10]]
            uri_btns = [(f"📄 {d['title'][:26]}", d["url"]) for d in docs[:4] if str(d.get("url") or "").startswith("https://")]
        return [flex.secretary_info_card("📁 ไฟล์ที่อนุมัติ / เซ็นครบแล้ว", "กดเพื่อเปิดดูหรือพิมพ์ PDF ที่มีลายเซ็น 2 ฝ่าย", lines, uri_buttons=uri_btns)]

    # 13. ดูแลลูกค้า
    if raw in ("ดูแลลูกค้า", "ลูกค้าที่ควรติดตาม", "ลูกค้าคนไหนรอนานสุด"):
        deny = await _require_sec()
        if deny:
            return deny
        cc = await get_customer_care(user)
        lines: list[str] = []
        if cc["overdue"]:
            lines.append(f"⚠️ ลูกหนี้ค้างเกินกำหนด ({len(cc['overdue'])} ราย):")
            for o in cc["overdue"][:4]:
                lines.append(f"  - {o['customer']} ฿{_fmt_money(o['balance'])} (ครบ {o['due_date']})")
        if cc["inactive"]:
            lines.append(f"🕒 ไม่มีใบเสนอราคา/บิลเกิน {cc['inactive_days']} วัน ({len(cc['inactive'])} ราย):")
            for c in cc["inactive"][:4]:
                lines.append(f"  - {c['customer']} (ล่าสุด: {c['last_activity']})")
        if not lines:
            lines = ["ยังไม่มีลูกค้าค้างชำระหรือห่างหายในสาขาของคุณครับ"]
        lines.append("💬 ตัวอย่างข้อความทักติดตาม (คัดลอกส่งเองได้):")
        lines.append(cc["suggested_draft"])
        return [flex.secretary_info_card("🤝 ดูแลลูกค้า & ติดตามยอด", "ระบบช่วยร่างข้อความให้ (ไม่ส่งหาลูกค้าอัตโนมัติ)", lines)]

    # 14. วิธีใช้กลุ่มงาน
    if raw == "วิธีใช้กลุ่มงาน":
        return [flex.text_message(
            "👥 วิธีใช้ฟีเจอร์กลุ่มงาน LINE:\n"
            "1. เชิญบอทเข้ากลุ่มงานที่ต้องการ\n"
            "2. ให้แอดมินพิมพ์ 'เปิดกลุ่มงาน' ในกลุ่มนั้น (บอทจะเก็บข้อความเฉพาะกลุ่มที่แอดมินเปิดเท่านั้น)\n"
            "3. พิมพ์ 'สรุปกลุ่ม' เพื่อให้ AI สรุปแชทและงานที่ต้องทำ\n"
            "4. พิมพ์ 'หาลิงก์' เพื่อดูลิงก์ล่าสุด 10 ลิงก์ หรือค้นหาลิงก์ตามคำค้น ผู้ส่ง และวันที่\n"
            "   • หาลิงก์ drive\n"
            "   • หาลิงก์ จาก Aor (ค้นชื่อผู้ส่งหรือชื่อผู้ใช้)\n"
            "   • หาลิงก์ drive จาก Aor สัปดาห์นี้ (แสดงสูงสุด 15 ลิงก์ล่าสุด)\n"
            "   • ใช้วันที่ได้: วันนี้, เมื่อวาน, สัปดาห์นี้, เดือนนี้ เช่น หาลิงก์ เมื่อวาน\n"
            "   • หาลิงก์ 01/01/2570 หรือ หาลิงก์ 01/01/2027\n"
            "   • หาลิงก์ 01/01/2570-07/01/2570 (ค้นช่วงวันที่)\n"
            "   หากชื่อผู้ส่งมีหลายคำ ให้ใส่ในเครื่องหมายคำพูด เช่น หาลิงก์ จาก \"Aor Smith\"\n"
            "5. คำสั่งอื่นในกลุ่ม ให้ขึ้นต้นด้วย บอท / bot / AI เช่น AI ยอดขายวันนี้ หรือ bot รอนด้า "
            "(ข้อความที่ไม่ได้ขึ้นต้นแบบนี้ บอทจะไม่ตอบ)"
        )]

    return None


async def handle_line_contract_upload(
    data: bytes,
    filename: str,
    user: dict[str, Any],
    line_user_id: str,
    settings: Any,
    *,
    base_url: str = "",
) -> list[dict[str, Any]]:
    """Handle PDF or image uploaded in LINE when user is in เซ็นเอกสาร mode."""
    from app import flex

    pending = await esign.get_pending_upload(int(user["id"]), line_user_id)
    if not pending:
        return []
    await esign.clear_pending_upload(int(user["id"]), line_user_id)
    await branches.ensure_loaded()
    bcode = branches.default_branch_for_user(user) or branches.DEFAULT_BRANCH_CODE

    temp_id = "ES-" + secrets.token_hex(3).upper()
    if getattr(settings, "storage_upload_enabled", False):
        try:
            file_url, _path, mime = await storage.upload_esign_document(settings, temp_id, data, filename=filename)
        except storage.StorageError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
    else:
        return [flex.text_message("⚠️ ยังไม่ได้ตั้งค่า Supabase Storage สำหรับเก็บไฟล์เอกสาร กรุณาตั้งค่า SUPABASE_URL และ SUPABASE_SERVICE_ROLE_KEY")]

    doc = await esign.create_for_document(
        title=pending.get("title") or filename or "เอกสารสัญญา",
        customer_name=pending.get("customer_name") or "ลูกค้า / คู่สัญญา",
        file_url=file_url,
        file_mime=mime,
        file_name=filename or "contract",
        branch_code=bcode,
        actor=user,
    )
    cust_url = esign.customer_sign_url(doc, base_url)
    int_url = esign.internal_sign_url(doc, base_url)
    return [
        flex.esign_card(doc, customer_url=cust_url, internal_url=int_url),
        flex.text_message(f"✅ อัปโหลดเอกสาร {doc['doc_id']} เรียบร้อยแล้ว!\n🔗 ลิงก์ให้ลูกค้าเซ็น:\n{cust_url}"),
    ]


# ==================================================================
# UO-63: bundle pair suggestions (คู่แนะนำจัดชุด) and bundle draft creation
# ==================================================================
_PAIR_COMPLEMENTS: list[tuple[tuple[str, ...], tuple[str, ...], str]] = [
    (("สุขภัณฑ์", "ชักโครก", "โถสุขภัณฑ์", "toilet"), ("ฉีดชำระ", "สายฉีด", "ฝักบัว", "อ่างล้างหน้า", "อ่างล้าง", "ก๊อก"), "สุขภัณฑ์กับอุปกรณ์ห้องน้ำที่ใช้คู่กัน"),
    (("กระเบื้อง", "tile"), ("กาวยาแนว", "ยาแนว", "กาวซีเมนต์", "ปูนซีเมนต์ขาว"), "กระเบื้องกับวัสดุติดตั้ง"),
    (("อ่างอาบน้ำ", "bathtub"), ("ก๊อก", "ฝักบัว", "สะดืออ่าง"), "อ่างอาบน้ำกับก๊อก/ฝักบัว"),
]


def nice_bundle_price(total: float, discount: float = 0.08) -> float:
    """Discount the normal total (default 8%, within 5-10%) and round down to a nice number."""
    import math

    if total <= 0:
        return 0.0
    raw = total * (1.0 - discount)
    step = 10 if raw >= 1000 else (5 if raw >= 100 else 1)
    nice = math.floor(raw / step) * step
    # Keep the discount within 5-10% when rounding allows it.
    if nice <= 0 or (total - nice) / total > 0.10:
        nice = math.ceil(total * 0.90 / step) * step
    if (total - nice) / total < 0.05:
        lower = math.floor(total * 0.95 / step) * step
        if lower > 0 and (total - lower) / total <= 0.10:
            nice = lower
    return float(nice)


async def _visible_stock_by_product(user: dict[str, Any]) -> dict[int, int] | None:
    """Available stock per product in the user's visible warehouses. None means all warehouses."""
    await permissions.ensure_loaded()
    ids: list[int] | None = None
    if user.get("role") != "admin":
        vis = permissions.visible_warehouse_codes(user)
        if vis is not None:
            rows = await db.list_warehouses(include_quarantine=True)
            ids = [int(w["id"]) for w in rows if str(w["code"]).upper() in vis]
        elif user.get("role") == "sales":
            ids = [int(w["id"]) for w in await db.list_user_assigned_warehouses(int(user["id"]))]
    sql = (
        "SELECT i.product_id, COALESCE(SUM(i.available_qty), 0) AS avail "
        "FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id "
        "WHERE w.is_active AND upper(w.code) <> 'WH-RTN'"
    )
    params: tuple[Any, ...] = ()
    if ids is not None:
        if not ids:
            return {}
        sql += " AND i.warehouse_id = ANY(%s)"
        params = (ids,)
    rows = await db.fetch_all(sql + " GROUP BY i.product_id", params)
    return {int(r["product_id"]): max(0, int(r["avail"] or 0)) for r in rows}


async def get_bundle_pair_suggestions(
    user: dict[str, Any], settings: Any = None, *, limit: int = 4
) -> list[dict[str, Any]]:
    from itertools import combinations

    stock = await _visible_stock_by_product(user)
    rows = await db.fetch_all(
        """
        SELECT p.id, p.sku, p.name, p.sale_price, p.unit, c.name AS category
        FROM products p LEFT JOIN categories c ON c.id = p.category_id
        WHERE p.is_active = TRUE
        """
    )
    prods = {int(r["id"]): r for r in rows}
    scores: dict[tuple[int, int], dict[str, Any]] = {}

    def add_basket(pids: set[int], weight: float, source: str) -> None:
        pids = {p for p in pids if p in prods}
        if len(pids) < 2 or len(pids) > 30:
            return
        for a, b in combinations(sorted(pids), 2):
            s = scores.setdefault((a, b), {"count": 0.0, "sources": set()})
            s["count"] += weight
            s["sources"].add(source)

    # 1) OUT movements sharing a reference number.
    try:
        mv = await db.fetch_all(
            """
            SELECT ref_no, array_agg(DISTINCT product_id) AS pids
            FROM stock_movements
            WHERE movement_type = 'OUT' AND COALESCE(ref_no, '') <> ''
              AND created_at >= NOW() - INTERVAL '180 days'
            GROUP BY ref_no
            """
        )
        for r in mv:
            add_basket({int(x) for x in (r["pids"] or [])}, 2.0, "เอกสารเดียวกัน")
    except Exception:
        log.debug("pair ref_no query skipped", exc_info=True)

    # 2) Same day, same user OUT movements.
    try:
        mv = await db.fetch_all(
            """
            SELECT created_by, (created_at AT TIME ZONE 'Asia/Bangkok')::date AS d,
                   array_agg(DISTINCT product_id) AS pids
            FROM stock_movements
            WHERE movement_type = 'OUT' AND created_at >= NOW() - INTERVAL '180 days'
            GROUP BY created_by, (created_at AT TIME ZONE 'Asia/Bangkok')::date
            """
        )
        for r in mv:
            add_basket({int(x) for x in (r["pids"] or [])}, 1.0, "ขายวันเดียวกัน")
    except Exception:
        log.debug("pair same-day query skipped", exc_info=True)

    # 3) Quotation line items.
    try:
        for q in (await quotes.latest_quotes()).values():
            if q.get("deleted") or q.get("status") in ("cancelled", "rejected"):
                continue
            pids = set()
            for it in q.get("items") or []:
                try:
                    if it.get("product_id"):
                        pids.add(int(it["product_id"]))
                except (TypeError, ValueError):
                    continue
            add_basket(pids, 2.0, "ใบเสนอราคาเดียวกัน")
    except Exception:
        log.debug("pair quote scan skipped", exc_info=True)

    def in_stock(pid: int) -> bool:
        return stock is None or stock.get(pid, 0) > 0

    ranked = sorted(
        ((k, v) for k, v in scores.items() if in_stock(k[0]) and in_stock(k[1])),
        key=lambda kv: (-kv[1]["count"], kv[0]),
    )
    pairs: list[dict[str, Any]] = []
    used: set[tuple[int, int]] = set()
    for (a, b), v in ranked[:limit]:
        used.add((a, b))
        pairs.append({"a": a, "b": b, "reason": "มักถูกซื้อด้วยกัน (" + ", ".join(sorted(v["sources"])) + ")",
                      "count": v["count"], "kind": "cooccurrence"})

    # 4) Category-complement fallback.
    if len(pairs) < limit:
        def text_of(p: dict[str, Any]) -> str:
            return f"{p.get('name') or ''} {p.get('category') or ''}".lower()

        for left, right, why in _PAIR_COMPLEMENTS:
            ls = [pid for pid, p in prods.items() if any(k in text_of(p) for k in left)
                  and not any(k in text_of(p) for k in right) and in_stock(pid)]
            rs = [pid for pid, p in prods.items() if any(k in text_of(p) for k in right) and in_stock(pid)]
            ls.sort(key=lambda pid: -(stock.get(pid, 0) if stock else 0))
            rs.sort(key=lambda pid: -(stock.get(pid, 0) if stock else 0))
            for a in ls[:2]:
                for b in rs[:1]:
                    key = (min(a, b), max(a, b))
                    if a == b or key in used:
                        continue
                    used.add(key)
                    pairs.append({"a": key[0], "b": key[1], "reason": why, "count": 0, "kind": "complement"})
                    if len(pairs) >= limit:
                        break
                if len(pairs) >= limit:
                    break
            if len(pairs) >= limit:
                break

    out: list[dict[str, Any]] = []
    for pr in pairs[:limit]:
        items = []
        total = 0.0
        sets: int | None = None
        for pid in (pr["a"], pr["b"]):
            p = prods[pid]
            price = _money(p.get("sale_price"))
            total += price
            avail = stock.get(pid, 0) if stock is not None else None
            if avail is not None:
                sets = avail if sets is None else min(sets, avail)
            items.append({"product_id": pid, "sku": p.get("sku"), "name": p.get("name"),
                          "sale_price": price, "unit": p.get("unit") or "ชิ้น", "available_qty": avail})
        total = round(total, 2)
        bundle_price = nice_bundle_price(total)
        out.append({
            "items": items,
            "normal_total": total,
            "bundle_price": bundle_price,
            "saving": round(total - bundle_price, 2),
            "saving_pct": round((total - bundle_price) / total * 100, 1) if total > 0 else 0,
            "available_sets": sets,
            "reason": pr["reason"],
            "kind": pr["kind"],
            "command": f"สร้างโปรชุด {items[0]['sku']}+{items[1]['sku']} {bundle_price:g}",
        })

    # Optional Gemini re-ranking/explanations; deterministic result is kept on any failure.
    if out and settings is not None and len(out) > 1:
        try:
            listing = "\n".join(
                f"{i}. {x['items'][0]['name']} + {x['items'][1]['name']} ({x['reason']})" for i, x in enumerate(out, 1)
            )
            ans = await call_gemini_text(
                "จัดลำดับคู่สินค้าที่เหมาะจัดเป็นชุดโปรโมชั่น จากน่าสนใจมากไปน้อย "
                "ตอบเป็นตัวเลขลำดับคั่นด้วยจุลภาคเท่านั้น เช่น 2,1,3\n" + listing,
                settings, timeout=6.0,
            )
            order = [int(n) for n in re.findall(r"\d+", str(ans or ""))]
            if sorted(set(order)) == list(range(1, len(out) + 1)) and len(order) == len(out):
                out = [out[i - 1] for i in order]
        except Exception:
            log.debug("gemini pair ranking skipped", exc_info=True)
    return out


async def create_bundle_promo_from_command(user: dict[str, Any], text: str) -> dict[str, Any]:
    from app import sales_suite

    await permissions.ensure_loaded()
    if not (user.get("role") == "admin" or permissions.can(user, "promo.manage")):
        raise SecretaryError("⛔ บัญชีนี้ไม่มีสิทธิ์สร้างโปรโมชั่น (ต้องมีสิทธิ์จัดการโปรโมชั่น)", 403)
    body = text[len("สร้างโปรชุด"):].strip()
    m = re.match(r"^(\S+(?:\s*\+\s*\S+)+)(?:\s+([\d,]+(?:\.\d+)?))?$", body)
    if not m:
        raise SecretaryError("รูปแบบไม่ถูกต้องครับ เช่น สร้างโปรชุด SKU-101+SKU-201 25")
    skus = [s.strip().upper() for s in m.group(1).split("+") if s.strip()]
    rows = await db.fetch_all(
        "SELECT id, sku, name, sale_price FROM products WHERE upper(sku) = ANY(%s) AND is_active = TRUE", (skus,)
    )
    by_sku = {str(r["sku"]).upper(): r for r in rows}
    missing = [s for s in skus if s not in by_sku]
    if missing:
        raise SecretaryError("ไม่พบสินค้า: " + ", ".join(missing), 404)
    chosen = [by_sku[s] for s in dict.fromkeys(skus)]
    if len(chosen) < 2:
        raise SecretaryError("โปรชุดต้องมีสินค้าอย่างน้อย 2 รายการครับ")
    total = round(sum(_money(r.get("sale_price")) for r in chosen), 2)
    price = float(m.group(2).replace(",", "")) if m.group(2) else nice_bundle_price(total)
    if price <= 0:
        raise SecretaryError("ราคาชุดต้องมากกว่า 0")
    today = _now_bkk().date()
    rec = await sales_suite.create_promotion(user, {
        "title": "ชุด " + " + ".join(str(r["name"]) for r in chosen)[:140],
        "promo_type": "bundle",
        "items": [{"product_id": int(r["id"]), "qty": 1} for r in chosen],
        "bundle_price": price,
        "start_date": today.isoformat(),
        "end_date": (today + timedelta(days=30)).isoformat(),
        "conditions": "สร้างจากคำแนะนำจัดโปรสินค้า",
        "status": "draft",
    })
    return {"promotion": rec, "normal_total": total, "bundle_price": price,
            "saving": round(total - price, 2), "items": chosen}
