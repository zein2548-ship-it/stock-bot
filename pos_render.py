"""UO-68: Thermal receipt renderer (80mm/58mm HTML + Pillow PNG/PDF) and
Full Tax Invoice renderer (A4 HTML + Pillow Sarabun PDF). Zero new dependencies.
"""
from __future__ import annotations

import html as html_lib
import io
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from app import promptpay

FONT_DIR = Path(__file__).parent / "fonts"
NAVY = (30, 58, 95)
GOLD = (176, 141, 87)
MUTED = (100, 116, 139)
LINE = (203, 213, 225)
DARK = (15, 23, 42)
RED = (185, 28, 28)


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "Sarabun-Bold.ttf" if bold else "Sarabun-Regular.ttf"
    return ImageFont.truetype(str(FONT_DIR / name), size)


def _esc(v: Any) -> str:
    return html_lib.escape(str(v or ""))


def _money(v: Any) -> str:
    try:
        return f"{float(v or 0):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _dt_th(iso: Any) -> str:
    s = str(iso or "").replace("T", " ")
    if len(s) >= 16 and s[4] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]} {s[11:16]}"
    return s[:16] or "-"


def _date_th(iso: Any) -> str:
    s = str(iso or "")[:10]
    if len(s) == 10 and s[4] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    return s or "-"


def _qr_svg_safe(text: str, size_px: int = 128) -> str:
    if not text:
        return ""
    try:
        svg = promptpay.render_qr_svg(text, border=3)
        return svg.replace("<svg ", f'<svg style="width:{size_px}px;height:{size_px}px;display:block;margin:6px auto" ', 1)
    except Exception:
        return ""


def _qr_pil_safe(text: str, size_px: int = 180) -> Image.Image | None:
    if not text:
        return None
    try:
        png = promptpay.render_qr_png(text, scale=6, border=3)
        im = Image.open(io.BytesIO(png)).convert("RGB")
        return im.resize((size_px, size_px), Image.Resampling.NEAREST)
    except Exception:
        return None


def _tax_invoice_url(sale: dict[str, Any], base_url: str) -> str:
    tok = str(sale.get("public_token") or "")
    if not tok:
        return ""
    base = (base_url or "").rstrip("/")
    return f"{base}/tax-invoice/{tok}" if base else f"/tax-invoice/{tok}"


