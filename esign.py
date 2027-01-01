"""UO-57: E-Signature system for Quotations & Uploaded Contract Documents (PDF/Image).

Zero SQL migrations: all e-sign document records and pending LINE upload sessions are stored
in chatbot_logs using dedicated response_type tags.
Signature PNGs and contract PDFs/images are uploaded to Supabase Storage via app.storage.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from app import branches, db, quotes, storage

log = logging.getLogger(__name__)

BKK_TZ = timezone(timedelta(hours=7))

ESIGN_DOC_EVENT = "esign_doc"
ESIGN_PENDING_UPLOAD_EVENT = "esign_pending_upload"
REPAIR_EVENT = "esign_quote_repair_uo64"


DEFAULT_EXPIRY_DAYS = 30
MAX_SIGNATURE_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_CONTRACT_BYTES = 15 * 1024 * 1024  # 15 MB

STATUS_PENDING = "รอเซ็น"
STATUS_WAIT_CUSTOMER = "รอลูกค้าเซ็น"
STATUS_WAIT_INTERNAL = "รอฝั่งเราเซ็น"
STATUS_COMPLETE = "เซ็นครบ"


class ESignError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now_bkk() -> datetime:
    return datetime.now(BKK_TZ)


def _now_iso() -> str:
    return _now_bkk().isoformat(timespec="seconds")


def _compute_status(doc: dict[str, Any]) -> str:
    has_cust = bool(doc.get("customer_sig"))
    has_int = bool(doc.get("internal_sig"))
    if has_cust and has_int:
        return STATUS_COMPLETE
    if has_cust and not has_int:
        return STATUS_WAIT_INTERNAL
    if has_int and not has_cust:
        return STATUS_WAIT_CUSTOMER
    return STATUS_PENDING


def _is_expired(doc: dict[str, Any], now: datetime | None = None) -> bool:
    exp = str(doc.get("expires_at") or "").strip()
    if not exp:
        return False
    try:
        dt = datetime.fromisoformat(exp)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BKK_TZ)
        cur = now or _now_bkk()
        return cur > dt
    except Exception:
        return False


async def _load_all_docs(conn: Any = None) -> dict[str, dict[str, Any]]:
    rows = await db._rows_of_type(ESIGN_DOC_EVENT, conn)
    latest: dict[str, dict[str, Any]] = {}
    for d in rows:
        if isinstance(d, dict) and d.get("doc_id"):
            latest[str(d["doc_id"]).upper()] = d
    return latest


def _next_doc_id(latest: dict[str, dict[str, Any]]) -> str:
    nums = [int(k[2:]) for k in latest if k.startswith("ES") and k[2:].isdigit()]
    return f"ES{(max(nums) + 1 if nums else 1):05d}"


async def _append_doc(conn: Any, doc: dict[str, Any], actor: dict[str, Any] | None) -> None:
    await db._uo21_append(conn, ESIGN_DOC_EVENT, doc, actor, None)


def _clean_text(v: Any, limit: int = 200) -> str:
    return re.sub(r"[\r\n\t]+", " ", str(v or "")).strip()[:limit]


def decode_signature_data_url(data_url: str) -> bytes:
    """Decode base64 data URL (image/png, jpeg, webp) into raw image bytes."""
    raw = str(data_url or "").strip()
    if not raw:
        raise ESignError("กรุณาวาดลายเซ็นก่อนกดยืนยัน")
    if "," in raw and raw.lower().startswith("data:image/"):
        _hdr, b64 = raw.split(",", 1)
    else:
        b64 = raw
    try:
        img_bytes = base64.b64decode(b64, validate=True)
    except Exception:
        raise ESignError("รูปแบบข้อมูลลายเซ็นไม่ถูกต้อง") from None
    if not img_bytes or len(img_bytes) < 64:
        raise ESignError("ลายเซ็นว่างเปล่า กรุณาวาดลายเซ็นใหม่อีกครั้ง")
    if len(img_bytes) > MAX_SIGNATURE_BYTES:
        raise ESignError("ไฟล์ลายเซ็นมีขนาดใหญ่เกินกำหนด")
    if storage.detect_image_type(img_bytes) is None:
        raise ESignError("ไฟล์ลายเซ็นต้องเป็นรูปภาพ PNG/JPEG/WebP")
    return img_bytes


def customer_from_draft(dc: Any) -> dict[str, Any]:
    """Map a secretary draft customer (including legacy {'name': ...}) to quotation fields."""
    dc = dc if isinstance(dc, dict) else {}
    limits = {"company_name": 200, "project_name": 200, "contact_name": 200, "phone": 60,
              "email": 200, "address": 500, "tax_id": 30}
    out = {k: str(dc.get(k) or "").strip()[:n] or None for k, n in limits.items()}
    if not out["company_name"]:
        fallback = dc.get("name") or dc.get("contact_name") or "ลูกค้าทั่วไป"
        out["company_name"] = str(fallback).strip()[:200] or "ลูกค้าทั่วไป"
    return out


def _empty_customer(customer: Any) -> bool:
    return not quotes.customer_name(customer)


_repair_done = False


async def repair_legacy_quotes(*, force: bool = False) -> dict[str, Any]:
    """One-time, idempotent repair of secretary quotations and their e-sign documents."""
    global _repair_done
    if _repair_done and not force:
        return {"skipped": True, "quotes": 0, "docs": 0}

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await quotes._lock(conn)
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('esign_doc_lock'))")
            cur = await conn.execute(
                "SELECT id FROM chatbot_logs WHERE response_type = %s LIMIT 1", (REPAIR_EVENT,)
            )
            if await cur.fetchone():
                _repair_done = True
                return {"skipped": True, "quotes": 0, "docs": 0}

            all_q = quotes._latest_map(await db._rows_of_type(quotes.QUOTE_EVENT, conn))
            docs = await _load_all_docs(conn)
            drafts: dict[str, dict[str, Any]] = {}
            for d in await db._rows_of_type("sec_quote_draft", conn):
                if d.get("draft_id"):
                    drafts[str(d["draft_id"]).upper()] = d

            recovered_names: dict[str, str] = {}
            fixed_q = 0
            now = _now_iso()
            signed_qids = {
                str(d.get("quote_id") or "")
                for d in docs.values()
                if not d.get("deleted") and (d.get("customer_sig") or d.get("internal_sig"))
            }
            for draft in drafts.values():
                if draft.get("status") != "confirmed" or not draft.get("quote_id"):
                    continue
                qid = str(draft["quote_id"])
                q = all_q.get(qid)
                if not q or q.get("deleted"):
                    continue
                updated = dict(q)
                changed = False
                dc = draft.get("customer") if isinstance(draft.get("customer"), dict) else {}
                if _empty_customer(q.get("customer")) and quotes.customer_name(dc):
                    recovered = customer_from_draft(dc)
                    existing = dict(q.get("customer") or {})
                    for k, v in recovered.items():
                        if not existing.get(k) and v:
                            existing[k] = v
                    updated["customer"] = existing
                    if not updated.get("customer_id") and dc.get("customer_id"):
                        updated["customer_id"] = str(dc["customer_id"])[:40]
                    recovered_names[qid] = quotes.customer_name(existing)
                    changed = True

                # The same legacy confirmation also dropped the confirmed bill discount.
                # Restore it only when nobody signed and the quotation was never edited.
                draft_discount = float(draft.get("discount_value") or 0)
                qt = quotes.quote_totals(q)
                if (draft_discount > 0 and not float(qt.get("overall_discount_amount") or 0)
                        and q.get("last_event") == "create" and qid not in signed_qids
                        and q.get("items")):
                    restored = quotes.compute_totals(
                        q["items"], draft.get("discount_type") or "amount", draft_discount,
                        q.get("vat_mode") or draft.get("vat_mode") or "exclude",
                    )
                    if abs(float(restored["grand_total"]) - float(draft.get("grand_total") or 0)) < 0.01:
                        updated["totals"] = restored
                        changed = True

                if changed:
                    updated["last_event"] = "repair_customer"
                    updated["updated_at"] = quotes._now()
                    updated["updated_by"] = "system"
                    await db._uo21_append(conn, quotes.QUOTE_EVENT, updated, None, None)
                    all_q[qid] = updated
                    fixed_q += 1

            fixed_d = 0
            for did, d in docs.items():
                if d.get("deleted") or d.get("doc_type") != "quotation":
                    continue
                qid = str(d.get("quote_id") or "")
                q = all_q.get(qid)
                if not q:
                    continue
                updated = dict(d)
                grand = float(quotes.quote_totals(q).get("grand_total") or 0)
                changed = False
                if d.get("grand_total") is None or abs(float(d.get("grand_total") or 0) - grand) >= 0.005:
                    updated["grand_total"] = grand
                    changed = True
                cname = quotes.customer_name(q.get("customer"))
                old_name = str(d.get("customer_name") or "")
                if cname and (qid in recovered_names or old_name in ("", "ลูกค้า")):
                    clean = _clean_text(cname, 160)
                    qno = d.get("quote_no") or q.get("quote_no")
                    old_title = str(d.get("title") or "")
                    if not old_title or old_title == f"ใบเสนอราคา {qno} - {old_name or 'ลูกค้า'}":
                        new_title = f"ใบเสนอราคา {qno} - {clean}"
                        if new_title != old_title:
                            updated["title"] = new_title
                            changed = True
                    if clean != old_name:
                        updated["customer_name"] = clean
                        changed = True
                if changed:
                    updated["updated_at"] = now
                    await _append_doc(conn, updated, None)
                    fixed_d += 1

            result = {"quotes": fixed_q, "docs": fixed_d, "at": now}
            await db._uo21_append(conn, REPAIR_EVENT, result, None, None)
    _repair_done = True
    if fixed_q or fixed_d:
        log.info("repaired legacy secretary quotations: quotes=%s esign_docs=%s", fixed_q, fixed_d)
    return {"skipped": False, **result}


async def ensure_repaired() -> None:
    if _repair_done:
        return
    try:
        await repair_legacy_quotes()
    except Exception:
        log.exception("legacy secretary quotation repair failed; will retry")


async def get_or_create_for_quote(
    quote: dict[str, Any],
    actor: dict[str, Any],
    *,
    expiry_days: int = DEFAULT_EXPIRY_DAYS,
) -> dict[str, Any]:
    """Return existing active e-sign doc for a quotation, or create a new one."""
    qid = str(quote.get("quote_id") or "").strip().upper()
    qno = str(quote.get("quote_no") or "").strip().upper()
    if not qid or not qno:
        raise ESignError("ข้อมูลใบเสนอราคาไม่ครบถ้วน")

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('esign_doc_lock'))")
            latest = await _load_all_docs(conn)
            for d in latest.values():
                if not d.get("deleted") and d.get("doc_type") == "quotation" and str(d.get("quote_id") or "").upper() == qid:
                    # Refresh expiry if expired and still incomplete
                    if _is_expired(d) and d.get("status") != STATUS_COMPLETE:
                        updated = dict(d)
                        updated["expires_at"] = (_now_bkk() + timedelta(days=expiry_days)).isoformat(timespec="seconds")
                        updated["updated_at"] = _now_iso()
                        await _append_doc(conn, updated, actor)
                        return updated
                    return d

            doc_id = _next_doc_id(latest)
            now_dt = _now_bkk()
            cust = quote.get("customer") or {}
            cust_name = _clean_text(quotes.customer_name(cust) or "ลูกค้า", 160)
            branch_code = branches.normalize_branch_code(quote.get("branch_code"))
            doc: dict[str, Any] = {
                "doc_id": doc_id,
                "doc_type": "quotation",
                "quote_id": qid,
                "quote_no": qno,
                "title": f"ใบเสนอราคา {qno} - {cust_name}",
                "customer_name": cust_name,
                "branch_code": branch_code,
                "grand_total": float(quotes.quote_totals(quote).get("grand_total") or 0),
                "file_url": None,
                "file_mime": None,
                "file_name": None,
                "public_token": secrets.token_urlsafe(24),
                "internal_token": secrets.token_urlsafe(24),
                "expires_at": (now_dt + timedelta(days=expiry_days)).isoformat(timespec="seconds"),
                "owner_user_id": int(actor.get("id") or 0) or None,
                "owner_username": actor.get("username"),
                "owner_name": actor.get("full_name") or actor.get("username"),
                "owner_line_id": actor.get("line_user_id"),
                "customer_sig": None,
                "internal_sig": None,
                "status": STATUS_PENDING,
                "deleted": False,
                "created_at": now_dt.isoformat(timespec="seconds"),
                "updated_at": now_dt.isoformat(timespec="seconds"),
            }
            await _append_doc(conn, doc, actor)
            return doc


async def create_for_document(
    *,
    title: str,
    customer_name: str,
    file_url: str,
    file_mime: str,
    file_name: str,
    branch_code: str | None,
    actor: dict[str, Any],
    expiry_days: int = DEFAULT_EXPIRY_DAYS,
) -> dict[str, Any]:
    """Create a signable e-sign document from an uploaded PDF or image contract."""
    clean_title = _clean_text(title, 200) or _clean_text(file_name, 160) or "เอกสารสัญญา"
    clean_cust = _clean_text(customer_name, 160) or "คู่สัญญา / ลูกค้า"
    bcode = branches.normalize_branch_code(branch_code)

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('esign_doc_lock'))")
            latest = await _load_all_docs(conn)
            doc_id = _next_doc_id(latest)
            now_dt = _now_bkk()
            doc: dict[str, Any] = {
                "doc_id": doc_id,
                "doc_type": "document",
                "quote_id": None,
                "quote_no": None,
                "title": clean_title,
                "customer_name": clean_cust,
                "branch_code": bcode,
                "grand_total": None,
                "file_url": file_url,
                "file_mime": file_mime,
                "file_name": _clean_text(file_name, 200),
                "public_token": secrets.token_urlsafe(24),
                "internal_token": secrets.token_urlsafe(24),
                "expires_at": (now_dt + timedelta(days=expiry_days)).isoformat(timespec="seconds"),
                "owner_user_id": int(actor.get("id") or 0) or None,
                "owner_username": actor.get("username"),
                "owner_name": actor.get("full_name") or actor.get("username"),
                "owner_line_id": actor.get("line_user_id"),
                "customer_sig": None,
                "internal_sig": None,
                "status": STATUS_PENDING,
                "deleted": False,
                "created_at": now_dt.isoformat(timespec="seconds"),
                "updated_at": now_dt.isoformat(timespec="seconds"),
            }
            await _append_doc(conn, doc, actor)
            return doc


async def get_by_id(doc_id: str) -> dict[str, Any] | None:
    latest = await _load_all_docs()
    d = latest.get(str(doc_id or "").strip().upper())
    if not d or d.get("deleted"):
        return None
    return d


async def get_by_token(token: str) -> dict[str, Any] | None:
    tok = str(token or "").strip()
    if not tok or len(tok) < 12:
        return None
    await ensure_repaired()
    latest = await _load_all_docs()
    for d in latest.values():
        if not d.get("deleted") and d.get("public_token") == tok:
            return d
    return None


async def find_by_ref(ref: str) -> dict[str, Any] | None:
    """Find an e-sign doc by doc_id (ES00001), quote_no (QT-...), or quote_id (QID...)."""
    r = str(ref or "").strip().upper()
    if not r:
        return None
    latest = await _load_all_docs()
    if r in latest and not latest[r].get("deleted"):
        return latest[r]
    for d in latest.values():
        if d.get("deleted"):
            continue
        if str(d.get("quote_no") or "").upper() == r or str(d.get("quote_id") or "").upper() == r:
            return d
    return None


async def list_docs(
    *,
    user: dict[str, Any] | None = None,
    status: str | None = None,
    query: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    await ensure_repaired()
    await branches.ensure_loaded()
    latest = await _load_all_docs()
    vis = branches.visible_branch_codes(user) if user is not None else None
    q_low = (query or "").strip().lower()
    out: list[dict[str, Any]] = []
    for d in latest.values():
        if d.get("deleted"):
            continue
        bcode = branches.normalize_branch_code(d.get("branch_code"))
        if vis is not None and bcode not in vis:
            continue
        if status and d.get("status") != status:
            continue
        if q_low:
            hay = " ".join([
                str(d.get("doc_id") or ""),
                str(d.get("quote_no") or ""),
                str(d.get("title") or ""),
                str(d.get("customer_name") or ""),
                str(d.get("file_name") or ""),
            ]).lower()
            if q_low not in hay:
                continue
        out.append(d)
    out.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
    return out[:limit]


async def record_signature(
    *,
    doc_id: str,
    role: str,
    signer_name: str,
    signature_bytes: bytes,
    ip: str,
    user_agent: str,
    settings: Any,
    signer_user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Upload signature PNG and record it on the e-sign document. Updates status to เซ็นครบ when both signed."""
    if role not in ("customer", "internal"):
        raise ESignError("บทบาทผู้เซ็นไม่ถูกต้อง")
    clean_name = _clean_text(signer_name, 120)
    if not clean_name:
        raise ESignError("กรุณาระบุชื่อผู้ลงนาม")

    # Upload signature PNG to Supabase Storage if configured; otherwise store safe data URL fallback
    sig_url: str
    if getattr(settings, "storage_upload_enabled", False):
        sig_url, _path = await storage.upload_esign_signature(settings, doc_id, role, signature_bytes)
    else:
        sig_url = "data:image/png;base64," + base64.b64encode(signature_bytes).decode("ascii")

    now_iso = _now_iso()
    sig_meta: dict[str, Any] = {
        "signer_name": clean_name,
        "signature_url": sig_url,
        "signed_at": now_iso,
        "ip": _clean_text(ip, 64) or "-",
        "user_agent": _clean_text(user_agent, 180),
    }
    if role == "internal" and signer_user:
        sig_meta["signer_user_id"] = int(signer_user.get("id") or 0) or None
        sig_meta["signer_username"] = signer_user.get("username")

    async with db._get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('esign_doc_lock'))")
            latest = await _load_all_docs(conn)
            cur = latest.get(str(doc_id or "").strip().upper())
            if not cur or cur.get("deleted"):
                raise ESignError("ไม่พบเอกสารสำหรับเซ็นชื่อ", 404)
            if _is_expired(cur) and cur.get("status") != STATUS_COMPLETE:
                raise ESignError("ลิงก์เซ็นเอกสารหมดอายุแล้ว กรุณาขอลิงก์ใหม่จากผู้ดูแล", 410)

            updated = dict(cur)
            if role == "customer":
                updated["customer_sig"] = sig_meta
            else:
                updated["internal_sig"] = sig_meta
            updated["status"] = _compute_status(updated)
            updated["updated_at"] = now_iso
            await _append_doc(conn, updated, signer_user)
            return updated


