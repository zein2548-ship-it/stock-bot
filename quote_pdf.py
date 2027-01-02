"""Server-side quotation PDF for browsers that cannot print, including LINE on iOS."""
from __future__ import annotations

import base64
import io
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger(__name__)

FONT_DIR = Path(__file__).parent / "fonts"
PAGE_W, PAGE_H = 1240, 1754  # A4 at 150 dpi
MARGIN = 70
NAVY = (30, 58, 95)
GOLD = (176, 141, 87)
MUTED = (107, 114, 128)
LINE = (214, 221, 231)
DARK = (31, 41, 55)


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "Sarabun-Bold.ttf" if bold else "Sarabun-Regular.ttf"
    return ImageFont.truetype(str(FONT_DIR / name), size)


def _money(v: Any) -> str:
    try:
        return f"{float(v or 0):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _qty(v: Any) -> str:
    try:
        n = float(v or 0)
    except (TypeError, ValueError):
        return "0"
    return f"{n:,.3f}".rstrip("0").rstrip(".")


def _date(iso: Any) -> str:
    t = str(iso or "")[:10]
    if len(t) == 10 and t[4] == "-":
        return f"{t[8:10]}/{t[5:7]}/{t[0:4]}"
    return "-"


def _ts(iso: Any) -> str:
    t = str(iso or "").replace("T", " ")
    return (t[:19] + " (UTC+7)") if t else "-"


class _Doc:
    def __init__(self) -> None:
        self.pages: list[Image.Image] = []
        self.img = Image.new("RGB", (PAGE_W, PAGE_H), "white")
        self.draw = ImageDraw.Draw(self.img)
        self.y = MARGIN

    def new_page(self) -> None:
        self.pages.append(self.img)
        self.img = Image.new("RGB", (PAGE_W, PAGE_H), "white")
        self.draw = ImageDraw.Draw(self.img)
        self.y = MARGIN

    def need(self, h: int) -> None:
        if self.y + h > PAGE_H - MARGIN:
            self.new_page()

    def text(self, xy: tuple[int, int], text: str, size: int = 22, bold: bool = False,
             fill: tuple[int, int, int] = DARK, anchor: str | None = None) -> None:
        self.draw.text(xy, text, font=_font(size, bold), fill=fill, anchor=anchor)

    def width(self, text: str, size: int, bold: bool = False) -> int:
        return int(self.draw.textlength(text, font=_font(size, bold)))

    def wrap(self, text: str, size: int, max_w: int, bold: bool = False) -> list[str]:
        text = str(text or "")
        lines: list[str] = []
        for para in text.splitlines() or [""]:
            if not para:
                lines.append("")
                continue
            cur = ""
            for ch in para:
                trial = cur + ch
                if cur and self.width(trial, size, bold) > max_w:
                    lines.append(cur)
                    cur = ch
                else:
                    cur = trial
            lines.append(cur)
        return lines or [""]

    def finish(self) -> bytes:
        self.pages.append(self.img)
        buf = io.BytesIO()
        self.pages[0].save(buf, format="PDF", save_all=True, append_images=self.pages[1:], resolution=150)
        return buf.getvalue()


async def _fetch_image(url: str | None) -> Image.Image | None:
    if not url:
        return None
    raw = str(url)
    try:
        if raw.startswith("data:image/"):
            b64 = raw.split(",", 1)[1]
            data = base64.b64decode(b64)
        elif raw.startswith("https://"):
            async with httpx.AsyncClient(timeout=8, follow_redirects=True) as client:
                resp = await client.get(raw)
                if resp.status_code != 200 or len(resp.content) > 4_000_000:
                    return None
                data = resp.content
        else:
            return None
        img = Image.open(io.BytesIO(data))
        img.load()
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA")
        return img
    except Exception:
        log.debug("pdf image skipped", exc_info=True)
        return None


