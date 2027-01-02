"""UO-69: Server-side A4 Thai PDF generator for Wholesale documents (SO, DO, INV, BN, REC, CN/DN)
using Sarabun TrueType fonts + Pillow (same proven approach as app/quote_pdf.py; works in LINE iOS).
"""
from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("stockbot.wholesale_pdf")

FONT_DIR = Path(__file__).parent / "fonts"
PAGE_W, PAGE_H = 1240, 1754  # A4 @ 150 dpi
MARGIN = 68
NAVY = (30, 58, 95)
GOLD = (176, 141, 87)
MUTED = (100, 116, 139)
LINE = (214, 221, 231)
DARK = (31, 41, 55)
BG_SOFT = (248, 250, 252)


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "Sarabun-Bold.ttf" if bold else "Sarabun-Regular.ttf"
    return ImageFont.truetype(str(FONT_DIR / name), size)


def _money(v: Any) -> str:
    try:
        return f"{float(v or 0):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _dstr(iso: Any) -> str:
    t = str(iso or "")[:10]
    if len(t) == 10 and t[4] == "-":
        return f"{t[8:10]}/{t[5:7]}/{int(t[0:4]) + 543}"
    return "-"


def _fetch_logo(url: str) -> Image.Image | None:
    if not url or urlparse(url).scheme != "https":
        return None
    try:
        with httpx.Client(timeout=4.0, follow_redirects=True) as cli:
            r = cli.get(url)
            if r.status_code == 200 and len(r.content) < 2_500_000:
                img = Image.open(io.BytesIO(r.content)).convert("RGBA")
                img.thumbnail((110, 110))
                return img
    except Exception:
        return None
    return None


class _DocCanvas:
    def __init__(self) -> None:
        self.pages: list[Image.Image] = []
        self.img: Image.Image
        self.draw: ImageDraw.ImageDraw
        self.y = MARGIN
        self.new_page()

    def new_page(self) -> None:
        self.img = Image.new("RGB", (PAGE_W, PAGE_H), "white")
        self.draw = ImageDraw.Draw(self.img)
        self.pages.append(self.img)
        self.y = MARGIN

    def ensure(self, need_h: int) -> None:
        if self.y + need_h > PAGE_H - MARGIN - 40:
            self.new_page()

    def text(self, xy: tuple[int, int], txt: str, size: int = 20, bold: bool = False,
             color: tuple[int, int, int] = DARK, anchor: str | None = None) -> None:
        self.draw.text(xy, str(txt or ""), font=_font(size, bold), fill=color, anchor=anchor)

    def wrap(self, txt: str, size: int, max_w: int, bold: bool = False) -> list[str]:
        f = _font(size, bold)
        out: list[str] = []
        for para in str(txt or "").splitlines() or [""]:
            line = ""
            for ch in para:
                cand = line + ch
                if f.getlength(cand) <= max_w:
                    line = cand
                else:
                    if line:
                        out.append(line)
                    line = ch
            if line or not out:
                out.append(line)
        return out

    def hline(self, y: int | None = None, color: tuple[int, int, int] = LINE, width: int = 2) -> None:
        yy = self.y if y is None else y
        self.draw.line((MARGIN, yy, PAGE_W - MARGIN, yy), fill=color, width=width)

    def to_pdf(self) -> bytes:
        buf = io.BytesIO()
        first, rest = self.pages[0], self.pages[1:]
        first.save(buf, format="PDF", resolution=150.0, save_all=True, append_images=rest)
        return buf.getvalue()