async def build_public_payload(
    doc: dict[str, Any],
    *,
    base_url: str = "",
    env_promptpay_id: str = "",
    env_promptpay_name: str = "",
) -> dict[str, Any]:
    """Build sanitized public JSON payload, using the same quotation view as /quote/<token>."""
    quote_view = None
    display_doc = doc
    if doc.get("doc_type") == "quotation" and doc.get("quote_id"):
        try:
            q = await quotes.get_quote(str(doc["quote_id"]))
            quote_view = await quotes.public_view(
                q, env_promptpay_id=env_promptpay_id, env_promptpay_name=env_promptpay_name
            )
            # Keep the separate quotation share token out of the signing page.
            pp = quote_view.get("promptpay")
            if pp and pp.get("enabled"):
                from app import promptpay
                pp = dict(pp)
                png = promptpay.render_qr_png(pp["payload"])
                pp["png_path"] = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
                quote_view["promptpay"] = pp
            totals = quote_view.get("totals") or {}
            customer = dict(quote_view.get("customer") or {})
            cname = quotes.customer_name(customer) or str(doc.get("customer_name") or "")
            customer["name"] = cname
            quote_view["customer"] = customer
            grand = float(totals.get("grand_total") or 0)
            profile = quote_view.get("profile") or {}
            branch = quote_view.get("branch") or {}
            # Compatibility aliases for any existing consumer; canonical fields remain totals/customer.
            quote_view.update({
                "quote_id": q.get("quote_id"),
                "branch_name": profile.get("company_name") or "",
                "branch_address": branch.get("address") or profile.get("address") or "",
                "branch_phone": branch.get("phone") or profile.get("phone") or "",
                "branch_tax_id": profile.get("tax_id") or "",
                "logo_url": profile.get("logo_url"),
                "subtotal": totals.get("subtotal") or 0,
                "discount_amount": totals.get("overall_discount_amount") or 0,
                "vat_mode": totals.get("vat_mode") or q.get("vat_mode"),
                "vat_amount": totals.get("vat_amount") or 0,
                "grand_total": grand,
                "baht_text": totals.get("baht_text") or quotes.baht_text(grand),
                "notes": q.get("notes") or "",
            })
            display_doc = dict(doc)
            if cname:
                display_doc["customer_name"] = cname
                if not display_doc.get("title") or str(display_doc.get("title")).startswith(
                    f"ใบเสนอราคา {q.get('quote_no')} - "
                ):
                    display_doc["title"] = f"ใบเสนอราคา {q.get('quote_no')} - {cname}"
        except Exception:
            log.warning("failed to load quote for esign doc %s", doc.get("doc_id"))
            quote_view = None

    doc = display_doc
    base = (base_url or "").rstrip("/")
    tok = doc.get("public_token") or ""
    return {
        "ok": True,
        "doc_id": doc.get("doc_id"),
        "doc_type": doc.get("doc_type"),
        "quote_no": doc.get("quote_no"),
        "title": doc.get("title"),
        "customer_name": doc.get("customer_name"),
        "branch_code": doc.get("branch_code"),
        "branch_label": branches.branch_label(doc.get("branch_code")),
        "file_url": doc.get("file_url"),
        "file_mime": doc.get("file_mime"),
        "file_name": doc.get("file_name"),
        "status": doc.get("status") or _compute_status(doc),
        "expired": _is_expired(doc),
        "expires_at": doc.get("expires_at"),
        "created_at": doc.get("created_at"),
        "owner_name": doc.get("owner_name"),
        "customer_sig": doc.get("customer_sig"),
        "internal_sig": doc.get("internal_sig"),
        "quote": quote_view,
        "public_url": f"{base}/sign/{tok}" if base and tok else f"/sign/{tok}",
    }