def _paste(doc: _Doc, img: Image.Image, box: tuple[int, int, int, int]) -> None:
    x, y, w, h = box
    im = img.copy()
    im.thumbnail((w, h))
    if im.mode == "RGBA":
        bg = Image.new("RGB", im.size, "white")
        bg.paste(im, mask=im.split()[-1])
        im = bg
    elif im.mode != "RGB":
        im = im.convert("RGB")
    px = x + (w - im.width) // 2
    py = y + (h - im.height) // 2
    doc.img.paste(im, (px, py))


def _customer_name(c: dict[str, Any]) -> str:
    for key in ("company_name", "contact_name", "name", "project_name"):
        val = str(c.get(key) or "").strip()
        if val:
            return val
    return "-"


async def render_quotation_pdf(q: dict[str, Any], *, signatures: dict[str, Any] | None = None) -> bytes:
    doc = _Doc()
    profile = q.get("profile") or {}
    branch = q.get("branch") or {}
    logo = await _fetch_image(profile.get("logo_url"))
    left = MARGIN
    if logo:
        _paste(doc, logo, (left, doc.y, 110, 110))
        left += 130
    title = str(profile.get("company_name") or "")
    if branch.get("display_title"):
        title = (title + " — " + str(branch["display_title"])).strip(" —")
    doc.text((left, doc.y), title or "ใบเสนอราคา", 32, True, NAVY)
    y = doc.y + 44
    if profile.get("company_name_en"):
        doc.text((left, y), str(profile["company_name_en"]), 20, True, (71, 85, 105))
        y += 30
    addr = str(branch.get("address") or profile.get("address") or "")
    for line in doc.wrap(addr, 18, 620):
        doc.text((left, y), line, 18)
        y += 26
    bits = []
    if profile.get("tax_id"):
        bits.append("เลขประจำตัวผู้เสียภาษี " + str(profile["tax_id"]))
    if branch.get("tax_branch_no"):
        bits.append("สาขาที่ " + str(branch["tax_branch_no"]))
    if branch.get("phone") or profile.get("phone"):
        bits.append("โทร. " + str(branch.get("phone") or profile.get("phone")))
    if profile.get("email"):
        bits.append("อีเมล " + str(profile["email"]))
    for line in doc.wrap(" · ".join(bits), 18, 620):
        doc.text((left, y), line, 18)
        y += 26

    rx = PAGE_W - MARGIN
    doc.text((rx, doc.y), "ใบเสนอราคา", 40, True, NAVY, anchor="ra")
    doc.text((rx, doc.y + 50), "QUOTATION", 18, True, GOLD, anchor="ra")
    meta = [
        ("เลขที่", q.get("quote_no") or "-"),
        ("วันที่", _date(q.get("issue_date"))),
        ("ยืนราคาถึง", _date(q.get("valid_until"))),
        ("อ้างอิง", q.get("reference") or "-"),
    ]
    my = doc.y + 86
    for k, v in meta:
        doc.text((rx, my), str(v), 18, True, anchor="ra")
        doc.text((rx - doc.width(str(v), 18, True) - 16, my), k, 18, False, MUTED, anchor="ra")
        my += 28
    doc.y = max(y, my, doc.y + 120) + 12
    doc.draw.line((MARGIN, doc.y, PAGE_W - MARGIN, doc.y), fill=NAVY, width=4)
    doc.y += 24

    cust = q.get("customer") or {}
    box_top = doc.y
    col_w = (PAGE_W - 2 * MARGIN - 20) // 2
    left_rows = [
        ("ลูกค้า", _customer_name(cust)),
        ("โครงการ", cust.get("project_name")),
        ("ผู้ติดต่อ", cust.get("contact_name")),
        ("โทรศัพท์", cust.get("phone")),
        ("อีเมล", cust.get("email")),
        ("เลขผู้เสียภาษี", cust.get("tax_id")),
        ("ที่อยู่", cust.get("address")),
    ]
    right_rows = [
        ("เงื่อนไขชำระเงิน", q.get("payment_terms") or "-"),
        ("กำหนดส่งมอบ", q.get("delivery_time") or "-"),
        ("ภาษีมูลค่าเพิ่ม", q.get("vat_mode_label") or "-"),
    ]

    def block(x: int, heading: str, rows: list[tuple[str, Any]]) -> int:
        doc.draw.rectangle((x, box_top, x + col_w, box_top + 42), fill=(238, 243, 249), outline=LINE)
        doc.text((x + 12, box_top + 8), heading, 18, True, NAVY)
        yy = box_top + 54
        for k, v in rows:
            if not v:
                continue
            doc.text((x + 12, yy), k, 17, False, MUTED)
            lines = doc.wrap(str(v), 17, col_w - 180)
            for i, line in enumerate(lines):
                doc.text((x + 160, yy + i * 24), line, 17, True)
            yy += max(1, len(lines)) * 24 + 4
        bottom = max(yy + 8, box_top + 120)
        doc.draw.rectangle((x, box_top, x + col_w, bottom), outline=LINE)
        return bottom

    b1 = block(MARGIN, "ลูกค้า / CUSTOMER", left_rows)
    b2 = block(MARGIN + col_w + 20, "รายละเอียด / DETAILS", right_rows)
    doc.y = max(b1, b2) + 24

    headers = ["#", "รายการ", "จำนวน", "หน่วย", "ราคา/หน่วย", "ส่วนลด", "รวมเงิน"]
    cols = [50, 430, 110, 100, 150, 120, 140]
    assert sum(cols) == PAGE_W - 2 * MARGIN

    def header_row() -> None:
        doc.need(46)
        x = MARGIN
        doc.draw.rectangle((MARGIN, doc.y, PAGE_W - MARGIN, doc.y + 42), fill=NAVY)
        for h, w in zip(headers, cols):
            doc.text((x + w // 2, doc.y + 8), h, 17, True, (255, 255, 255), anchor="ma")
            x += w
        doc.y += 42

    header_row()
    for i, it in enumerate(q.get("items") or [], 1):
        name_lines = []
        if it.get("sku"):
            name_lines.append(str(it["sku"]))
        name_lines.extend(doc.wrap(str(it.get("name") or ""), 18, cols[1] - 20, True))
        if it.get("brand"):
            name_lines.append("แบรนด์: " + str(it["brand"]))
        if it.get("description"):
            name_lines.extend(doc.wrap(str(it["description"]), 16, cols[1] - 20))
        row_h = max(48, 16 + len(name_lines) * 24)
        if doc.y + row_h > PAGE_H - MARGIN:
            doc.new_page()
            header_row()
        if i % 2 == 0:
            doc.draw.rectangle((MARGIN, doc.y, PAGE_W - MARGIN, doc.y + row_h), fill=(248, 250, 252))
        doc.draw.rectangle((MARGIN, doc.y, PAGE_W - MARGIN, doc.y + row_h), outline=LINE)
        vals_right_start = 2
        x = MARGIN
        doc.text((x + cols[0] // 2, doc.y + 10), str(i), 18, anchor="ma")
        x += cols[0]
        yy = doc.y + 8
        for li, line in enumerate(name_lines):
            doc.text((x + 10, yy), line, 18 if li < 3 else 16, bold=(li == 0 or (it.get("sku") and li == 1)))
            yy += 24
        x += cols[1]
        dv = float(it.get("discount_value") or 0)
        disc = "-" if not dv else (_qty(dv) + "%" if it.get("discount_type") == "percent" else _money(dv))
        cells = [_qty(it.get("qty")), str(it.get("unit") or ""), _money(it.get("unit_price")), disc, _money(it.get("line_total"))]
        for val, w in zip(cells, cols[vals_right_start:]):
            doc.text((x + w - 10, doc.y + 10), val, 18, anchor="ra")
            x += w
        doc.y += row_h

    doc.y += 22
    t = q.get("totals") or {}
    notes = str(q.get("notes") or "-")
    note_lines = doc.wrap(notes, 18, 560)
    totals_rows = [("รวมเป็นเงิน", _money(t.get("subtotal")))]
    if float(t.get("overall_discount_amount") or 0):
        totals_rows.append(("ส่วนลดท้ายบิล", "-" + _money(t.get("overall_discount_amount"))))
        totals_rows.append(("ราคาหลังหักส่วนลด", _money(t.get("after_discount"))))
    if t.get("vat_mode") != "none":
        totals_rows.append(("มูลค่าก่อน VAT", _money(t.get("amount_before_vat"))))
        label = "ภาษีมูลค่าเพิ่ม 7% (รวมในราคาแล้ว)" if t.get("vat_mode") == "include" else "ภาษีมูลค่าเพิ่ม 7%"
        totals_rows.append((label, _money(t.get("vat_amount"))))
    totals_rows.append(("ยอดสุทธิรวมทั้งสิ้น", _money(t.get("grand_total")) + " บาท"))
    block_h = max(70 + len(note_lines) * 26, 20 + len(totals_rows) * 36 + 50)
    doc.need(block_h)
    top = doc.y
    doc.draw.rectangle((MARGIN, top, MARGIN + 600, top + block_h), outline=LINE)
    doc.draw.rectangle((MARGIN, top, MARGIN + 600, top + 40), fill=(238, 243, 249), outline=LINE)
    doc.text((MARGIN + 12, top + 6), "หมายเหตุ / เงื่อนไข", 18, True, NAVY)
    yy = top + 52
    for line in note_lines:
        doc.text((MARGIN + 12, yy), line, 18)
        yy += 26
    tx = MARGIN + 630
    tw = PAGE_W - MARGIN - tx
    yy = top
    for idx, (lab, val) in enumerate(totals_rows):
        last = idx == len(totals_rows) - 1
        if last:
            doc.draw.rectangle((tx, yy, tx + tw, yy + 42), fill=NAVY)
            doc.text((tx + 12, yy + 8), lab, 18, True, (255, 255, 255))
            doc.text((tx + tw - 12, yy + 8), val, 18, True, (255, 255, 255), anchor="ra")
        else:
            doc.text((tx + 12, yy + 6), lab, 18)
            doc.text((tx + tw - 12, yy + 6), val, 18, anchor="ra")
            doc.draw.line((tx, yy + 34, tx + tw, yy + 34), fill=LINE)
        yy += 40
    baht = str(t.get("baht_text") or "")
    if baht:
        doc.text((tx + tw, yy + 6), baht, 16, False, MUTED, anchor="ra")
    doc.y = top + block_h + 36

    sigs = signatures or {}
    columns = [
        ("internal", "ผู้เสนอราคา / ฝั่งบริษัท", q.get("signatory_prepared")),
        (None, "ผู้อนุมัติ", q.get("signatory_approved")),
        ("customer", "ผู้สั่งซื้อ / ตอบรับใบเสนอราคา", q.get("signatory_customer")),
    ]
    if sigs.get("contract"):
        columns = [
            ("customer", "ฝั่งลูกค้า / ผู้ว่าจ้าง", sigs.get("customer_name")),
            ("internal", "ฝั่งบริษัท / ผู้เสนอราคา", None),
        ]
    doc.need(250)
    n = len(columns)
    gap = 24
    cw = (PAGE_W - 2 * MARGIN - gap * (n - 1)) // n
    for i, (role, label, default_name) in enumerate(columns):
        x = MARGIN + i * (cw + gap)
        doc.draw.rectangle((x, doc.y, x + cw, doc.y + 230), outline=LINE)
        doc.text((x + cw // 2, doc.y + 10), label, 17, True, NAVY, anchor="ma")
        sig = sigs.get(role) if role else None
        if isinstance(sig, dict) and sig.get("signature_url"):
            img = await _fetch_image(str(sig.get("signature_url")))
            if img:
                _paste(doc, img, (x + 16, doc.y + 42, cw - 32, 90))
            doc.text((x + cw // 2, doc.y + 140), "ผู้ลงนาม: " + str(sig.get("signer_name") or "-"), 16, anchor="ma")
            doc.text((x + cw // 2, doc.y + 166), "เวลา: " + _ts(sig.get("signed_at")), 15, False, MUTED, anchor="ma")
        else:
            doc.draw.line((x + 30, doc.y + 130, x + cw - 30, doc.y + 130), fill=(107, 114, 128), width=1)
            name = f"( {default_name} )" if default_name else "( ................................ )"
            doc.text((x + cw // 2, doc.y + 142), name, 16, anchor="ma")
            doc.text((x + cw // 2, doc.y + 176), "วันที่ ......../......../............", 15, False, MUTED, anchor="ma")
    doc.y += 250
    doc.text((PAGE_W // 2, doc.y), "ขอบคุณที่ให้ความไว้วางใจ", 16, False, MUTED, anchor="ma")
    return doc.finish()


async def render_contract_pdf(doc_payload: dict[str, Any]) -> bytes:
    doc = _Doc()
    doc.text((MARGIN, doc.y), str(doc_payload.get("title") or "เอกสารสัญญา"), 34, True, NAVY)
    doc.y += 50
    if doc_payload.get("branch_label"):
        doc.text((MARGIN, doc.y), "สาขา: " + str(doc_payload["branch_label"]), 20)
        doc.y += 32
    if doc_payload.get("customer_name"):
        doc.text((MARGIN, doc.y), "ลูกค้า / คู่สัญญา: " + str(doc_payload["customer_name"]), 20)
        doc.y += 36
    file_url = str(doc_payload.get("file_url") or "")
    mime = str(doc_payload.get("file_mime") or "")
    if file_url and mime.startswith("image/"):
        img = await _fetch_image(file_url)
        if img:
            doc.need(700)
            _paste(doc, img, (MARGIN, doc.y, PAGE_W - 2 * MARGIN, 680))
            doc.y += 700
    elif file_url:
        doc.text((MARGIN, doc.y), "ไฟล์ต้นฉบับ: " + str(doc_payload.get("file_name") or "เอกสาร"), 18)
        doc.y += 36
    return await _finish_contract(doc, doc_payload)


async def _finish_contract(doc: _Doc, payload: dict[str, Any]) -> bytes:
    # Draw signature boxes onto the current page.
    doc.need(250)
    columns = [
        ("customer_sig", "ฝั่งลูกค้า / ผู้ว่าจ้าง"),
        ("internal_sig", "ฝั่งบริษัท / ผู้เสนอราคา"),
    ]
    cw = (PAGE_W - 2 * MARGIN - 24) // 2
    for i, (key, label) in enumerate(columns):
        x = MARGIN + i * (cw + 24)
        doc.draw.rectangle((x, doc.y, x + cw, doc.y + 230), outline=LINE)
        doc.text((x + cw // 2, doc.y + 10), label, 17, True, NAVY, anchor="ma")
        sig = payload.get(key)
        if isinstance(sig, dict) and sig.get("signature_url"):
            img = await _fetch_image(str(sig.get("signature_url")))
            if img:
                _paste(doc, img, (x + 16, doc.y + 42, cw - 32, 90))
            doc.text((x + cw // 2, doc.y + 140), "ผู้ลงนาม: " + str(sig.get("signer_name") or "-"), 16, anchor="ma")
            doc.text((x + cw // 2, doc.y + 166), "เวลา: " + _ts(sig.get("signed_at")), 15, False, MUTED, anchor="ma")
        else:
            doc.draw.line((x + 30, doc.y + 130, x + cw - 30, doc.y + 130), fill=(107, 114, 128), width=1)
    return doc.finish()
