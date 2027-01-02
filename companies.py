"""UO-69: Multi-company bill headers stored in chatbot_logs (no SQL migrations).

Event: company_cfg  {"companies": [ ... ]}  (latest row wins).
Company 1 (COMP-01) is seeded from existing quote_profile or HOUSE CERAMIC defaults.
Each company has its own Thai/English name, 13-digit Thai Tax ID (checksum validated),
head-office/branch code, address, phone, https logo URL, VAT registration flag, and
optional document running-number prefix so each company maintains separate numbering.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from app import branches, db

log = logging.getLogger("stockbot.companies")

COMPANY_CFG_EVENT = "company_cfg"
DEFAULT_COMPANY_ID = "COMP-01"
BKK = timezone(timedelta(hours=7))

SEED_COMPANY: dict[str, Any] = {
    "company_id": DEFAULT_COMPANY_ID,
    "name_th": "บจก. เฮ้าส์ เซรามิก",
    "name_en": "HOUSE CERAMIC CO.,LTD.",
    "tax_id": "0115560005354",
    "branch_type": "head_office",
    "branch_code": "00000",
    "address": "699/83 หมู่ 10 หมู่บ้านไลบรารี่ทาวน์ ต.ในคลองบางปลากด อ.พระสมุทรเจดีย์ จ.สมุทรปราการ",
    "phone": "",
    "email": "",
    "website": "",
    "logo_url": "",
    "vat_registered": True,
    "doc_prefix": "",
    "is_default": True,
    "is_active": True,
}

_loaded = False
_companies: dict[str, dict[str, Any]] = {DEFAULT_COMPANY_ID: dict(SEED_COMPANY)}
write_lock = asyncio.Lock()


class CompanyError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now_iso() -> str:
    return datetime.now(BKK).isoformat(timespec="seconds")


def _clean_text(raw: Any, limit: int = 200) -> str:
    s = re.sub(r"[\r\n]+", " ", str(raw or "")).strip()
    return s[:limit]


def _clean_multiline(raw: Any, limit: int = 500) -> str:
    return str(raw or "").strip()[:limit]


def validate_thai_tax_id(raw: Any, *, required: bool = True) -> str:
    digits = re.sub(r"[\s\-]+", "", str(raw or "").strip())
    if not digits:
        if required:
            raise CompanyError("กรุณาระบุเลขประจำตัวผู้เสียภาษี 13 หลัก")
        return ""
    if not re.fullmatch(r"\d{13}", digits):
        raise CompanyError("เลขประจำตัวผู้เสียภาษีต้องเป็นตัวเลข 13 หลัก")
    total = sum(int(digits[i]) * (13 - i) for i in range(12))
    check = (11 - (total % 11)) % 10
    if check != int(digits[12]):
        raise CompanyError("เลขประจำตัวผู้เสียภาษี 13 หลักไม่ถูกต้อง (Checksum ไม่ผ่าน)")
    return digits


def _clean_logo_url(raw: Any) -> str:
    url = str(raw or "").strip()[:1000]
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise CompanyError("ลิงก์โลโก้ต้องขึ้นต้นด้วย https:// เท่านั้น")
    return url


def _clean_doc_prefix(raw: Any) -> str:
    s = re.sub(r"[^A-Za-z0-9]", "", str(raw or "").strip().upper())[:8]
    return s


def _clean_branch_code(branch_type: str, raw: Any) -> tuple[str, str]:
    bt = "branch" if str(branch_type or "").strip().lower() == "branch" else "head_office"
    if bt == "head_office":
        return "head_office", "00000"
    digits = re.sub(r"\D", "", str(raw or "").strip())
    if not digits:
        raise CompanyError("กรุณาระบุรหัสสาขา 5 หลัก (เช่น 00001)")
    if len(digits) > 5:
        raise CompanyError("รหัสสาขาต้องไม่เกิน 5 หลัก")
    code = digits.zfill(5)
    if code == "00000":
        return "head_office", "00000"
    return "branch", code


def branch_label(comp: dict[str, Any]) -> str:
    if comp.get("branch_type") == "branch" and comp.get("branch_code") and comp.get("branch_code") != "00000":
        return f"สาขาที่ {comp['branch_code']}"
    return "สำนักงานใหญ่"


def _normalize_company(raw: dict[str, Any]) -> dict[str, Any]:
    cid = re.sub(r"[^A-Za-z0-9_-]", "", str(raw.get("company_id") or "").strip().upper())[:24]
    if not cid:
        cid = DEFAULT_COMPANY_ID
    bt = "branch" if str(raw.get("branch_type") or "").lower() == "branch" else "head_office"
    bc = str(raw.get("branch_code") or ("00000" if bt == "head_office" else "00001")).strip()[:5].zfill(5)
    if bt == "head_office":
        bc = "00000"
    return {
        "company_id": cid,
        "name_th": _clean_text(raw.get("name_th") or SEED_COMPANY["name_th"], 200),
        "name_en": _clean_text(raw.get("name_en") or "", 200),
        "tax_id": re.sub(r"[\s\-]+", "", str(raw.get("tax_id") or ""))[:20],
        "branch_type": bt,
        "branch_code": bc,
        "address": _clean_multiline(raw.get("address") or "", 500),
        "phone": _clean_text(raw.get("phone") or "", 60),
        "email": _clean_text(raw.get("email") or "", 200),
        "website": _clean_text(raw.get("website") or "", 200),
        "logo_url": str(raw.get("logo_url") or "").strip()[:1000],
        "vat_registered": bool(raw.get("vat_registered", True)),
        "doc_prefix": _clean_doc_prefix(raw.get("doc_prefix") or ""),
        "is_default": bool(raw.get("is_default", False)),
        "is_active": bool(raw.get("is_active", True)),
        "updated_at": str(raw.get("updated_at") or ""),
        "updated_by": str(raw.get("updated_by") or ""),
    }


def reset_cache() -> None:
    global _loaded, _companies
    _loaded = False
    _companies = {DEFAULT_COMPANY_ID: dict(SEED_COMPANY)}


async def _seed_from_quote_profile() -> dict[str, Any]:
    seed = dict(SEED_COMPANY)
    try:
        rows = await db._rows_of_type("quote_profile")
        if rows:
            prof = rows[-1] if isinstance(rows[-1], dict) else {}
            if prof.get("company_name"):
                seed["name_th"] = _clean_text(prof["company_name"], 200)
            if prof.get("company_name_en"):
                seed["name_en"] = _clean_text(prof["company_name_en"], 200)
            if prof.get("tax_id"):
                digits = re.sub(r"[\s\-]+", "", str(prof["tax_id"]))
                if re.fullmatch(r"\d{13}", digits):
                    seed["tax_id"] = digits
            if prof.get("address"):
                seed["address"] = _clean_multiline(prof["address"], 500)
            if prof.get("phone"):
                seed["phone"] = _clean_text(prof["phone"], 60)
            if prof.get("email"):
                seed["email"] = _clean_text(prof["email"], 200)
            if prof.get("website"):
                seed["website"] = _clean_text(prof["website"], 200)
            if prof.get("logo_url") and str(prof["logo_url"]).startswith("https://"):
                seed["logo_url"] = str(prof["logo_url"]).strip()[:1000]
    except Exception as exc:
        log.debug("seed_from_quote_profile skipped: %s", exc)
    return seed


async def ensure_loaded(force: bool = False) -> None:
    global _loaded, _companies
    if _loaded and not force:
        return
    try:
        rows = await db.fetch_all(
            "SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 1",
            (COMPANY_CFG_EVENT,),
        )
    except Exception as exc:
        log.warning("companies.ensure_loaded failed: %s", exc)
        rows = []
    if rows:
        try:
            data = json.loads(rows[0]["raw_query"])
        except Exception:
            data = {}
        items = data.get("companies") if isinstance(data, dict) else None
        if isinstance(items, list) and items:
            loaded: dict[str, dict[str, Any]] = {}
            for raw in items:
                if isinstance(raw, dict):
                    c = _normalize_company(raw)
                    loaded[c["company_id"]] = c
            if loaded:
                if not any(c.get("is_default") and c.get("is_active") for c in loaded.values()):
                    first_active = next((c for c in loaded.values() if c.get("is_active")), next(iter(loaded.values())))
                    first_active["is_default"] = True
                _companies = loaded
                _loaded = True
                return
    seed = await _seed_from_quote_profile()
    _companies = {DEFAULT_COMPANY_ID: seed}
    _loaded = True


def list_companies(*, include_inactive: bool = True) -> list[dict[str, Any]]:
    out = [
        dict(c, branch_label=branch_label(c))
        for c in _companies.values()
        if include_inactive or c.get("is_active", True)
    ]
    out.sort(key=lambda c: (not c.get("is_default"), not c.get("is_active"), c["company_id"]))
    return out


def get_company(company_id: str | None) -> dict[str, Any] | None:
    cid = str(company_id or "").strip().upper()
    if not cid:
        return None
    c = _companies.get(cid)
    return dict(c, branch_label=branch_label(c)) if c else None


def get_default_company() -> dict[str, Any]:
    for c in _companies.values():
        if c.get("is_default") and c.get("is_active", True):
            return dict(c, branch_label=branch_label(c))
    for c in _companies.values():
        if c.get("is_active", True):
            return dict(c, branch_label=branch_label(c))
    first = next(iter(_companies.values()))
    return dict(first, branch_label=branch_label(first))


def resolve_company(company_id: str | None = None, branch_code: str | None = None) -> dict[str, Any]:
    """Resolve company: explicit company_id > branch's default_company_id > global default company."""
    if company_id:
        c = get_company(company_id)
        if c:
            return c
    if branch_code:
        br = branches.get_branch(branch_code)
        if br and br.get("default_company_id"):
            c = get_company(br.get("default_company_id"))
            if c and c.get("is_active", True):
                return c
    return get_default_company()