# ------------------------------------------------------------------ 1. Thermal Receipt HTML (80mm / 58mm)
def _effective_profile(doc: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    snap = doc.get("company_snapshot") if isinstance(doc, dict) else None
    if isinstance(snap, dict) and snap:
        from app import companies as _companies
        return _companies.to_quote_profile(snap, profile)
    return profile


def render_thermal_receipt_html(
    sale: dict[str, Any],
    pos_settings: dict[str, Any],
    profile: dict[str, Any],
    branch_info: dict[str, str],
    *,
    copy: bool = False,
    base_url: str = "",
    auto_print: bool = False,
) -> str:
    width_mm = 58 if int(pos_settings.get("paper_width") or 80) == 58 else 80
    fs_map = {"sm": 11, "md": 12.5, "lg": 14}
    base_px = fs_map.get(str(pos_settings.get("font_size") or "md"), 12.5)
    if width_mm == 58:
        base_px = max(10.5, base_px - 1.5)

    profile = _effective_profile(sale, profile)
    is_void = sale.get("status") == "void"
    seller_name = str(profile.get("company_name") or branch_info.get("name") or "ร้านค้า")
    tax_id = str(profile.get("tax_id") or "")
    branch_no = str(branch_info.get("tax_branch_no") or "")
    address = str(branch_info.get("address") or profile.get("address") or "")
    phone = str(branch_info.get("phone") or profile.get("phone") or "")
    logo_url = str(profile.get("logo_url") or "") if pos_settings.get("show_logo", True) else ""
    pos_id = str(sale.get("pos_id") or pos_settings.get("pos_id") or "POS-01")
    rd_no = str(sale.get("rd_approval_no") or pos_settings.get("rd_approval_no") or "")

    banners = []
    if is_void:
        banners.append(f'<div class="banner void">*** ยกเลิก / VOID ***<br><small>{_esc(sale.get("void_reason") or "")}</small></div>')
    if copy:
        banners.append('<div class="banner copy">*** สำเนา / COPY ***</div>')
    if sale.get("tax_invoice_no"):
        banners.append(f'<div class="banner tx">ออกใบกำกับเต็มรูปแล้ว<br>เลขที่ {_esc(sale["tax_invoice_no"])}</div>')

    header_html = "".join(f'<div class="hdr-line">{_esc(h)}</div>' for h in (pos_settings.get("header_lines") or []))
    show_sku = bool(pos_settings.get("show_sku", True))

    item_rows = []
    for it in sale.get("items") or []:
        sku_html = f'<span class="sku">{_esc(it.get("sku"))}</span> ' if show_sku and it.get("sku") else ""
        disc_html = ""
        if float(it.get("discount_amount") or 0) > 0:
            disc_html = f'<div class="it-sub">ส่วนลดรายการ -{_money(it["discount_amount"])}</div>'
        item_rows.append(
            f'<div class="it">'
            f'<div class="it-name">{sku_html}{_esc(it.get("name"))}</div>'
            f'<div class="it-row"><span>{int(it.get("qty") or 0)} x {_money(it.get("unit_price"))}</span><strong>{_money(it.get("line_total"))}</strong></div>'
            f'{disc_html}'
            f'</div>'
        )

    coupons_by_block = {str(c.get("block_id") or ""): c for c in (sale.get("coupons") or [])}
    footer_html_parts: list[str] = []
    for blk in pos_settings.get("footer_blocks") or []:
        btype = blk.get("type")
        if btype == "text":
            title = f'<div class="fb-title">{_esc(blk.get("title"))}</div>' if blk.get("title") else ""
            body = f'<div class="fb-text">{_esc(blk.get("text")).replace(chr(10), "<br>")}</div>' if blk.get("text") else ""
            footer_html_parts.append(f'<div class="fb">{title}{body}</div>')
        elif btype == "qr" and blk.get("qr_value"):
            qr_svg = _qr_svg_safe(str(blk["qr_value"]), 116 if width_mm == 58 else 136)
            title = f'<div class="fb-title">{_esc(blk.get("title"))}</div>' if blk.get("title") else ""
            cap = f'<div class="fb-cap">{_esc(blk.get("caption"))}</div>' if blk.get("caption") else ""
            footer_html_parts.append(f'<div class="fb center">{title}{qr_svg}{cap}</div>')
        elif btype == "coupon":
            c = coupons_by_block.get(str(blk.get("id") or ""))
            if not c:
                # Preview fallback
                dtype = blk.get("discount_type") or "amount"
                dval = float(blk.get("discount_value") or 0)
                lbl = f"ส่วนลด {dval:g}% ครั้งถัดไป" if dtype == "percent" else f"ส่วนลด {dval:,.0f} บาท ครั้งถัดไป"
                c = {
                    "title": blk.get("title") or "คูปองส่วนลดท้ายใบเสร็จ",
                    "code": f"{blk.get('prefix') or 'SAVE'}-SAMPLE",
                    "label": lbl,
                    "expires_on": "2027-02-01",
                    "note": blk.get("note") or "",
                    "show_qr": bool(blk.get("show_qr", True)),
                }
            qr_svg = _qr_svg_safe(f"COUPON:{c['code']}", 108 if width_mm == 58 else 124) if c.get("show_qr", True) else ""
            footer_html_parts.append(
                f'<div class="coupon">'
                f'<div class="fb-title">🎟️ {_esc(c.get("title"))}</div>'
                f'<div class="cp-lbl">{_esc(c.get("label"))}</div>'
                f'<div class="cp-code">{_esc(c.get("code"))}</div>'
                f'{qr_svg}'
                f'<div class="fb-cap">ใช้ได้ถึง {_date_th(c.get("expires_on"))}</div>'
                f'{f"<div class=fb-cap>{_esc(c.get(chr(110)+chr(111)+chr(116)+chr(101)))}</div>" if c.get("note") else ""}'
                f'</div>'
            )

    tax_qr_html = ""
    if pos_settings.get("show_tax_invoice_qr", True) and not is_void:
        tx_url = _tax_invoice_url(sale, base_url)
        if tx_url:
            qr_svg = _qr_svg_safe(tx_url, 118 if width_mm == 58 else 138)
            win = int(pos_settings.get("tax_invoice_window_days") or 3)
            tax_qr_html = (
                f'<div class="fb center tax-qr">'
                f'<div class="fb-title">ขอใบกำกับภาษีเต็มรูปออนไลน์</div>'
                f'<div class="fb-cap">สแกน QR ภายใน {win} วันนับจากวันซื้อ</div>'
                f'{qr_svg}'
                f'<div class="fb-url">{_esc(tx_url)}</div>'
                f'</div>'
            )

    bill_disc_html = ""
    if float(sale.get("bill_discount_amount") or 0) > 0:
        bill_disc_html = f'<div class="sum-row"><span>ส่วนลดท้ายบิล</span><span>-{_money(sale["bill_discount_amount"])}</span></div>'

    vat_rows = ""
    if pos_settings.get("show_vat_breakdown", True):
        vat_rows = (
            f'<div class="sum-row sm"><span>มูลค่าสินค้าก่อน VAT</span><span>{_money(sale.get("vat_base"))}</span></div>'
            f'<div class="sum-row sm"><span>ภาษีมูลค่าเพิ่ม 7%</span><span>{_money(sale.get("vat_amount"))}</span></div>'
        )

    cust_html = ""
    if pos_settings.get("show_customer", True) and (sale.get("customer_name") or sale.get("customer_phone")):
        cust_html = f'<div>ลูกค้า: {_esc(sale.get("customer_name") or "-")} {_esc(sale.get("customer_phone") or "")}</div>'

    cashier_html = f'<div>พนักงานขาย: {_esc(sale.get("cashier_name") or "-")}</div>' if pos_settings.get("show_cashier", True) else ""
    logo_html = f'<img class="logo" src="{_esc(logo_url)}" alt="logo">' if logo_url else ""
    auto_js = "<script>window.addEventListener('load',function(){setTimeout(function(){window.print();},250);});<" + "/script>" if auto_print else ""

    return f"""<!doctype html>
<html lang="th">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ใบเสร็จรับเงิน / ใบกำกับภาษีอย่างย่อ {_esc(sale.get("receipt_no"))}</title>
<style>
  @page {{ size: {width_mm}mm auto; margin: 2mm; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: #e2e8f0; font-family: "Sarabun", "Noto Sans Thai", -apple-system, sans-serif; color: #0f172a; font-size: {base_px}px; line-height: 1.38; }}
  .toolbar {{ text-align: center; padding: 10px; background: #0f172a; color: #fff; display: flex; gap: 8px; justify-content: center; flex-wrap: wrap; }}
  .toolbar button, .toolbar a {{ padding: 7px 13px; border-radius: 7px; border: 0; background: #2563eb; color: #fff; font-weight: 700; cursor: pointer; text-decoration: none; font-size: 13px; }}
  .toolbar a.sec {{ background: #334155; }}
  .paper {{ width: {width_mm}mm; max-width: 100%; margin: 12px auto; background: #fff; padding: 4mm 3.5mm; box-shadow: 0 4px 16px rgba(15,23,42,.15); }}
  .center {{ text-align: center; }}
  .logo {{ max-width: 34mm; max-height: 16mm; object-fit: contain; display: block; margin: 0 auto 4px; }}
  .co {{ font-weight: 700; font-size: 1.15em; }}
  .doc-title {{ font-weight: 700; font-size: 1.08em; margin: 5px 0 3px; border-top: 1px dashed #334155; border-bottom: 1px dashed #334155; padding: 3px 0; }}
  .hdr-line {{ font-size: 0.92em; color: #334155; }}
  .meta {{ font-size: 0.92em; margin: 4px 0; }}
  .hr {{ border-top: 1px dashed #64748b; margin: 6px 0; }}
  .it {{ margin: 4px 0; }}
  .it-name {{ font-weight: 600; word-break: break-word; }}
  .sku {{ color: #475569; font-size: 0.88em; }}
  .it-row {{ display: flex; justify-content: space-between; font-size: 0.95em; }}
  .it-sub {{ font-size: 0.85em; color: #475569; text-align: right; }}
  .sum-row {{ display: flex; justify-content: space-between; margin: 2px 0; }}
  .sum-row.sm {{ font-size: 0.9em; color: #334155; }}
  .sum-row.grand {{ font-weight: 700; font-size: 1.18em; border-top: 1px solid #0f172a; padding-top: 3px; margin-top: 4px; }}
  .vat-inc {{ text-align: center; font-weight: 700; font-size: 0.92em; margin: 4px 0; }}
  .banner {{ text-align: center; font-weight: 700; padding: 4px; margin: 4px 0; border-radius: 4px; }}
  .banner.void {{ border: 2px solid #dc2626; color: #dc2626; }}
  .banner.copy {{ border: 1px dashed #475569; color: #334155; }}
  .banner.tx {{ border: 1px solid #1d4ed8; color: #1d4ed8; font-size: 0.9em; }}
  .fb {{ margin-top: 7px; padding-top: 6px; border-top: 1px dashed #94a3b8; }}
  .fb-title {{ font-weight: 700; font-size: 0.96em; }}
  .fb-text {{ font-size: 0.9em; margin-top: 2px; }}
  .fb-cap {{ font-size: 0.85em; color: #475569; }}
  .fb-url {{ font-size: 0.72em; color: #64748b; word-break: break-all; margin-top: 2px; }}
  .coupon {{ margin-top: 8px; padding: 6px; border: 1.5px dashed #0f172a; border-radius: 6px; text-align: center; }}
  .cp-lbl {{ font-weight: 700; font-size: 1.05em; margin: 2px 0; }}
  .cp-code {{ font-family: monospace; font-size: 1.1em; font-weight: 700; letter-spacing: 1px; background: #f1f5f9; padding: 2px 6px; display: inline-block; margin: 3px 0; }}
  @media print {{
    body {{ background: #fff; }}
    .toolbar {{ display: none !important; }}
    .paper {{ margin: 0; box-shadow: none; width: {width_mm}mm; padding: 1mm 2mm; }}
  }}
</style>
</head>
<body>
  <div class="toolbar">
    <button type="button" onclick="window.print()">🖨️ พิมพ์ใบเสร็จ ({width_mm}mm)</button>
    <a class="sec" href="/api/pos/sales/{_esc(sale.get('sale_id'))}/receipt.pdf{'?copy=1' if copy else ''}">📄 ดาวน์โหลด PDF</a>
    <a class="sec" href="/api/pos/sales/{_esc(sale.get('sale_id'))}/receipt.png{'?copy=1' if copy else ''}">🖼️ รูปภาพ PNG</a>
  </div>
  <div class="paper">
    <div class="center">
      {logo_html}
      <div class="co">{_esc(seller_name)}</div>
      {f'<div>{_esc(branch_info.get("name"))} {f"(สาขาที่ {_esc(branch_no)})" if branch_no else ""}</div>' if branch_info.get("name") else ""}
      {f'<div>{_esc(address)}</div>' if address else ""}
      {f'<div>โทร. {_esc(phone)}</div>' if phone else ""}
      {f'<div>เลขประจำตัวผู้เสียภาษี {_esc(tax_id)}</div>' if tax_id else ""}
      {header_html}
      <div class="doc-title">ใบเสร็จรับเงิน / ใบกำกับภาษีอย่างย่อ</div>
    </div>
    {"".join(banners)}
    <div class="meta">
      <div>เลขที่: <strong>{_esc(sale.get("receipt_no"))}</strong></div>
      <div>วันที่: {_dt_th(sale.get("created_at"))}</div>
      <div>เครื่อง POS: {_esc(pos_id)}{f' · ภ.พ.06: {_esc(rd_no)}' if rd_no else ''}</div>
      {cashier_html}
      {cust_html}
    </div>
    <div class="hr"></div>
    {"".join(item_rows)}
    <div class="hr"></div>
    <div class="sum-row"><span>รวมสินค้า ({sum(int(i.get("qty") or 0) for i in (sale.get("items") or []))} ชิ้น)</span><span>{_money(sale.get("subtotal"))}</span></div>
    {bill_disc_html}
    <div class="sum-row grand"><span>ยอดสุทธิ</span><span>{_money(sale.get("grand_total"))} บาท</span></div>
    <div class="vat-inc">ราคารวมภาษีมูลค่าเพิ่มแล้ว (VAT INCLUDED)</div>
    {vat_rows}
    <div class="hr"></div>
    <div class="sum-row"><span>รับเงินสด</span><span>{_money(sale.get("cash_received"))}</span></div>
    <div class="sum-row"><span>เงินทอน</span><span>{_money(sale.get("change_amount"))}</span></div>
    {"".join(footer_html_parts)}
    {tax_qr_html}
  </div>
  {auto_js}
</body>
</html>"""


# ------------------------------------------------------------------ 2. Thermal Receipt Server PNG / PDF (Pillow + Sarabun)
def render_thermal_receipt_image(
    sale: dict[str, Any],
    pos_settings: dict[str, Any],
    profile: dict[str, Any],
    branch_info: dict[str, str],
    *,
    copy: bool = False,
    base_url: str = "",
    as_pdf: bool = False,
) -> bytes:
    width_mm = 58 if int(pos_settings.get("paper_width") or 80) == 58 else 80
    W = 420 if width_mm == 58 else 576
    pad = 24
    y = 24
    ops: list[tuple[str, Any]] = []

    def add_center(text: str, size: int = 20, bold: bool = False, fill=DARK) -> None:
        nonlocal y
        f = _font(size, bold)
        dummy = ImageDraw.Draw(Image.new("RGB", (W, 10), "white"))
        # wrap
        words = str(text or "").split(" ")
        cur = ""
        lines = []
        for w in words:
            cand = (cur + " " + w).strip()
            if dummy.textlength(cand, font=f) <= W - 2 * pad:
                cur = cand
            else:
                if cur:
                    lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        for ln in lines or [""]:
            ops.append(("center", (W // 2, y, ln, size, bold, fill)))
            y += int(size * 1.38)

    def add_lr(left: str, right: str, size: int = 19, bold: bool = False, fill=DARK) -> None:
        nonlocal y
        ops.append(("lr", (pad, W - pad, y, left, right, size, bold, fill)))
        y += int(size * 1.38)

    def add_line() -> None:
        nonlocal y
        y += 6
        ops.append(("hr", y))
        y += 12

    def add_qr(qr_text: str, sz: int = 170) -> None:
        nonlocal y
        im = _qr_pil_safe(qr_text, sz)
        if im:
            ops.append(("img", ((W - sz) // 2, y, im)))
            y += sz + 10

    profile = _effective_profile(sale, profile)
    seller_name = str(profile.get("company_name") or branch_info.get("name") or "ร้านค้า")
    add_center(seller_name, 24, True, NAVY)
    if branch_info.get("display_title"):
        add_center(branch_info["display_title"], 18)
    if profile.get("tax_id"):
        add_center(f"เลขประจำตัวผู้เสียภาษี {profile['tax_id']}", 17)
    add_line()
    add_center("ใบเสร็จรับเงิน / ใบกำกับภาษีอย่างย่อ", 21, True)
    if sale.get("status") == "void":
        add_center(f"*** ยกเลิก / VOID *** ({sale.get('void_reason') or ''})", 20, True, RED)
    if copy:
        add_center("*** สำเนา / COPY ***", 19, True, MUTED)
    if sale.get("tax_invoice_no"):
        add_center(f"ออกใบกำกับเต็มรูปแล้ว เลขที่ {sale['tax_invoice_no']}", 17, True, NAVY)
    add_line()
    add_lr("เลขที่", str(sale.get("receipt_no") or ""), 18, True)
    add_lr("วันที่", _dt_th(sale.get("created_at")), 18)
    pos_id = str(sale.get("pos_id") or pos_settings.get("pos_id") or "POS-01")
    rd_no = str(sale.get("rd_approval_no") or pos_settings.get("rd_approval_no") or "")
    add_lr("เครื่อง POS", pos_id + (f" / ภ.พ.06: {rd_no}" if rd_no else ""), 17)
    if pos_settings.get("show_cashier", True):
        add_lr("พนักงานขาย", str(sale.get("cashier_name") or "-"), 17)
    add_line()
    for it in sale.get("items") or []:
        add_lr(str(it.get("name") or "")[:36], "", 18, True)
        add_lr(f"  {int(it.get('qty') or 0)} x {_money(it.get('unit_price'))}", _money(it.get("line_total")), 18)
    add_line()
    if float(sale.get("bill_discount_amount") or 0) > 0:
        add_lr("ส่วนลดท้ายบิล", "-" + _money(sale["bill_discount_amount"]), 18)
    add_lr("ยอดสุทธิ", _money(sale.get("grand_total")) + " บาท", 23, True, NAVY)
    add_center("ราคารวมภาษีมูลค่าเพิ่มแล้ว", 18, True)
    if pos_settings.get("show_vat_breakdown", True):
        add_lr("มูลค่าก่อน VAT", _money(sale.get("vat_base")), 17, False, MUTED)
        add_lr("VAT 7%", _money(sale.get("vat_amount")), 17, False, MUTED)
    add_line()
    add_lr("รับเงินสด", _money(sale.get("cash_received")), 19)
    add_lr("เงินทอน", _money(sale.get("change_amount")), 19, True)

    for c in sale.get("coupons") or []:
        add_line()
        add_center(str(c.get("title") or "คูปองส่วนลด"), 18, True)
        add_center(str(c.get("label") or ""), 19, True, NAVY)
        add_center(f"โค้ด: {c.get('code')}", 18, True)
        if c.get("show_qr", True):
            add_qr(f"COUPON:{c.get('code')}", 140)
        add_center(f"ใช้ได้ถึง {_date_th(c.get('expires_on'))}", 16, False, MUTED)

    if pos_settings.get("show_tax_invoice_qr", True) and sale.get("status") != "void":
        tx_url = _tax_invoice_url(sale, base_url)
        if tx_url:
            add_line()
            add_center("ขอใบกำกับภาษีเต็มรูปออนไลน์", 18, True)
            add_qr(tx_url, 150)

    H = y + 28
    canvas = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(canvas)
    for kind, data in ops:
        if kind == "center":
            cx, yy, txt, sz, bld, col = data
            draw.text((cx, yy), txt, font=_font(sz, bld), fill=col, anchor="ma")
        elif kind == "lr":
            lx, rx, yy, lt, rt, sz, bld, col = data
            f = _font(sz, bld)
            draw.text((lx, yy), lt, font=f, fill=col)
            if rt:
                draw.text((rx, yy), rt, font=f, fill=col, anchor="ra")
        elif kind == "hr":
            draw.line((pad, data, W - pad, data), fill=LINE, width=2)
        elif kind == "img":
            ix, iy, im = data
            canvas.paste(im, (ix, iy))

    buf = io.BytesIO()
    if as_pdf:
        canvas.save(buf, format="PDF", resolution=150.0)
    else:
        canvas.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ------------------------------------------------------------------ 3. Full Tax Invoice A4 HTML
def render_full_tax_invoice_html(
    tx: dict[str, Any],
    profile: dict[str, Any],
    branch_info: dict[str, str],
) -> str:
    profile = _effective_profile(tx, profile)
    seller_name = str(profile.get("company_name") or branch_info.get("name") or "บริษัท")
    tax_id = str(profile.get("tax_id") or "-")
    branch_no = str(branch_info.get("tax_branch_no") or "00000")
    address = str(branch_info.get("address") or profile.get("address") or "")
    phone = str(branch_info.get("phone") or profile.get("phone") or "")
    rows_html = []
    for idx, it in enumerate(tx.get("items") or [], start=1):
        rows_html.append(
            f"<tr>"
            f"<td class='c'>{idx}</td>"
            f"<td><strong>{_esc(it.get('sku'))}</strong> {_esc(it.get('name'))}</td>"
            f"<td class='r'>{int(it.get('qty') or 0)}</td>"
            f"<td class='c'>{_esc(it.get('unit') or 'ชิ้น')}</td>"
            f"<td class='r'>{_money(it.get('unit_price'))}</td>"
            f"<td class='r'>{_money(it.get('discount_amount'))}</td>"
            f"<td class='r'><strong>{_money(it.get('line_total'))}</strong></td>"
            f"</tr>"
        )
    return f"""<!doctype html>
<html lang="th">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ใบกำกับภาษี / ใบเสร็จรับเงิน {_esc(tx.get("tax_invoice_no"))}</title>
<style>
  @page {{ size: A4 portrait; margin: 12mm; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: #f1f5f9; font-family: "Sarabun", "Noto Sans Thai", -apple-system, sans-serif; color: #0f172a; font-size: 13px; }}
  .bar {{ background: #0f172a; padding: 10px; text-align: center; display: flex; gap: 10px; justify-content: center; flex-wrap: wrap; }}
  .bar button, .bar a {{ padding: 8px 14px; border-radius: 8px; border: 0; background: #1e40af; color: #fff; font-weight: 700; cursor: pointer; text-decoration: none; font-size: 13px; }}
  .paper {{ max-width: 210mm; margin: 16px auto; background: #fff; padding: 14mm 13mm; box-shadow: 0 8px 24px rgba(15,23,42,.1); }}
  .top {{ display: flex; justify-content: space-between; gap: 16px; border-bottom: 3px solid #1e3a5f; padding-bottom: 10px; }}
  .title {{ font-size: 22px; font-weight: 700; color: #1e3a5f; text-align: right; }}
  .sub {{ font-size: 12px; color: #b08d57; font-weight: 700; text-align: right; }}
  .grid {{ display: grid; grid-template-columns: 1.3fr 1fr; gap: 12px; margin-top: 12px; }}
  .box {{ border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px; }}
  .box h4 {{ margin: 0 0 6px; color: #1e3a5f; font-size: 13px; border-bottom: 1px solid #e2e8f0; padding-bottom: 4px; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 12px; }}
  th {{ background: #1e3a5f; color: #fff; padding: 7px 6px; text-align: left; font-size: 12px; }}
  td {{ border-bottom: 1px solid #e2e8f0; padding: 7px 6px; }}
  .r {{ text-align: right; }} .c {{ text-align: center; }}
  .totals {{ width: 320px; margin-left: auto; margin-top: 12px; }}
  .totals tr.grand td {{ background: #1e3a5f; color: #fff; font-weight: 700; font-size: 14px; }}
  .baht {{ text-align: right; color: #475569; margin-top: 6px; font-weight: 600; }}
  .signs {{ display: grid; grid-template-columns: 1fr 1fr; gap: 24px; margin-top: 36px; text-align: center; }}
  .sig-line {{ border-top: 1px solid #475569; margin-top: 40px; padding-top: 6px; }}
  @media print {{ body {{ background: #fff; }} .bar {{ display: none !important; }} .paper {{ margin: 0; box-shadow: none; padding: 0; }} }}
</style>
</head>
<body>
  <div class="bar">
    <button type="button" onclick="window.print()">🖨️ พิมพ์ A4</button>
    <a href="/api/public/tax-invoice/{_esc(tx.get('public_token'))}.pdf">📄 ดาวน์โหลด PDF</a>
  </div>
  <div class="paper">
    <div class="top">
      <div>
        <div style="font-size:18px;font-weight:700;color:#1e3a5f">{_esc(seller_name)}</div>
        <div>{_esc(branch_info.get("display_title") or "")}</div>
        <div>{_esc(address)}</div>
        <div>เลขประจำตัวผู้เสียภาษี {_esc(tax_id)} · สาขาที่ {_esc(branch_no)}{f' · โทร. {_esc(phone)}' if phone else ''}</div>
      </div>
      <div>
        <div class="title">ใบกำกับภาษี / ใบเสร็จรับเงิน</div>
        <div class="sub">TAX INVOICE / RECEIPT (ต้นฉบับ)</div>
        <div style="text-align:right;margin-top:6px">
          <div>เลขที่: <strong>{_esc(tx.get("tax_invoice_no"))}</strong></div>
          <div>วันที่ออก: {_date_th(tx.get("issue_date"))}</div>
          <div>อ้างอิงใบกำกับภาษีอย่างย่อ: <strong>{_esc(tx.get("receipt_no"))}</strong></div>
        </div>
      </div>
    </div>
    <div class="grid">
      <div class="box">
        <h4>ข้อมูลผู้ซื้อ / BUYER</h4>
        <div><strong>{_esc(tx.get("buyer_name"))}</strong></div>
        <div>{_esc(tx.get("buyer_address")).replace(chr(10), "<br>")}</div>
        <div>เลขประจำตัวผู้เสียภาษี: <strong>{_esc(tx.get("buyer_tax_id"))}</strong> ({_esc(tx.get("buyer_branch_label"))})</div>
        {f'<div>โทร. {_esc(tx.get("buyer_phone"))} {_esc(tx.get("buyer_email"))}</div>' if (tx.get("buyer_phone") or tx.get("buyer_email")) else ''}
      </div>
      <div class="box">
        <h4>รายละเอียดการชำระเงิน</h4>
        <div>วิธีชำระเงิน: <strong>เงินสด (Cash)</strong></div>
        <div>วันที่ซื้อสินค้า: {_date_th(tx.get("sale_date"))}</div>
        <div>สาขาที่ออก: {_esc(tx.get("branch_label"))}</div>
        <div>ออกเอกสารโดย: {_esc(tx.get("issued_by"))}</div>
      </div>
    </div>
    <table>
      <thead>
        <tr><th class="c" style="width:36px">#</th><th>รายการสินค้า</th><th class="r" style="width:65px">จำนวน</th><th class="c" style="width:60px">หน่วย</th><th class="r" style="width:90px">ราคา/หน่วย</th><th class="r" style="width:75px">ส่วนลด</th><th class="r" style="width:100px">จำนวนเงิน</th></tr>
      </thead>
      <tbody>{"".join(rows_html)}</tbody>
    </table>
    <table class="totals">
      <tr><td>มูลค่าสินค้าก่อนภาษีมูลค่าเพิ่ม</td><td class="r">{_money(tx.get("vat_base"))}</td></tr>
      <tr><td>ภาษีมูลค่าเพิ่ม 7%</td><td class="r">{_money(tx.get("vat_amount"))}</td></tr>
      <tr class="grand"><td>ยอดเงินสุทธิรวมภาษีมูลค่าเพิ่ม</td><td class="r">{_money(tx.get("grand_total"))} บาท</td></tr>
    </table>
    <div class="baht">({_esc(tx.get("baht_text"))})</div>
    <div class="signs">
      <div><div class="sig-line">ผู้รับเงิน / ผู้มีอำนาจลงนาม</div></div>
      <div><div class="sig-line">ผู้รับเอกสาร / ผู้ซื้อ</div></div>
    </div>
  </div>
</body>
</html>"""


# ------------------------------------------------------------------ 4. Full Tax Invoice A4 PDF (Pillow + Sarabun)
def render_full_tax_invoice_pdf(
    tx: dict[str, Any],
    profile: dict[str, Any],
    branch_info: dict[str, str],
) -> bytes:
    W, H = 1240, 1754
    M = 70
    img = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(img)

    def wrap(txt: str, size: int, max_w: int, bold: bool = False) -> list[str]:
        f = _font(size, bold)
        out: list[str] = []
        for para in str(txt or "").splitlines() or [""]:
            cur = ""
            for w in para.split(" "):
                cand = (cur + " " + w).strip()
                if draw.textlength(cand, font=f) <= max_w:
                    cur = cand
                else:
                    if cur:
                        out.append(cur)
                    cur = w
            if cur:
                out.append(cur)
        return out or [""]

    seller_name = str(profile.get("company_name") or branch_info.get("name") or "บริษัท")
    y = M
    draw.text((M, y), seller_name, font=_font(30, True), fill=NAVY)
    y += 42
    if branch_info.get("display_title"):
        draw.text((M, y), branch_info["display_title"], font=_font(19, True), fill=DARK)
        y += 28
    for ln in wrap(str(branch_info.get("address") or profile.get("address") or ""), 18, 620):
        draw.text((M, y), ln, font=_font(18), fill=DARK)
        y += 25
    bits = []
    if profile.get("tax_id"):
        bits.append(f"เลขประจำตัวผู้เสียภาษี {profile['tax_id']}")
    if branch_info.get("tax_branch_no"):
        bits.append(f"สาขาที่ {branch_info['tax_branch_no']}")
    if branch_info.get("phone") or profile.get("phone"):
        bits.append("โทร. " + str(branch_info.get("phone") or profile.get("phone")))
    if bits:
        draw.text((M, y), " · ".join(bits), font=_font(18), fill=DARK)
        y += 26

    rx = W - M
    draw.text((rx, M), "ใบกำกับภาษี / ใบเสร็จรับเงิน", font=_font(32, True), fill=NAVY, anchor="ra")
    draw.text((rx, M + 44), "TAX INVOICE / RECEIPT (ต้นฉบับ)", font=_font(17, True), fill=GOLD, anchor="ra")
    my = M + 78
    for k, v in (
        ("เลขที่", tx.get("tax_invoice_no") or "-"),
        ("วันที่ออก", _date_th(tx.get("issue_date"))),
        ("อ้างอิงใบย่อ", tx.get("receipt_no") or "-"),
    ):
        draw.text((rx, my), str(v), font=_font(18, True), fill=DARK, anchor="ra")
        draw.text((rx - int(draw.textlength(str(v), font=_font(18, True))) - 14, my), k, font=_font(18), fill=MUTED, anchor="ra")
        my += 28

    y = max(y, my) + 14
    draw.line((M, y, W - M, y), fill=NAVY, width=4)
    y += 20

    # Buyer box
    col_w = (W - 2 * M - 20) // 2
    bx1, bx2 = M, M + col_w + 20
    draw.rectangle((bx1, y, bx1 + col_w, y + 40), fill=(238, 243, 249), outline=LINE)
    draw.text((bx1 + 12, y + 8), "ผู้ซื้อ / BUYER", font=_font(18, True), fill=NAVY)
    draw.rectangle((bx2, y, bx2 + col_w, y + 40), fill=(238, 243, 249), outline=LINE)
    draw.text((bx2 + 12, y + 8), "รายละเอียด / DETAILS", font=_font(18, True), fill=NAVY)

    by1 = y + 52
    for ln in wrap(str(tx.get("buyer_name") or ""), 18, col_w - 24, True):
        draw.text((bx1 + 12, by1), ln, font=_font(18, True), fill=DARK)
        by1 += 25
    for ln in wrap(str(tx.get("buyer_address") or ""), 17, col_w - 24):
        draw.text((bx1 + 12, by1), ln, font=_font(17), fill=DARK)
        by1 += 24
    draw.text((bx1 + 12, by1), f"เลขผู้เสียภาษี: {tx.get('buyer_tax_id')} ({tx.get('buyer_branch_label')})", font=_font(17, True), fill=DARK)
    by1 += 28

    by2 = y + 52
    for k, v in (
        ("ชำระโดย", "เงินสด (Cash)"),
        ("วันที่ซื้อ", _date_th(tx.get("sale_date"))),
        ("สาขา", tx.get("branch_label") or "-"),
        ("ออกโดย", tx.get("issued_by") or "-"),
    ):
        draw.text((bx2 + 12, by2), k, font=_font(17), fill=MUTED)
        draw.text((bx2 + 140, by2), str(v), font=_font(17, True), fill=DARK)
        by2 += 28

    box_bot = max(by1, by2) + 12
    draw.rectangle((bx1, y, bx1 + col_w, box_bot), outline=LINE)
    draw.rectangle((bx2, y, bx2 + col_w, box_bot), outline=LINE)
    y = box_bot + 24

    # Items table
    cols = [50, 470, 90, 90, 140, 110, 150]  # sum = 1100
    headers = ["#", "รายการสินค้า", "จำนวน", "หน่วย", "ราคา/หน่วย", "ส่วนลด", "จำนวนเงิน"]
    draw.rectangle((M, y, W - M, y + 42), fill=NAVY)
    cx = M
    for w, h in zip(cols, headers):
        draw.text((cx + 10, y + 10), h, font=_font(17, True), fill=(255, 255, 255))
        cx += w
    y += 42

    for idx, it in enumerate(tx.get("items") or [], start=1):
        name_lines = wrap(f"{it.get('sku') or ''} {it.get('name') or ''}".strip(), 17, cols[1] - 18)
        rh = max(38, len(name_lines) * 24 + 14)
        draw.rectangle((M, y, W - M, y + rh), outline=LINE)
        cx = M
        draw.text((cx + 12, y + 9), str(idx), font=_font(17), fill=DARK); cx += cols[0]
        for li, ln in enumerate(name_lines):
            draw.text((cx + 8, y + 8 + li * 24), ln, font=_font(17), fill=DARK)
        cx += cols[1]
        draw.text((cx + cols[2] - 10, y + 9), str(int(it.get("qty") or 0)), font=_font(17), fill=DARK, anchor="ra"); cx += cols[2]
        draw.text((cx + 10, y + 9), str(it.get("unit") or "ชิ้น"), font=_font(17), fill=DARK); cx += cols[3]
        draw.text((cx + cols[4] - 10, y + 9), _money(it.get("unit_price")), font=_font(17), fill=DARK, anchor="ra"); cx += cols[4]
        draw.text((cx + cols[5] - 10, y + 9), _money(it.get("discount_amount")), font=_font(17), fill=DARK, anchor="ra"); cx += cols[5]
        draw.text((cx + cols[6] - 10, y + 9), _money(it.get("line_total")), font=_font(17, True), fill=DARK, anchor="ra")
        y += rh

    y += 22
    tx_x = W - M - 480
    tw = 480
    for k, v, is_grand in (
        ("มูลค่าสินค้าก่อนภาษีมูลค่าเพิ่ม", _money(tx.get("vat_base")), False),
        ("ภาษีมูลค่าเพิ่ม 7%", _money(tx.get("vat_amount")), False),
        ("ยอดสุทธิรวมภาษีมูลค่าเพิ่ม", _money(tx.get("grand_total")) + " บาท", True),
    ):
        if is_grand:
            draw.rectangle((tx_x, y, tx_x + tw, y + 44), fill=NAVY)
            draw.text((tx_x + 12, y + 10), k, font=_font(19, True), fill=(255, 255, 255))
            draw.text((tx_x + tw - 12, y + 10), v, font=_font(20, True), fill=(255, 255, 255), anchor="ra")
            y += 50
        else:
            draw.rectangle((tx_x, y, tx_x + tw, y + 36), outline=LINE)
            draw.text((tx_x + 12, y + 7), k, font=_font(17), fill=DARK)
            draw.text((tx_x + tw - 12, y + 7), v, font=_font(17, True), fill=DARK, anchor="ra")
            y += 36
    draw.text((tx_x + tw, y + 4), f"({tx.get('baht_text') or ''})", font=_font(17), fill=MUTED, anchor="ra")

    # Signature boxes
    sy = max(y + 90, H - 240)
    sw = (W - 2 * M - 60) // 2
    for i, lbl in enumerate(("ผู้รับเงิน / ผู้มีอำนาจลงนาม", "ผู้รับเอกสาร / ผู้ซื้อ")):
        sx = M + i * (sw + 60)
        draw.rectangle((sx, sy, sx + sw, sy + 140), outline=LINE)
        draw.line((sx + 40, sy + 92, sx + sw - 40, sy + 92), fill=DARK, width=2)
        draw.text((sx + sw // 2, sy + 104), lbl, font=_font(17, True), fill=NAVY, anchor="ma")

    buf = io.BytesIO()
    img.save(buf, format="PDF", resolution=150.0)
    return buf.getvalue()
