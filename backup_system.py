"""UO-67 Part B: Full system backup (streamed DB JSON + domain Excel workbooks + source code snapshot),
private Supabase Storage persistence with retention (last 8), weekly idempotent cron,
and non-destructive backup zip verification.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import secrets
import tempfile
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from app import branches, db, exports, quotes, storage

log = logging.getLogger(__name__)

BKK = timezone(timedelta(hours=7))

BACKUP_META_EVENT = "backup_meta"
MAX_KEEP_BACKUPS = 8
WEEKLY_MIN_GAP_DAYS = 6
DB_BATCH_SIZE = 500
MAX_VALIDATE_BYTES = 80 * 1024 * 1024  # 80 MB

LOCAL_BACKUP_DIR = Path(os.environ.get("STOCKBOT_BACKUP_DIR", "/tmp/stockbot-backups"))

# All application tables to dump. user_sessions is intentionally excluded.
BACKUP_TABLES: tuple[tuple[str, str], ...] = (
    ("categories", "id"),
    ("products", "id"),
    ("product_images", "id"),
    ("warehouses", "id"),
    ("users", "id"),
    ("user_warehouses", "user_id"),
    ("inventory", "product_id"),
    ("stock_movements", "id"),
    ("reservations", "id"),
    ("chatbot_logs", "id"),
)

_CODE_ROOT = Path(__file__).resolve().parent.parent
_SECRET_EXTS = {".key", ".pem", ".p12", ".pfx", ".crt", ".der", ".env", ".sqlite", ".db", ".zip"}
_SKIP_DIRS = {"__pycache__", ".git", ".venv", ".lsvenv", "node_modules", ".pytest_cache", "dist", "build", "tests"}

_JOB_LOCK = asyncio.Lock()
_JOB_STATE: dict[str, Any] = {
    "running": False,
    "job_id": None,
    "stage": "idle",
    "progress": 0,
    "started_at": None,
    "finished_at": None,
    "backup_id": None,
    "error": None,
}
_ACTIVE_TASK: asyncio.Task[Any] | None = None


class BackupError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now_bkk() -> datetime:
    return datetime.now(BKK)


def _now_iso() -> str:
    return _now_bkk().isoformat(timespec="seconds")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", errors="replace")
    return str(obj)


def _parse_json(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _is_safe_code_file(rel: Path) -> bool:
    parts = set(rel.parts)
    if parts & _SKIP_DIRS:
        return False
    name = rel.name.lower()
    if name.startswith(".env") or "secret" in name or name.endswith(".pyc") or name.endswith(".pyo"):
        return False
    if rel.suffix.lower() in _SECRET_EXTS:
        return False
    return True


def _collect_code_files() -> list[tuple[Path, str]]:
    """Return list of (abs_path, zip_member_name) for deployed application source."""
    out: list[tuple[Path, str]] = []
    for top in ("Dockerfile", "requirements.txt"):
        p = _CODE_ROOT / top
        if p.is_file() and _is_safe_code_file(Path(top)):
            out.append((p, f"code/{top}"))
    for subdir in ("app", "scripts", "sql"):
        base = _CODE_ROOT / subdir
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(_CODE_ROOT)
            if _is_safe_code_file(rel):
                out.append((p, f"code/{rel.as_posix()}"))
    return out


async def _stream_table_json(table: str, order_col: str, tmp_dir: Path) -> tuple[Path, int, str]:
    """Stream a Postgres table in small batches to a JSON file on disk (low RAM)."""
    out_path = tmp_dir / f"{table}.json"
    sha = hashlib.sha256()
    count = 0
    offset = 0
    has_id = order_col == "id"
    last_id = -1

    with out_path.open("wb") as fh:
        def _w(b: bytes) -> None:
            fh.write(b)
            sha.update(b)

        _w(b"[\n")
        first = True
        while True:
            if has_id:
                rows = await db.fetch_all(
                    f"SELECT * FROM {table} WHERE id > %s ORDER BY id ASC LIMIT %s",
                    (last_id, DB_BATCH_SIZE),
                )
            else:
                rows = await db.fetch_all(
                    f"SELECT * FROM {table} ORDER BY {order_col} ASC LIMIT %s OFFSET %s",
                    (DB_BATCH_SIZE, offset),
                )
            if not rows:
                break
            for r in rows:
                d = dict(r)
                if has_id and d.get("id") is not None:
                    last_id = int(d["id"])
                line = json.dumps(d, ensure_ascii=False, default=_json_default).encode("utf-8")
                if not first:
                    _w(b",\n")
                first = False
                _w(line)
                count += 1
            if not has_id:
                offset += len(rows)
            if len(rows) < DB_BATCH_SIZE:
                break
        _w(b"\n]\n")
    return out_path, count, sha.hexdigest()


async def _build_domain_excels() -> list[tuple[str, bytes]]:
    """Build 7 human-readable multi-sheet Excel workbooks split by business domain."""
    workbooks: list[tuple[str, bytes]] = []

    # 1. ลูกค้า / ลูกหนี้
    try:
        ar = await db.ar_snapshot()
        cust_rows = [
            [
                c.get("customer_id"), c.get("company_name"), c.get("project_name"),
                c.get("contact_name"), c.get("phone"), c.get("email"), c.get("tax_id"),
                c.get("address"), c.get("credit_limit"), c.get("outstanding_balance"),
                c.get("branch_code"), "ใช้งาน" if c.get("is_active", True) else "ปิด",
            ]
            for c in (ar.get("customers") or [])
        ]
        inv_rows = [
            [
                v.get("invoice_id"), v.get("invoice_no"), v.get("customer_name"),
                v.get("issue_date"), v.get("due_date"), v.get("total_amount"),
                v.get("paid_amount"), v.get("remaining"), v.get("status"),
                v.get("aging_bucket"), v.get("branch_code"),
            ]
            for v in (ar.get("invoices") or [])
        ]
    except Exception:
        cust_rows, inv_rows = [], []
    workbooks.append((
        "excel/01_ลูกค้าและลูกหนี้.xlsx",
        exports.to_xlsx_multi([
            ("ลูกค้า", ["รหัสลูกค้า", "ชื่อบริษัท", "โครงการ", "ผู้ติดต่อ", "โทร", "อีเมล", "เลขผู้เสียภาษี", "ที่อยู่", "วงเงินเครดิต", "ยอดค้างชำระ", "สาขา", "สถานะ"], cust_rows),
            ("ใบแจ้งหนี้ลูกหนี้", ["รหัส", "เลขที่บิล", "ลูกค้า", "วันที่ออก", "ครบกำหนด", "ยอดรวม", "ชำระแล้ว", "คงเหลือ", "สถานะ", "กลุ่มอายุหนี้", "สาขา"], inv_rows),
        ]),
    ))

    # 2. เจ้าหนี้ / ใบสั่งซื้อ (PO)
    try:
        sup_rows_raw = await db._rows_of_type("supplier_event")
        sup_by_id = {str(s.get("supplier_id")): s for s in sup_rows_raw if isinstance(s, dict) and s.get("supplier_id")}
        sup_rows = [
            [s.get("supplier_id"), s.get("name"), s.get("contact_name"), s.get("phone"), s.get("email"), s.get("tax_id"), s.get("address")]
            for s in sup_by_id.values()
        ]
        po_rows_raw = await db._rows_of_type("po_event")
        po_by_id = {str(p.get("po_id")): p for p in po_rows_raw if isinstance(p, dict) and p.get("po_id")}
        po_rows = [
            [
                p.get("po_id"), p.get("po_no"), p.get("supplier_name"), p.get("warehouse_code"),
                p.get("status"), p.get("expected_date"), p.get("total_amount"), p.get("notes"), p.get("created_at"),
            ]
            for p in po_by_id.values()
        ]
    except Exception:
        sup_rows, po_rows = [], []
    workbooks.append((
        "excel/02_เจ้าหนี้และใบสั่งซื้อ.xlsx",
        exports.to_xlsx_multi([
            ("ซัพพลายเออร์", ["รหัส", "ชื่อเจ้าหนี้/ซัพพลายเออร์", "ผู้ติดต่อ", "โทร", "อีเมล", "เลขผู้เสียภาษี", "ที่อยู่"], sup_rows),
            ("ใบสั่งซื้อ (PO)", ["รหัส PO", "เลขที่ PO", "เจ้าหนี้", "คลัง", "สถานะ", "กำหนดรับ", "ยอดรวม", "หมายเหตุ", "สร้างเมื่อ"], po_rows),
        ]),
    ))

    # 3. บัญชี / การเงิน (accounting & OCR scans)
    try:
        acc_raw = await db._rows_of_type("accounting_entry")
        acc_rows = [
            [
                e.get("entry_id"), e.get("doc_type"), e.get("doc_no"), e.get("doc_date"),
                e.get("vendor_name") or e.get("counterparty"), e.get("total_amount") or e.get("amount"),
                e.get("vat_amount"), e.get("category"), e.get("note") or e.get("notes"), e.get("branch_code"),
            ]
            for e in acc_raw if isinstance(e, dict)
        ]
        ocr_raw = await db._rows_of_type("ocr_scan")
        ocr_by_id = {str(o.get("scan_id")): o for o in ocr_raw if isinstance(o, dict) and o.get("scan_id")}
        ocr_rows = [
            [
                o.get("scan_id"), o.get("doc_type"), o.get("status"), o.get("vendor_name"),
                o.get("doc_no"), o.get("doc_date"), o.get("total_amount"), o.get("created_at"),
            ]
            for o in ocr_by_id.values()
        ]
    except Exception:
        acc_rows, ocr_rows = [], []
    workbooks.append((
        "excel/03_บัญชีและการเงิน.xlsx",
        exports.to_xlsx_multi([
            ("รายการบัญชี", ["รหัส", "ประเภท", "เลขที่เอกสาร", "วันที่", "คู่ค้า", "จำนวนเงิน", "VAT", "หมวดหมู่", "หมายเหตุ", "สาขา"], acc_rows),
            ("เอกสารสแกน OCR", ["รหัสสแกน", "ประเภท", "สถานะ", "ร้านค้า/คู่ค้า", "เลขที่", "วันที่", "ยอดรวม", "บันทึกเมื่อ"], ocr_rows),
        ]),
    ))

    # 4. ค่าใช้จ่ายส่วนตัว
    try:
        exp_raw = await db._rows_of_type("expense_claim")
        exp_by_id = {str(e.get("claim_id")): e for e in exp_raw if isinstance(e, dict) and e.get("claim_id")}
        exp_rows = [
            [
                e.get("claim_id"), e.get("username"), e.get("full_name"), e.get("expense_date"),
                e.get("category"), e.get("vendor"), e.get("amount"), e.get("status"), e.get("note"),
            ]
            for e in exp_by_id.values()
        ]
    except Exception:
        exp_rows = []
    workbooks.append((
        "excel/04_ค่าใช้จ่ายส่วนตัว.xlsx",
        exports.to_xlsx_multi([
            ("ค่าใช้จ่ายส่วนตัว", ["รหัส", "ผู้ใช้", "ชื่อ-สกุล", "วันที่จ่าย", "หมวดหมู่", "ร้านค้า", "จำนวนเงิน", "สถานะ", "หมายเหตุ"], exp_rows),
        ]),
    ))

    # 5. ใบเสนอราคา
    try:
        q_list = await quotes.list_quotes()
        q_rows = [
            [
                q.get("quote_id"), q.get("quote_no"), q.get("status"), q.get("issue_date"),
                q.get("valid_until"), quotes.customer_name(q.get("customer") or {}),
                (q.get("totals") or {}).get("subtotal"), (q.get("totals") or {}).get("vat_amount"),
                (q.get("totals") or {}).get("grand_total"), q.get("branch_code"), q.get("created_by_name"),
            ]
            for q in (q_list or [])
        ]
    except Exception:
        q_rows = []
    workbooks.append((
        "excel/05_ใบเสนอราคา.xlsx",
        exports.to_xlsx_multi([
            ("ใบเสนอราคา", ["รหัส", "เลขที่", "สถานะ", "วันที่ออก", "ยืนราคาถึง", "ลูกค้า", "รวมก่อนภาษี", "VAT", "ยอดสุทธิ", "สาขา", "ผู้สร้าง"], q_rows),
        ]),
    ))

    # 6. สินค้า / สต็อก
    try:
        prods = await db.fetch_all(
            "SELECT p.id, p.sku, p.barcode, p.name, p.brand, c.name AS category, p.unit, p.cost_price, p.sale_price, p.is_active "
            "FROM products p LEFT JOIN categories c ON c.id = p.category_id ORDER BY p.id ASC"
        )
        prod_rows = [
            [r["id"], r["sku"], r.get("barcode"), r["name"], r.get("brand"), r.get("category"), r.get("unit"),
             float(r["cost_price"]) if r.get("cost_price") is not None else "",
             float(r["sale_price"]) if r.get("sale_price") is not None else "",
             "ใช้งาน" if r.get("is_active") else "ปิด"]
            for r in (prods or [])
        ]
        inv = await db.fetch_all(
            "SELECT p.sku, p.name, w.code AS warehouse_code, w.name AS warehouse_name, i.on_hand_qty, i.reserved_qty, i.available_qty "
            "FROM inventory i JOIN products p ON p.id = i.product_id JOIN warehouses w ON w.id = i.warehouse_id ORDER BY p.sku, w.code"
        )
        inv_rows = [
            [r["sku"], r["name"], r["warehouse_code"], r["warehouse_name"], r["on_hand_qty"], r["reserved_qty"], r["available_qty"]]
            for r in (inv or [])
        ]
        moves = await db.fetch_all(
            "SELECT m.id, m.created_at, m.movement_type, p.sku, w.code AS warehouse_code, m.qty_change, m.ref_no, m.note "
            "FROM stock_movements m JOIN products p ON p.id = m.product_id JOIN warehouses w ON w.id = m.warehouse_id "
            "ORDER BY m.id DESC LIMIT 2000"
        )
        move_rows = [
            [r["id"], str(r["created_at"]), r["movement_type"], r["sku"], r["warehouse_code"], r["qty_change"], r.get("ref_no"), r.get("note")]
            for r in (moves or [])
        ]
    except Exception:
        prod_rows, inv_rows, move_rows = [], [], []
    workbooks.append((
        "excel/06_สินค้าและสต็อก.xlsx",
        exports.to_xlsx_multi([
            ("สินค้า", ["ID", "SKU", "บาร์โค้ด", "ชื่อสินค้า", "แบรนด์", "หมวดหมู่", "หน่วย", "ราคาทุน", "ราคาขาย", "สถานะ"], prod_rows),
            ("สต็อกคงเหลือ", ["SKU", "ชื่อสินค้า", "รหัสคลัง", "ชื่อคลัง", "คงเหลือ", "จอง", "พร้อมขาย"], inv_rows),
            ("ความเคลื่อนไหวล่าสุด", ["ID", "เวลา", "ประเภท", "SKU", "คลัง", "จำนวนเปลี่ยนแปลง", "เลขเอกสาร", "หมายเหตุ"], move_rows),
        ]),
    ))

    # 7. ผู้ใช้ / สิทธิ์ (never export password hashes in Excel)
    try:
        us = await db.fetch_all(
            "SELECT id, username, full_name, role, line_user_id, is_active, created_at FROM users ORDER BY id ASC"
        )
        u_rows = [
            [u["id"], u["username"], u.get("full_name"), u.get("role"),
             "เชื่อมแล้ว" if u.get("line_user_id") else "ยังไม่เชื่อม",
             "ใช้งาน" if u.get("is_active") else "ปิด", str(u.get("created_at") or "")]
            for u in (us or [])
        ]
        await branches.ensure_loaded()
        br_rows = [
            [b.get("code"), b.get("name"), b.get("tax_branch_no"), b.get("phone"), b.get("address")]
            for b in branches.list_branches()
        ]
    except Exception:
        u_rows, br_rows = [], []
    workbooks.append((
        "excel/07_ผู้ใช้และสิทธิ์.xlsx",
        exports.to_xlsx_multi([
            ("ผู้ใช้", ["ID", "ชื่อผู้ใช้", "ชื่อ-สกุล", "บทบาท", "LINE", "สถานะ", "สร้างเมื่อ"], u_rows),
            ("สาขาบริษัท", ["รหัสสาขา", "ชื่อสาขา", "เลขสาขาภาษี", "โทร", "ที่อยู่"], br_rows),
        ]),
    ))

    return workbooks


async def _load_backup_metas() -> list[dict[str, Any]]:
    rows = await db._rows_of_type(BACKUP_META_EVENT)
    by_id: dict[str, dict[str, Any]] = {}
    for r in rows:
        if isinstance(r, dict) and r.get("backup_id"):
            by_id[str(r["backup_id"])] = r
    items = [v for v in by_id.values() if not v.get("deleted")]
    items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return items


async def _save_backup_meta(meta: dict[str, Any], actor: dict[str, Any] | None) -> None:
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (
            int(actor["id"]) if actor and actor.get("id") else None,
            actor.get("line_user_id") if actor else None,
            json.dumps(meta, ensure_ascii=False),
            BACKUP_META_EVENT,
        ),
    )


async def list_backups() -> list[dict[str, Any]]:
    return await _load_backup_metas()


def get_job_status() -> dict[str, Any]:
    return dict(_JOB_STATE)


async def _enforce_retention(settings: Any) -> int:
    """Keep only the newest MAX_KEEP_BACKUPS backups; delete older ones from storage and local cache."""
    items = await _load_backup_metas()
    if len(items) <= MAX_KEEP_BACKUPS:
        return 0
    removed = 0
    for old in items[MAX_KEEP_BACKUPS:]:
        bid = str(old.get("backup_id") or "")
        if old.get("storage_path"):
            await storage.delete_private_object(settings, old["storage_path"], bucket=old.get("storage_bucket"))
        lp = LOCAL_BACKUP_DIR / f"{bid}.zip"
        if lp.is_file():
            try:
                lp.unlink()
            except OSError:
                pass
        tomb = dict(old)
        tomb["deleted"] = True
        tomb["deleted_at"] = _now_iso()
        await _save_backup_meta(tomb, None)
        removed += 1
    return removed


async def run_backup_now(
    settings: Any,
    actor: dict[str, Any] | None = None,
    *,
    trigger: str = "manual",
) -> dict[str, Any]:
    """Create a complete backup zip (streamed DB JSON + Excel + code + manifest), upload to private storage."""
    async with _JOB_LOCK:
        job_id = "BKJ" + secrets.token_hex(4).upper()
        backup_id = f"backup-{_now_bkk().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        _JOB_STATE.update({
            "running": True,
            "job_id": job_id,
            "stage": "เตรียมสำรองฐานข้อมูล",
            "progress": 5,
            "started_at": _now_iso(),
            "finished_at": None,
            "backup_id": backup_id,
            "error": None,
        })

        LOCAL_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        final_local = LOCAL_BACKUP_DIR / f"{backup_id}.zip"
        checksums: dict[str, str] = {}
        table_counts: dict[str, int] = {}
        excel_names: list[str] = []
        code_count = 0
        total_uncompressed = 0

        try:
            with tempfile.TemporaryDirectory(prefix="stockbot-bk-") as tmp_str:
                tmp_dir = Path(tmp_str)
                tmp_zip = tmp_dir / f"{backup_id}.zip"
                with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    # 1. Streamed DB JSON dump
                    for idx, (tbl, order_col) in enumerate(BACKUP_TABLES, start=1):
                        _JOB_STATE["stage"] = f"สำรองตาราง {tbl} ({idx}/{len(BACKUP_TABLES)})"
                        _JOB_STATE["progress"] = 5 + int(45 * idx / len(BACKUP_TABLES))
                        f_path, cnt, digest = await _stream_table_json(tbl, order_col, tmp_dir)
                        member = f"db/{tbl}.json"
                        zf.write(f_path, member)
                        checksums[member] = digest
                        table_counts[tbl] = cnt
                        total_uncompressed += f_path.stat().st_size
                        f_path.unlink(missing_ok=True)

                    # 2. Domain Excel workbooks
                    _JOB_STATE["stage"] = "สร้างไฟล์ Excel แยกตามหมวด"
                    _JOB_STATE["progress"] = 60
                    workbooks = await _build_domain_excels()
                    for member, data in workbooks:
                        zf.writestr(member, data)
                        checksums[member] = hashlib.sha256(data).hexdigest()
                        excel_names.append(member)
                        total_uncompressed += len(data)

                    # 3. Source code snapshot (strictly excluding secrets)
                    _JOB_STATE["stage"] = "สำรองซอร์สโค้ดโปรแกรม"
                    _JOB_STATE["progress"] = 78
                    for abs_path, member in _collect_code_files():
                        raw_bytes = abs_path.read_bytes()
                        zf.writestr(member, raw_bytes)
                        checksums[member] = hashlib.sha256(raw_bytes).hexdigest()
                        code_count += 1
                        total_uncompressed += len(raw_bytes)

                    # 4. Manifest
                    _JOB_STATE["stage"] = "สร้างไฟล์ manifest และตรวจสอบความถูกต้อง"
                    _JOB_STATE["progress"] = 88
                    manifest = {
                        "backup_id": backup_id,
                        "schema_version": 1,
                        "created_at": _now_iso(),
                        "trigger": trigger,
                        "created_by": (actor.get("username") if actor else "cron"),
                        "tables": table_counts,
                        "excluded_tables": ["user_sessions"],
                        "excel_files": excel_names,
                        "code_files_count": code_count,
                        "total_uncompressed_bytes": total_uncompressed,
                        "checksums": checksums,
                    }
                    zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))

                zip_bytes = tmp_zip.read_bytes()
                final_local.write_bytes(zip_bytes)

            zip_size = len(zip_bytes)
            zip_sha = hashlib.sha256(zip_bytes).hexdigest()

            storage_bucket: str | None = None
            storage_path: str | None = None
            if getattr(settings, "storage_upload_enabled", False):
                _JOB_STATE["stage"] = "อัปโหลดไฟล์สำรองไปยัง Private Storage"
                _JOB_STATE["progress"] = 92
                storage_bucket, storage_path = await storage.upload_private_object(
                    settings,
                    f"backups/{backup_id}.zip",
                    zip_bytes,
                    "application/zip",
                )

            meta = {
                "backup_id": backup_id,
                "filename": f"{backup_id}.zip",
                "trigger": trigger,
                "created_at": _now_iso(),
                "created_by": (actor.get("username") if actor else "cron"),
                "size_bytes": zip_size,
                "sha256": zip_sha,
                "table_counts": table_counts,
                "excel_count": len(excel_names),
                "code_files_count": code_count,
                "storage_bucket": storage_bucket,
                "storage_path": storage_path,
                "local_available": True,
                "deleted": False,
            }
            await _save_backup_meta(meta, actor)
            pruned = await _enforce_retention(settings)
            meta["pruned_old"] = pruned

            _JOB_STATE.update({
                "running": False,
                "stage": "เสร็จสมบูรณ์",
                "progress": 100,
                "finished_at": _now_iso(),
                "backup_id": backup_id,
                "error": None,
            })
            return meta
        except Exception as exc:
            log.exception("backup failed: %s", backup_id)
            _JOB_STATE.update({
                "running": False,
                "stage": "เกิดข้อผิดพลาด",
                "finished_at": _now_iso(),
                "error": str(exc)[:300],
            })
            raise BackupError(f"สำรองข้อมูลไม่สำเร็จ: {exc}", 500) from exc


def start_backup_background(settings: Any, actor: dict[str, Any], *, trigger: str = "manual") -> dict[str, Any]:
    """Start backup in background asyncio task so Render free requests never time out."""
    global _ACTIVE_TASK
    if _JOB_STATE.get("running") and _ACTIVE_TASK is not None and not _ACTIVE_TASK.done():
        return {"ok": True, "already_running": True, "status": get_job_status()}

    async def _runner() -> None:
        try:
            await run_backup_now(settings, actor, trigger=trigger)
        except Exception:
            pass

    _ACTIVE_TASK = asyncio.create_task(_runner())
    return {"ok": True, "already_running": False, "status": get_job_status()}


async def delete_backup(backup_id: str, settings: Any, actor: dict[str, Any]) -> bool:
    items = await _load_backup_metas()
    target = next((x for x in items if x.get("backup_id") == backup_id), None)
    if not target:
        raise BackupError("ไม่พบไฟล์สำรองนี้", 404)
    if target.get("storage_path"):
        await storage.delete_private_object(settings, target["storage_path"], bucket=target.get("storage_bucket"))
    lp = LOCAL_BACKUP_DIR / f"{backup_id}.zip"
    if lp.is_file():
        try:
            lp.unlink()
        except OSError:
            pass
    tomb = dict(target)
    tomb["deleted"] = True
    tomb["deleted_at"] = _now_iso()
    tomb["deleted_by"] = actor.get("username")
    await _save_backup_meta(tomb, actor)
    return True


async def run_weekly_cron_backup(settings: Any, *, force: bool = False) -> dict[str, Any]:
    """Idempotent weekly backup triggered by /cron/backup."""
    if not force:
        items = await _load_backup_metas()
        now = _now_bkk()
        for it in items:
            ts = it.get("created_at")
            if not ts:
                continue
            try:
                dt = datetime.fromisoformat(str(ts))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=BKK)
                age_days = (now - dt).total_seconds() / 86400.0
                if age_days < WEEKLY_MIN_GAP_DAYS:
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": f"มีไฟล์สำรองล่าสุดแล้ว ({it['backup_id']}, อายุ {age_days:.1f} วัน)",
                        "latest_backup_id": it["backup_id"],
                    }
            except Exception:
                continue
    meta = await run_backup_now(settings, None, trigger="cron")
    return {"ok": True, "skipped": False, "backup": meta}


def validate_backup_zip(data: bytes) -> dict[str, Any]:
    """Non-destructive validation of an uploaded backup .zip file."""
    if not data:
        raise BackupError("ไฟล์สำรองว่างเปล่า")
    if len(data) > MAX_VALIDATE_BYTES:
        raise BackupError("ไฟล์สำรองมีขนาดใหญ่เกินกำหนด")

    errors: list[str] = []
    warnings: list[str] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data), "r")
    except zipfile.BadZipFile:
        raise BackupError("ไฟล์ไม่ใช่รูปแบบ ZIP ที่ถูกต้อง") from None

    with zf:
        bad = zf.testzip()
        if bad is not None:
            errors.append(f"ไฟล์ภายในเสียหาย (CRC ผิดพลาด): {bad}")
        names = set(zf.namelist())
        if "manifest.json" not in names:
            errors.append("ไม่พบไฟล์ manifest.json")
            return {"ok": False, "valid": False, "errors": errors, "warnings": warnings}
        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except Exception:
            errors.append("ไม่สามารถอ่าน manifest.json ได้")
            return {"ok": False, "valid": False, "errors": errors, "warnings": warnings}

        # Verify checksums
        checksums = manifest.get("checksums") or {}
        verified = 0
        mismatches: list[str] = []
        missing: list[str] = []
        for member, expected in checksums.items():
            if member not in names:
                missing.append(member)
                continue
            actual = hashlib.sha256(zf.read(member)).hexdigest()
            if actual != expected:
                mismatches.append(member)
            else:
                verified += 1
        if missing:
            errors.append(f"ขาดไฟล์ตาม manifest ({len(missing)} ไฟล์): {', '.join(missing[:5])}")
        if mismatches:
            errors.append(f"ค่า SHA-256 ไม่ตรง ({len(mismatches)} ไฟล์): {', '.join(mismatches[:5])}")

        # Verify required domains
        for tbl, _ in BACKUP_TABLES:
            if f"db/{tbl}.json" not in names:
                warnings.append(f"ไม่พบตาราง db/{tbl}.json")
        if "db/user_sessions.json" in names:
            warnings.append("พบไฟล์ user_sessions.json ซึ่งไม่ควรรวมอยู่ในไฟล์สำรอง")
        for n in names:
            low = n.lower()
            if low.endswith(".env") or "/.env" in low or low.endswith(".key") or low.endswith(".pem"):
                errors.append(f"พบไฟล์ความลับไม่พึงประสงค์ในสำรอง: {n}")

        excel_files = sorted(n for n in names if n.startswith("excel/") and n.endswith(".xlsx"))
        code_files = [n for n in names if n.startswith("code/")]

        return {
            "ok": True,
            "valid": len(errors) == 0,
            "backup_id": manifest.get("backup_id"),
            "created_at": manifest.get("created_at"),
            "trigger": manifest.get("trigger"),
            "tables": manifest.get("tables") or {},
            "excel_count": len(excel_files),
            "code_files_count": len(code_files),
            "verified_checksums": verified,
            "total_files": len(names),
            "errors": errors,
            "warnings": warnings,
        }
