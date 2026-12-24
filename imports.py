"""UO-23: bulk product import (CSV / XLSX) reader — Python standard library only.

Reads .csv (UTF-8, UTF-8 BOM, CP874/TIS-620 fallback for Thai Excel CSV) and .xlsx
(zipfile + xml.etree.ElementTree: sharedStrings, inline strings, first worksheet).
Safety limits: max file 5 MB, max 2,000 data rows, max 64 columns, max 60 MB total
uncompressed XLSX content, per-entry compression ratio guard, XML DOCTYPE/ENTITY rejected.
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
from typing import Any
from xml.etree import ElementTree as ET

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000
MAX_COLS = 64
MAX_UNCOMPRESSED = 60 * 1024 * 1024
MAX_RATIO = 200
MAX_CELL = 4000

TEMPLATE_COLUMNS = ["sku", "name", "category", "brand", "unit", "sale_price", "min_stock_level",
                    "barcode", "description", "cost_price"]
TEMPLATE_EXAMPLE = ["SKU-EXAMPLE", "ตัวอย่างสินค้า (ลบแถวนี้ก่อนนำเข้า)", "หมวดหมู่ตัวอย่าง", "แบรนด์",
                    "ชิ้น", "150.00", "5", "8850000000001", "คำค้นหาเพิ่มเติม", "100.00"]

HEADER_ALIASES: dict[str, set[str]] = {
    "sku": {"sku", "รหัสสินค้า", "รหัส", "รหัส sku"},
    "name": {"name", "ชื่อสินค้า", "ชื่อ", "product name"},
    "category": {"category", "หมวดหมู่", "หมวด"},
    "brand": {"brand", "แบรนด์", "ยี่ห้อ"},
    "unit": {"unit", "หน่วย"},
    "sale_price": {"sale_price", "sale price", "price", "ราคาขาย", "ราคา"},
    "min_stock_level": {"min_stock_level", "min stock", "min_stock", "สต็อกขั้นต่ำ", "จุดแจ้งเตือน"},
    "barcode": {"barcode", "บาร์โค้ด"},
    "description": {"description", "keywords", "search_keywords", "คำอธิบาย", "คำค้นหา"},
    "cost_price": {"cost_price", "cost", "ต้นทุน"},
}


class ImportFileError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _decode_csv(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for enc in ("cp874", "tis-620"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("cp874", errors="replace")


def _read_csv(data: bytes) -> list[list[str]]:
    text = _decode_csv(data)
    sample = text[:4096]
    delim = ","
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except Exception:
        if sample.count("\t") > sample.count(","):
            delim = "\t"
    rows: list[list[str]] = []
    try:
        for rec in csv.reader(io.StringIO(text, newline=""), delimiter=delim):
            rows.append([str(c)[:MAX_CELL] for c in rec[:MAX_COLS]])
            if len(rows) > MAX_ROWS + 1:
                raise ImportFileError(f"ไฟล์มีมากกว่า {MAX_ROWS:,} แถว กรุณาแบ่งไฟล์แล้วนำเข้าใหม่")
    except csv.Error as exc:
        raise ImportFileError(f"อ่านไฟล์ CSV ไม่สำเร็จ: {exc}") from None
    return rows


def _safe_xml(blob: bytes) -> ET.Element:
    head = blob[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in blob.upper():
        raise ImportFileError("ไฟล์ Excel มีโครงสร้าง XML ที่ไม่อนุญาต")
    try:
        return ET.fromstring(blob)
    except ET.ParseError:
        raise ImportFileError("ไฟล์ Excel เสียหายหรืออ่านไม่ได้") from None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _col_index(ref: str) -> int:
    m = re.match(r"([A-Za-z]+)", ref or "")
    if not m:
        return -1
    n = 0
    for ch in m.group(1).upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _num_text(v: str) -> str:
    v = (v or "").strip()
    if re.fullmatch(r"-?\d+\.0+", v):
        return v.split(".")[0]
    return v


def _read_xlsx(data: bytes) -> list[list[str]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ImportFileError("ไฟล์ .xlsx ไม่ถูกต้อง (ไม่ใช่ไฟล์ Excel)") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > 500:
            raise ImportFileError("ไฟล์ Excel มีส่วนประกอบมากเกินไป")
        total = 0
        for info in infos:
            total += info.file_size
            if info.file_size > 1024 * 1024 and info.compress_size and info.file_size / info.compress_size > MAX_RATIO:
                raise ImportFileError("ไฟล์ Excel มีอัตราการบีบอัดผิดปกติ (อาจเป็นไฟล์อันตราย)")
        if total > MAX_UNCOMPRESSED:
            raise ImportFileError("ไฟล์ Excel มีขนาดหลังคลายบีบอัดใหญ่เกินไป")
        names = set(zf.namelist())

        def read(name: str) -> bytes:
            with zf.open(name) as fh:
                blob = fh.read(MAX_UNCOMPRESSED + 1)
            if len(blob) > MAX_UNCOMPRESSED:
                raise ImportFileError("ไฟล์ Excel มีขนาดหลังคลายบีบอัดใหญ่เกินไป")
            return blob

        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = _safe_xml(read("xl/sharedStrings.xml"))
            for si in root:
                if _local(si.tag) != "si":
                    continue
                parts = []
                for child in si:
                    if _local(child.tag) == "t":
                        parts.append(child.text or "")
                    elif _local(child.tag) == "r":  # rich text run (phonetic rPh runs are skipped)
                        parts += [t.text or "" for t in child if _local(t.tag) == "t"]
                shared.append("".join(parts)[:MAX_CELL])

        sheet_path = None
        # first sheet in workbook order -> its relationship target
        if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
            wb = _safe_xml(read("xl/workbook.xml"))
            rels = _safe_xml(read("xl/_rels/workbook.xml.rels"))
            rid = None
            for el in wb.iter():
                if _local(el.tag) == "sheet":
                    for k, v in el.attrib.items():
                        if _local(k) == "id":
                            rid = v
                    break
            for rel in rels:
                if rid and rel.attrib.get("Id") == rid:
                    tgt = rel.attrib.get("Target", "")
                    tgt = tgt.lstrip("/") if tgt.startswith("/") else "xl/" + tgt
                    tgt = tgt.replace("xl/../", "")
                    if tgt in names:
                        sheet_path = tgt
                    break
        if sheet_path is None:
            cands = sorted(n for n in names if n.startswith("xl/worksheets/") and n.endswith(".xml"))
            sheet_path = cands[0] if cands else None
        if sheet_path is None:
            raise ImportFileError("ไม่พบชีตข้อมูลในไฟล์ Excel")
        root = _safe_xml(read(sheet_path))

        rows: list[list[str]] = []
        for row_el in root.iter():
            if _local(row_el.tag) != "row":
                continue
            cells: dict[int, str] = {}
            auto = 0
            for c in row_el:
                if _local(c.tag) != "c":
                    continue
                idx = _col_index(c.attrib.get("r", ""))
                if idx < 0:
                    idx = auto
                auto = idx + 1
                if idx >= MAX_COLS:
                    continue
                ctype = c.attrib.get("t", "n")
                val = ""
                if ctype == "inlineStr":
                    val = "".join(t.text or "" for t in c.iter() if _local(t.tag) == "t")
                else:
                    v_el = next((x for x in c if _local(x.tag) == "v"), None)
                    raw = (v_el.text or "") if v_el is not None else ""
                    if ctype == "s":
                        try:
                            val = shared[int(raw)]
                        except (ValueError, IndexError):
                            val = ""
                    elif ctype == "b":
                        val = "TRUE" if raw.strip() == "1" else "FALSE"
                    else:
                        val = _num_text(raw)
                cells[idx] = val[:MAX_CELL]
            if not cells:
                rows.append([])
            else:
                width = max(cells) + 1
                rows.append([cells.get(i, "") for i in range(width)])
            if len(rows) > MAX_ROWS + 1:
                raise ImportFileError(f"ไฟล์มีมากกว่า {MAX_ROWS:,} แถว กรุณาแบ่งไฟล์แล้วนำเข้าใหม่")
        return rows


def detect_kind(filename: str | None, data: bytes) -> str:
    name = (filename or "").lower().strip()
    if data[:2] == b"PK":
        return "xlsx"
    if name.endswith(".xlsx") or name.endswith(".xlsm"):
        raise ImportFileError("ไฟล์ .xlsx ไม่ถูกต้อง")
    if name.endswith(".xls"):
        raise ImportFileError("ไม่รองรับไฟล์ .xls (Excel รุ่นเก่า) กรุณาบันทึกเป็น .xlsx หรือ .csv")
    return "csv"


def _norm_header(h: Any) -> str:
    return " ".join(str(h or "").replace("\ufeff", "").strip().lower().split())


def parse_table(filename: str | None, data: bytes) -> dict[str, Any]:
    """Return {kind, columns: {field: index}, rows: [{row, values:{field: text}}]}."""
    if not data:
        raise ImportFileError("ไฟล์ว่างเปล่า")
    if len(data) > MAX_FILE_BYTES:
        raise ImportFileError("ไฟล์ใหญ่เกิน 5 MB", 413)
    kind = detect_kind(filename, data)
    raw = _read_xlsx(data) if kind == "xlsx" else _read_csv(data)
    header_idx = next((i for i, r in enumerate(raw) if any(str(c).strip() for c in r)), None)
    if header_idx is None:
        raise ImportFileError("ไม่พบหัวตารางในไฟล์")
    columns: dict[str, int] = {}
    for i, h in enumerate(raw[header_idx]):
        nh = _norm_header(h)
        for field, aliases in HEADER_ALIASES.items():
            if nh in aliases and field not in columns:
                columns[field] = i
    missing = [c for c in ("sku", "name") if c not in columns]
    if missing:
        raise ImportFileError("หัวตารางต้องมีคอลัมน์ sku และ name (ดาวน์โหลดไฟล์ตัวอย่างเพื่อดูรูปแบบ)")
    out_rows = []
    for n, r in enumerate(raw[header_idx + 1:], start=header_idx + 2):
        if not any(str(c).strip() for c in r):
            continue
        vals = {f: (str(r[i]).strip() if i < len(r) else "") for f, i in columns.items()}
        out_rows.append({"row": n, "values": vals})
        if len(out_rows) > MAX_ROWS:
            raise ImportFileError(f"ไฟล์มีมากกว่า {MAX_ROWS:,} แถว กรุณาแบ่งไฟล์แล้วนำเข้าใหม่")
    return {"kind": kind, "columns": columns, "rows": out_rows}


def template_rows(with_example: bool = True) -> list[list[str]]:
    return [list(TEMPLATE_EXAMPLE)] if with_example else []