def _draw_header(doc: _DocCanvas, comp: dict[str, Any], title_th: str, title_en: str, doc_no: str, meta_rows: list[tuple[str, str]]) -> None:
    left = MARGIN
    logo = _fetch_logo(str(comp.get("logo_url") or ""))
    if logo:
        bg = Image.new("RGB", logo.size, "white")
        bg.paste(logo, mask=logo.split()[3])
        doc.img.paste(bg, (left, doc.y))
        left += logo.width + 18

    right_x = PAGE_W - MARGIN
    name_th = str(comp.get("name_th") or "บริษัท")
    name_en = str(comp.get("name_en") or "")
    doc.text((left, doc.y), name_th, 28, True, NAVY)
    y_l = doc.y + 38
    if name_en:
        doc.text((left, y_l), name_en, 18, True, MUTED)
        y_l += 26
    for ln in doc.wrap(str(comp.get("address") or ""), 17, 600):
        doc.text((left, y_l), ln, 17, False, DARK)
        y_l += 23
    tax_id = str(comp.get("tax_id") or "")
    bl = str(comp.get("branch_label") or "สำนักงานใหญ่")
    phone = str(comp.get("phone") or "")
    info = " · ".join(x for x in [f"เลขประจำตัวผู้เสียภาษี {tax_id}" if tax_id else "", bl, f"โทร. {phone}" if phone else ""] if x)
    if info:
        doc.text((left, y_l), info, 17, False, MUTED)
        y_l += 24

    # Right box: title & doc no
    y_r = doc.y
    doc.text((right_x, y_r), title_th, 28, True, NAVY, anchor="ra")
    y_r += 36
    doc.text((right_x, y_r), title_en, 16, True, GOLD, anchor="ra")
    y_r += 28
    doc.text((right_x, y_r), f"เลขที่: {doc_no}", 20, True, DARK, anchor="ra")
    y_r += 28
    for k, v in meta_rows:
        doc.text((right_x, y_r), f"{k}: {v}", 17, False, MUTED, anchor="ra")
        y_r += 23

    doc.y = max(y_l, y_r) + 14
    doc.hline(color=NAVY, width=3)
    doc.y += 16


def _draw_customer_box(doc: _DocCanvas, cust: dict[str, Any], extra_right: list[tuple[str, str]] | None = None) -> None:
    top = doc.y
    lines_l = [f"ลูกค้า: {cust.get('name') or '-'}"]
    if cust.get("contact_name"):
        lines_l.append(f"ผู้ติดต่อ: {cust['contact_name']}" + (f" · โทร. {cust['phone']}" if cust.get("phone") else ""))
    elif cust.get("phone"):
        lines_l.append(f"โทร. {cust['phone']}")
    if cust.get("address"):
        lines_l.extend(doc.wrap(f"ที่อยู่: {cust['address']}", 17, 620))
    if cust.get("tax_id"):
        lines_l.append(f"เลขผู้เสียภาษี: {cust['tax_id']} ({cust.get('branch_label') or 'สำนักงานใหญ่'})")

    lines_r = [f"{k}: {v}" for k, v in (extra_right or []) if v]
    box_h = max(len(lines_l), len(lines_r), 2) * 25 + 24
    doc.ensure(box_h + 20)
    doc.draw.rounded_rectangle((MARGIN, top, PAGE_W - MARGIN, top + box_h), radius=10, fill=BG_SOFT, outline=LINE, width=2)
    yy = top + 12
    for i, ln in enumerate(lines_l):
        doc.text((MARGIN + 16, yy), ln, 18 if i == 0 else 17, bold=(i == 0), color=NAVY if i == 0 else DARK)
        yy += 25
    yr = top + 12
    for ln in lines_r:
        doc.text((PAGE_W - MARGIN - 16, yr), ln, 17, False, DARK, anchor="ra")
        yr += 25
    doc.y = top + box_h + 18