def company_snapshot(comp: dict[str, Any]) -> dict[str, Any]:
    """Immutable snapshot embedded in quotes, POS sales, tax invoices, and wholesale docs."""
    return {
        "company_id": comp["company_id"],
        "name_th": comp["name_th"],
        "name_en": comp.get("name_en") or "",
        "tax_id": comp.get("tax_id") or "",
        "branch_type": comp.get("branch_type") or "head_office",
        "branch_code": comp.get("branch_code") or "00000",
        "branch_label": branch_label(comp),
        "address": comp.get("address") or "",
        "phone": comp.get("phone") or "",
        "email": comp.get("email") or "",
        "website": comp.get("website") or "",
        "logo_url": comp.get("logo_url") or "",
        "vat_registered": bool(comp.get("vat_registered", True)),
        "doc_prefix": comp.get("doc_prefix") or "",
    }


def doc_prefix_str(comp: dict[str, Any] | None, base_prefix: str) -> str:
    """Return '{doc_prefix}-{base_prefix}' if company has a custom doc_prefix, else '{base_prefix}'."""
    pref = _clean_doc_prefix((comp or {}).get("doc_prefix") or "")
    return f"{pref}-{base_prefix}" if pref else base_prefix


def to_quote_profile(comp: dict[str, Any], fallback_profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Convert a company or company_snapshot into the dict shape expected by quote_pdf / public-quote."""
    base = dict(fallback_profile or {})
    base.update({
        "company_id": comp.get("company_id") or DEFAULT_COMPANY_ID,
        "company_name": comp.get("name_th") or base.get("company_name") or SEED_COMPANY["name_th"],
        "company_name_en": comp.get("name_en") or "",
        "tax_id": comp.get("tax_id") or base.get("tax_id") or "",
        "branch_type": comp.get("branch_type") or "head_office",
        "branch_code": comp.get("branch_code") or "00000",
        "branch_label": comp.get("branch_label") or branch_label(comp),
        "address": comp.get("address") or base.get("address") or "",
        "phone": comp.get("phone") or base.get("phone") or "",
        "email": comp.get("email") or base.get("email") or "",
        "website": comp.get("website") or base.get("website") or "",
        "logo_url": comp.get("logo_url") if comp.get("logo_url") is not None else (base.get("logo_url") or ""),
        "vat_registered": bool(comp.get("vat_registered", True)),
        "doc_prefix": comp.get("doc_prefix") or "",
    })
    return base


async def _persist(actor: dict[str, Any]) -> None:
    payload = {"companies": list(_companies.values()), "updated_at": _now_iso()}
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (
            int(actor["id"]) if actor and actor.get("id") else None,
            actor.get("line_user_id") if actor else None,
            json.dumps(payload, ensure_ascii=False),
            COMPANY_CFG_EVENT,
        ),
    )


def _next_company_id() -> str:
    nums = []
    for cid in _companies:
        m = re.match(r"^COMP-(\d+)$", cid)
        if m:
            nums.append(int(m.group(1)))
    return f"COMP-{(max(nums) + 1 if nums else 1):02d}"


async def upsert_company(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    async with write_lock:
        await ensure_loaded(force=True)
        raw_id = str(fields.get("company_id") or "").strip().upper()
        is_new = not raw_id or raw_id not in _companies
        cid = _next_company_id() if is_new else raw_id
        cur = dict(_companies.get(cid) or {})

        name_th = _clean_text(fields.get("name_th") if "name_th" in fields else cur.get("name_th"), 200)
        if not name_th:
            raise CompanyError("กรุณาระบุชื่อบริษัท (ภาษาไทย)")

        tax_id = validate_thai_tax_id(
            fields.get("tax_id") if "tax_id" in fields else cur.get("tax_id"),
            required=True,
        )
        bt, bc = _clean_branch_code(
            fields.get("branch_type") if "branch_type" in fields else cur.get("branch_type", "head_office"),
            fields.get("branch_code") if "branch_code" in fields else cur.get("branch_code", "00000"),
        )
        logo_url = _clean_logo_url(fields.get("logo_url") if "logo_url" in fields else cur.get("logo_url", ""))
        doc_prefix = _clean_doc_prefix(fields.get("doc_prefix") if "doc_prefix" in fields else cur.get("doc_prefix", ""))

        # Non-default new companies should have a unique non-empty doc_prefix so running numbers never collide
        if is_new and not doc_prefix and len(_companies) >= 1:
            num_part = re.sub(r"\D", "", cid) or str(len(_companies) + 1)
            doc_prefix = f"C{int(num_part)}"

        for other_id, other in _companies.items():
            if other_id != cid and (other.get("doc_prefix") or "") == doc_prefix:
                raise CompanyError(
                    f"รหัสนำหน้าเอกสาร '{doc_prefix or '(ค่าว่าง)'}' ซ้ำกับบริษัท {other.get('name_th')} กรุณาตั้งรหัสใหม่ เช่น C2 หรือ HC2"
                )

        is_default = bool(fields.get("is_default", cur.get("is_default", False)))
        is_active = bool(fields.get("is_active", cur.get("is_active", True)))
        if is_default:
            is_active = True
            for other in _companies.values():
                other["is_default"] = False
        elif cur.get("is_default") and not is_default:
            # Keep default if no other default exists
            if not any(o.get("is_default") and oid != cid for oid, o in _companies.items()):
                is_default = True

        if not is_active and is_default:
            raise CompanyError("ไม่สามารถปิดการใช้งานบริษัทหลักได้ กรุณาตั้งบริษัทอื่นเป็นบริษัทหลักก่อน")

        rec = {
            "company_id": cid,
            "name_th": name_th,
            "name_en": _clean_text(fields.get("name_en") if "name_en" in fields else cur.get("name_en", ""), 200),
            "tax_id": tax_id,
            "branch_type": bt,
            "branch_code": bc,
            "address": _clean_multiline(fields.get("address") if "address" in fields else cur.get("address", ""), 500),
            "phone": _clean_text(fields.get("phone") if "phone" in fields else cur.get("phone", ""), 60),
            "email": _clean_text(fields.get("email") if "email" in fields else cur.get("email", ""), 200),
            "website": _clean_text(fields.get("website") if "website" in fields else cur.get("website", ""), 200),
            "logo_url": logo_url,
            "vat_registered": bool(fields.get("vat_registered", cur.get("vat_registered", True))),
            "doc_prefix": doc_prefix,
            "is_default": is_default,
            "is_active": is_active,
            "updated_at": _now_iso(),
            "updated_by": str(actor.get("username") or actor.get("id") or "") if actor else "",
        }
        _companies[cid] = rec
        await _persist(actor)
        return dict(rec, branch_label=branch_label(rec))


async def set_default_company(company_id: str, actor: dict[str, Any]) -> dict[str, Any]:
    async with write_lock:
        await ensure_loaded(force=True)
        cid = str(company_id or "").strip().upper()
        if cid not in _companies:
            raise CompanyError("ไม่พบบริษัทที่เลือก", 404)
        for k, c in _companies.items():
            c["is_default"] = (k == cid)
            if k == cid:
                c["is_active"] = True
                c["updated_at"] = _now_iso()
                c["updated_by"] = str(actor.get("username") or actor.get("id") or "") if actor else ""
        await _persist(actor)
        return dict(_companies[cid], branch_label=branch_label(_companies[cid]))


async def toggle_company_active(company_id: str, is_active: bool, actor: dict[str, Any]) -> dict[str, Any]:
    async with write_lock:
        await ensure_loaded(force=True)
        cid = str(company_id or "").strip().upper()
        if cid not in _companies:
            raise CompanyError("ไม่พบบริษัทที่เลือก", 404)
        c = _companies[cid]
        if not is_active:
            if c.get("is_default"):
                raise CompanyError("ไม่สามารถปิดการใช้งานบริษัทหลักได้ กรุณาตั้งบริษัทอื่นเป็นบริษัทหลักก่อน")
            active_count = sum(1 for x in _companies.values() if x.get("is_active", True))
            if active_count <= 1:
                raise CompanyError("ต้องมีบริษัทที่เปิดใช้งานอย่างน้อย 1 บริษัท")
        c["is_active"] = bool(is_active)
        c["updated_at"] = _now_iso()
        c["updated_by"] = str(actor.get("username") or actor.get("id") or "") if actor else ""
        await _persist(actor)
        return dict(c, branch_label=branch_label(c))