def customer_sign_url(doc: dict[str, Any], base_url: str | None) -> str:
    base = (base_url or "").rstrip("/")
    tok = doc.get("public_token") or ""
    return f"{base}/sign/{tok}" if base else f"/sign/{tok}"


def internal_sign_url(doc: dict[str, Any], base_url: str | None) -> str:
    base = (base_url or "").rstrip("/")
    tok = doc.get("public_token") or ""
    itok = doc.get("internal_token") or ""
    return f"{base}/sign/{tok}?role=internal&itok={itok}" if base else f"/sign/{tok}?role=internal&itok={itok}"


async def notify_owner_customer_signed(
    doc: dict[str, Any],
    line_client: Any,
    base_url: str = "",
) -> bool:
    """Notify the quotation/document owner via LINE push when the customer signs."""
    if line_client is None:
        return False
    owner_line_id = doc.get("owner_line_id")
    if not owner_line_id and doc.get("owner_user_id"):
        try:
            u = await db.get_user_by_id(int(doc["owner_user_id"]))
            if u:
                owner_line_id = u.get("line_user_id")
        except Exception:
            owner_line_id = None
    if not owner_line_id:
        return False

    csig = doc.get("customer_sig") or {}
    signer = csig.get("signer_name") or doc.get("customer_name") or "ลูกค้า"
    status = doc.get("status") or _compute_status(doc)
    title = doc.get("title") or doc.get("quote_no") or doc.get("doc_id")
    if status == STATUS_COMPLETE:
        link = customer_sign_url(doc, base_url)
        msg = (
            f"✅ เอกสารเซ็นครบ 2 ฝ่ายแล้ว!\n"
            f"📄 {title}\n"
            f"✍️ ลูกค้า: {signer}\n"
            f"🔗 ดู/พิมพ์ PDF ที่มีลายเซ็นทั้ง 2 ฝ่าย:\n{link}"
        )
    else:
        int_link = internal_sign_url(doc, base_url)
        msg = (
            f"✍️ ลูกค้าเซ็นเอกสารแล้ว!\n"
            f"📄 {title}\n"
            f"👤 ผู้เซ็น: {signer}\n"
            f"⏳ สถานะ: {status}\n"
            f"🖋️ กดลิงก์เพื่อเซ็นฝั่งเรา:\n{int_link}"
        )
    try:
        return bool(await line_client.push_message(str(owner_line_id), [{"type": "text", "text": msg}]))
    except Exception:
        log.warning("esign owner LINE push failed for doc %s", doc.get("doc_id"))
        return False