def _draw_items_table(doc: _DocCanvas, items: list[dict[str, Any]], *, show_price: bool = True) -> None:
    # Columns
    x_no = MARGIN + 10
    x_desc = MARGIN + 65
    x_qty = PAGE_W - MARGIN - (320 if show_price else 90)
    x_up = PAGE_W - MARGIN - 180
    x_tot = PAGE_W - MARGIN - 12

    doc.ensure(60)
    doc.draw.rectangle((MARGIN, doc.y, PAGE_W - MARGIN, doc.y + 42), fill=NAVY)
    hy = doc.y + 10
    doc.text((x_no, hy), "#", 18, True, (255, 255, 255))
    doc.text((x_desc, hy), "รายการสินค้า / รหัส", 18, True, (255, 255, 255))
    doc.text((x_qty, hy), "จำนวน", 18, True, (255, 255, 255), anchor="ra")
    if show_price:
        doc.text((x_up, hy), "ราคา/หน่วย", 18, True, (255, 255, 255), anchor="ra")
        doc.text((x_tot, hy), "รวมเงิน", 18, True, (255, 255, 255), anchor="ra")
    doc.y += 46

    desc_w = (x_qty - x_desc - 30)
    for idx, it in enumerate(items, start=1):
        label = (f"[{it['sku']}] " if it.get("sku") else "") + str(it.get("name") or "-")
        wrapped = doc.wrap(label, 17, max(200, desc_w))
        row_h = max(34, len(wrapped) * 23 + 12)
        doc.ensure(row_h + 10)
        if idx % 2 == 0:
            doc.draw.rectangle((MARGIN, doc.y, PAGE_W - MARGIN, doc.y + row_h), fill=BG_SOFT)
        ry = doc.y + 7
        doc.text((x_no, ry), str(idx), 17, False, MUTED)
        for j, ln in enumerate(wrapped):
            doc.text((x_desc, ry + j * 23), ln, 17, False, DARK)
        qtxt = f"{int(it.get('qty') or 0):,} {it.get('unit') or 'ชิ้น'}"
        doc.text((x_qty, ry), qtxt, 17, False, DARK, anchor="ra")
        if show_price:
            doc.text((x_up, ry), _money(it.get("unit_price")), 17, False, DARK, anchor="ra")
            doc.text((x_tot, ry), _money(it.get("line_total")), 17, True, DARK, anchor="ra")
        doc.y += row_h
        doc.hline(color=LINE, width=1)
    doc.y += 14


def _draw_totals_and_sigs(doc: _DocCanvas, summary_rows: list[tuple[str, str, bool]], baht_text: str, notes: str, sig_labels: tuple[str, str]) -> None:
    doc.ensure(260)
    top = doc.y
    # Left: baht text + notes
    if baht_text:
        doc.draw.rounded_rectangle((MARGIN, top, MARGIN + 560, top + 46), radius=8, fill=BG_SOFT, outline=LINE)
        doc.text((MARGIN + 14, top + 12), f"({baht_text})", 18, True, NAVY)
    yl = top + 58
    if notes:
        doc.text((MARGIN, yl), "หมายเหตุ:", 17, True, MUTED)
        yl += 24
        for ln in doc.wrap(notes, 16, 550)[:5]:
            doc.text((MARGIN, yl), ln, 16, False, DARK)
            yl += 22

    # Right: summary
    yr = top
    for label, val, is_bold in summary_rows:
        sz = 21 if is_bold else 18
        col = NAVY if is_bold else DARK
        doc.text((PAGE_W - MARGIN - 200, yr), label, sz, is_bold, col, anchor="ra")
        doc.text((PAGE_W - MARGIN - 8, yr), val, sz, is_bold, col, anchor="ra")
        yr += 30 if is_bold else 26

    doc.y = max(yl, yr) + 42
    doc.ensure(120)
    # Two signature lines
    mid = PAGE_W // 2
    for sx, lbl in ((MARGIN + 60, sig_labels[0]), (mid + 60, sig_labels[1])):
        doc.draw.line((sx, doc.y + 52, sx + 380, doc.y + 52), fill=DARK, width=1)
        doc.text((sx + 190, doc.y + 62), lbl, 17, True, DARK, anchor="ma")
        doc.text((sx + 190, doc.y + 86), "วันที่ ______ / ______ / ________", 15, False, MUTED, anchor="ma")


