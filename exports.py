"""UO-18: CSV (UTF-8 BOM) and minimal real .xlsx export built with the standard library only."""
from __future__ import annotations

import csv
import io
import zipfile
from typing import Any, Iterable, Sequence
from xml.sax.saxutils import escape

BOM = "\ufeff"
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def neutralize(value: Any) -> str:
    """Convert to text and defuse spreadsheet formula injection (prefix ' for = + - @ tab CR)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "ใช่" if value else "ไม่ใช่"
    text = str(value)
    if text[:1] in _FORMULA_PREFIXES:
        # plain negative numbers are safe and should stay numeric-looking
        if text[:1] == "-" and _is_number(text):
            return text
        return "'" + text
    return text


def _is_number(text: str) -> bool:
    try:
        float(text.replace(",", ""))
        return True
    except ValueError:
        return False


def to_csv(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow([neutralize(h) for h in headers])
    for r in rows:
        w.writerow([neutralize(v) for v in r])
    return (BOM + buf.getvalue()).encode("utf-8")


def _col_letter(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, rem = divmod(i - 1, 26)
        s = chr(65 + rem) + s
    return s


def _xml_text(text: str) -> str:
    return escape("".join(ch for ch in text if ch in "\t\n\r" or ord(ch) >= 32))


def _cell(ref: str, value: Any, style: int = 0) -> str:
    st = f' s="{style}"' if style else ""
    if isinstance(value, bool) or value is None:
        return f'<c r="{ref}"{st} t="inlineStr"><is><t>{_xml_text(neutralize(value))}</t></is></c>'
    if isinstance(value, (int, float)):
        return f'<c r="{ref}"{st}><v>{value}</v></c>'
    text = neutralize(value)
    return f'<c r="{ref}"{st} t="inlineStr"><is><t xml:space="preserve">{_xml_text(text)}</t></is></c>'


def to_xlsx(sheet_name: str, headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> bytes:
    """Minimal OOXML workbook (one sheet, bold header row, frozen header)."""
    safe_name = "".join(ch for ch in sheet_name if ch not in "[]:*?/\\")[:31] or "Sheet1"
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
             '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
             'state="frozen"/></sheetView></sheetViews>',
             "<sheetData>"]
    all_rows = [list(headers)] + [list(r) for r in rows]
    for ri, row in enumerate(all_rows, start=1):
        cells = []
        for ci, v in enumerate(row):
            if ri == 1:
                v = str(v)
            cells.append(_cell(f"{_col_letter(ci)}{ri}", v, 1 if ri == 1 else 0))
        lines.append(f'<row r="{ri}">' + "".join(cells) + "</row>")
    lines.append("</sheetData></worksheet>")
    sheet = "".join(lines)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                   'spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-'
                   'officedocument.spreadsheetml.worksheet+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                   'spreadsheetml.styles+xml"/></Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
                   'officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                   f'<sheets><sheet name="{escape(safe_name)}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
                   'worksheet" Target="worksheets/sheet1.xml"/>'
                   '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
                   'styles" Target="styles.xml"/></Relationships>')
        z.writestr("xl/styles.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
                   '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
                   '<fills count="2"><fill><patternFill patternType="none"/></fill>'
                   '<fill><patternFill patternType="gray125"/></fill></fills>'
                   '<borders count="1"><border/></borders>'
                   '<cellStyleXfs count="1"><xf/></cellStyleXfs>'
                   '<cellXfs count="2"><xf fontId="0"/><xf fontId="1" applyFont="1"/></cellXfs>'
                   "</styleSheet>")
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return out.getvalue()


# ------------------------------------------------------------------ UO-20: OCR scans / accounting entries
OCR_SCAN_HEADERS = ["รหัสสแกน", "สถานะ", "แหล่งที่มา", "AI", "ประเภทเอกสาร", "เลขที่เอกสาร", "วันที่เอกสาร",
                    "คู่ค้า/ผู้โอน", "ธนาคาร", "รายรับ/รายจ่าย", "ยอดก่อนภาษี", "VAT", "ยอดรวม", "สกุลเงิน",
                    "รายการสินค้า", "ความมั่นใจ", "คำเตือน", "การยืนยัน", "ผู้สแกน", "เวลาสแกน (UTC+7)", "ลิงก์รูป"]
ACCOUNTING_HEADERS = ["รหัสบัญชี", "รหัสสแกน", "ประเภทเอกสาร", "รายรับ/รายจ่าย", "เลขที่เอกสาร", "วันที่เอกสาร",
                      "คู่ค้า/ผู้โอน", "ธนาคาร", "เลขอ้างอิงธนาคาร", "ยอดก่อนภาษี", "VAT", "ยอดรวม", "สกุลเงิน",
                      "หมายเหตุ", "ผู้ยืนยัน", "เวลายืนยัน (UTC+7)"]


def _bkk_iso_text(v: Any) -> str:
    from datetime import datetime, timedelta, timezone

    try:
        dt = datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=7))).strftime("%d/%m/%Y %H:%M")
    except Exception:
        return "" if v is None else str(v)


def export_ocr_scans(scans: Iterable[dict[str, Any]], status_th: dict[str, str], doc_type_th: dict[str, str],
                     direction_th: dict[str, str]) -> tuple[list[str], list[list[Any]]]:
    """Rows for CSV / XLSX export of OCR scans (neutralised by to_csv / to_xlsx)."""
    rows: list[list[Any]] = []
    for s in scans:
        ex = s.get("extracted") or {}
        items = "; ".join(
            f"{i.get('matched_sku') or i.get('raw_code') or '-'} {i.get('description') or ''} x{i.get('qty') if i.get('qty') is not None else '-'}"
            for i in (ex.get("line_items") or []) if isinstance(i, dict))
        confs = ", ".join(sorted((s.get("confirmations") or {}).keys()))
        rows.append([
            s.get("scan_id"), status_th.get(s.get("status"), s.get("status")),
            "LINE" if s.get("source") == "line" else "เว็บ",
            s.get("provider") or "กรอกเอง/ไม่มี AI",
            doc_type_th.get(ex.get("doc_type"), ex.get("doc_type")), ex.get("ref_no"), ex.get("doc_date"),
            ex.get("party_name"), ex.get("bank_name"), direction_th.get(ex.get("direction"), ex.get("direction")),
            ex.get("subtotal"), ex.get("vat"), ex.get("total"), ex.get("currency"), items,
            ex.get("confidence"), " | ".join(ex.get("warnings") or []), confs, s.get("created_by"),
            _bkk_iso_text(s.get("created_at")), s.get("image_url"),
        ])
    return list(OCR_SCAN_HEADERS), rows


def export_accounting_entries(entries: Iterable[dict[str, Any]], doc_type_th: dict[str, str],
                             direction_th: dict[str, str]) -> tuple[list[str], list[list[Any]]]:
    rows: list[list[Any]] = []
    for e in entries:
        rows.append([
            e.get("entry_id"), e.get("scan_id"), doc_type_th.get(e.get("doc_type"), e.get("doc_type")),
            direction_th.get(e.get("direction"), e.get("direction")), e.get("ref_no"), e.get("doc_date"),
            e.get("party_name"), e.get("bank_name"), e.get("bank_ref"), e.get("subtotal"), e.get("vat"),
            e.get("total"), e.get("currency"), e.get("note"), e.get("confirmed_by"),
            _bkk_iso_text(e.get("confirmed_at")),
        ])
    return list(ACCOUNTING_HEADERS), rows


EXPENSE_HEADERS = [
    "รหัสเบิก", "วันที่ใบเสร็จ", "ผู้เบิก", "ชื่อผู้ใช้", "หมวดหมู่", "ร้านค้า/ผู้รับเงิน",
    "รายละเอียดรายการ", "เลขที่เอกสาร", "ก่อน VAT", "VAT", "ยอดรวม (บาท)", "อ้างอิงการจ่าย",
    "หมายเหตุ", "สถานะ", "รหัสสแกน", "ผู้ตรวจสอบ", "เวลาตรวจ", "เหตุผลไม่อนุมัติ",
    "อ้างอิงจ่ายคืน", "เวลาจ่ายคืน", "วันที่บันทึก", "รูปใบเสร็จ",
]


def export_expense_claims(claims: Iterable[dict[str, Any]], category_th: dict[str, str],
                          status_th: dict[str, str]) -> tuple[list[str], list[list[Any]]]:
    """Rows for CSV / XLSX export of personal expense claims (neutralised by to_csv / to_xlsx)."""
    rows: list[list[Any]] = []
    for c in claims:
        rows.append([
            c.get("claim_id"), c.get("expense_date"), c.get("full_name") or c.get("username"),
            c.get("username"), category_th.get(c.get("category"), c.get("category")),
            c.get("merchant"), c.get("description"), c.get("ref_no"),
            c.get("subtotal"), c.get("vat"), c.get("total"), c.get("payment_ref"),
            c.get("note"), status_th.get(c.get("status"), c.get("status")),
            c.get("scan_id"), c.get("reviewed_by_name"), _bkk_iso_text(c.get("reviewed_at")),
            c.get("reject_reason"), c.get("reimbursement_ref"), _bkk_iso_text(c.get("reimbursed_at")),
            _bkk_iso_text(c.get("created_at")), c.get("image_url"),
        ])
    return list(EXPENSE_HEADERS), rows


def to_xlsx_multi(sheets: Sequence[tuple[str, Sequence[str], Iterable[Sequence[Any]]]]) -> bytes:
    """Build a multi-sheet .xlsx workbook with no external dependencies."""
    if not sheets:
        sheets = [("Sheet1", ["ข้อมูล"], [])]
    used_names: set[str] = set()
    clean_sheets: list[tuple[str, Sequence[str], Iterable[Sequence[Any]]]] = []
    for idx, (raw_name, headers, rows) in enumerate(sheets, start=1):
        name = (raw_name or f"Sheet{idx}").replace("/", "-").replace(chr(92), "-").replace("*", "").replace("?", "").replace("[", "").replace("]", "").replace(":", "")[:31] or f"Sheet{idx}"
        base = name
        n = 2
        while name in used_names:
            suffix = f"_{n}"
            name = base[:31 - len(suffix)] + suffix
            n += 1
        used_names.add(name)
        clean_sheets.append((name, headers, rows))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        ct_overrides = [
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        ]
        wb_sheets = []
        wb_rels = [
            '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        ]
        for idx, (sname, headers, rows) in enumerate(clean_sheets, start=1):
            ct_overrides.append(
                f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
            wb_sheets.append(f'<sheet name="{escape(sname)}" sheetId="{idx}" r:id="rId{idx}"/>')
            wb_rels.append(
                f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
            )
            row_xml = [
                f'<row r="1">{"".join(_cell(f"{_col_letter(i)}1", h, style=1) for i, h in enumerate(headers))}</row>'
            ]
            for r_idx, row in enumerate(rows, start=2):
                cells = "".join(_cell(f"{_col_letter(i)}{r_idx}", v, style=0) for i, v in enumerate(row))
                row_xml.append(f'<row r="{r_idx}">{cells}</row>')
            sheet_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml)}</sheetData>'
                '</worksheet>'
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", sheet_xml)

        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            + "".join(ct_overrides)
            + '</Types>',
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>',
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets)}</sheets>'
            '</workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(wb_rels)
            + '</Relationships>',
        )
        zf.writestr(
            "xl/styles.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2">'
            '<font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font>'
            '</fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
            '</cellXfs>'
            '</styleSheet>',
        )
    return buf.getvalue()