# ------------------------------------------------------------------ Pending LINE contract upload state
async def set_pending_upload(user_id: int, line_user_id: str, title: str = "", customer_name: str = "") -> None:
    payload = {
        "active": True,
        "user_id": int(user_id),
        "line_user_id": line_user_id,
        "title": _clean_text(title, 180),
        "customer_name": _clean_text(customer_name, 160),
        "at": _now_iso(),
    }
    await db.log_chat(json.dumps(payload, ensure_ascii=False), user_id, line_user_id, None, ESIGN_PENDING_UPLOAD_EVENT)


async def clear_pending_upload(user_id: int, line_user_id: str) -> None:
    payload = {"active": False, "user_id": int(user_id), "line_user_id": line_user_id, "at": _now_iso()}
    await db.log_chat(json.dumps(payload, ensure_ascii=False), user_id, line_user_id, None, ESIGN_PENDING_UPLOAD_EVENT)


async def get_pending_upload(user_id: int, line_user_id: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT raw_query, created_at FROM chatbot_logs "
        "WHERE response_type = %s AND user_id = %s AND line_user_id = %s "
        "ORDER BY id DESC LIMIT 1",
        (ESIGN_PENDING_UPLOAD_EVENT, int(user_id), str(line_user_id)),
    )
    if not row:
        return None
    try:
        d = json.loads(row.get("raw_query") or "{}")
    except Exception:
        return None
    if not isinstance(d, dict) or not d.get("active"):
        return None
    # Expire pending upload after 15 minutes
    try:
        at = datetime.fromisoformat(str(d.get("at") or ""))
        if at.tzinfo is None:
            at = at.replace(tzinfo=BKK_TZ)
        if _now_bkk() - at > timedelta(minutes=15):
            return None
    except Exception:
        pass
    return d


def render_sign_page(static_dir: Any) -> str:
    """Compose the signing page from the standard public quotation template."""
    from pathlib import Path

    base = Path(static_dir)
    template = (base / "public-quote.html").read_text(encoding="utf-8")
    sign = (base / "public-sign.html").read_text(encoding="utf-8")

    def part(name: str) -> str:
        start = f"<!-- SIGN-{name}:start -->"
        end = f"<!-- SIGN-{name}:end -->"
        i = sign.index(start) + len(start)
        j = sign.index(end, i)
        return sign[i:j]

    if template.count("<body>") != 1:
        raise RuntimeError("quotation template body missing")
    template = template.replace("<body>", '<body data-signing="1">\n' + part("EXTRA"), 1)
    template = template.replace("</head>", part("STYLE") + "\n</head>", 1)
    template = template.replace("<title>ใบเสนอราคา</title>", "<title>เซ็นเอกสารออนไลน์ — E-Signature</title>", 1)
    template = template.replace("</body>", part("PAD") + "\n" + part("SCRIPT") + "\n</body>", 1)
    return template