def render_wholesale_pdf(doc_type: str, data: dict[str, Any]) -> bytes:
    """Render SO / DO / INV / BN / REC / NOTE as an A4 Thai PDF."""
    doc = _DocCanvas()
    comp = data.get("company_snapshot") or {}
    cust = data.get("customer_snapshot") or {}
    dt = doc_type.lower()

    if dt == "so":
        _draw_header(doc, comp, "ใบสั่งขาย", "SALES ORDER", str(data.get("order_no") or ""), [
            ("วันที่ออก", _dstr(data.get("issue_date"))),
            ("ครบกำหนด", _dstr(data.get("due_date"))),
            ("คลังสินค้า", str(data.get("warehouse_code") or "-")),
        ])
        _draw_customer_box(doc, cust, [
            ("เครดิตเทอม", f"{cust.get('credit_term_days', 30)} วัน"),
            ("อ้างอิงใบเสนอราคา", str(data.get("quote_no") or "")),
        ])
        _draw_items_table(doc, data.get("items") or [], show_price=True)
        rows = [
            ("รวมเป็นเงิน", _money(data.get("subtotal")), False),
            ("ส่วนลดรวม", _money(data.get("discount_amount")), False),
            ("มูลค่าก่อนภาษี", _money(data.get("vat_base")), False),
            ("ภาษีมูลค่าเพิ่ม 7%", _money(data.get("vat_amount")), False),
            ("ยอดสุทธิรวมทั้งสิ้น", _money(data.get("grand_total")) + " บาท", True),
        ]
        _draw_totals_and_sigs(doc, rows, str(data.get("baht_text") or ""), str(data.get("notes") or ""), ("ผู้สั่งซื้อ / ลูกค้า", "ผู้รับคำสั่งซื้อ / ผู้อนุมัติ"))

    elif dt == "do":
        _draw_header(doc, comp, "ใบส่งของ", "DELIVERY NOTE", str(data.get("delivery_no") or ""), [
            ("วันที่ส่งของ", _dstr(data.get("delivery_date"))),
            ("อ้างอิงใบสั่งขาย", str(data.get("order_no") or "-")),
            ("ตัดสต๊อกจากคลัง", str(data.get("warehouse_code") or "-")),
        ])
        _draw_customer_box(doc, cust, [("ผู้รับสินค้า", str(data.get("receiver_name") or ""))])
        _draw_items_table(doc, data.get("items") or [], show_price=False)
        total_qty = sum(int(i.get("qty") or 0) for i in (data.get("items") or []))
        _draw_totals_and_sigs(doc, [("จำนวนสินค้าส่งรวม", f"{total_qty:,} หน่วย", True)], "", str(data.get("notes") or ""), ("ผู้รับสินค้า (ได้รับสินค้าครบถ้วนแล้ว)", "ผู้ส่งสินค้า"))

    elif dt == "inv":
        is_vat = bool(comp.get("vat_registered", True)) and data.get("vat_mode") != "none"
        title_th = "ใบแจ้งหนี้ / ใบกำกับภาษี" if is_vat else "ใบแจ้งหนี้"
        title_en = "INVOICE / TAX INVOICE" if is_vat else "INVOICE"
        _draw_header(doc, comp, title_th, title_en, str(data.get("invoice_no") or ""), [
            ("วันที่ออก", _dstr(data.get("issue_date"))),
            ("วันครบกำหนดชำระ", _dstr(data.get("due_date"))),
            ("อ้างอิง SO/DO", " / ".join(x for x in [data.get("order_no"), data.get("delivery_no")] if x) or "-"),
        ])
        _draw_customer_box(doc, cust, [("เครดิตเทอม", f"{cust.get('credit_term_days', 30)} วัน")])
        _draw_items_table(doc, data.get("items") or [], show_price=True)
        rows = [
            ("รวมเป็นเงิน", _money(data.get("subtotal")), False),
            ("ส่วนลดรวม", _money(data.get("discount_amount")), False),
            ("มูลค่าก่อนภาษี", _money(data.get("vat_base")), False),
            ("ภาษีมูลค่าเพิ่ม 7%", _money(data.get("vat_amount")), False),
            ("ยอดสุทธิรวมทั้งสิ้น", _money(data.get("grand_total")) + " บาท", True),
        ]
        _draw_totals_and_sigs(doc, rows, str(data.get("baht_text") or ""), str(data.get("notes") or ""), ("ผู้รับสินค้า / ผู้รับวางบิล", "ผู้มีอำนาจลงนาม"))

    elif dt == "bn":
        _draw_header(doc, comp, "ใบวางบิล", "BILLING NOTE", str(data.get("billing_no") or ""), [
            ("วันที่วางบิล", _dstr(data.get("issue_date"))),
            ("วันนัดชำระเงิน", _dstr(data.get("due_date"))),
            ("จำนวนเอกสาร", f"{len(data.get('invoice_rows') or [])} ใบ"),
        ])
        _draw_customer_box(doc, cust)
        # Table of invoices
        doc.ensure(60)
        doc.draw.rectangle((MARGIN, doc.y, PAGE_W - MARGIN, doc.y + 42), fill=NAVY)
        hy = doc.y + 10
        doc.text((MARGIN + 12, hy), "#", 18, True, (255, 255, 255))
        doc.text((MARGIN + 70, hy), "เลขที่ใบแจ้งหนี้", 18, True, (255, 255, 255))
        doc.text((MARGIN + 380, hy), "วันที่ออก", 18, True, (255, 255, 255))
        doc.text((MARGIN + 580, hy), "วันครบกำหนด", 18, True, (255, 255, 255))
        doc.text((PAGE_W - MARGIN - 12, hy), "ยอดค้างชำระ (บาท)", 18, True, (255, 255, 255), anchor="ra")
        doc.y += 46
        for idx, ir in enumerate(data.get("invoice_rows") or [], start=1):
            doc.ensure(40)
            if idx % 2 == 0:
                doc.draw.rectangle((MARGIN, doc.y, PAGE_W - MARGIN, doc.y + 36), fill=BG_SOFT)
            ry = doc.y + 7
            doc.text((MARGIN + 12, ry), str(idx), 17, False, MUTED)
            doc.text((MARGIN + 70, ry), str(ir.get("invoice_no") or ""), 17, True, DARK)
            doc.text((MARGIN + 380, ry), _dstr(ir.get("issue_date")), 17, False, DARK)
            doc.text((MARGIN + 580, ry), _dstr(ir.get("due_date")), 17, False, DARK)
            doc.text((PAGE_W - MARGIN - 12, ry), _money(ir.get("remaining_amount")), 17, True, DARK, anchor="ra")
            doc.y += 36
            doc.hline(color=LINE, width=1)
        doc.y += 16
        _draw_totals_and_sigs(doc, [("ยอดรวมวางบิลทั้งสิ้น", _money(data.get("total_amount")) + " บาท", True)], str(data.get("baht_text") or ""), str(data.get("notes") or ""), ("ผู้รับวางบิล", "ผู้วางบิล"))

    elif dt == "rec":
        _draw_header(doc, comp, "ใบเสร็จรับเงิน", "OFFICIAL RECEIPT", str(data.get("receipt_no") or ""), [
            ("วันที่รับชำระ", _dstr(data.get("payment_date"))),
            ("วิธีชำระเงิน", str(data.get("payment_method_label") or data.get("payment_method") or "-")),
        ])
        extra = []
        if data.get("bank_name"):
            extra.append(("ธนาคาร", str(data["bank_name"])))
        if data.get("cheque_no"):
            extra.append(("เลขที่เช็ค", f"{data['cheque_no']} ({_dstr(data.get('cheque_date'))})"))
        _draw_customer_box(doc, cust, extra)
        doc.ensure(60)
        doc.draw.rectangle((MARGIN, doc.y, PAGE_W - MARGIN, doc.y + 42), fill=NAVY)
        hy = doc.y + 10
        doc.text((MARGIN + 12, hy), "#", 18, True, (255, 255, 255))
        doc.text((MARGIN + 70, hy), "เลขที่ใบแจ้งหนี้ที่ชำระ", 18, True, (255, 255, 255))
        doc.text((PAGE_W - MARGIN - 200, hy), "ภาษีหัก ณ ที่จ่าย", 18, True, (255, 255, 255), anchor="ra")
        doc.text((PAGE_W - MARGIN - 12, hy), "ยอดตัดหนี้ (บาท)", 18, True, (255, 255, 255), anchor="ra")
        doc.y += 46
        for idx, al in enumerate(data.get("allocations") or [], start=1):
            doc.ensure(40)
            if idx % 2 == 0:
                doc.draw.rectangle((MARGIN, doc.y, PAGE_W - MARGIN, doc.y + 36), fill=BG_SOFT)
            ry = doc.y + 7
            doc.text((MARGIN + 12, ry), str(idx), 17, False, MUTED)
            doc.text((MARGIN + 70, ry), str(al.get("invoice_no") or ""), 17, True, DARK)
            doc.text((PAGE_W - MARGIN - 200, ry), _money(al.get("wht_amount")), 17, False, MUTED, anchor="ra")
            doc.text((PAGE_W - MARGIN - 12, ry), _money(al.get("amount")), 17, True, DARK, anchor="ra")
            doc.y += 36
            doc.hline(color=LINE, width=1)
        doc.y += 16
        rows = [
            ("ยอดตัดชำระหนี้รวม", _money(data.get("gross_paid")), False),
            (f"หัก ณ ที่จ่าย ({int(data.get('wht_rate') or 0)}%)", _money(data.get("wht_amount")), False),
            ("ยอดเงินรับสุทธิ", _money(data.get("net_received")) + " บาท", True),
        ]
        _draw_totals_and_sigs(doc, rows, str(data.get("baht_text") or ""), str(data.get("notes") or ""), ("ผู้ชำระเงิน", "ผู้รับเงิน / ผู้มีอำนาจลงนาม"))

    else:  # credit / debit note
        is_cn = data.get("note_type") == "credit"
        title_th = "ใบลดหนี้ / ใบกำกับภาษี" if is_cn else "ใบเพิ่มหนี้ / ใบกำกับภาษี"
        title_en = "CREDIT NOTE" if is_cn else "DEBIT NOTE"
        _draw_header(doc, comp, title_th, title_en, str(data.get("note_no") or ""), [
            ("วันที่ออก", _dstr(data.get("issue_date"))),
            ("อ้างอิงใบแจ้งหนี้", str(data.get("invoice_no") or "-")),
        ])
        extra = [("เหตุผล", str(data.get("reason") or "-"))]
        if data.get("return_to_stock"):
            extra.append(("รับคืนสต๊อกเข้าคลัง", str(data.get("return_warehouse_code") or "WH-RTN")))
        _draw_customer_box(doc, cust, extra)
        _draw_items_table(doc, data.get("items") or [], show_price=True)
        rows = [
            ("มูลค่าก่อนภาษี", _money(data.get("vat_base")), False),
            ("ภาษีมูลค่าเพิ่ม 7%", _money(data.get("vat_amount")), False),
            ("ยอดสุทธิรวมทั้งสิ้น", _money(data.get("grand_total")) + " บาท", True),
        ]
        _draw_totals_and_sigs(doc, rows, str(data.get("baht_text") or ""), str(data.get("reason") or ""), ("ผู้รับเอกสาร", "ผู้มีอำนาจลงนาม"))

    return doc.to_pdf()
