"""LINE Flex Message builders (Thai labels)."""
from __future__ import annotations

import json

from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

BRAND = "#06C755"
DARK = "#1F2937"
MUTED = "#6B7280"
DANGER = "#DC2626"
LIGHT = "#F3F4F6"

ROLE_LABELS = {"admin": "ผู้ดูแลระบบ", "warehouse": "พนักงานคลัง", "sales": "ฝ่ายขาย", "viewer": "ผู้ดูข้อมูล"}


# ------------------------------------------------------------------ helpers
def text_message(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text[:5000]}


def safe_https(url: str | None) -> str | None:
    """LINE only loads https image URLs (max 2000 chars)."""
    if not url:
        return None
    url = url.strip()
    if url.lower().startswith("https://") and len(url) <= 2000:
        return url
    return None


def _fmt_price(value: Any) -> str:
    try:
        d = Decimal(str(value))
    except Exception:
        return str(value)
    return f"{d:,.2f}"


def _fmt_qty(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except Exception:
        return str(value)


def _txt(text: str, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"type": "text", "text": str(text) if str(text) else "-", "wrap": True}
    base.update(kw)
    return base


def _hero(image_url: str | None) -> dict[str, Any] | None:
    url = safe_https(image_url)
    if not url:
        return None
    return {"type": "image", "url": url, "size": "full", "aspectRatio": "1:1", "aspectMode": "cover"}


def _flex(alt_text: str, contents: dict[str, Any]) -> dict[str, Any]:
    return {"type": "flex", "altText": alt_text[:400], "contents": contents}


def _kv_row(label: str, value: str, bold: bool = False, color: str = DARK) -> dict[str, Any]:
    return {
        "type": "box",
        "layout": "horizontal",
        "contents": [
            _txt(label, size="sm", color=MUTED, flex=3),
            _txt(value, size="sm", color=color, flex=4, align="end", weight="bold" if bold else "regular"),
        ],
    }


def product_image(product: dict[str, Any]) -> str | None:
    return safe_https(product.get("thumbnail_url")) or safe_https(product.get("image_url"))


# ------------------------------------------------------------------ cards
def login_prompt_card(liff_url: str, reason: str | None = None) -> dict[str, Any]:
    body = [
        _txt("🔐 กรุณาเข้าสู่ระบบ", weight="bold", size="lg", color=DARK),
        _txt(reason or "กรุณาเข้าสู่ระบบก่อนใช้งานระบบเช็กสต็อกสินค้า", size="sm", color=MUTED, margin="md"),
        _txt("รหัสผ่านจะถูกกรอกในหน้าเว็บที่ปลอดภัย ไม่ถูกบันทึกในห้องแชท", size="xs", color=MUTED, margin="md"),
    ]
    bubble: dict[str, Any] = {
        "type": "bubble",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": BRAND,
                    "action": {"type": "uri", "label": "เข้าสู่ระบบ", "uri": liff_url},
                }
            ],
        },
    }
    return _flex("กรุณาเข้าสู่ระบบเพื่อใช้งานระบบเช็กสต็อก", bubble)


def _label_is_long(label: str) -> bool:
    """Thai/Latin label too long to share a half-width button on a mobile LINE bubble."""
    core = "".join(ch for ch in str(label) if ch.isalnum() or ch.isspace() or "\u0e00" <= ch <= "\u0e7f")
    return len(core.replace(" ", "")) > 9


def _stock_warehouse_label(code: Any, name: Any) -> str:
    c = str(code or "").strip()
    n = str(name or "").strip()
    if c and n and n != c:
        return f"{c} {n}"
    return c or n or "-"


def product_stock_card(
    product: dict[str, Any],
    stock_rows: list[dict[str, Any]],
    user_role: str = "viewer",
    stock_menu_buttons: list[tuple[str, str]] | None = None,
    extra_buttons: list[tuple[str, Any]] | None = None,
    manage_buttons: list[tuple[str, Any]] | None = None,
    incoming_note: str | None = None,
    restricted_warehouses: bool = False,
) -> dict[str, Any]:
    """stock_menu_buttons: list of (label, signed postback data) for รับเข้า / ตัดสต็อก / ปรับยอด."""
    unit = product.get("unit") or "ชิ้น"
    header_lines: list[dict[str, Any]] = [
        _txt(product.get("name", "-"), weight="bold", size="lg", color=DARK),
        _txt(f"SKU: {product.get('sku', '-')}", size="sm", color=MUTED),
    ]
    if product.get("brand"):
        header_lines.append(_txt(f"แบรนด์: {product['brand']}", size="sm", color=MUTED))
    header_lines.append(
        _txt(f"ราคา: {_fmt_price(product.get('sale_price', 0))} บาท / {unit}", size="sm", color=DARK, margin="sm")
    )

    total_available = sum(int(r.get("available_qty") or 0) for r in stock_rows)
    min_level = int(product.get("min_stock_level") or 0)

    rows: list[dict[str, Any]] = [
        {
            "type": "box",
            "layout": "horizontal",
            "contents": [
                _txt("คลัง", size="xs", color=MUTED, flex=4),
                _txt("พร้อมขาย", size="xs", color=MUTED, flex=2, align="end"),
                _txt("มีจริง", size="xs", color=MUTED, flex=2, align="end"),
                _txt("ติดจอง", size="xs", color=MUTED, flex=2, align="end"),
                _txt("กำลังเข้า", size="xs", color=MUTED, flex=2, align="end"),
            ],
        },
        {"type": "separator", "margin": "sm"},
    ]
    current_branch = None
    warehouse_entries: list[dict[str, Any]] = []
    for r in stock_rows:
        branch_code = r.get("branch_code")
        if branch_code and branch_code != current_branch:
            current_branch = branch_code
            branch_rows = [x for x in stock_rows if x.get("branch_code") == branch_code]
            b_on = sum(int(x.get("on_hand_qty") or 0) for x in branch_rows)
            b_res = sum(int(x.get("reserved_qty") or 0) for x in branch_rows)
            b_av = sum(int(x.get("available_qty") or 0) for x in branch_rows)
            branch_text = f"{str(r.get('branch_name') or branch_code)[:120]} · คงเหลือ {_fmt_qty(b_on)}"
            if b_res:
                branch_text += f" (จอง {_fmt_qty(b_res)}) · พร้อมขาย {_fmt_qty(b_av)}"
            branch_header = _txt(branch_text, size="sm", color=BRAND, weight="bold", margin="md")
            branch_header["_uo56"] = "branch"
            rows.append(branch_header)
        avail = int(r.get("available_qty") or 0)
        rows.append(
            {
                "type": "box",
                "layout": "horizontal",
                "margin": "sm",
                "contents": [
                    _txt(_stock_warehouse_label(r.get("code"), r.get("name")), size="xs", color=DARK, flex=4),
                    _txt(_fmt_qty(avail), size="xs", flex=2, align="end", weight="bold",
                         color=DANGER if avail <= 0 else DARK),
                    _txt(_fmt_qty(r.get("on_hand_qty")), size="xs", color=DARK, flex=2, align="end"),
                    _txt(_fmt_qty(r.get("reserved_qty")), size="xs", color=DARK, flex=2, align="end"),
                    _txt(_fmt_qty(r.get("incoming_qty")), size="xs", color=DARK, flex=2, align="end"),
                ],
            }
        )
        warehouse_entries.append(rows[-1])
    rows.append({"type": "separator", "margin": "md"})
    total_color = DANGER if total_available <= min_level else BRAND
    rows.append(
        {
            "type": "box",
            "layout": "horizontal",
            "margin": "md",
            "contents": [
                _txt("รวมพร้อมขาย (คลังที่มีสิทธิ์)" if restricted_warehouses else "รวมพร้อมขายทุกคลัง", size="sm", color=DARK, flex=4, weight="bold"),
                _txt(f"{_fmt_qty(total_available)} {unit}", size="sm", color=total_color, flex=4,
                     align="end", weight="bold"),
            ],
        }
    )
    total_on_hand = sum(int(r.get("on_hand_qty") or 0) for r in stock_rows)
    total_reserved = sum(int(r.get("reserved_qty") or 0) for r in stock_rows)
    rows.append(_txt(f"คงเหลือจริง {_fmt_qty(total_on_hand)} · ติดจอง {_fmt_qty(total_reserved)} · "
                     f"ขายได้จริง {_fmt_qty(total_available)} {unit}", size="xs", color=MUTED, margin="sm"))
    if incoming_note:
        rows.append(_txt(incoming_note, size="xs", color="#2563EB", margin="sm"))
    if min_level and total_available <= min_level:
        rows.append(_txt(f"⚠️ สต็อกต่ำกว่าจุดสั่งซื้อ ({_fmt_qty(min_level)} {unit})", size="xs", color=DANGER,
                         margin="sm"))

    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {
            "type": "box",
            "layout": "vertical",
            "contents": header_lines + [{"type": "separator", "margin": "md"},
                                        {"type": "box", "layout": "vertical", "margin": "md", "contents": rows}],
        },
    }
    hero = _hero(product_image(product))
    if hero:
        bubble["hero"] = hero

    menu = stock_menu_buttons or []
    extra = extra_buttons or []
    manage = manage_buttons or []
    footer_rows: list[dict[str, Any]] = []

    def _btn(label: str, data: Any, primary: bool = False) -> dict[str, Any]:
        if isinstance(data, dict):
            action = dict(data, label=label[:40])
        else:
            action = {"type": "postback", "label": label[:40], "data": data, "displayText": label}
        b: dict[str, Any] = {"type": "button", "style": "primary" if primary else "secondary",
                             "height": "sm", "action": action}
        if primary:
            b["color"] = BRAND
        return b

    def _row(btns: list[dict[str, Any]]) -> None:
        # UO-24: at most 2 buttons per horizontal row (and 1 full-width button when alone)
        # so every label stays fully readable on mobile LINE (~300px mega bubble).
        row: dict[str, Any] = {"type": "box", "layout": "horizontal" if len(btns) == 2 else "vertical",
                               "spacing": "sm", "contents": btns}
        if footer_rows:
            row["margin"] = "sm"
        footer_rows.append(row)

    def _pairs(btns: list[dict[str, Any]]) -> None:
        for i in range(0, len(btns), 2):
            _row(btns[i:i + 2])

    if menu:
        m_btns = [_btn(label, data, primary=(i == 0)) for i, (label, data) in enumerate(menu)]
        if len(m_btns) >= 4:
            for b in m_btns:  # keep the familiar full-width stack for รับเข้า / ตัดสต็อก / ปรับยอด / โอนคลัง
                _row([b])
        else:
            _pairs(m_btns)
    if extra:
        # long labels (e.g. "📋 ประวัติเข้า-ออก") get their own full-width row; short ones are paired
        pending: list[dict[str, Any]] = []
        for label, data in extra:
            b = _btn(label, data)
            if _label_is_long(label):
                if pending:
                    _pairs(pending)
                    pending = []
                _row([b])
            else:
                pending.append(b)
                if len(pending) == 2:
                    _pairs(pending)
                    pending = []
        if pending:
            _pairs(pending)
    if manage:
        _pairs([_btn(label, data) for label, data in manage])
    if footer_rows:
        bubble["footer"] = {"type": "box", "layout": "vertical", "contents": footer_rows}

    # LINE limits each Flex bubble to 30 KB and each box to a limited number of elements.
    # Preserve totals calculated from every visible warehouse while shortening only the displayed rows.
    for item in rows:
        item.pop("_uo56", None)

    def _size() -> int:
        return len(json.dumps(_flex(
            f"{str(product.get('name', ''))[:200]} ({str(product.get('sku', ''))[:64]}) พร้อมขายรวม "
            f"{_fmt_qty(total_available)} {unit}", bubble), ensure_ascii=False).encode("utf-8"))

    if _size() >= 28000 or len(rows) > 45:
        omitted = _txt("", size="xs", color=MUTED, margin="sm")
        total_index = next(i for i, item in enumerate(rows) if i >= 2 and item.get("type") == "separator"
                           and item.get("margin") == "md")
        rows.insert(total_index, omitted)
        hidden_count = 0
        for entry in reversed(warehouse_entries):
            idx = next(i for i, item in enumerate(rows) if item is entry)
            rows.pop(idx)
            hidden_count += 1
            # Remove a branch heading if none of its warehouse rows remain.
            if idx > 0 and idx < len(rows):
                prev = rows[idx - 1]
                nxt = rows[idx]
                if prev.get("type") == "text" and prev.get("weight") == "bold" and prev.get("color") == BRAND \
                        and (nxt is omitted):
                    rows.pop(idx - 1)
            omitted["text"] = f"มีอีก {hidden_count} คลัง ดูทั้งหมดได้ที่หน้าจัดการสินค้า · ยอดรวมด้านล่างรวมทุกคลังที่มีสิทธิ์"
            # Keep room; check in batches to limit repeated serialization.
            if hidden_count % 5 == 0 or hidden_count == len(warehouse_entries):
                if _size() < 26000 and len(rows) <= 40:
                    break
        if _size() >= 30000:
            bubble.pop("hero", None)
        if _size() >= 30000:
            for item in header_lines:
                if item.get("type") == "text":
                    item["text"] = str(item.get("text") or "-")[:200]
            for item in rows:
                if item.get("type") == "text" and len(str(item.get("text") or "")) > 500:
                    item["text"] = str(item["text"])[:500]

    alt = f"{product.get('name', '')} ({product.get('sku', '')}) พร้อมขายรวม {_fmt_qty(total_available)} {unit}"
    return _flex(alt, bubble)


def deduct_confirm_card(
    product: dict[str, Any],
    warehouse: dict[str, Any],
    qty: int,
    before_available: int,
    confirm_token: str,
    ref_no: str | None = None,
) -> dict[str, Any]:
    unit = product.get("unit") or "ชิ้น"
    after = before_available - qty
    body: list[dict[str, Any]] = [
        _txt("ยืนยันการตัดสต็อก", weight="bold", size="lg", color=DARK),
        _txt(product.get("name", "-"), size="md", margin="md"),
        _kv_row("SKU", str(product.get("sku", "-"))),
        _kv_row("คลัง", str(warehouse.get("name") or warehouse.get("code"))),
        _kv_row("จำนวนที่ตัด", f"{_fmt_qty(qty)} {unit}", bold=True, color=DANGER),
        {"type": "separator", "margin": "md"},
        _kv_row("พร้อมขายก่อนตัด", f"{_fmt_qty(before_available)} {unit}"),
        _kv_row("พร้อมขายหลังตัด", f"{_fmt_qty(after)} {unit}", bold=True,
                color=DANGER if after <= 0 else BRAND),
    ]
    if ref_no:
        body.append(_kv_row("อ้างอิง", ref_no))
    body.append(_txt("กรุณากดยืนยันภายในเวลาที่กำหนด", size="xs", color=MUTED, margin="md"))

    confirm_data = urlencode({"a": "confirm", "t": confirm_token})
    cancel_data = urlencode({"a": "cancel"})
    bubble: dict[str, Any] = {
        "type": "bubble",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {
            "type": "box",
            "layout": "horizontal",
            "spacing": "sm",
            "contents": [
                {
                    "type": "button",
                    "style": "secondary",
                    "action": {"type": "postback", "label": "ยกเลิก", "data": cancel_data,
                               "displayText": "ยกเลิกการตัดสต็อก"},
                },
                {
                    "type": "button",
                    "style": "primary",
                    "color": BRAND,
                    "action": {"type": "postback", "label": "ยืนยันตัดสต็อก", "data": confirm_data,
                               "displayText": "ยืนยันตัดสต็อก"},
                },
            ],
        },
    }
    hero = _hero(product_image(product))
    if hero:
        bubble["hero"] = hero
    return _flex(f"ยืนยันตัดสต็อก {product.get('sku')} จำนวน {qty} {unit}?", bubble)


def deduct_receipt_card(
    success: bool,
    message: str,
    *,
    product: dict[str, Any] | None = None,
    warehouse: dict[str, Any] | None = None,
    qty: int | None = None,
    on_hand_after: int | None = None,
    available_after: int | None = None,
) -> dict[str, Any]:
    title = "✅ ตัดสต็อกสำเร็จ" if success else "❌ ตัดสต็อกไม่สำเร็จ"
    body: list[dict[str, Any]] = [
        _txt(title, weight="bold", size="lg", color=BRAND if success else DANGER),
        _txt(message, size="sm", color=MUTED, margin="sm"),
    ]
    if product:
        body.append(_txt(product.get("name", "-"), size="md", margin="md"))
        body.append(_kv_row("SKU", str(product.get("sku", "-"))))
    if warehouse:
        body.append(_kv_row("คลัง", str(warehouse.get("name") or warehouse.get("code"))))
    unit = (product or {}).get("unit") or "ชิ้น"
    if success and qty is not None:
        body.append(_kv_row("จำนวนที่ตัด", f"{_fmt_qty(qty)} {unit}"))
    if on_hand_after is not None:
        body.append(_kv_row("คงเหลือมีจริง", f"{_fmt_qty(on_hand_after)} {unit}"))
    if available_after is not None:
        body.append(_kv_row("พร้อมขายคงเหลือ", f"{_fmt_qty(available_after)} {unit}", bold=True))
    bubble: dict[str, Any] = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body}}
    if product:
        hero = _hero(product_image(product))
        if hero:
            bubble["hero"] = hero
    return _flex(f"{title}: {message}", bubble)


def suggestions_card(query: str, products: list[dict[str, Any]]) -> dict[str, Any]:
    bubbles = []
    for p in products[:10]:
        bubble: dict[str, Any] = {
            "type": "bubble",
            "size": "micro",
            "body": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    _txt(p.get("name", "-"), weight="bold", size="sm", maxLines=2),
                    _txt(f"SKU: {p.get('sku', '-')}", size="xs", color=MUTED),
                    _txt(f"{_fmt_price(p.get('sale_price', 0))} บาท", size="xs", color=DARK),
                ],
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    {
                        "type": "button",
                        "style": "primary",
                        "color": BRAND,
                        "height": "sm",
                        "action": {"type": "message", "label": "ดูสต็อก", "text": str(p.get("sku", ""))[:300]},
                    }
                ],
            },
        }
        hero = _hero(product_image(p))
        if hero:
            hero["aspectRatio"] = "1:1"
            bubble["hero"] = hero
        bubbles.append(bubble)
    carousel = {"type": "carousel", "contents": bubbles}
    return _flex(f"พบสินค้าที่ใกล้เคียงกับ \"{query}\" {len(bubbles)} รายการ", carousel)


def help_message(role: str | None = None, allowed_features: set[str] | None = None) -> dict[str, Any]:
    def _has(feat: str, fallback_roles: tuple[str, ...]) -> bool:
        if allowed_features is not None:
            return feat in allowed_features
        return (role in fallback_roles) if role else (feat == "stock.view")

    lines = ["📖 วิธีใช้งานระบบสต็อก (เฉพาะคำสั่งที่คุณมีสิทธิ์ใช้)"]
    if _has("stock.view", ("admin", "warehouse", "sales", "viewer")):
        lines += [
            "",
            "🔎 เช็กสต็อกสินค้า: พิมพ์รหัส SKU, บาร์โค้ด หรือชื่อสินค้า",
            "   เช่น  SKU-101  หรือ  น้ำดื่ม",
        ]
    if _has("stock.deduct", ("admin", "warehouse", "sales")):
        lines += [
            "",
            "➖ ตัดสต็อก (เบิกของออก): ตัด <SKU> <คลัง> <จำนวน> [เลขอ้างอิง]",
            "   เช่น  ตัด SKU-101 คลัง2 5 SO-1234",
        ]
    if _has("stock.receive", ("admin", "warehouse")):
        lines += [
            "",
            "📥 รับเข้าสต็อก: รับเข้า <SKU> <คลัง> <จำนวน> <เลขที่เอกสาร> [หมายเหตุ]",
            "   เช่น  รับเข้า SKU-101 คลัง2 10 PO-001",
        ]
    if _has("stock.transfer", ("admin", "warehouse")):
        lines += [
            "",
            "🔄 โอนย้ายระหว่างคลัง: โอน <SKU> จาก <คลังต้นทาง> ไป <คลังปลายทาง> <จำนวน> <เลขที่เอกสาร>",
        ]
    if _has("products.edit", ("admin", "warehouse", "sales")):
        lines += [
            "",
            "🆕 สร้างสินค้าใหม่: สร้างสินค้า <SKU> <ชื่อสินค้า>",
            "   เช่น  สร้างสินค้า SKU-001 ชื่อสินค้า",
            "📸 เพิ่มรูปสินค้า: พิมพ์  เพิ่มรูป <SKU>  แล้วส่งรูปตามมา (พิมพ์ เสร็จ เมื่อครบ)",
        ]
    if _has("stock.adjust", ("admin",)):
        lines += [
            "",
            "🧮 ปรับยอดคงเหลือ: ปรับยอด <SKU> <คลัง> <ยอดใหม่> <เลขที่เอกสาร> [หมายเหตุ]",
            "   เช่น  ปรับยอด SKU-101 คลัง2 95 CC-2569-01",
        ]
    lines += [
        "",
        "☰ ดูเมนูทั้งหมดของคุณ: พิมพ์  เมนู",
        "🔑 ดูสิทธิ์ของบัญชีฉัน: พิมพ์  สิทธิ์ของฉัน",
        "🔐 เข้าสู่ระบบ: พิมพ์  ล็อกอิน  ·  🚪 ออกจากระบบ: พิมพ์  ออกจากระบบ",
    ]
    return text_message("\n".join(lines))


# ------------------------------------------------------------------ receive / adjust cards
BLUE = "#2563EB"


def _signed_delta(n: int) -> str:
    return f"+{n:,}" if n > 0 else f"{n:,}"


def _confirm_footer(confirm_data: str, confirm_label: str, cancel_data: str, cancel_text: str) -> dict[str, Any]:
    return {
        "type": "box",
        "layout": "horizontal",
        "spacing": "sm",
        "contents": [
            {
                "type": "button",
                "style": "secondary",
                "action": {"type": "postback", "label": "ยกเลิก", "data": cancel_data, "displayText": cancel_text},
            },
            {
                "type": "button",
                "style": "primary",
                "color": BRAND,
                "action": {"type": "postback", "label": confirm_label, "data": confirm_data,
                           "displayText": confirm_label},
            },
        ],
    }


def receive_confirm_card(
    product: dict[str, Any],
    warehouse: dict[str, Any],
    qty: int,
    on_hand_before: int,
    confirm_token: str,
    ref_no: str,
    note: str | None = None,
) -> dict[str, Any]:
    unit = product.get("unit") or "ชิ้น"
    after = on_hand_before + qty
    body: list[dict[str, Any]] = [
        _txt("📥 ยืนยันการรับเข้าสต็อก", weight="bold", size="lg", color=DARK),
        _txt(product.get("name", "-"), size="md", margin="md"),
        _kv_row("SKU", str(product.get("sku", "-"))),
        _kv_row("คลัง", str(warehouse.get("name") or warehouse.get("code"))),
        _kv_row("เลขที่เอกสาร", ref_no, bold=True),
        _kv_row("จำนวนรับเข้า", f"+{_fmt_qty(qty)} {unit}", bold=True, color=BRAND),
        {"type": "separator", "margin": "md"},
        _kv_row("คงเหลือปัจจุบัน", f"{_fmt_qty(on_hand_before)} {unit}"),
        _kv_row("คงเหลือหลังรับเข้า", f"{_fmt_qty(after)} {unit}", bold=True, color=BRAND),
    ]
    if note:
        body.append(_kv_row("หมายเหตุ", note))
    body.append(_txt("กรุณากดยืนยันภายในเวลาที่กำหนด", size="xs", color=MUTED, margin="md"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": _confirm_footer(urlencode({"a": "cs", "t": confirm_token}), "ยืนยันรับเข้า",
                                  urlencode({"a": "xs", "k": "r"}), "ยกเลิกการรับเข้า"),
    }
    hero = _hero(product_image(product))
    if hero:
        bubble["hero"] = hero
    return _flex(f"ยืนยันรับเข้า {product.get('sku')} จำนวน {qty} {unit} (เอกสาร {ref_no})?", bubble)


def adjust_confirm_card(
    product: dict[str, Any],
    warehouse: dict[str, Any],
    new_on_hand: int,
    on_hand_before: int,
    reserved: int,
    confirm_token: str,
    ref_no: str,
    note: str | None = None,
) -> dict[str, Any]:
    unit = product.get("unit") or "ชิ้น"
    delta = new_on_hand - on_hand_before
    body: list[dict[str, Any]] = [
        _txt("🧮 ยืนยันการปรับยอดคงเหลือ", weight="bold", size="lg", color=DARK),
        _txt(product.get("name", "-"), size="md", margin="md"),
        _kv_row("SKU", str(product.get("sku", "-"))),
        _kv_row("คลัง", str(warehouse.get("name") or warehouse.get("code"))),
        _kv_row("เลขที่เอกสาร", ref_no, bold=True),
        {"type": "separator", "margin": "md"},
        _kv_row("คงเหลือปัจจุบัน", f"{_fmt_qty(on_hand_before)} {unit}"),
        _kv_row("ยอดใหม่ (นับจริง)", f"{_fmt_qty(new_on_hand)} {unit}", bold=True, color=BLUE),
        _kv_row("ส่วนต่าง", f"{_signed_delta(delta)} {unit}", bold=True,
                color=BRAND if delta > 0 else (DANGER if delta < 0 else MUTED)),
    ]
    if reserved:
        body.append(_kv_row("ถูกจองไว้", f"{_fmt_qty(reserved)} {unit}"))
    if note:
        body.append(_kv_row("หมายเหตุ", note))
    body.append(_txt("กรุณากดยืนยันภายในเวลาที่กำหนด", size="xs", color=MUTED, margin="md"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": _confirm_footer(urlencode({"a": "cs", "t": confirm_token}), "ยืนยันปรับยอด",
                                  urlencode({"a": "xs", "k": "j"}), "ยกเลิกการปรับยอด"),
    }
    hero = _hero(product_image(product))
    if hero:
        bubble["hero"] = hero
    return _flex(f"ยืนยันปรับยอด {product.get('sku')} เป็น {new_on_hand} {unit} (เอกสาร {ref_no})?", bubble)


def _stock_result_card(
    kind: str,
    success: bool,
    message: str,
    *,
    product: dict[str, Any] | None,
    warehouse: dict[str, Any] | None,
    ref_no: str | None,
    on_hand_before: int | None,
    on_hand_after: int | None,
    available_after: int | None,
    qty_change: int | None,
    already_done: bool = False,
) -> dict[str, Any]:
    label = "รับเข้าสต็อก" if kind == "receive" else "ปรับยอดสต็อก"
    if success and already_done:
        title = f"ℹ️ {label}: รายการนี้บันทึกไปแล้ว"
    elif success:
        title = f"✅ {label}สำเร็จ"
    else:
        title = f"❌ {label}ไม่สำเร็จ"
    body: list[dict[str, Any]] = [
        _txt(title, weight="bold", size="lg", color=(BRAND if success else DANGER)),
        _txt(message, size="sm", color=MUTED, margin="sm"),
    ]
    if product:
        body.append(_txt(product.get("name", "-"), size="md", margin="md"))
        body.append(_kv_row("SKU", str(product.get("sku", "-"))))
    if warehouse:
        body.append(_kv_row("คลัง", str(warehouse.get("name") or warehouse.get("code"))))
    if ref_no:
        body.append(_kv_row("เลขที่เอกสาร", ref_no, bold=True))
    unit = (product or {}).get("unit") or "ชิ้น"
    if success:
        if on_hand_before is not None and on_hand_after is not None:
            body.append(_kv_row("คงเหลือ", f"{_fmt_qty(on_hand_before)} → {_fmt_qty(on_hand_after)} {unit}", bold=True))
        elif on_hand_after is not None:
            body.append(_kv_row("คงเหลือ", f"{_fmt_qty(on_hand_after)} {unit}", bold=True))
        if qty_change is not None:
            body.append(_kv_row("ส่วนต่าง", f"{_signed_delta(int(qty_change))} {unit}",
                                color=BRAND if qty_change > 0 else (DANGER if qty_change < 0 else MUTED)))
        if available_after is not None:
            body.append(_kv_row("พร้อมขาย", f"{_fmt_qty(available_after)} {unit}"))
    bubble: dict[str, Any] = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body}}
    if product:
        hero = _hero(product_image(product))
        if hero:
            bubble["hero"] = hero
    return _flex(f"{title}: {message}", bubble)


def receive_result_card(success: bool, message: str, **kw: Any) -> dict[str, Any]:
    return _stock_result_card("receive", success, message, **kw)


def adjust_result_card(success: bool, message: str, **kw: Any) -> dict[str, Any]:
    return _stock_result_card("adjust", success, message, **kw)


# ------------------------------------------------------------------ LINE create product / photo cards
def _short(text: Any, n: int = 300) -> str:
    t = str(text if text is not None else "")
    return t if len(t) <= n else t[: n - 1] + "…"


def product_draft_confirm_card(draft: dict[str, Any], confirm_data: str, cancel_data: str) -> dict[str, Any]:
    body: list[dict[str, Any]] = [
        _txt("🆕 ยืนยันการสร้างสินค้าใหม่", weight="bold", size="lg", color=BRAND),
        _kv_row("SKU", str(draft.get("sku", "-")), bold=True),
        _txt(_short(draft.get("name")), size="md", margin="sm"),
    ]
    if draft.get("brand"):
        body.append(_kv_row("แบรนด์", _short(draft["brand"], 120)))
    if draft.get("category"):
        body.append(_kv_row("หมวดหมู่", _short(draft["category"], 150)))
    body.append(_kv_row("หน่วยนับ", str(draft.get("unit") or "ชิ้น")))
    body.append(_kv_row("ราคาขาย", _fmt_price(draft.get("sale_price") or 0) + " บาท"))
    if draft.get("barcode"):
        body.append(_kv_row("บาร์โค้ด", str(draft["barcode"])))
    if draft.get("min_stock_level") not in (None, "", "0", 0):
        body.append(_kv_row("สต็อกต่ำ", str(draft["min_stock_level"])))
    if draft.get("search_keywords"):
        body.append(_kv_row("คำค้น", _short(draft["search_keywords"], 200)))
    body.append(_txt("กดยืนยันภายใน 15 นาที · หลังสร้างแล้วพิมพ์ เพิ่มรูป <SKU> เพื่อใส่รูปได้", size="xs", color=MUTED, margin="md"))
    bubble = {
        "type": "bubble",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": _confirm_footer(confirm_data, "ยืนยันสร้างสินค้า", cancel_data, "ยกเลิกสร้างสินค้า"),
    }
    return _flex(f"ยืนยันสร้างสินค้า {draft.get('sku', '')}", bubble)


def product_created_card(product: dict[str, Any]) -> dict[str, Any]:
    sku = str(product.get("sku", "-"))
    body: list[dict[str, Any]] = [
        _txt("✅ สร้างสินค้าใหม่สำเร็จ", weight="bold", size="lg", color=BRAND),
        _kv_row("SKU", sku, bold=True),
        _txt(_short(product.get("name")), size="md", margin="sm"),
    ]
    if product.get("category_name"):
        body.append(_kv_row("หมวดหมู่", str(product["category_name"])))
    body.append(_kv_row("ราคาขาย", _fmt_price(product.get("sale_price") or 0) + " บาท"))
    body.append(_txt(f"📸 เพิ่มรูปสินค้า: พิมพ์  เพิ่มรูป {sku}  แล้วส่งรูปตามมาได้เลย", size="sm", color=MUTED, margin="md"))
    bubble = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body}}
    return _flex(f"สร้างสินค้า {sku} สำเร็จ", bubble)


def photo_uploaded_card(product: dict[str, Any], image_url: str, is_primary: bool,
                        delete_data: str | None = None, compression_note: str | None = None) -> dict[str, Any]:
    sku = str(product.get("sku", "-"))
    count = int(product.get("image_count") or 0)
    body: list[dict[str, Any]] = [
        _txt("✅ เพิ่มรูปสินค้าแล้ว", weight="bold", size="lg", color=BRAND),
        _kv_row("SKU", sku, bold=True),
        _txt(_short(product.get("name")), size="md", margin="sm"),
        _kv_row("รูปทั้งหมด", f"{count} รูป"),
    ]
    if is_primary:
        body.append(_txt("⭐ รูปหลัก", weight="bold", color=BRAND, margin="sm"))
    if compression_note:
        body.append(_txt(compression_note, size="sm", color=MUTED, margin="sm"))
    body.append(_txt("ส่งรูปเพิ่มต่อได้ หรือพิมพ์ เสร็จ เพื่อจบ", size="sm", color=MUTED, margin="md"))
    bubble: dict[str, Any] = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body}}
    hero = _hero(image_url)
    if hero:
        bubble["hero"] = hero
    if delete_data:
        bubble["footer"] = {"type": "box", "layout": "vertical", "contents": [
            {"type": "button", "style": "secondary", "height": "sm",
             "action": {"type": "postback", "label": "🗑️ ลบรูปนี้", "data": delete_data}}]}
    return _flex(f"เพิ่มรูปสินค้า {sku} แล้ว (รวม {count} รูป)", bubble)


# ------------------------------------------------------------------ stock menu: warehouse picker
STOCK_ACTION_LABELS = {"in": "รับเข้า", "out": "ตัดสต็อก", "adjust": "ปรับยอด"}
STOCK_ACTION_ICONS = {"in": "📥", "out": "✂️", "adjust": "🧮"}


def warehouse_picker_card(
    action: str,
    product: dict[str, Any],
    warehouses: list[dict[str, Any]],
    buttons: list[tuple[str, str]],
    cancel_data: str,
) -> dict[str, Any]:
    """warehouses rows: code, name, on_hand_qty, available_qty. buttons aligned with warehouses: (label, postback)."""
    label = STOCK_ACTION_LABELS.get(action, action)
    unit = product.get("unit") or "ชิ้น"
    body: list[dict[str, Any]] = [
        _txt(f"{STOCK_ACTION_ICONS.get(action, '')} {label}: เลือกคลัง", weight="bold", size="lg", color=BRAND),
        _txt(_short(product.get("name")), size="md", margin="sm"),
        _txt(f"SKU: {product.get('sku', '-')}", size="sm", color=MUTED),
        {"type": "separator", "margin": "md"},
    ]
    for w in warehouses:
        body.append({
            "type": "box",
            "layout": "horizontal",
            "margin": "sm",
            "contents": [
                _txt(str(w.get("name") or w.get("code")), size="sm", flex=5),
                _txt(f"มีจริง {_fmt_qty(w.get('on_hand_qty'))}", size="xs", color=MUTED, flex=3, align="end"),
                _txt(f"พร้อมขาย {_fmt_qty(w.get('available_qty'))}", size="xs", color=MUTED, flex=4, align="end"),
            ],
        })
    body.append(_txt(f"หน่วย: {unit} · แสดงเฉพาะคลังที่คุณมีสิทธิ์", size="xs", color=MUTED, margin="md"))
    footer: list[dict[str, Any]] = [
        {"type": "button", "style": "primary", "color": BRAND, "height": "sm", "margin": "sm",
         "action": {"type": "postback", "label": lbl[:20], "data": data, "displayText": lbl[:20]}}
        for lbl, data in buttons
    ]
    footer.append({"type": "button", "style": "secondary", "height": "sm", "margin": "sm",
                   "action": {"type": "postback", "label": "ยกเลิก", "data": cancel_data, "displayText": "ยกเลิก"}})
    bubble = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body},
              "footer": {"type": "box", "layout": "vertical", "contents": footer}}
    return _flex(f"{label} {product.get('sku', '')}: เลือกคลัง", bubble)


# ------------------------------------------------------------------ LINE UX: photo carousel, movement report, menu card
def product_image_carousel(product: dict[str, Any], images: list[dict[str, Any]],
                           delete_actions: dict[int, str] | None = None,
                           allow_single: bool = False) -> dict[str, Any] | None:
    """Swipeable carousel of all product photos (max 12 bubbles). Non-https URLs are skipped.

    delete_actions: optional {image_id: signed postback} -> adds a 🗑️ ลบรูปนี้ footer button per bubble.
    allow_single: also build the carousel when only one photo is shown (used by ลบรูป <SKU>).
    """
    valid: list[tuple[dict[str, Any], str]] = []
    for img in images:
        url = safe_https(img.get("image_url")) or safe_https(img.get("thumbnail_url"))
        if url:
            valid.append((img, url))
    if len(valid) < (1 if allow_single else 2):
        return None
    total = len(valid)
    shown = valid[:12]
    bubbles: list[dict[str, Any]] = []
    for idx, (img, url) in enumerate(shown, start=1):
        hero: dict[str, Any] = {"type": "image", "url": url, "size": "full", "aspectRatio": "1:1",
                                "aspectMode": "cover", "action": {"type": "uri", "label": "ดูรูปเต็ม", "uri": url}}
        body: list[dict[str, Any]] = [{
            "type": "box", "layout": "horizontal", "contents": [
                _txt(f"{idx}/{total}", size="sm", color=MUTED, flex=1),
                *([_txt("⭐ รูปหลัก", size="sm", weight="bold", color=BRAND, align="end", flex=2)]
                  if img.get("is_primary") else []),
            ],
        }]
        body.append(_txt(f"{product.get('sku', '')}", size="xs", color=MUTED))
        if idx == len(shown) and total > 12:
            body.append(_txt(f"แสดง 12 จาก {total} รูป", size="xs", color=MUTED))
        bubble: dict[str, Any] = {"type": "bubble", "size": "kilo", "hero": hero,
                                  "body": {"type": "box", "layout": "vertical", "spacing": "xs", "contents": body}}
        data = (delete_actions or {}).get(int(img["id"])) if img.get("id") is not None else None
        if data:
            bubble["footer"] = {"type": "box", "layout": "vertical", "contents": [
                {"type": "button", "style": "secondary", "height": "sm",
                 "action": {"type": "postback", "label": "🗑️ ลบรูปนี้", "data": data}}]}
        bubbles.append(bubble)
    contents: dict[str, Any] = ({"type": "carousel", "contents": bubbles} if len(bubbles) > 1 or not allow_single
                                else bubbles[0])
    return _flex(f"รูปสินค้า {product.get('sku', '')} ทั้งหมด {total} รูป (เลื่อนดูได้)", contents)


MOVEMENT_LABELS = {
    "IN": "📥 รับเข้า",
    "OUT": "✂️ ตัดสต็อก",
    "ADJUST": "🧮 ปรับยอด",
    "RESERVE": "📌 จอง",
    "RELEASE": "↩️ คืนการจอง",
    "TRANSFER": "🔁 โอนย้าย",
}


def _bangkok_time(value: Any) -> str:
    from datetime import datetime, timedelta, timezone

    if value is None:
        return "-"
    dt = value
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(timezone(timedelta(hours=7)))
    return local.strftime("%d/%m %H:%M")


def _short_text(text: Any, n: int) -> str:
    t = " ".join(str(text if text is not None else "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


def movement_report_card(
    rows: list[dict[str, Any]],
    *,
    product: dict[str, Any] | None,
    warehouse_scope: str,
    sku_query: str | None = None,
) -> dict[str, Any]:
    scope = f"{product.get('sku')} · {_short_text(product.get('name'), 60)}" if product else "ทุกสินค้า"
    body: list[dict[str, Any]] = [
        _txt("📋 รายงานเข้า-ออก", weight="bold", size="lg", color=BRAND),
        _txt(scope, size="sm", margin="xs"),
        _txt(f"คลัง: {warehouse_scope} · {len(rows)} รายการล่าสุด" if rows else f"คลัง: {warehouse_scope}",
             size="xs", color=MUTED),
        {"type": "separator", "margin": "md"},
    ]
    if not rows:
        body.append(_txt("ยังไม่มีประวัติเข้า-ออก", size="sm", color=MUTED, margin="md"))
    for r in rows:
        mtype = str(r.get("movement_type") or "")
        change = int(r.get("qty_change") or 0)
        unit = r.get("unit") or "ชิ้น"
        line1 = f"{MOVEMENT_LABELS.get(mtype, mtype)}  {_signed_delta(change)} {unit}"
        parts = [str(r.get("warehouse_name") or r.get("warehouse_code") or "-")]
        if not product:
            parts.insert(0, str(r.get("sku") or "-"))
        if r.get("ref_no"):
            parts.append(f"เอกสาร {r['ref_no']}")
        staff = r.get("staff_name") or r.get("staff_username")
        if staff:
            parts.append(f"โดย {staff}")
        parts.append(_bangkok_time(r.get("created_at")))
        item: list[dict[str, Any]] = [
            _txt(line1, size="sm", weight="bold", color=BRAND if change > 0 else (DANGER if change < 0 else DARK)),
            _txt(_short_text(" · ".join(parts), 120), size="xs", color=MUTED),
        ]
        if not product and r.get("product_name"):
            item.insert(1, _txt(_short_text(r["product_name"], 60), size="xs", color=DARK))
        if r.get("note"):
            item.append(_txt("📝 " + _short_text(r["note"], 80), size="xs", color=MUTED))
        body.append({"type": "box", "layout": "vertical", "margin": "md", "contents": item})
    bubble = {"type": "bubble", "size": "mega", "body": {"type": "box", "layout": "vertical", "contents": body}}
    return _flex(f"รายงานเข้า-ออก {scope}", bubble)


def menu_card(
    user: dict[str, Any],
    *,
    warehouse_scope: str,
    can_lines: list[str] | None = None,
    cannot_lines: list[str] | None = None,
    buttons: list[tuple[str, str]] | None = None,
    uri_buttons: list[tuple[str, str]] | None = None,
    sections: list[dict[str, Any]] | None = None,
    group_label: str | None = None,
    tips: list[str] | None = None,
) -> dict[str, Any]:
    role = user.get("role") or "viewer"
    from app import permissions
    role_label = group_label or permissions.user_group_label(user)
    name = user.get("full_name") or user.get("username") or "-"

    if sections is not None:
        body: list[dict[str, Any]] = [
            _txt("☰ เมนูคำสั่งของคุณ", weight="bold", size="lg", color=BRAND),
            {
                "type": "box", "layout": "horizontal", "margin": "sm", "contents": [
                    _txt(f"👤 {_short_text(name, 36)}", size="sm", flex=3),
                    _txt(_short_text(role_label, 24), size="xs", weight="bold", align="end", color=BRAND, flex=2),
                ],
            },
            _txt(f"🏬 คลังที่ใช้งานได้: {warehouse_scope}", size="xs", color=MUTED, wrap=True, margin="xs"),
        ]
        for tip in tips or []:
            body.append(_txt(tip, size="xs", color=DARK, wrap=True, margin="sm"))
        non_empty = [sec for sec in sections if sec.get("items")]
        for sec in non_empty:
            body.append({"type": "separator", "margin": "md"})
            body.append(_txt(sec["title"], weight="bold", size="sm", color=DARK, margin="md"))
            for item in sec["items"]:
                label = str(item["label"])[:40]
                desc = str(item.get("desc") or "").strip()
                style = item.get("style") or "secondary"
                if item.get("uri"):
                    uri = str(item["uri"])
                    if not uri.startswith("https://"):
                        continue
                    btn: dict[str, Any] = {
                        "type": "button", "style": style, "height": "sm", "margin": "sm",
                        "action": {"type": "uri", "label": label, "uri": uri},
                    }
                else:
                    btn = {
                        "type": "button", "style": style, "height": "sm", "margin": "sm",
                        "action": {"type": "message", "label": label, "text": str(item["text"])},
                    }
                if style == "primary":
                    btn["color"] = item.get("color") or BRAND
                body.append(btn)
                if desc:
                    body.append(_txt(desc, size="xxs", color=MUTED, wrap=True, margin="xs"))
        bubble: dict[str, Any] = {
            "type": "bubble", "size": "mega",
            "body": {"type": "box", "layout": "vertical", "contents": body},
        }
        return _flex(f"เมนูคำสั่งและสิทธิ์ของ {name}", bubble)

    # Legacy fallback if called directly with can_lines / buttons
    body = [
        _txt("☰ เมนูคำสั่งของคุณ", weight="bold", size="lg", color=BRAND),
        {
            "type": "box", "layout": "horizontal", "margin": "sm", "contents": [
                _txt(f"👤 {_short_text(name, 40)}", size="sm", flex=3),
                _txt(role_label, size="sm", weight="bold", align="end", color=BRAND, flex=2),
            ],
        },
        _txt(f"คลัง: {warehouse_scope}", size="xs", color=MUTED, wrap=True),
    ]
    if can_lines:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("✅ สิ่งที่บัญชีนี้ทำได้", weight="bold", size="sm", margin="md"))
        body += [_txt("• " + line, size="xs", margin="xs") for line in can_lines]
    bubble = {"type": "bubble", "size": "mega",
              "body": {"type": "box", "layout": "vertical", "contents": body}}
    footer: list[dict[str, Any]] = []
    for label, uri in uri_buttons or []:
        if uri and str(uri).startswith("https://"):
            footer.append({"type": "button", "style": "primary", "color": BRAND, "height": "sm",
                           "action": {"type": "uri", "label": label[:40], "uri": str(uri)}})
    footer += [
        {"type": "button", "style": "secondary", "height": "sm",
         "action": {"type": "message", "label": label[:40], "text": text}}
        for label, text in (buttons or [])
    ]
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex(f"เมนูคำสั่งและสิทธิ์ของ {name}", bubble)


REPORT_BUBBLE_ROWS = 5
REPORT_MAX_BUBBLES = 12


def _t(text: str, **kw: Any) -> dict[str, Any]:
    """Text component without the default wrap flag (smaller JSON for carousel bubbles)."""
    base: dict[str, Any] = {"type": "text", "text": str(text) if str(text) else "-"}
    base.update(kw)
    return base


def _movement_row(r: dict[str, Any], compact: int = 0) -> dict[str, Any]:
    """Compact one-movement block for a per-SKU report bubble.

    Normal mode: a bold movement/qty line plus one detail line
    (warehouse · ref · staff · Bangkok time, with the note appended).
    compact >= 1: a single detail line (movement, qty, warehouse, time).
    """
    mtype = str(r.get("movement_type") or "")
    change = int(r.get("qty_change") or 0)
    unit = r.get("unit") or "ชิ้น"
    label = MOVEMENT_LABELS.get(mtype, mtype)
    color = BRAND if change > 0 else (DANGER if change < 0 else DARK)
    wh = str(r.get("warehouse_name") or r.get("warehouse_code") or "-")
    when = _bangkok_time(r.get("created_at"))
    if compact >= 1:
        return _t(_short_text(f"{label} {_signed_delta(change)} · {when} · {wh}", 60), size="xs", weight="bold",
                  color=color, wrap=True, margin="sm")
    parts = [_short_text(wh, 24)]
    if r.get("ref_no"):
        parts.append("เอกสาร " + _short_text(r["ref_no"], 20))
    staff = r.get("staff_name") or r.get("staff_username")
    if staff:
        parts.append("โดย " + _short_text(staff, 16))
    parts.append(when)
    detail = " · ".join(parts)
    if r.get("note"):
        detail += " · 📝 " + _short_text(r["note"], 30)
    return {"type": "box", "layout": "vertical", "margin": "sm", "contents": [
        _t(f"{label}  {_signed_delta(change)} {_short_text(unit, 10)}", size="sm", weight="bold", color=color),
        _t(_short_text(detail, 110), size="xs", color=MUTED, wrap=True),
    ]}


def grouped_movement_report_carousel(groups: list[dict[str, Any]], *, warehouse_scope: str,
                                     compact: int = 0) -> dict[str, Any]:
    """Swipeable carousel: one bubble per SKU.

    groups: [{"sku", "name", "rows": [...latest first...], "total": int}] ordered by latest movement DESC.
    """
    bubbles: list[dict[str, Any]] = []
    for g in groups[:REPORT_MAX_BUBBLES]:
        sku = str(g.get("sku") or "-")
        rows = list(g.get("rows") or [])[:REPORT_BUBBLE_ROWS]
        total = int(g.get("total") or len(rows))
        badge = f"แสดง {len(rows)} จาก {total} รายการ" if total > len(rows) else f"{len(rows)} รายการล่าสุด"
        body: list[dict[str, Any]] = [
            _t(_short_text(sku, 64), weight="bold", size="lg", color=DARK, margin="xs", wrap=True),
            _t(_short_text(g.get("name") or "-", 50), size="sm", margin="xs", wrap=True),
            _t(f"คลัง: {_short_text(warehouse_scope, 60)} · {badge}", size="xs", color=MUTED, wrap=True),
            {"type": "separator", "margin": "md"},
        ]
        if not rows:
            body.append(_txt("ยังไม่มีประวัติเข้า-ออก", size="sm", color=MUTED, margin="md"))
        body += [_movement_row(r, compact) for r in rows]
        bubbles.append({
            "type": "bubble",
            "size": "mega",
            "body": {"type": "box", "layout": "vertical", "contents": body},
            "footer": {
                "type": "box", "layout": "vertical", "spacing": "sm",
                "contents": [
                    {"type": "button", "style": "secondary", "height": "sm",
                     "action": {"type": "message", "label": "ดูประวัติเพิ่ม (10)", "text": f"รายงาน {sku}"[:300]}},
                    {"type": "button", "height": "sm",
                     "action": {"type": "message", "label": "เช็กสต็อก", "text": sku[:300]}},
                ],
            },
        })
    contents: dict[str, Any] = ({"type": "carousel", "contents": bubbles} if len(bubbles) > 1
                                else bubbles[0])
    return _flex(f"รายงานเข้า-ออกแยกตาม SKU ({len(bubbles)} SKU) เลื่อนดูได้", contents)


# ------------------------------------------------------------------ LINE: delete photo confirmation
def delete_photo_confirm_card(product: dict[str, Any], image: dict[str, Any], confirm_data: str,
                              cancel_data: str) -> dict[str, Any]:
    sku = str(product.get("sku", "-"))
    body: list[dict[str, Any]] = [
        _txt("🗑️ ยืนยันการลบรูป", weight="bold", size="lg", color=DANGER),
        _kv_row("SKU", sku, bold=True),
        _txt(_short(product.get("name")), size="sm", margin="sm"),
    ]
    if image.get("is_primary"):
        body.append(_txt("⚠️ รูปนี้เป็นรูปหลัก หากลบแล้วรูปถัดไปจะขึ้นมาเป็นรูปหลักแทนอัตโนมัติ", size="xs",
                         color=DANGER, margin="md"))
    body.append(_txt("การลบรูปย้อนกลับไม่ได้ กรุณาตรวจสอบรูปก่อนกดยืนยัน", size="xs", color=MUTED, margin="md"))
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "kilo",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "secondary", "height": "sm",
             "action": {"type": "postback", "label": "ยกเลิก", "data": cancel_data}},
            {"type": "button", "style": "primary", "height": "sm", "color": DANGER,
             "action": {"type": "postback", "label": "ยืนยันลบรูป", "data": confirm_data}},
        ]},
    }
    hero = _hero(safe_https(image.get("thumbnail_url")) or image.get("image_url"))
    if hero:
        bubble["hero"] = hero
    return _flex(f"ยืนยันการลบรูปสินค้า {sku}", bubble)


# ------------------------------------------------------------------ UO-15: product edit / delete cards
def _postback_button(label: str, data: str, style: str = "secondary", color: str | None = None) -> dict[str, Any]:
    b: dict[str, Any] = {"type": "button", "style": style, "height": "sm",
                         "action": {"type": "postback", "label": label[:20], "data": data}}
    if color:
        b["color"] = color
    return b


def _message_button(label: str, text: str) -> dict[str, Any]:
    return {"type": "button", "style": "secondary", "height": "sm",
            "action": {"type": "message", "label": label[:20], "text": text[:300]}}


def product_edit_card(product: dict[str, Any], field_buttons: list[tuple[str, str]], cancel_data: str,
                      note: str | None = None) -> dict[str, Any]:
    unit = product.get("unit") or "ชิ้น"
    active = product.get("is_active", True)
    body: list[dict[str, Any]] = [
        _txt("✏️ แก้ไขสินค้า", weight="bold", size="lg", color=BRAND),
        _kv_row("SKU", str(product.get("sku", "-")), bold=True),
        _kv_row("ชื่อ", _short(product.get("name"))),
        _kv_row("แบรนด์", str(product.get("brand") or "-")),
        _kv_row("หมวดหมู่", str(product.get("category_name") or "-")),
        _kv_row("หน่วย", str(unit)),
        _kv_row("ราคา", f"{_fmt_price(product.get('sale_price', 0))} บาท"),
        _kv_row("จุดแจ้งเตือน", _fmt_qty(product.get("min_stock_level") or 0)),
        _kv_row("บาร์โค้ด", str(product.get("barcode") or "-")),
        _kv_row("คำค้นหา", _short(product.get("search_keywords") or "-", 80)),
        _kv_row("สถานะ", "เปิดใช้งาน" if active else "ปิดใช้งาน"),
        {"type": "separator", "margin": "md"},
        _txt(note or "กดเลือกข้อมูลที่ต้องการแก้ หรือพิมพ์เช่น  ราคา=120  (พิมพ์ ยกเลิก เพื่อจบ)", size="xs",
             color=MUTED, margin="md"),
    ]
    rows: list[dict[str, Any]] = []
    btns = [_postback_button(lbl, data) for lbl, data in field_buttons]
    for i in range(0, len(btns), 2):
        rows.append({"type": "box", "layout": "horizontal", "spacing": "sm", "contents": btns[i:i + 2]})
    rows.append(_postback_button("ยกเลิก", cancel_data))
    bubble = {"type": "bubble", "size": "mega",
              "body": {"type": "box", "layout": "vertical", "contents": body},
              "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": rows}}
    return _flex(f"แก้ไขสินค้า {product.get('sku', '')}", bubble)


def product_updated_card(product: dict[str, Any], changed_label: str) -> dict[str, Any]:
    sku = str(product.get("sku", "-"))
    body = [
        _txt(f"✅ แก้ไข{changed_label}แล้ว", weight="bold", size="lg", color=BRAND),
        _kv_row("SKU", sku, bold=True),
        _kv_row("ชื่อ", _short(product.get("name"))),
        _kv_row("ราคา", f"{_fmt_price(product.get('sale_price', 0))} บาท / {product.get('unit') or 'ชิ้น'}"),
        _kv_row("สถานะ", "เปิดใช้งาน" if product.get("is_active", True) else "ปิดใช้งาน"),
    ]
    bubble = {"type": "bubble",
              "body": {"type": "box", "layout": "vertical", "contents": body},
              "footer": {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
                  _message_button("✏️ แก้ไขต่อ", f"แก้สินค้า {sku}"),
                  _message_button("เช็กสต็อก", sku),
              ]}}
    return _flex(f"แก้ไขสินค้า {sku} แล้ว", bubble)


def product_delete_confirm_card(product: dict[str, Any], info: dict[str, Any], *, mode: str,
                                confirm_data: str | None, cancel_data: str, note: str | None = None) -> dict[str, Any]:
    """mode: 'hard' (safe permanent delete), 'archive' (release SKU), 'blocked' (no permission to release)."""
    sku = str(product.get("sku", "-"))
    body: list[dict[str, Any]] = [
        _txt("🗑️ ยืนยันการลบสินค้า" if mode == "hard" else "🗑️ ลบสินค้า / ปลดรหัส SKU", weight="bold", size="lg",
             color=DANGER),
        _kv_row("SKU", sku, bold=True),
        _txt(_short(product.get("name")), size="sm", margin="sm"),
        _kv_row("สต็อกคงเหลือรวม", f"{_fmt_qty(info.get('total_on_hand', 0))} {product.get('unit') or 'ชิ้น'}"),
        _kv_row("จำนวนรูป", f"{int(info.get('image_count') or 0)} รูป"),
        _kv_row("ประวัติเข้า-ออก", f"{int(info.get('movements_count') or 0)} รายการ"),
    ]
    if int(info.get("reservations_count") or 0):
        body.append(_kv_row("รายการจอง", f"{int(info['reservations_count'])} รายการ"))
    if mode == "hard":
        body.append(_txt("⚠️ การลบถาวรจะลบสินค้าและรูปทั้งหมด และรหัส SKU จะว่างให้สร้างสินค้าใหม่ด้วยรหัสเดิมได้ทันที",
                         size="xs", color=DANGER, margin="md"))
        confirm_label = "ยืนยันลบถาวร"
    else:
        reasons = []
        if int(info.get("movements_count") or 0):
            reasons.append("มีประวัติเข้า-ออก")
        if int(info.get("total_on_hand") or 0) or int(info.get("total_reserved") or 0) or int(info.get("total_incoming") or 0):
            reasons.append("ยังมียอดสต็อกค้างอยู่")
        if int(info.get("reservations_count") or 0):
            reasons.append("มีรายการจอง")
        body.append(_txt("⚠️ ลบถาวรไม่ได้ เพราะสินค้านี้" + " และ".join(reasons or ["มีข้อมูลสต็อก"]) +
                         " (ระบบเก็บประวัติสต็อกไว้)", size="xs", color=DANGER, margin="md"))
        if mode == "archive":
            body.append(_txt("ปลดรหัส & ปิดใช้งาน: เปลี่ยนรหัสเดิมเป็นรหัสเก็บถาวรและปิดใช้งานสินค้า "
                             "ประวัติเข้า-ออกยังอยู่ครบ และรหัส " + sku + " จะว่างให้สร้างสินค้าใหม่ได้ทันที",
                             size="xs", color=MUTED, margin="sm"))
        confirm_label = "ปลดรหัส & ปิดใช้งาน"
    if note:
        body.append(_txt(note, size="xs", color=MUTED, margin="sm"))
    footer: list[dict[str, Any]] = [_postback_button("ยกเลิก", cancel_data)]
    if confirm_data and mode in ("hard", "archive"):
        footer.append(_postback_button(confirm_label, confirm_data, "primary", DANGER))
    bubble = {"type": "bubble", "size": "mega",
              "body": {"type": "box", "layout": "vertical", "contents": body},
              "footer": {"type": "box", "layout": "horizontal" if len(footer) > 1 else "vertical",
                         "spacing": "sm", "contents": footer}}
    return _flex(f"ยืนยันการลบสินค้า {sku}", bubble)


def product_deleted_message(sku: str, archived_sku: str | None = None) -> dict[str, Any]:
    nl = chr(10)
    if archived_sku:
        text = nl.join([f"✅ ปลดรหัส {sku} และปิดใช้งานสินค้าเดิมแล้ว",
                        f"(สินค้าเดิมถูกเก็บเป็น {archived_sku} พร้อมประวัติครบ)",
                        f"ตอนนี้สร้างสินค้าใหม่ด้วยรหัส {sku} ได้ทันที"])
    else:
        text = nl.join([f"✅ ลบสินค้า {sku} ถาวรแล้ว", f"ตอนนี้สร้างสินค้าใหม่ด้วยรหัส {sku} ได้ทันที"])
    return {
        "type": "text",
        "text": text,
        "quickReply": {"items": [
            {"type": "action", "action": {"type": "message", "label": "➕ เพิ่มสินค้าใหม่",
                                          "text": f"สร้างสินค้า {sku} "[:300]}},
        ]},
    }


# ------------------------------------------------------------------ UO-16: transfer + low-stock cards
def _btn_pb(label: str, data: str, style: str = "primary") -> dict[str, Any]:
    b: dict[str, Any] = {"type": "button", "style": style, "height": "sm", "margin": "sm",
                         "action": {"type": "postback", "label": label[:20], "data": data, "displayText": label[:20]}}
    if style == "primary":
        b["color"] = BLUE
    return b


def transfer_wh_picker_card(step: str, product: dict[str, Any], warehouses: list[dict[str, Any]],
                            buttons: list[tuple[str, str]], cancel_data: str,
                            source: dict[str, Any] | None = None) -> dict[str, Any]:
    """step 'src' or 'dst'. warehouses rows: name, code, on_hand_qty, available_qty."""
    unit = product.get("unit") or "ชิ้น"
    title = "🔄 โอนย้ายระหว่างคลัง: เลือกคลังต้นทาง" if step == "src" else "🔄 โอนย้ายระหว่างคลัง: เลือกคลังปลายทาง"
    body: list[dict[str, Any]] = [
        _txt(title, weight="bold", size="md", color=BLUE, wrap=True),
        _txt(_short(product.get("name")), size="md", margin="sm"),
        _txt(f"SKU: {product.get('sku', '-')}", size="sm", color=MUTED),
    ]
    if source:
        body.append(_txt(f"ต้นทาง: {source.get('name') or source.get('code')} ({source.get('code')})", size="sm",
                         color=DARK, margin="xs"))
    body.append({"type": "separator", "margin": "md"})
    for w in warehouses:
        body.append({
            "type": "box", "layout": "horizontal", "margin": "sm",
            "contents": [
                _txt(str(w.get("name") or w.get("code")), size="sm", flex=5, wrap=True),
                _txt(f"พร้อมขาย {_fmt_qty(w.get('available_qty'))}", size="xs", color=MUTED, flex=4, align="end"),
            ],
        })
    body.append(_txt(f"หน่วย: {unit} · พิมพ์ชื่อคลังหรือรหัสคลังแทนการกดปุ่มได้", size="xs", color=MUTED,
                     margin="md", wrap=True))
    footer = [_btn_pb(lbl, data) for lbl, data in buttons]
    footer.append(_btn_pb("ยกเลิก", cancel_data, "secondary"))
    return _flex(f"โอนย้าย {product.get('sku', '')}", {
        "type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "contents": footer}})


def transfer_confirm_card(product: dict[str, Any], src: dict[str, Any], dst: dict[str, Any], qty: int,
                          ref_no: str, note: str | None, src_avail: int, dst_on_hand: int,
                          confirm_data: str, cancel_data: str) -> dict[str, Any]:
    unit = product.get("unit") or "ชิ้น"
    body = [
        _txt("🔄 ยืนยันการโอนย้ายระหว่างคลัง", weight="bold", size="md", color=BLUE, wrap=True),
        _txt(_short(product.get("name")), size="md", margin="sm"),
        _txt(f"SKU: {product.get('sku', '-')}", size="sm", color=MUTED),
        {"type": "separator", "margin": "md"},
        _kv_row("จากคลัง", f"{src.get('name') or src.get('code')} ({src.get('code')})"),
        _kv_row("ไปคลัง", f"{dst.get('name') or dst.get('code')} ({dst.get('code')})"),
        _kv_row("จำนวนโอน", f"{_fmt_qty(qty)} {unit}", bold=True, color=BLUE),
        _kv_row("เลขที่เอกสาร", ref_no),
        _kv_row("ต้นทางพร้อมขาย", f"{_fmt_qty(src_avail)} → {_fmt_qty(src_avail - qty)}"),
        _kv_row("ปลายทางมีจริง", f"{_fmt_qty(dst_on_hand)} → {_fmt_qty(dst_on_hand + qty)}"),
    ]
    if note:
        body.append(_kv_row("หมายเหตุ", _short(note, 120)))
    body.append(_txt("กดยืนยันภายใน 10 นาที · ยังไม่มีการเปลี่ยนแปลงสต็อกจนกว่าจะกดยืนยัน", size="xs",
                     color=MUTED, margin="md", wrap=True))
    return _flex(f"ยืนยันโอนย้าย {product.get('sku', '')} {qty} {unit}", {
        "type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "contents": [
            _btn_pb("✅ ยืนยันโอนย้าย", confirm_data), _btn_pb("ยกเลิก", cancel_data, "secondary")]}})


def transfer_result_card(result: dict[str, Any]) -> dict[str, Any]:
    unit = result.get("unit") or "ชิ้น"
    ok = bool(result.get("success"))
    title = ("🔁 รายการนี้บันทึกไปแล้ว" if result.get("already_done") else "✅ โอนย้ายเรียบร้อย") if ok else "❌ โอนย้ายไม่สำเร็จ"
    body = [_txt(title, weight="bold", size="md", color=BRAND if ok else DANGER, wrap=True)]
    if result.get("sku"):
        body.append(_txt(f"{_short(result.get('product_name') or '')} · SKU: {result.get('sku')}", size="sm",
                         margin="sm", wrap=True))
    if ok:
        body += [
            {"type": "separator", "margin": "md"},
            _kv_row("จากคลัง", f"{result.get('from_name') or ''} ({result.get('from_code')})"),
            _kv_row("ไปคลัง", f"{result.get('to_name') or ''} ({result.get('to_code')})"),
            _kv_row("จำนวนโอน", f"{_fmt_qty(result.get('qty'))} {unit}", bold=True),
            _kv_row("เลขที่เอกสาร", str(result.get("ref_no") or "-")),
        ]
        if result.get("from_before") is not None:
            body.append(_kv_row("ต้นทางคงเหลือ", f"{_fmt_qty(result.get('from_before'))} → {_fmt_qty(result.get('from_after'))}"))
            body.append(_kv_row("ปลายทางคงเหลือ", f"{_fmt_qty(result.get('to_before'))} → {_fmt_qty(result.get('to_after'))}"))
        elif result.get("from_after") is not None:
            body.append(_kv_row("ต้นทางคงเหลือ", _fmt_qty(result.get("from_after"))))
            body.append(_kv_row("ปลายทางคงเหลือ", _fmt_qty(result.get("to_after"))))
    if not ok or result.get("already_done"):
        body.append(_txt(str(result.get("message") or ""), size="sm", margin="md", wrap=True))
    return _flex(f"{title} {result.get('sku') or ''}", {
        "type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body}})


def low_stock_warning_text(alerts: list[dict[str, Any]]) -> str:
    lines = ["⚠️ แจ้งเตือนสินค้าใกล้หมด"]
    for a in alerts[:10]:
        unit = a.get("unit") or "ชิ้น"
        lines.append(f"• {a.get('sku')} {a.get('name')}: พร้อมขายรวม {_fmt_qty(a.get('total_available'))} {unit} "
                     f"(จุดแจ้งเตือน {_fmt_qty(a.get('min_stock_level'))})")
        whs = a.get("warehouses") or []
        if whs:
            lines.append("   " + " · ".join(f"{w.get('name') or w.get('code')} {_fmt_qty(w.get('available_qty'))}"
                                            for w in whs[:6]))
    return "\n".join(lines)


def low_stock_carousel(items: list[dict[str, Any]], total: int | None = None) -> dict[str, Any]:
    if not items:
        return text_message("✅ ไม่มีสินค้าใกล้หมดในขณะนี้ (นับเฉพาะสินค้าที่ตั้งจุดแจ้งเตือนสต็อกต่ำมากกว่า 0)")
    bubbles = []
    for a in items[:12]:
        unit = a.get("unit") or "ชิ้น"
        body: list[dict[str, Any]] = [
            _txt("⚠️ สินค้าใกล้หมด", weight="bold", size="sm", color=DANGER),
            _txt(_short_text(a.get("name") or "-", 60), weight="bold", size="md", margin="xs", wrap=True),
            _txt(f"SKU: {a.get('sku')}", size="xs", color=MUTED),
            {"type": "separator", "margin": "md"},
            _kv_row("พร้อมขายรวม", f"{_fmt_qty(a.get('total_available'))} {unit}", bold=True, color=DANGER),
            _kv_row("จุดแจ้งเตือน", f"{_fmt_qty(a.get('min_stock_level'))} {unit}"),
        ]
        for w in (a.get("warehouses") or [])[:6]:
            body.append({
                "type": "box", "layout": "horizontal", "margin": "xs",
                "contents": [
                    _txt(_short_text(w.get("name") or w.get("code"), 24), size="xs", color=MUTED, flex=5),
                    _txt(_fmt_qty(w.get("available_qty")), size="xs", flex=2, align="end"),
                ],
            })
        sku = str(a.get("sku") or "")
        bubbles.append({
            "type": "bubble", "size": "kilo",
            "body": {"type": "box", "layout": "vertical", "contents": body},
            "footer": {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
                {"type": "button", "style": "secondary", "height": "sm",
                 "action": {"type": "message", "label": "เช็กสต็อก", "text": sku[:300]}},
                {"type": "button", "style": "secondary", "height": "sm",
                 "action": {"type": "message", "label": "ประวัติ", "text": ("รายงาน " + sku)[:300]}},
            ]},
        })
    n = total if total is not None else len(items)
    contents: dict[str, Any] = {"type": "carousel", "contents": bubbles} if len(bubbles) > 1 else bubbles[0]
    return _flex(f"⚠️ สินค้าใกล้หมด {n} รายการ", contents)


def low_stock_push_message(alert: dict[str, Any]) -> dict[str, Any]:
    return text_message("🔔 " + low_stock_warning_text([alert]).split("\n", 1)[1] .replace("• ", "", 1)
                        + "\nพิมพ์  ของใกล้หมด  เพื่อดูรายการทั้งหมด")


# ------------------------------------------------------------------ UO-18: reservations, daily summary, spec share card
def _stock_triplet_rows(on_hand: int, reserved: int, unit: str) -> list[dict[str, Any]]:
    return [
        _kv_row("คงเหลือจริง", f"{_fmt_qty(on_hand)} {unit}"),
        _kv_row("ติดจอง", f"{_fmt_qty(reserved)} {unit}"),
        _kv_row("ขายได้จริง", f"{_fmt_qty(on_hand - reserved)} {unit}", bold=True,
                color=DANGER if on_hand - reserved <= 0 else BRAND),
    ]


def reservation_confirm_card(kind: str, product: dict[str, Any], wh: dict[str, Any], qty: int, ref_no: str,
                             project: str | None, on_hand: int, reserved: int, confirm_data: str,
                             cancel_data: str, reservation_id: int | None = None) -> dict[str, Any]:
    """kind: 'reserve' | 'release'."""
    unit = product.get("unit") or "ชิ้น"
    is_res = kind == "reserve"
    title = "📌 ยืนยันการจองสต็อกโครงการ" if is_res else "🔓 ยืนยันการปลดจองสต็อก"
    after_reserved = reserved + qty if is_res else reserved - qty
    body: list[dict[str, Any]] = [
        _txt(title, weight="bold", size="md", color=BLUE, wrap=True),
        _txt(_short(product.get("name")), size="md", margin="sm"),
        _txt(f"SKU: {product.get('sku', '-')}", size="sm", color=MUTED),
        {"type": "separator", "margin": "md"},
        _kv_row("คลัง", f"{wh.get('name') or wh.get('code')} ({wh.get('code')})"),
        _kv_row("จำนวน" + ("จอง" if is_res else "ปลดจอง"), f"{_fmt_qty(qty)} {unit}", bold=True, color=BLUE),
        _kv_row("เลขที่เอกสาร", ref_no or "-"),
    ]
    if reservation_id:
        body.append(_kv_row("รายการจอง", f"#{reservation_id}"))
    if project:
        body.append(_kv_row("โครงการ/ลูกค้า", _short(project, 120)))
    body.append({"type": "separator", "margin": "md"})
    body.append(_kv_row("คงเหลือจริง", f"{_fmt_qty(on_hand)} {unit}"))
    body.append(_kv_row("ติดจอง", f"{_fmt_qty(reserved)} → {_fmt_qty(after_reserved)} {unit}"))
    body.append(_kv_row("ขายได้จริง", f"{_fmt_qty(on_hand - reserved)} → {_fmt_qty(on_hand - after_reserved)} {unit}",
                        bold=True))
    body.append(_txt("กดยืนยันภายใน 10 นาที · ยังไม่มีการเปลี่ยนแปลงสต็อกจนกว่าจะกดยืนยัน", size="xs",
                     color=MUTED, margin="md", wrap=True))
    return _flex(f"{'ยืนยันจอง' if is_res else 'ยืนยันปลดจอง'} {product.get('sku', '')} {qty} {unit}", {
        "type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "contents": [
            _btn_pb("✅ ยืนยันจอง" if is_res else "✅ ยืนยันปลดจอง", confirm_data),
            _btn_pb("ยกเลิก", cancel_data, "secondary")]}})


def reservation_result_card(kind: str, result: dict[str, Any]) -> dict[str, Any]:
    unit = result.get("unit") or "ชิ้น"
    ok = bool(result.get("success"))
    is_res = kind == "reserve"
    if ok:
        title = ("🔁 รายการนี้บันทึกไปแล้ว" if result.get("already_done")
                 else ("✅ จองสต็อกเรียบร้อย" if is_res else "✅ ปลดจองสต็อกเรียบร้อย"))
    else:
        title = "❌ จองสต็อกไม่สำเร็จ" if is_res else "❌ ปลดจองไม่สำเร็จ"
    body = [_txt(title, weight="bold", size="md", color=BRAND if ok else DANGER, wrap=True)]
    if result.get("sku"):
        body.append(_txt(f"{_short(result.get('product_name') or '')} · SKU: {result.get('sku')}", size="sm",
                         margin="sm", wrap=True))
    if ok:
        body += [
            {"type": "separator", "margin": "md"},
            _kv_row("คลัง", f"{result.get('warehouse_name') or ''} ({result.get('warehouse_code')})"),
            _kv_row("จำนวน" + ("จอง" if is_res else "ปลดจอง"), f"{_fmt_qty(result.get('qty'))} {unit}", bold=True),
            _kv_row("เลขที่เอกสาร", str(result.get("ref_no") or "-")),
        ]
        if is_res and result.get("reservation_id"):
            body.append(_kv_row("รายการจอง", f"#{result['reservation_id']}"))
        if is_res and (result.get("project_name") or result.get("customer_name")):
            body.append(_kv_row("โครงการ/ลูกค้า", _short(" / ".join(
                x for x in (result.get("project_name"), result.get("customer_name")) if x), 120)))
        body.append({"type": "separator", "margin": "md"})
        body += _stock_triplet_rows(int(result.get("on_hand") or 0), int(result.get("reserved_qty") or 0), unit)
    if not ok or result.get("already_done"):
        body.append(_txt(str(result.get("message") or ""), size="sm", margin="md", wrap=True))
    return _flex(f"{title} {result.get('sku') or ''}", {
        "type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body}})


def reservations_list_card(items: list[dict[str, Any]], title_suffix: str = "",
                           release_buttons: dict[int, str] | None = None) -> dict[str, Any]:
    release_buttons = release_buttons or {}
    body: list[dict[str, Any]] = [
        _txt(f"📌 รายการจองสต็อกที่ยังมีผล{title_suffix}", weight="bold", size="md", color=BLUE, wrap=True),
        _txt(f"ทั้งหมด {len(items)} รายการ" + (" · แสดง 10 รายการล่าสุด" if len(items) > 10 else ""),
             size="xs", color=MUTED, margin="xs"),
    ]
    if not items:
        body.append(_txt("ไม่มีรายการจองที่ยังมีผล", size="sm", margin="md"))
    for it in items[:10]:
        unit = it.get("unit") or "ชิ้น"
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt(f"#{it['id']} · {it['sku']} · {_short_text(it.get('product_name'), 40)}", size="sm",
                         weight="bold", margin="md"))
        who = " / ".join(x for x in (it.get("project_name"), it.get("customer_name")) if x) or "-"
        body.append(_txt(
            f"{it.get('warehouse_name') or it.get('warehouse_code')} · จอง {_fmt_qty(it['qty'])} {unit} · "
            f"เอกสาร {it.get('ref_no') or '-'}", size="xs", margin="xs"))
        body.append(_txt(f"โครงการ/ลูกค้า: {_short_text(who, 60)} · โดย {it.get('full_name') or it.get('username') or '-'} · "
                         f"{_bangkok_time(it.get('created_at'))}", size="xs", color=MUTED, margin="xs"))
        data = release_buttons.get(int(it["id"]))
        if data:
            body.append({"type": "button", "style": "secondary", "height": "sm", "margin": "sm",
                         "action": {"type": "postback", "label": f"🔓 ปลดจอง #{it['id']}"[:20], "data": data,
                                    "displayText": f"ปลดจอง #{it['id']}"}})
    return _flex("รายการจองสต็อก", {"type": "bubble", "size": "mega",
                                   "body": {"type": "box", "layout": "vertical", "contents": body}})


_SUMMARY_TYPES = (("IN", "รับเข้า"), ("OUT", "ตัดสต็อก"), ("ADJUST", "ปรับยอด"), ("TRANSFER", "โอนย้าย"),
                  ("RESERVE", "จอง"), ("RELEASE", "ปลดจอง"))


def daily_summary_card(s: dict[str, Any], stock_url: str | None = None) -> dict[str, Any]:
    body: list[dict[str, Any]] = [
        _txt("📊 สรุปสต็อกประจำวัน", weight="bold", size="lg", color=BRAND),
        _txt(f"วันที่ {s.get('date_display') or s.get('date')} (เวลาไทย UTC+7)", size="xs", color=MUTED),
        {"type": "separator", "margin": "md"},
        _kv_row("จำนวน SKU", f"{_fmt_qty(s.get('total_skus'))} รายการ"),
        _kv_row("คงเหลือจริงรวม", f"{_fmt_qty(s.get('total_on_hand'))} หน่วย"),
        _kv_row("ติดจองรวม", f"{_fmt_qty(s.get('total_reserved'))} หน่วย"),
        _kv_row("ขายได้จริงรวม", f"{_fmt_qty(s.get('total_available'))} หน่วย", bold=True, color=BRAND),
        _kv_row("รายการจองที่ยังมีผล", f"{_fmt_qty(s.get('active_reservations'))} รายการ"),
        {"type": "separator", "margin": "md"},
        _txt("ความเคลื่อนไหววันนี้", weight="bold", size="sm", margin="md"),
    ]
    mv = s.get("movements") or {}
    for code, label in _SUMMARY_TYPES:
        m = mv.get(code) or {}
        body.append(_kv_row(f"{label} ({code})", f"{_fmt_qty(m.get('count'))} ครั้ง · {_fmt_qty(m.get('qty'))} หน่วย"))
    low = s.get("low_stock") or {}
    body.append({"type": "separator", "margin": "md"})
    body.append(_txt(f"⚠️ สินค้าใกล้หมด {_fmt_qty(low.get('count'))} รายการ", weight="bold", size="sm", margin="md",
                     color=DANGER if int(low.get("count") or 0) else DARK))
    for it in (low.get("items") or [])[:5]:
        body.append(_txt(f"• {it['sku']} {_short_text(it.get('name'), 30)}: ขายได้ {_fmt_qty(it.get('total_available'))} "
                         f"/ จุดเตือน {_fmt_qty(it.get('min_stock_level'))}", size="xs", margin="xs"))
    top = s.get("top_moved") or []
    if top:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("🏆 สินค้าเคลื่อนไหวมากสุดวันนี้", weight="bold", size="sm", margin="md"))
        for it in top[:5]:
            body.append(_txt(f"• {it['sku']} {_short_text(it.get('name'), 30)}: {_fmt_qty(it.get('qty'))} "
                             f"{it.get('unit') or ''} ({_fmt_qty(it.get('count'))} ครั้ง)", size="xs", margin="xs"))
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    if stock_url and stock_url.startswith("https://"):
        bubble["footer"] = {"type": "box", "layout": "vertical", "contents": [
            {"type": "button", "style": "link", "height": "sm",
             "action": {"type": "uri", "label": "📦 เปิดหน้าสต็อก", "uri": stock_url}}]}
    return _flex(f"สรุปสต็อกประจำวัน {s.get('date_display') or s.get('date')}", bubble)


def spec_share_card(product: dict[str, Any], total_available: int) -> dict[str, Any]:
    """Customer-safe B2B spec card: no warehouse breakdown, refs, notes or internal data."""
    unit = product.get("unit") or "ชิ้น"
    body: list[dict[str, Any]] = [
        _txt("📤 สเปกสินค้า", size="xs", color=MUTED),
        _txt(_short(product.get("name"), 120), weight="bold", size="lg", color=DARK, margin="xs"),
        _txt(f"รหัสสินค้า: {product.get('sku', '-')}", size="sm", color=MUTED),
        {"type": "separator", "margin": "md"},
    ]
    if product.get("brand"):
        body.append(_kv_row("แบรนด์", _short_text(product["brand"], 60)))
    if product.get("category_name"):
        body.append(_kv_row("หมวดหมู่", _short_text(product["category_name"], 60)))
    body.append(_kv_row("หน่วย", unit))
    body.append(_kv_row("ราคา", f"{_fmt_price(product.get('sale_price', 0))} บาท / {unit}", bold=True, color=BLUE))
    avail = int(total_available or 0)
    body.append(_kv_row("สินค้าพร้อมส่ง", f"{_fmt_qty(avail)} {unit}" if avail > 0 else "สอบถามเพิ่มเติม",
                        bold=True, color=BRAND if avail > 0 else DANGER))
    body.append(_txt("ราคาอาจเปลี่ยนแปลงได้ กรุณายืนยันราคากับฝ่ายขายอีกครั้ง", size="xxs", color=MUTED,
                     margin="md", wrap=True))
    bubble: dict[str, Any] = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body}}
    hero = _hero(product_image(product))
    if hero:
        bubble["hero"] = hero
    return _flex(f"สเปกสินค้า {product.get('name', '')} ({product.get('sku', '')})", bubble)


def spec_quote_text(product: dict[str, Any], total_available: int) -> str:
    unit = product.get("unit") or "ชิ้น"
    avail = int(total_available or 0)
    lines = ["📋 ใบเสนอราคาสินค้า (คัดลอกส่งลูกค้าได้)",
             f"สินค้า: {product.get('name', '-')}",
             f"รหัสสินค้า: {product.get('sku', '-')}"]
    if product.get("brand"):
        lines.append(f"แบรนด์: {product['brand']}")
    if product.get("category_name"):
        lines.append(f"หมวดหมู่: {product['category_name']}")
    lines.append(f"ราคา: {_fmt_price(product.get('sale_price', 0))} บาท / {unit}")
    lines.append(f"สินค้าพร้อมส่ง: {_fmt_qty(avail)} {unit}" if avail > 0 else "สินค้าพร้อมส่ง: สอบถามเพิ่มเติม")
    lines.append("สนใจสั่งจองหรือขอใบเสนอราคาสำหรับโครงการ แจ้งจำนวนได้เลยครับ")
    return "\n".join(lines)



# ------------------------------------------------------------------ UO-19: logistics cards
LOGI_STATUS_TH = {
    "pending_pack": "รอแพ็ก", "packing": "กำลังแพ็ก", "ready_to_ship": "พร้อมส่ง",
    "in_transit": "กำลังจัดส่ง", "delivered": "ส่งสำเร็จ", "issue": "ติดปัญหา/เลื่อนส่ง",
}
LOGI_STATUS_COLOR = {
    "pending_pack": "#6B7280", "packing": "#D97706", "ready_to_ship": "#2563EB",
    "in_transit": "#7C3AED", "delivered": "#059669", "issue": "#DC2626",
}
LOGI_NEXT_TH = {"packing": "▶️ เริ่มแพ็ก", "ready_to_ship": "✅ แพ็กเสร็จ พร้อมส่ง",
                "in_transit": "🚚 เริ่มจัดส่ง", "delivered": "📬 ส่งสำเร็จ"}


def _logi_badge(status: str) -> dict[str, Any]:
    return _txt(LOGI_STATUS_TH.get(status, status), size="sm", weight="bold", align="end",
                color=LOGI_STATUS_COLOR.get(status, DARK))


def _logi_lines(sh: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    who = " / ".join(x for x in (sh.get("project_name"), sh.get("customer_name")) if x)
    if sh.get("ref_no"):
        rows.append(_txt(f"เอกสาร: {sh['ref_no']}", size="xs", margin="xs"))
    if who:
        rows.append(_txt(f"โครงการ/ลูกค้า: {_short_text(who, 60)}", size="xs", margin="xs"))
    carrier = " · ".join(x for x in (sh.get("carrier_or_driver"), sh.get("tracking_no")) if x)
    if carrier:
        rows.append(_txt(f"ผู้ขนส่ง/ทะเบียน: {_short_text(carrier, 60)}", size="xs", margin="xs"))
    if sh.get("bill_amount") not in (None, ""):
        rows.append(_txt(f"💰 ยอดเงินรวมบิล: {_fmt_baht_short(sh.get('bill_amount'))} บาท", size="xs", weight="bold", color="#059669", margin="xs"))
    boxes = _logi_box_count(sh)
    box_line = f"📦 จำนวนกล่อง: {boxes} กล่อง"
    if boxes > 1:
        box_line += f" (กล่อง 1/{boxes} – {boxes}/{boxes})"
    rows.append(_txt(box_line, size="xs", margin="xs", weight="bold"))
    rec = sh.get("boxes_received")
    if rec not in (None, ""):
        try:
            mismatch = int(rec) != boxes
        except (TypeError, ValueError):
            mismatch = False
        rows.append(_txt(f"กล่องที่ได้รับ: {rec} กล่อง" + (" ⚠️ ไม่ตรงกับจำนวนกล่อง" if mismatch else " ✅ ตรงกัน"),
                         size="xs", color="#DC2626" if mismatch else "#059669", margin="xs", wrap=True))
    rows.append(_txt(
        f"📄 บิลจัดของ {len(sh.get('bill_photos') or [])} รูป · 📦 รูปแพ็ก {len(sh.get('packing_photos') or [])} รูป · "
        f"🚚 รูปส่งของ {len(sh.get('pod_photos') or [])} รูป",
        size="xs", color=MUTED, margin="xs", wrap=True))
    return rows


def _logi_box_count(sh: dict[str, Any]) -> int:
    try:
        return max(1, int(sh.get("box_count") or 1))
    except (TypeError, ValueError):
        return 1


def _logi_photo_url(p: Any) -> str:
    if isinstance(p, dict):
        return str(p.get("url") or "")
    return str(p or "")


def _logi_photo_sections(sh: dict[str, Any]) -> list[dict[str, Any]]:
    """Separate thumbnail rows: picking bill, packing, POD. URLs only, so the bubble stays small."""
    out: list[dict[str, Any]] = []
    sections = (
        ("📄 รูปบิลจัดของ", sh.get("bill_photos") or [], False),
        ("📦 รูปแพ็ก (Packing)", sh.get("packing_photos") or [], True),
        ("🚚 รูปส่งของ (POD)", sh.get("pod_photos") or [], False),
    )
    for title, photos, show_box in sections:
        out.append({"type": "separator", "margin": "md"})
        out.append(_txt(f"{title} · {len(photos)} รูป", size="xs", weight="bold", margin="md"))
        urls = []
        for ph in photos:
            u = _logi_photo_url(ph)
            if u.startswith("https://"):
                urls.append((u, ph.get("box_no") if isinstance(ph, dict) else None))
        if not urls:
            out.append(_txt("ยังไม่มีรูป", size="xxs", color=MUTED, margin="xs"))
            continue
        row: list[dict[str, Any]] = []
        for u, box_no in urls[:3]:
            img: dict[str, Any] = {"type": "image", "url": u, "size": "full", "aspectRatio": "1:1",
                                   "aspectMode": "cover",
                                   "action": {"type": "uri", "label": "ดูรูป", "uri": u}}
            if show_box and box_no:
                row.append({"type": "box", "layout": "vertical", "flex": 1, "contents": [
                    img, _txt(f"กล่อง {box_no}/{_logi_box_count(sh)}", size="xxs", color=MUTED, align="center")]})
            else:
                row.append(img)
        while len(row) < 3:
            row.append({"type": "box", "layout": "vertical", "flex": 1, "contents": [_txt(" ", size="xxs")]})
        out.append({"type": "box", "layout": "horizontal", "spacing": "sm", "margin": "sm", "contents": row})
        if len(urls) > 3:
            out.append(_txt(f"+ อีก {len(urls) - 3} รูป — กดลิงก์ติดตามเพื่อดูรูปทั้งหมด", size="xxs", color=MUTED, margin="xs"))
    return out


def _logi_footer(buttons: list[dict[str, Any]] | None, track_url: str | None) -> dict[str, Any] | None:
    contents: list[dict[str, Any]] = list(buttons or [])
    if track_url and track_url.startswith("https://"):
        contents.append({"type": "button", "style": "link", "height": "sm",
                         "action": {"type": "uri", "label": "🔗 ลิงก์ติดตามลูกค้า", "uri": track_url}})
    if not contents:
        return None
    return {"type": "box", "layout": "vertical", "spacing": "sm", "contents": contents[:6]}


def logistics_shipment_bubble(sh: dict[str, Any], buttons: list[dict[str, Any]] | None = None,
                              track_url: str | None = None, timeline: bool = False) -> dict[str, Any]:
    status = sh.get("status") or "pending_pack"
    body: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "contents": [
            _txt(f"🚚 {sh.get('shipment_id')}", weight="bold", size="md", color=BRAND, flex=3),
            _logi_badge(status),
        ]},
    ]
    body += _logi_lines(sh)
    if status == "issue":
        body.append(_txt("⚠️ ติดปัญหา/เลื่อนส่ง" + (f": {_short_text(sh.get('note'), 80)}" if sh.get("note") else ""),
                         size="xs", color="#DC2626", weight="bold", margin="sm", wrap=True))
    elif sh.get("note"):
        body.append(_txt(f"หมายเหตุ: {_short_text(sh.get('note'), 80)}", size="xs", color=MUTED, margin="xs"))
    if timeline:
        hist = [h for h in (sh.get("history") or []) if h.get("event") in ("create", "status")][-6:]
        if hist:
            body.append({"type": "separator", "margin": "md"})
            body.append(_txt("🕒 ประวัติสถานะ", size="xs", weight="bold", margin="md"))
            for h in hist:
                line = f"• {_bangkok_time(h.get('at'))} · {LOGI_STATUS_TH.get(h.get('status'), h.get('status'))}"
                if h.get("event") == "create":
                    line += " (สร้างรายการ)"
                body.append(_txt(line, size="xs", color=MUTED, margin="xs"))
    if timeline:
        body += _logi_photo_sections(sh)
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega" if timeline else "kilo",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    footer = _logi_footer(buttons, track_url)
    if footer:
        bubble["footer"] = footer
    return bubble


def logistics_shipment_card(sh: dict[str, Any], buttons: list[dict[str, Any]] | None = None,
                            track_url: str | None = None, headline: str | None = None) -> dict[str, Any]:
    bubble = logistics_shipment_bubble(sh, buttons, track_url, timeline=True)
    if headline:
        bubble["header"] = {"type": "box", "layout": "vertical", "contents": [
            _txt(headline, weight="bold", size="sm", color=BRAND, wrap=True)]}
    alt = f"จัดส่ง {sh.get('shipment_id')} · {LOGI_STATUS_TH.get(sh.get('status'), '')}"
    return _flex(alt, bubble)


def logistics_list_carousel(items: list[dict[str, Any]], counts: dict[str, int],
                            bubbles_extra: list[tuple[list[dict[str, Any]] | None, str | None]],
                            can_manage: bool) -> dict[str, Any]:
    bubbles = []
    for sh, (btns, url) in zip(items, bubbles_extra):
        bubbles.append(logistics_shipment_bubble(sh, btns, url))
    summary = " · ".join(f"{LOGI_STATUS_TH[k]} {counts.get(k, 0)}" for k in
                         ("pending_pack", "packing", "ready_to_ship", "in_transit", "issue"))
    alt = "รายการแพ็ก/จัดส่ง: " + summary
    if not bubbles:
        body = [_txt("🚚 รายการแพ็ก/จัดส่ง", weight="bold", size="md", color=BRAND),
                _txt("ยังไม่มีรายการจัดส่งที่กำลังดำเนินการ", size="sm", margin="md")]
        if can_manage:
            body.append(_txt("สร้างรายการใหม่: พิมพ์  สร้างส่ง <เลขเอกสาร> [ชื่อลูกค้า/โครงการ]", size="xs",
                             color=MUTED, margin="sm"))
        return _flex(alt, {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body},
                           "footer": {"type": "box", "layout": "vertical", "contents": [
                               {"type": "button", "style": "secondary", "height": "sm",
                                "action": {"type": "message", "label": "📊 สรุปจัดส่ง", "text": "สรุปจัดส่ง"}}
                           ]}})
    kpi_bubble = {"type": "bubble", "size": "kilo", "body": {"type": "box", "layout": "vertical", "contents": [
        _txt("📊 สรุป KPI การจัดส่ง", weight="bold", size="md", color=BRAND),
        _txt("ดูยอดบิลจัดส่ง ยอดเงินรวม จำนวนกล่อง และอัตราความครบถ้วนรูป", size="xs", color=MUTED, wrap=True, margin="sm"),
    ]}, "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": [
        {"type": "button", "style": "primary", "color": BRAND, "height": "sm", "action": {"type": "message", "label": "📊 สรุปจัดส่งสัปดาห์นี้", "text": "สรุปจัดส่ง"}},
        {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "📅 สรุปจัดส่งเดือนนี้", "text": "สรุปจัดส่ง เดือนนี้"}},
        {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "🗓️ สรุปจัดส่งปีนี้", "text": "สรุปจัดส่ง ปีนี้"}},
    ]}}
    return _flex(alt, {"type": "carousel", "contents": (bubbles[:9] + [kpi_bubble])})


def logistics_photo_added_card(sh: dict[str, Any], kind: str, url: str | None,
                               buttons: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    label = {"packing": "รูปแพ็ก", "pod": "รูปส่งของ (POD)", "bill": "รูปบิลจัดของ"}.get(kind, "รูป")
    bubble = logistics_shipment_bubble(sh, buttons, None)
    bubble["header"] = {"type": "box", "layout": "vertical", "contents": [
        _txt(f"📸 แนบ{label}ให้ {sh.get('shipment_id')} แล้ว", weight="bold", size="sm", color=BRAND, wrap=True)]}
    if url and str(url).startswith("https://"):
        bubble["hero"] = {"type": "image", "url": url, "size": "full", "aspectRatio": "4:3", "aspectMode": "cover"}
    return _flex(f"แนบ{label} {sh.get('shipment_id')} แล้ว", bubble)



# ------------------------------------------------------------------ UO-20: OCR review card, accounting summary, user guide
OCR_DOC_TYPE_TH = {
    "receipt": "ใบเสร็จรับเงิน", "bank_slip": "สลิปโอนเงิน", "tax_invoice": "ใบกำกับภาษี",
    "delivery_note": "ใบส่งของ", "po": "ใบสั่งซื้อ (PO)", "packing_slip": "ใบแพ็กสินค้า", "other": "เอกสารอื่น ๆ",
}
OCR_DIRECTION_TH = {"income": "รายรับ", "expense": "รายจ่าย", "unknown": "ยังไม่ระบุ"}
OCR_STATUS_TH = {
    "pending_review": "รอตรวจสอบ", "confirmed_accounting": "บันทึกบัญชีแล้ว", "confirmed_stock_in": "รับเข้าสต็อกแล้ว",
    "confirmed_stock_out": "ตัดสต็อกแล้ว", "confirmed_shipment": "สร้างงานจัดส่งแล้ว", "cancelled": "ยกเลิกแล้ว",
}
OCR_CONF_TH = {"high": "สูง", "medium": "ปานกลาง", "low": "ต่ำ"}
OCR_ACTION_TH = {"accounting": "บันทึกบัญชี", "stock_in": "รับเข้าสต็อก", "stock_out": "ตัดสต็อก", "shipment": "สร้างงานจัดส่ง"}


def _money(v: Any) -> str:
    if v is None or v == "":
        return "-"
    try:
        return f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v)


def _ocr_btn(label: str, data: str | None = None, text: str | None = None, uri: str | None = None,
             style: str = "secondary", color: str | None = None) -> dict[str, Any] | None:
    if data:
        action: dict[str, Any] = {"type": "postback", "label": label[:20], "data": data, "displayText": label[:20]}
    elif uri and str(uri).startswith("https://"):
        action = {"type": "uri", "label": label[:20], "uri": str(uri)}
    elif text:
        action = {"type": "message", "label": label[:20], "text": text}
    else:
        return None
    b: dict[str, Any] = {"type": "button", "style": style, "height": "sm", "action": action}
    if color:
        b["color"] = color
    return b


def ocr_review_card(scan: dict[str, Any], buttons: list[dict[str, Any]] | None = None,
                    headline: str | None = None) -> dict[str, Any]:
    ex = scan.get("extracted") or {}
    status = scan.get("status") or "pending_review"
    body: list[dict[str, Any]] = [
        _txt(headline or "🧾 ผลการอ่านเอกสาร (รอตรวจสอบ)", weight="bold", size="md", color=BRAND),
        _txt(f"รหัสสแกน {scan.get('scan_id')} · สถานะ: {OCR_STATUS_TH.get(status, status)}", size="xs", color=MUTED),
    ]
    rows = [
        ("ประเภท", OCR_DOC_TYPE_TH.get(ex.get("doc_type"), ex.get("doc_type") or "-")),
        ("เลขที่เอกสาร", ex.get("ref_no") or "-"),
        ("วันที่", ex.get("doc_date") or "-"),
        ("คู่ค้า/ผู้โอน", ex.get("party_name") or "-"),
    ]
    if ex.get("bank_name") or ex.get("bank_ref"):
        rows.append(("ธนาคาร", " · ".join(str(x) for x in (ex.get("bank_name"), ex.get("bank_ref")) if x)))
    rows += [
        ("รายรับ/รายจ่าย", OCR_DIRECTION_TH.get(ex.get("direction"), "-")),
        ("ยอดก่อนภาษี", _money(ex.get("subtotal"))),
        ("VAT", _money(ex.get("vat"))),
        ("ยอดรวม", _money(ex.get("total")) + " " + str(ex.get("currency") or "THB")),
    ]
    if scan.get("warehouse_code"):
        rows.append(("คลัง", scan.get("warehouse_code")))
    body.append({"type": "separator", "margin": "md"})
    for k, v in rows:
        body.append(_kv_row(k, _short_text(v, 80), bold=(k == "ยอดรวม")))
    items = [i for i in (ex.get("line_items") or []) if isinstance(i, dict)]
    if items:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt(f"📦 รายการสินค้า ({len(items)})", weight="bold", size="sm", margin="md"))
        for i in items[:6]:
            sku = i.get("matched_sku")
            mark = f"✅ {sku}" if sku and i.get("match_type") in ("sku", "barcode") else (
                f"≈ {sku}" if sku else "❓ ไม่พบ SKU")
            qty = i.get("qty")
            qty_s = "-" if qty is None else (str(int(qty)) if float(qty).is_integer() else str(qty))
            body.append(_txt(f"• {_short_text(i.get('description') or i.get('raw_code') or '-', 40)} x{qty_s} "
                             f"{i.get('unit') or ''} = {_money(i.get('amount'))}  [{mark}]", size="xs", margin="xs"))
        if len(items) > 6:
            body.append(_txt(f"… และอีก {len(items) - 6} รายการ (ดูทั้งหมดที่หน้าเว็บ /admin/ocr)", size="xs", color=MUTED))
    warns = [w for w in (ex.get("warnings") or []) if w]
    if scan.get("ai_error"):
        warns = [scan["ai_error"]] + [w for w in warns if w != scan["ai_error"]]
    if warns:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("⚠️ ข้อควรตรวจสอบ", weight="bold", size="sm", margin="md", color=DANGER))
        for w in warns[:5]:
            body.append(_txt("• " + _short_text(w, 160), size="xs", margin="xs", color=DANGER))
    confs = scan.get("confirmations") or {}
    if scan.get("expense_claim_id"):
        body.append(_txt(f"🧾 ส่งเบิกค่าใช้จ่ายส่วนตัวแล้ว: {scan.get('expense_claim_id')}", size="xs", color=BRAND, margin="sm", weight="bold"))
    if confs:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("บันทึกแล้ว: " + ", ".join(OCR_ACTION_TH.get(k, k) for k in confs), size="xs",
                         color=BRAND, margin="md", weight="bold"))
    if status == "pending_review" or (status != "cancelled" and not headline):
        body.append(_txt("ℹ️ ยังไม่มีการบันทึกบัญชี/สต็อก/จัดส่ง จนกว่าจะกดปุ่มยืนยัน "
                         f"(ความมั่นใจของ AI: {OCR_CONF_TH.get(ex.get('confidence'), '-')}) · แก้ไขข้อมูลได้ที่ /admin/ocr",
                         size="xxs", color=MUTED, margin="md"))
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    url = safe_https(scan.get("image_url"))
    if url:
        bubble["hero"] = {"type": "image", "url": url, "size": "full", "aspectRatio": "4:3", "aspectMode": "cover"}
    btns = [b for b in (buttons or []) if b]
    if btns:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": btns[:8]}
    return _flex(f"ผลอ่านเอกสาร {scan.get('scan_id')} ({OCR_STATUS_TH.get(status, status)})", bubble)


def ocr_warehouse_picker_card(scan_id: str, action_label: str, buttons: list[dict[str, Any]]) -> dict[str, Any]:
    body = [_txt(f"🏬 เลือกคลังสำหรับ{action_label}", weight="bold", size="md", color=BRAND),
            _txt(f"รหัสสแกน {scan_id} · ยังไม่มีการเปลี่ยนแปลงสต็อก", size="xs", color=MUTED)]
    bubble = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body},
              "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": buttons[:8]}}
    return _flex(f"เลือกคลังสำหรับ{action_label} {scan_id}", bubble)


def accounting_summary_card(today: dict[str, Any], month: dict[str, Any], recent: list[dict[str, Any]],
                            pending_count: int = 0, focus: str = "today",
                            web_url: str | None = None) -> dict[str, Any]:
    def block(title: str, s: dict[str, Any]) -> list[dict[str, Any]]:
        out = [_txt(title, weight="bold", size="sm", margin="md")]
        out.append(_kv_row("รายรับ", f"{_money(s.get('income'))} บาท ({s.get('income_count', 0)})", color=BRAND))
        out.append(_kv_row("รายจ่าย", f"{_money(s.get('expense'))} บาท ({s.get('expense_count', 0)})", color=DANGER))
        out.append(_kv_row("สุทธิ", f"{_money(s.get('net'))} บาท", bold=True))
        bt = s.get("by_doc_type") or {}
        if bt:
            out.append(_txt("ประเภทเอกสาร: " + ", ".join(f"{OCR_DOC_TYPE_TH.get(k, k)} {v}" for k, v in bt.items()),
                            size="xxs", color=MUTED, margin="xs"))
        return out

    body: list[dict[str, Any]] = [_txt("💰 สรุปบัญชี (รายรับ-รายจ่าย)", weight="bold", size="lg", color=BRAND),
                                  _txt("นับเฉพาะรายการที่กดยืนยันแล้ว · เวลาไทย (UTC+7)", size="xxs", color=MUTED)]
    blocks = [("📅 วันนี้", today), ("🗓️ เดือนนี้", month)]
    if focus == "month":
        blocks.reverse()
    for t, s in blocks:
        body.append({"type": "separator", "margin": "md"})
        body += block(t, s)
    if pending_count:
        body.append(_txt(f"🕒 มีเอกสารรอตรวจสอบ {pending_count} รายการ (พิมพ์  รายการสแกน)", size="xs", margin="md"))
    if recent:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("รายการล่าสุด", weight="bold", size="sm", margin="md"))
        for e in recent[:5]:
            sign = "+" if e.get("direction") == "income" else "-"
            body.append(_txt(f"• {e.get('doc_date') or ''} {OCR_DIRECTION_TH.get(e.get('direction'), '')} "
                             f"{sign}{_money(e.get('total'))} · {_short_text(e.get('party_name') or '-', 24)} · "
                             f"{e.get('ref_no') or '-'}", size="xs", margin="xs"))
    footer = [b for b in [
        _ocr_btn("🧾 สแกนเอกสาร", text="สแกนเอกสาร", style="primary", color=BRAND),
        _ocr_btn("📋 รายการสแกน", text="รายการสแกน"),
        _ocr_btn("🌐 เปิดหน้าเอกสาร/บัญชี", uri=web_url),
    ] if b]
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega",
                              "body": {"type": "box", "layout": "vertical", "contents": body},
                              "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}}
    return _flex("สรุปบัญชี รายรับ-รายจ่าย", bubble)


def ocr_scan_list_card(scans: list[dict[str, Any]], web_url: str | None = None) -> dict[str, Any]:
    body: list[dict[str, Any]] = [_txt("🧾 รายการสแกนเอกสารล่าสุด", weight="bold", size="md", color=BRAND)]
    if not scans:
        body.append(_txt("ยังไม่มีรายการสแกน พิมพ์  สแกนเอกสาร  เพื่อเริ่ม", size="sm", margin="md"))
    for s in scans[:8]:
        ex = s.get("extracted") or {}
        st = s.get("status") or "pending_review"
        body.append(_txt(f"• {s.get('scan_id')} · {OCR_DOC_TYPE_TH.get(ex.get('doc_type'), '-')} · "
                         f"{ex.get('ref_no') or '-'} · {_money(ex.get('total'))} · {OCR_STATUS_TH.get(st, st)}",
                         size="xs", margin="sm"))
    footer = [b for b in [_ocr_btn("🧾 สแกนเอกสาร", text="สแกนเอกสาร", style="primary", color=BRAND),
                          _ocr_btn("💰 สรุปบัญชี", text="สรุปบัญชี"),
                          _ocr_btn("🌐 เปิดหน้าเอกสาร/บัญชี", uri=web_url)] if b]
    bubble = {"type": "bubble", "size": "mega", "body": {"type": "box", "layout": "vertical", "contents": body},
              "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}}
    return _flex("รายการสแกนเอกสาร", bubble)


GUIDE_SECTIONS: list[dict[str, Any]] = [
    {"title": "📦 เช็กสต็อก / รับเข้า / ตัดออก", "lines": [
        (("stock.view",), "🔎 เช็กสต็อก: พิมพ์รหัส SKU, บาร์โค้ด หรือชื่อสินค้า"),
        (("stock.receive",), "📥 รับเข้าสต็อก: รับเข้า <SKU> <คลัง> <จำนวน> <เลขที่เอกสาร>"),
        (("stock.deduct",), "➖ ตัดสต็อก: ตัด <SKU> <คลัง> <จำนวน> <เลขที่เอกสาร>"),
        (("stock.transfer",), "🔄 โอนย้ายคลัง: โอน <SKU> จาก <คลังต้นทาง> ไป <คลังปลายทาง> <จำนวน> <เลขที่เอกสาร>"),
        (("stock.adjust",), "🧮 ปรับยอดคงเหลือ: ปรับยอด <SKU> <คลัง> <ยอดใหม่> <เลขที่เอกสาร>"),
        (("stock.low",), "⚠️ ดูสินค้าใกล้หมด: พิมพ์  ของใกล้หมด"),
        (("reports.movement",), "📋 ดูประวัติเข้า-ออก: พิมพ์  รายงาน  หรือ  รายงาน <SKU>"),
        (("stock.summary",), "📊 สรุปสต็อกประจำวัน: พิมพ์  สรุปวันนี้"),
        (("stock.receive", "stock.deduct", "stock.adjust"), "💡 ทุกการรับเข้า/ตัด/ปรับยอด จะมีการ์ดให้กดยืนยันก่อนบันทึก"),
    ], "buttons": [
        (("stock.low",), "⚠️ ดูสินค้าใกล้หมด", "ของใกล้หมด"),
        (("reports.movement",), "📋 ดูประวัติเข้า-ออก", "รายงาน"),
    ]},
    {"title": "🏷️ สินค้า / รูปภาพ / จองสต็อก", "lines": [
        (("products.edit",), "🆕 สร้างสินค้าใหม่: สร้างสินค้า <SKU> <ชื่อสินค้า>"),
        (("products.edit",), "✏️ แก้ไขสินค้า: แก้สินค้า <SKU>"),
        (("products.edit",), "🖼️ เพิ่มรูปสินค้า: เพิ่มรูป <SKU> แล้วส่งรูปตามมา (พิมพ์  เสร็จ  เมื่อครบ)"),
        (("products.edit",), "🗑️ ลบรูปสินค้า: ลบรูป <SKU>  (มีการถามยืนยันก่อนลบ)"),
        (("products.delete",), "🗑️ ลบสินค้า / ปลดรหัส SKU: ลบสินค้า <SKU>"),
        (("stock.view",), "📷 สแกนบาร์โค้ด/QR: กดปุ่มสแกนบาร์โค้ดจากหน้า เมนู"),
        (("stock.reserve",), "📌 จองสต็อกโครงการ: จอง <SKU> <จำนวน> <คลัง> <PO/QT> [ชื่อโครงการ]"),
        (("stock.reserve",), "🔓 ปลดจองสต็อก: ปลดจอง <SKU> <จำนวน> <คลัง> <PO/QT>"),
        (("stock.reservations",), "📌 ดูรายการจอง: พิมพ์  รายการจอง"),
        (("products.spec",), "📤 แชร์สเปกให้ลูกค้า: สเปก <SKU>  หรือ  แชร์ <SKU>"),
        (("reports.category",), "🗂️ ดูสินค้าตามหมวด: พิมพ์  รายงานสินค้าตามหมวด  ·  รายงานสินค้า <ชื่อหมวด>"),
    ], "buttons": [
        (("stock.reservations",), "📌 ดูรายการจองสต็อก", "รายการจอง"),
        (("reports.category",), "🗂️ ดูสินค้าตามหมวดหมู่", "รายงานสินค้าตามหมวด"),
    ]},
    {"title": "🚚 แพ็กและติดตามจัดส่ง", "lines": [
        (("logistics.view", "logistics.manage"), "🚚 ดูรายการแพ็ก/จัดส่ง: พิมพ์  แพ็ก  หรือ  รายการส่ง"),
        (("logistics.view", "logistics.manage"), "📍 ดูสถานะจัดส่ง: สถานะส่ง <เลขเอกสาร หรือ SHP-...>"),
        (("logistics.manage",), "➕ สร้างงานจัดส่ง: สร้างส่ง <เลขเอกสาร> [ชื่อลูกค้า/โครงการ]"),
        (("logistics.manage",), "📸 แนบรูปแพ็ก: แนบรูปแพ็ก <เลขเอกสาร> แล้วส่งรูป"),
        (("logistics.manage",), "📬 แนบรูปส่งของ: แนบรูปส่ง <เลขเอกสาร> แล้วส่งรูป"),
        (("logistics.view", "logistics.manage"), "🌐 หน้าเว็บจัดการจัดส่ง: /admin/logistics"),
    ], "buttons": [
        (("logistics.view", "logistics.manage"), "🚚 ดูรายการแพ็ก / จัดส่ง", "แพ็ก"),
    ]},
    {"title": "↩️ รับคืน / นับสต็อก / ใบสั่งซื้อ", "lines": [
        (("rma.view", "rma.create", "rma.manage"), "↩️ ดูเคสรับคืน: พิมพ์  รับคืน  หรือ  ของชำรุด"),
        (("rma.create",), "➕ เปิดเคสรับคืน: สร้างคืน <เอกสาร> <SKU> <จำนวน> [เหตุผล]"),
        (("rma.create",), "📸 แนบรูปสินค้าคืน: แนบรูปคืน <RMA-...> แล้วส่งรูป"),
        (("rma.manage",), "🏭 คลังพักรับคืน: พิมพ์  คลังพักสินค้า  เพื่อตรวจและจัดการของคืน"),
        (("stocktake.view", "stocktake.count"), "🧮 ดูรอบนับสต็อก: พิมพ์  นับสต็อก"),
        (("stocktake.count",), "🔢 บันทึกยอดนับ: เปิดนับ <WH-01> · นับ <ST-...> <SKU> <จำนวน> · ส่งอนุมัติ <ST-...>"),
        (("po.view", "po.receive", "po.manage"), "🛒 ดูใบสั่งซื้อ / ของกำลังเข้า: พิมพ์  ของกำลังเข้า  หรือ  po"),
        (("po.manage",), "➕ สร้างใบสั่งซื้อใหม่: พิมพ์  สร้าง PO  (หรือ /admin/po)"),
        (("po.receive",), "📥 รับสินค้าตาม PO: รับpo <PO-...> [SKU] [จำนวน]"),
    ], "buttons": [
        (("rma.view", "rma.create", "rma.manage"), "↩️ ดูเคสรับคืน / ของชำรุด", "รับคืน"),
        (("po.view", "po.receive", "po.manage"), "🛒 ดูใบสั่งซื้อ / ของกำลังเข้า", "ของกำลังเข้า"),
    ]},
    {"title": "🧾 สแกนเอกสาร / บัญชี / เบิกค่าใช้จ่าย", "lines": [
        (("ocr.manage",), "🧾 สแกนใบเสร็จ/สลิป/PO: พิมพ์  สแกนเอกสาร  แล้วส่งรูป"),
        (("ocr.manage",), "📊 สรุปบัญชี: พิมพ์  สรุปบัญชี  · บันทึกตรง: บันทึกรายรับ / บันทึกรายจ่าย <ยอด> <รายละเอียด>"),
        (("ocr.manage",), "🌐 หน้าเว็บเอกสาร/บัญชี: /admin/ocr"),
        (("expenses.use",), "💳 เบิกค่าใช้จ่ายส่วนตัว: พิมพ์  เมนูพิเศษ  หรือ  เบิกค่าใช้จ่าย  แล้วส่งรูปใบเสร็จ"),
        (("expenses.use",), "📊 ดูยอดเบิกของฉัน: สรุปเบิกวันนี้ · สรุปเบิกเดือนนี้ · รายการเบิก"),
    ], "buttons": [
        (("ocr.manage",), "🧾 สแกนใบเสร็จ / บันทึกบัญชี", "สแกนเอกสาร"),
        (("expenses.use",), "💳 เบิกค่าใช้จ่ายส่วนตัว", "เมนูพิเศษ"),
    ]},
    {"title": "💼 ลูกค้าโครงการ / ลูกหนี้ & นำเข้าข้อมูล", "lines": [
        (("ar.view", "ar.manage"), "💰 ดูลูกหนี้ค้างชำระ: พิมพ์  บิลค้างชำระ  หรือ  รายงานลูกหนี้คงเหลือ"),
        (("ar.manage",), "🧾 จัดการลูกค้า/บิล: สร้างลูกค้า <ชื่อ> · สร้างใบแจ้งหนี้ · รับชำระ <รหัสบิล> <ยอด>"),
        (("products.import",), "📥 นำเข้าสินค้า CSV/Excel: /admin/products → นำเข้า CSV/Excel"),
        (("admin.audit",), "💾 ประวัติใช้งาน & สำรองข้อมูล: /admin/audit"),
    ], "buttons": [
        (("ar.view", "ar.manage"), "💰 ดูรายงานลูกหนี้", "รายงานลูกหนี้คงเหลือ"),
    ]},
    {"title": "📄 ใบเสนอราคา / พร้อมเพย์ / ลงเวลา", "lines": [
        (("quote.use",), "📄 ใบเสนอราคา: พิมพ์  ใบเสนอราคา  · สร้างใหม่: พิมพ์  สร้างใบเสนอราคา"),
        (("promptpay.use",), "📱 สร้าง QR รับเงินพร้อมเพย์: กดปุ่มใน เมนู หรือพิมพ์  พร้อมเพย์ <ยอด> [หมายเหตุ]"),
        (("attendance.checkin",), "🕘 ลงเวลา / เช็คอิน GPS: พิมพ์  ลงเวลา / เช็คอิน / เช็คเอาท์ / ประวัติลงเวลา"),
        (("attendance.view_all",), "📍 รายงานลงเวลาพนักงาน: พิมพ์  รายงานลงเวลา  (หรือ /admin/attendance)"),
        (("trips.own",), "🗓️ แผนเดินทาง / ปฏิทินเซลล์: พิมพ์  แผนเดินทาง / แผนวันนี้ / แผนพรุ่งนี้"),
        (("promo.view",), "🔥 สินค้าโปรโมชั่น: พิมพ์  โปรโมชั่น"),
        (("products.categories",), "🗂️ แก้ไข/ลบหมวดหมู่สินค้า: พิมพ์  จัดการหมวดหมู่  หรือเปิด /admin/products"),
        (("admin.sales_push",), "🔔 ตั้งค่าแจ้งเตือนกระตุ้นยอดขาย: พิมพ์  ตั้งค่าแจ้งเตือนยอดขาย  (หรือ /admin/sales-push)"),
        (("admin.approvals",), "✅ ศูนย์อนุมัติ (อนุมัติรายการรออนุมัติ): พิมพ์  รออนุมัติ"),
        (("admin.logo",), "🖼️ เปลี่ยนโลโก้ใบเสนอราคา: พิมพ์  เปลี่ยนโลโก้  แล้วส่งรูป"),
        (("admin.promptpay",), "⚙️ ตั้งบัญชีพร้อมเพย์: พิมพ์  ตั้งพร้อมเพย์ <เบอร์/เลข13หลัก> | <ชื่อบัญชี>"),
        (("admin.permissions",), "🔐 ตั้งค่ากลุ่มและสิทธิ์: พิมพ์  ตั้งสิทธิ์  หรือเปิด /admin/users"),
    ], "buttons": [
        (("quote.use",), "📄 ดู/สร้างใบเสนอราคา", "ใบเสนอราคา"),
        (("attendance.checkin",), "🕘 ลงเวลา / เช็คอิน", "ลงเวลา"),
    ]},
]


def guide_carousel(
    web_guide_url: str | None = None,
    role_label: str | None = None,
    allowed_features: set[str] | None = None,
) -> dict[str, Any]:
    def _ok(feats: tuple[str, ...] | None) -> bool:
        if allowed_features is None or not feats:
            return True
        return any(f in allowed_features for f in feats)

    bubbles = []
    for sec in GUIDE_SECTIONS:
        vis_lines = [line for feats, line in sec["lines"] if _ok(feats)]
        if not vis_lines:
            continue
        sub = f"📖 คู่มือวิธีใช้งาน · {role_label}" if role_label else "📖 คู่มือวิธีใช้งาน"
        body = [_txt(sub, size="xs", color=MUTED),
                _txt(sec["title"], weight="bold", size="md", color=BRAND, margin="xs"),
                {"type": "separator", "margin": "md"}]
        body += [_txt(line, size="xs", margin="sm") for line in vis_lines]
        footer = []
        for feats, label, text in sec.get("buttons") or []:
            if text and _ok(feats):
                b = _ocr_btn(label, text=text)
                if b:
                    footer.append(b)
        g = _ocr_btn("📖 คู่มือฉบับเต็มบนเว็บ", uri=web_guide_url, style="primary", color=BRAND)
        if g:
            footer.append(g)
        footer.append(_ocr_btn("☰ กลับหน้าเมนู", text="เมนู"))
        bubbles.append({"type": "bubble", "size": "kilo",
                        "body": {"type": "box", "layout": "vertical", "contents": body},
                        "footer": {"type": "box", "layout": "vertical", "spacing": "sm",
                                   "contents": [f for f in footer if f]}})
    if not bubbles:
        body = [
            _txt("📖 คู่มือวิธีใช้งาน", size="xs", color=MUTED),
            _txt("ℹ️ คำสั่งพื้นฐาน", weight="bold", size="md", color=BRAND, margin="xs"),
            {"type": "separator", "margin": "md"},
            _txt("☰ ดูเมนูของคุณ: พิมพ์  เมนู", size="xs", margin="sm"),
            _txt("🔑 ดูสิทธิ์ของบัญชีฉัน: พิมพ์  สิทธิ์ของฉัน", size="xs", margin="sm"),
            _txt("🔓 ออกจากระบบ: พิมพ์  ออกจากระบบ", size="xs", margin="sm"),
        ]
        bubbles.append({"type": "bubble", "size": "kilo",
                        "body": {"type": "box", "layout": "vertical", "contents": body},
                        "footer": {"type": "box", "layout": "vertical", "spacing": "sm",
                                   "contents": [_ocr_btn("☰ กลับหน้าเมนู", text="เมนู"),
                                                _ocr_btn("🔑 ดูสิทธิ์ของบัญชีฉัน", text="สิทธิ์ของฉัน")]}})
    return _flex("📖 คู่มือวิธีใช้ระบบสต็อก (เลื่อนดูทีละหัวข้อ)", {"type": "carousel", "contents": bubbles})


# ------------------------------------------------------------------ UO-21: RMA / stock take cards
RMA_STATUS_TH = {"open": "รอตรวจสอบ", "inspecting": "กำลังตรวจ", "resolved": "ปิดเคส", "cancelled": "ยกเลิก"}
RMA_STATUS_COLOR = {"open": "#D97706", "inspecting": "#2563EB", "resolved": "#059669", "cancelled": "#6B7280"}
RMA_RESOLUTION_TH = {"restock": "คืนเข้าสต็อกขายได้", "damaged_claim": "พักรอเคลม",
                     "supplier_return": "ส่งคืนซัพพลายเออร์", "scrap": "ตัดชำรุด/จำหน่ายออก"}
RMA_REASON_TH = {"damaged_transit": "เสียหายระหว่างขนส่ง", "defective": "สินค้าชำรุด/บกพร่อง",
                 "wrong_size": "ผิดขนาด", "wrong_item": "ผิดรุ่น/ผิดรายการ", "project_surplus": "เหลือจากโครงการ",
                 "other": "อื่น ๆ"}
ST_STATUS_TH = {"draft": "กำลังนับ", "submitted": "รออนุมัติ", "approved": "อนุมัติและปรับยอดแล้ว",
                "cancelled": "ยกเลิก"}
ST_STATUS_COLOR = {"draft": "#D97706", "submitted": "#2563EB", "approved": "#059669", "cancelled": "#6B7280"}


def variance_text(v: Any) -> str:
    if v is None:
        return "ยังไม่นับ"
    v = int(v)
    if v == 0:
        return "ตรง 0"
    return f"ขาด {abs(v)}" if v < 0 else f"เกิน {v}"


def rma_bubble(r: dict[str, Any], buttons: list[dict[str, Any]] | None = None,
               headline: str | None = None) -> dict[str, Any]:
    st = r.get("status") or "open"
    unit = r.get("unit") or "ชิ้น"
    body: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "contents": [
            _txt(f"↩️ {r.get('rma_id')}", weight="bold", size="md", color=BRAND, flex=3),
            _txt(RMA_STATUS_TH.get(st, st), size="sm", weight="bold", align="end",
                 color=RMA_STATUS_COLOR.get(st, DARK)),
        ]},
        _txt(f"{r.get('sku')} · {_short_text(r.get('product_name'), 40)}", size="sm", weight="bold", margin="sm"),
        _txt(f"จำนวน: {r.get('qty')} {unit} · ปลายทาง {r.get('warehouse_code') or '-'}", size="sm", margin="xs"),
        _txt(
            f"คลังพัก: {r.get('quarantine_warehouse_code') or 'WH-RTN'} (รอตรวจ {r.get('quarantine_qty', r.get('qty', 0))} {unit})"
            if st in ("open", "inspecting")
            else f"คลังพัก: {r.get('quarantine_warehouse_code') or 'WH-RTN'} · จัดการแล้ว {r.get('disposed_qty', r.get('qty', 0))} {unit}",
            size="xs", color="#B45309" if st in ("open", "inspecting") else MUTED, margin="xs",
        ),
        _txt(f"เอกสาร: {r.get('ref_no') or '-'}", size="sm", margin="xs"),
        _txt(f"เหตุผล: {RMA_REASON_TH.get(r.get('reason'), r.get('reason') or '-')}", size="sm", margin="xs"),
    ]
    if r.get("party_name"):
        body.append(_txt(f"ลูกค้า/โครงการ: {_short_text(r.get('party_name'), 40)}", size="sm", margin="xs"))
    if r.get("note"):
        body.append(_txt(f"หมายเหตุ: {_short_text(r.get('note'), 60)}", size="xs", color=MUTED, margin="xs"))
    if st == "resolved":
        res = r.get("resolution")
        body.append(_txt("ผล: " + RMA_RESOLUTION_TH.get(res, res or "-"), size="sm", weight="bold", margin="sm",
                         color="#059669" if res == "restock" else DARK))
    n_ph = len(r.get("photos") or [])
    body.append(_txt(f"📷 รูปหลักฐาน {n_ph} รูป · อัปเดต {_bangkok_time(r.get('updated_at'))}", size="xs",
                     color=MUTED, margin="sm"))
    if st in ("open", "inspecting"):
        body.append(_txt("สินค้าอยู่ในคลังพัก (WH-RTN) แยกจากสต็อกขายได้ จนกว่าจะอนุมัติโอนไปสต๊อกขาย",
                         size="xxs", color=MUTED, margin="xs"))
    bubble: dict[str, Any] = {"type": "bubble", "size": "kilo",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    if headline:
        bubble["header"] = {"type": "box", "layout": "vertical", "contents": [
            _txt(headline, size="sm", weight="bold", wrap=True)]}
    if buttons:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": list(buttons)[:6]}
    return bubble


def rma_card(r: dict[str, Any], buttons: list[dict[str, Any]] | None = None,
             headline: str | None = None) -> dict[str, Any]:
    return _flex(f"เคสรับคืน {r.get('rma_id')} · {RMA_STATUS_TH.get(r.get('status'), '')}",
                 rma_bubble(r, buttons, headline))


def rma_quarantine_carousel(data: dict[str, Any], buttons_by_id: dict[str, list[dict[str, Any]]] | None = None,
                            summary_buttons: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Summary + pending inspection cards for WH-RTN (คลังพักสินค้า)."""
    buttons_by_id = buttons_by_id or {}
    wh = data.get("warehouse") or {}
    wh_code = wh.get("code") or "WH-RTN"
    wh_name = wh.get("name") or "คลังพักสินค้า (รอตรวจสอบ)"
    inv_items = list(data.get("items") or [])
    pending = list(data.get("pending_cases") or [])
    head: list[dict[str, Any]] = [
        _txt(f"📦 {wh_name}", weight="bold", size="md", color="#B45309"),
        _txt(f"รหัสคลัง: {wh_code} (แยกจากสต็อกขายได้)", size="xs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "sm"},
        _txt(f"คงค้างในคลังพัก: {data.get('total_skus', 0)} SKU · {data.get('total_qty', 0)} ชิ้น",
             size="sm", weight="bold", margin="sm"),
        _txt(f"เคสรอตรวจ/จัดการ: {data.get('pending_count', 0)} เคส · พักรอเคลม: {data.get('claim_count', 0)} เคส",
             size="xs", color=MUTED, margin="xs"),
    ]
    if inv_items:
        head.append({"type": "separator", "margin": "sm"})
        for it in inv_items[:6]:
            head.append(_txt(
                f"• {it.get('sku')} · {_short_text(it.get('product_name'), 26)} ({it.get('on_hand_qty')} {it.get('unit') or 'ชิ้น'})",
                size="xs", margin="xs",
            ))
        if len(inv_items) > 6:
            head.append(_txt(f"… และอีก {len(inv_items) - 6} รายการ", size="xxs", color=MUTED, margin="xs"))
    else:
        head.append(_txt("ไม่มีสินค้าค้างในคลังพักขณะนี้", size="sm", color=MUTED, margin="md"))
    sum_bubble: dict[str, Any] = {"type": "bubble", "size": "kilo",
                                  "body": {"type": "box", "layout": "vertical", "contents": head}}
    if summary_buttons:
        sum_bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm",
                                "contents": list(summary_buttons)[:4]}
    bubbles = [sum_bubble]
    for r in pending[:8]:
        bubbles.append(rma_bubble(r, buttons_by_id.get(str(r.get("rma_id")))))
    return _flex(f"คลังพักสินค้า ({wh_code}): คงค้าง {data.get('total_qty', 0)} ชิ้น",
                 {"type": "carousel", "contents": bubbles})


def rma_list_carousel(items: list[dict[str, Any]], summary: dict[str, int], counts: dict[str, int],
                      buttons_by_id: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    buttons_by_id = buttons_by_id or {}
    head = [_txt("↩️ รับคืน / ของชำรุด", weight="bold", size="md", color=BRAND),
            _txt(f"เคสค้าง {summary.get('open_cases', 0)} · ชำรุด/รอเคลม {summary.get('claim_qty', 0)} ชิ้น",
                 size="sm", margin="sm"),
            _txt(f"คืนเข้าสต็อกแล้ว {summary.get('restocked_qty', 0)} · ส่งคืนซัพฯ/ตัดทิ้ง "
                 f"{summary.get('returned_scrap_qty', 0)} ชิ้น", size="sm", margin="xs"),
            {"type": "separator", "margin": "md"},
            _txt("สร้างเคส: สร้างคืน <เอกสาร> <SKU> <จำนวน> [เหตุผล]", size="xs", color=MUTED, margin="md"),
            _txt("แนบรูป: แนบรูปคืน <RMA-...>", size="xs", color=MUTED, margin="xs")]
    if not items:
        head.append(_txt("ยังไม่มีเคสรับคืน", size="sm", margin="md"))
    bubbles = [{"type": "bubble", "size": "kilo", "body": {"type": "box", "layout": "vertical", "contents": head}}]
    for r in items[:9]:
        bubbles.append(rma_bubble(r, buttons_by_id.get(str(r.get("rma_id")))))
    return _flex(f"รับคืน/ของชำรุด: เคสค้าง {summary.get('open_cases', 0)}",
                 {"type": "carousel", "contents": bubbles})


def stocktake_bubble(st: dict[str, Any], buttons: list[dict[str, Any]] | None = None,
                     headline: str | None = None, max_items: int = 8) -> dict[str, Any]:
    status = st.get("status") or "draft"
    items = st.get("items") or []
    counted = [i for i in items if i.get("counted_qty") is not None]
    var_items = [i for i in counted if int(i.get("variance") or 0) != 0]
    body: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "contents": [
            _txt(f"📋 {st.get('count_id')}", weight="bold", size="md", color=BRAND, flex=3),
            _txt(ST_STATUS_TH.get(status, status), size="xs", weight="bold", align="end",
                 color=ST_STATUS_COLOR.get(status, DARK), flex=3),
        ]},
        _txt(f"คลัง {st.get('warehouse_code')} · {st.get('warehouse_name') or ''}", size="sm", margin="sm"),
    ]
    if st.get("title"):
        body.append(_txt(_short_text(st.get("title"), 60), size="xs", color=MUTED, margin="xs"))
    body.append(_txt(f"นับแล้ว {len(counted)}/{len(items)} รายการ · มีผลต่าง {len(var_items)} รายการ",
                     size="sm", margin="xs"))
    if items:
        body.append({"type": "separator", "margin": "md"})
    for i in items[:max_items]:
        v = i.get("variance")
        color = MUTED if v is None else ("#059669" if int(v) == 0 else ("#DC2626" if int(v) < 0 else "#D97706"))
        cq = i.get("counted_qty")
        body.append({"type": "box", "layout": "horizontal", "margin": "xs", "contents": [
            _txt(f"{i.get('sku')}  ระบบ {i.get('system_on_hand')} / นับ {cq if cq is not None else '-'}",
                 size="xs", flex=4),
            _txt(variance_text(v), size="xs", align="end", color=color, weight="bold", flex=2),
        ]})
    if len(items) > max_items:
        body.append(_txt(f"… และอีก {len(items) - max_items} รายการ (ดูทั้งหมดบนเว็บ)", size="xxs", color=MUTED,
                         margin="xs"))
    body.append(_txt("การนับไม่ปรับสต็อก — ปรับยอดเมื่อผู้ดูแลระบบอนุมัติเท่านั้น", size="xxs", color=MUTED,
                     margin="md"))
    bubble: dict[str, Any] = {"type": "bubble", "size": "kilo",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    if headline:
        bubble["header"] = {"type": "box", "layout": "vertical", "contents": [
            _txt(headline, size="sm", weight="bold", wrap=True)]}
    if buttons:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": list(buttons)[:4]}
    return bubble


def stocktake_card(st: dict[str, Any], buttons: list[dict[str, Any]] | None = None,
                   headline: str | None = None) -> dict[str, Any]:
    return _flex(f"นับสต็อก {st.get('count_id')} · {ST_STATUS_TH.get(st.get('status'), '')}",
                 stocktake_bubble(st, buttons, headline))


# ------------------------------------------------------------------ UO-22: purchase order cards
PO_STATUS_TH = {"draft": "ร่าง", "ordered": "สั่งซื้อแล้ว", "partial_received": "รับบางส่วน",
                "received": "รับครบแล้ว", "cancelled": "ยกเลิก"}
PO_STATUS_COLOR = {"draft": "#6B7280", "ordered": "#2563EB", "partial_received": "#D97706",
                   "received": "#059669", "cancelled": "#DC2626"}


def _po_date(v: Any) -> str:
    s = str(v or "")
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    return s or "-"


def po_bubble(po: dict[str, Any], show_cost: bool = False, show_supplier: bool = True,
              buttons: list[dict[str, Any]] | None = None, headline: str | None = None,
              confirm_lines: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    status = po.get("status") or "draft"
    body: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "contents": [
            _txt(f"🛒 {po.get('po_id')}", weight="bold", size="md", color=BRAND, flex=3),
            _txt(PO_STATUS_TH.get(status, status), size="xs", weight="bold", align="end",
                 color=PO_STATUS_COLOR.get(status, DARK), flex=3),
        ]},
    ]
    meta = f"คลัง {po.get('warehouse_code') or '-'}"
    if show_supplier and po.get("supplier_name"):
        meta = f"ซัพพลายเออร์ {_short_text(po.get('supplier_name'), 30)} · " + meta
    body.append(_txt(meta, size="sm", margin="sm"))
    body.append(_txt(f"📅 คาดว่าจะได้รับ: {_po_date(po.get('eta_date')) if po.get('eta_date') else 'ยังไม่ระบุ'}",
                     size="sm", margin="xs"))
    body.append({"type": "separator", "margin": "md"})
    items = po.get("items") or []
    total_cost = 0.0
    have_cost = False
    for it in items[:10]:
        ordered = int(it.get("ordered_qty") or 0)
        received = int(it.get("received_qty") or 0)
        rem = max(0, ordered - received)
        unit = it.get("unit") or "ชิ้น"
        right = f"เหลือ {rem} {unit}" if status in ("ordered", "partial_received") else f"{ordered} {unit}"
        body.append({"type": "box", "layout": "horizontal", "margin": "xs", "contents": [
            _txt(f"{it.get('sku')} · {_short_text(it.get('name') or '', 24)}", size="xs", flex=4),
            _txt(right, size="xs", align="end", weight="bold", flex=2),
        ]})
        detail = f"สั่ง {ordered} · รับแล้ว {received}"
        if show_cost and it.get("unit_cost") is not None:
            detail += f" · ทุน/หน่วย {_fmt_price(it.get('unit_cost'))}"
            total_cost += float(it.get("unit_cost")) * ordered
            have_cost = True
        body.append(_txt(detail, size="xxs", color=MUTED, margin="none"))
    if len(items) > 10:
        body.append(_txt(f"… และอีก {len(items) - 10} รายการ (ดูทั้งหมดบนเว็บ)", size="xxs", color=MUTED, margin="xs"))
    if show_cost and have_cost:
        body.append(_txt(f"💰 มูลค่าสั่งซื้อรวม {_fmt_price(total_cost)} บาท", size="xs", weight="bold", margin="sm"))
    if confirm_lines:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("📥 ยืนยันรับสินค้าเข้าคลัง", weight="bold", size="sm", margin="md", color="#D97706"))
        for ln in confirm_lines:
            body.append(_txt(f"• {ln.get('sku')} จำนวน {ln.get('qty')} {ln.get('unit') or 'ชิ้น'}", size="sm",
                             margin="xs"))
        body.append(_txt("กดปุ่ม ✅ ยืนยันรับสินค้า ด้านล่างเท่านั้น ระบบจะยังไม่บันทึกจนกว่าจะกด (ปุ่มหมดอายุใน 10 นาที)",
                         size="xxs", color=MUTED, margin="sm", wrap=True))
    bubble: dict[str, Any] = {"type": "bubble", "size": "kilo",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    if headline:
        bubble["header"] = {"type": "box", "layout": "vertical", "contents": [
            _txt(headline, size="sm", weight="bold", wrap=True)]}
    if buttons:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": list(buttons)[:4]}
    return bubble


def po_card(po: dict[str, Any], show_cost: bool = False, show_supplier: bool = True,
            buttons: list[dict[str, Any]] | None = None, headline: str | None = None,
            confirm_lines: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return _flex(f"ใบสั่งซื้อ {po.get('po_id')} · {PO_STATUS_TH.get(po.get('status'), '')}",
                 po_bubble(po, show_cost, show_supplier, buttons, headline, confirm_lines))


def po_list_carousel(items: list[dict[str, Any]], show_cost: bool = False, show_supplier: bool = True,
                     buttons_by_id: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    buttons_by_id = buttons_by_id or {}
    bubbles = [po_bubble(po, show_cost, show_supplier, buttons_by_id.get(str(po.get("po_id")))) for po in items[:10]]
    return _flex(f"🛒 ใบสั่งซื้อ / ของกำลังเข้า {len(items)} รายการ", {"type": "carousel", "contents": bubbles})


# ------------------------------------------------------------------ UO-23: AR aging card
AR_BUCKET_TH = {"not_due": "ยังไม่ครบกำหนด", "due_soon": "ใกล้ครบกำหนด (7 วัน)",
                "overdue_1_30": "เกินกำหนด 1–30 วัน", "overdue_31_60": "เกินกำหนด 31–60 วัน",
                "overdue_61_plus": "เกินกำหนด > 60 วัน"}
AR_BUCKET_COLOR = {"not_due": "#059669", "due_soon": "#D97706", "overdue_1_30": "#EA580C",
                   "overdue_31_60": "#DC2626", "overdue_61_plus": "#991B1B"}


def _ar_money(v: Any) -> str:
    try:
        return f"{float(v or 0):,.2f}"
    except Exception:
        return str(v)


def _ar_day_th(iso: Any) -> str:
    t = str(iso or "")[:10]
    if len(t) == 10 and t[4] == "-":
        return f"{t[8:10]}/{t[5:7]}/{t[0:4]}"
    return t or "-"


def ar_aging_card(summary: dict[str, Any], invoices: list[dict[str, Any]], web_url: str | None = None) -> dict[str, Any]:
    body = [_txt("💼 ลูกหนี้โครงการ / บิลค้างชำระ", weight="bold", size="md", color=BRAND),
            _txt(f"ข้อมูล ณ วันที่ {_ar_day_th(summary.get('today'))} (เวลาไทย)", size="xxs", color=MUTED),
            {"type": "separator", "margin": "md"},
            _kv_row("ยอดค้างชำระรวม", _ar_money(summary.get("outstanding_total")) + " บาท", bold=True),
            _kv_row("เกินกำหนด", _ar_money(summary.get("overdue_total")) + " บาท", color="#DC2626"),
            _kv_row("เกินวงเงินเครดิต", f"{int(summary.get('over_credit_customers') or 0)} ราย", color="#B45309")]
    buckets = summary.get("buckets") or {}
    for b in ("not_due", "due_soon", "overdue_1_30", "overdue_31_60", "overdue_61_plus"):
        x = buckets.get(b) or {}
        body.append(_kv_row(AR_BUCKET_TH[b], f"{int(x.get('count') or 0)} บิล · {_ar_money(x.get('amount'))}",
                            color=AR_BUCKET_COLOR[b]))
    open_inv = [v for v in invoices if v.get("status") in ("unpaid", "partial")]
    order = {"overdue_61_plus": 0, "overdue_31_60": 1, "overdue_1_30": 2, "due_soon": 3, "not_due": 4}
    open_inv.sort(key=lambda v: (order.get(v.get("aging_bucket"), 9), -(int(v.get("days_overdue") or 0))))
    body.append({"type": "separator", "margin": "md"})
    if not open_inv:
        body.append(_txt("✅ ไม่มีบิลค้างชำระ", size="sm", margin="md", color="#059669"))
    else:
        body.append(_txt("บิลที่ควรติดตาม", size="xs", weight="bold", margin="md", color=MUTED))
        for v in open_inv[:6]:
            d = int(v.get("days_overdue") or 0)
            when = f"เกินกำหนด {d} วัน" if d > 0 else ("ครบกำหนดวันนี้" if d == 0 else f"อีก {-d} วัน")
            who = str(v.get("company_name") or v.get("customer_id") or "-")
            if v.get("project_name"):
                who += f" / {v['project_name']}"
            body.append(_txt(f"• {v.get('invoice_id')} · {who[:60]}", size="xs", margin="sm", weight="bold"))
            body.append(_txt(f"   คงค้าง {_ar_money(v.get('remaining'))} บาท · ครบกำหนด {_ar_day_th(v.get('due_date'))} · {when}",
                             size="xxs", color=AR_BUCKET_COLOR.get(v.get("aging_bucket"), DARK)))
        if len(open_inv) > 6:
            body.append(_txt(f"… และอีก {len(open_inv) - 6} บิล ดูทั้งหมดบนเว็บ", size="xxs", color=MUTED, margin="sm"))
    footer = []
    b = _ocr_btn("💼 เปิดหน้าลูกค้า/ลูกหนี้", uri=web_url, style="primary", color=BRAND)
    if b:
        footer.append(b)
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "contents": footer}
    return _flex(f"💼 บิลค้างชำระรวม {_ar_money(summary.get('outstanding_total'))} บาท", bubble)


# ------------------------------------------------------------------ UO-32: AR Outstanding Balance Report card
AR_REPORT_BUCKET_TH = {
    "current": "ยังไม่ครบกำหนด",
    "overdue_1_30": "เกินกำหนด 1–30 วัน",
    "overdue_31_60": "เกินกำหนด 31–60 วัน",
    "overdue_61_90": "เกินกำหนด 61–90 วัน",
    "overdue_91_plus": "เกินกำหนด > 90 วัน",
}
AR_REPORT_BUCKET_COLOR = {
    "current": "#059669",
    "overdue_1_30": "#EA580C",
    "overdue_31_60": "#DC2626",
    "overdue_61_90": "#B91C1C",
    "overdue_91_plus": "#7F1D1D",
}


def ar_outstanding_report_card(
    report: dict[str, Any],
    *,
    web_url: str | None = None,
    can_manage: bool = False,
    filter_label: str | None = None,
) -> dict[str, Any]:
    summary = report.get("summary") or {}
    customers = report.get("customers") or []
    buckets = summary.get("buckets") or {}
    filters = report.get("filters") or {}
    overdue_only = bool(filters.get("overdue_only"))

    title = "📊 รายงานลูกหนี้คงเหลือ"
    if filter_label:
        title += f" ({_short_text(filter_label, 24)})"

    body: list[dict[str, Any]] = [
        _txt(title, weight="bold", size="md", color=BRAND),
        _txt(f"ข้อมูล ณ วันที่ {_ar_day_th(summary.get('today'))} (เวลาไทย)", size="xxs", color=MUTED),
        {"type": "separator", "margin": "md"},
        _kv_row("ยอดลูกหนี้คงเหลือรวม", _ar_money(summary.get("outstanding_total")) + " บาท", bold=True),
        _kv_row("เกินกำหนดชำระ", _ar_money(summary.get("overdue_total")) + " บาท", color="#DC2626"),
        _kv_row("ยังไม่ครบกำหนด", _ar_money(summary.get("current_total")) + " บาท", color="#059669"),
        _kv_row(
            "บิลค้าง / ลูกหนี้",
            f"{int(summary.get('invoice_count') or 0)} บิล · {int(summary.get('customer_count') or 0)} ราย",
        ),
        {"type": "separator", "margin": "md"},
        _txt("แยกตามอายุหนี้ (Aging)", size="xs", weight="bold", margin="md", color=MUTED),
    ]

    for b in ("current", "overdue_1_30", "overdue_31_60", "overdue_61_90", "overdue_91_plus"):
        x = buckets.get(b) or {}
        body.append(_kv_row(
            AR_REPORT_BUCKET_TH[b],
            f"{int(x.get('count') or 0)} บิล · {_ar_money(x.get('amount'))}",
            color=AR_REPORT_BUCKET_COLOR[b],
        ))

    body.append({"type": "separator", "margin": "md"})
    if not customers:
        empty_msg = "✅ ไม่พบลูกหนี้เกินกำหนดชำระ" if overdue_only else "✅ ไม่มียอดลูกหนี้คงเหลือ"
        body.append(_txt(empty_msg, size="sm", margin="md", color="#059669"))
    else:
        body.append(_txt("แยกตามลูกค้า (เรียงยอดค้างสูงสุด)", size="xs", weight="bold", margin="md", color=MUTED))
        max_rows = 8
        for idx, c in enumerate(customers[:max_rows]):
            who = str(c.get("company_name") or c.get("customer_id") or "-")
            if c.get("project_name"):
                who += f" / {c['project_name']}"
            who = _short_text(who, 56)
            over_amt = float(c.get("overdue_total") or 0)
            over_txt = f" · เกินกำหนด {_ar_money(over_amt)}" if over_amt > 0.004 else ""
            oldest = _ar_day_th(c.get("oldest_due_date")) if c.get("oldest_due_date") else "-"
            warn = " ⚠️" if c.get("over_credit") else ""
            body.append(_txt(f"{idx + 1}. {who}{warn}", size="xs", weight="bold", margin="sm"))
            body.append(_txt(
                f"   คงเหลือ {_ar_money(c.get('outstanding_total'))} บาท · {int(c.get('invoice_count') or 0)} บิล{over_txt}",
                size="xxs",
                color="#DC2626" if over_amt > 0.004 else DARK,
            ))
            body.append(_txt(f"   ครบกำหนดเก่าสุด: {oldest}", size="xxs", color=MUTED))
            if can_manage and idx < 3 and c.get("top_invoice_id"):
                body.append({
                    "type": "button",
                    "style": "secondary",
                    "height": "sm",
                    "margin": "xs",
                    "action": {
                        "type": "message",
                        "label": f"💳 รับชำระ {str(c['top_invoice_id'])[:26]}",
                        "text": f"รับชำระ {c['top_invoice_id']}",
                    },
                })
        if len(customers) > max_rows:
            body.append(_txt(
                f"… และอีก {len(customers) - max_rows} ราย ดูทั้งหมดหรือส่งออก Excel บนเว็บ",
                size="xxs", color=MUTED, margin="sm",
            ))

    footer: list[dict[str, Any]] = []
    if overdue_only:
        footer.append({
            "type": "button", "style": "secondary", "height": "sm",
            "action": {"type": "message", "label": "📊 ดูลูกหนี้คงเหลือทั้งหมด", "text": "รายงานลูกหนี้คงเหลือ"},
        })
    else:
        footer.append({
            "type": "button", "style": "secondary", "height": "sm",
            "action": {"type": "message", "label": "⚠️ เฉพาะเกินกำหนดชำระ", "text": "รายงานลูกหนี้ เกินกำหนด"},
        })
    web_btn = _ocr_btn("📊 เปิดรายงาน / ส่งออก CSV·Excel", uri=web_url, style="primary", color=BRAND)
    if web_btn:
        footer.append(web_btn)

    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    alt = f"📊 รายงานลูกหนี้คงเหลือ {_ar_money(summary.get('outstanding_total'))} บาท ({int(summary.get('customer_count') or 0)} ราย)"
    return _flex(alt, bubble)

# ------------------------------------------------------------------ UO-33: Product Report Grouped by Category
def _cat_qty(v: Any) -> str:
    try:
        return f"{int(v or 0):,}"
    except Exception:
        return "0"


def product_category_report_card(
    report: dict[str, Any],
    *,
    web_url: str | None = None,
    filter_label: str | None = None,
) -> dict[str, Any]:
    """LINE Flex card/carousel for Full Product Report Grouped by Category (< 30KB guaranteed)."""
    summary = report.get("summary") or {}
    categories = report.get("categories") or []
    filters = report.get("filters") or {}
    low_only = bool(filters.get("low_stock_only"))
    cat_filter = str(filters.get("category") or "").strip()
    can_view_cost = bool(summary.get("can_view_cost"))
    wh_scoped = bool(summary.get("warehouse_scoped"))
    total_quarantine = int(summary.get("total_quarantine_qty") or 0)
    total_low = int(summary.get("low_stock_count") or 0)

    title = "📦 รายงานสินค้าตามหมวดหมู่"
    if filter_label:
        title += f" ({_short_text(filter_label, 24)})"

    sub = f"ข้อมูล ณ วันที่ {_ar_day_th(summary.get('today'))} (เวลาไทย)"
    if wh_scoped:
        sub += " · เฉพาะคลังที่ได้รับมอบหมาย"

    sum_body: list[dict[str, Any]] = [
        _txt(title, weight="bold", size="md", color=BRAND),
        _txt(sub, size="xxs", color=MUTED),
        {"type": "separator", "margin": "md"},
        _kv_row("หมวดหมู่ทั้งหมด", f"{_cat_qty(summary.get('category_count'))} หมวด", bold=True),
        _kv_row("จำนวนสินค้า (SKU)", f"{_cat_qty(summary.get('sku_count'))} รายการ", bold=True),
        _kv_row("สต็อกขายได้รวม", f"{_cat_qty(summary.get('total_sellable_qty'))} หน่วย", color="#059669", bold=True),
        _kv_row(
            "สินค้าสต็อกต่ำ",
            f"{_cat_qty(total_low)} รายการ",
            color="#DC2626" if total_low > 0 else "#059669",
        ),
        _kv_row("มูลค่าขายรวม", _ar_money(summary.get("total_sale_value")) + " บาท"),
    ]
    if can_view_cost and "total_cost_value" in summary:
        sum_body.append(_kv_row("มูลค่าต้นทุนรวม", _ar_money(summary.get("total_cost_value")) + " บาท", color="#7C3AED"))
    if total_quarantine > 0:
        sum_body.append(_kv_row(
            "คลังพักรับคืน (WH-RTN)",
            f"{_cat_qty(total_quarantine)} หน่วย (แยกจากสต็อกขาย)",
            color="#D97706",
        ))

    sum_body.append({"type": "separator", "margin": "md"})
    if not categories:
        empty_txt = "✅ ไม่พบสินค้าสต็อกต่ำ" if low_only else "ไม่พบสินค้าตามเงื่อนไขที่เลือก"
        sum_body.append(_txt(empty_txt, size="sm", margin="md", color=MUTED))
    else:
        sum_body.append(_txt("สรุปรายหมวดหมู่ (เลื่อนขวาเพื่อดูรายละเอียด)", size="xs", weight="bold", margin="md", color=MUTED))
        for idx, c in enumerate(categories[:8]):
            cname = _short_text(str(c.get("category_name") or "ไม่มีหมวดหมู่"), 36)
            low_tag = f" · ต่ำ {int(c.get('low_stock_count') or 0)}" if int(c.get("low_stock_count") or 0) > 0 else ""
            sum_body.append(_kv_row(
                f"{idx + 1}. {cname}",
                f"{_cat_qty(c.get('sku_count'))} SKU · {_cat_qty(c.get('total_sellable_qty'))}{low_tag}",
            ))
        if len(categories) > 8:
            sum_body.append(_txt(
                f"… และอีก {len(categories) - 8} หมวด ดูทั้งหมดหรือส่งออก Excel บนเว็บ",
                size="xxs", color=MUTED, margin="sm",
            ))

    sum_footer: list[dict[str, Any]] = []
    if low_only or cat_filter:
        sum_footer.append({
            "type": "button", "style": "secondary", "height": "sm",
            "action": {"type": "message", "label": "📦 ดูสินค้าทั้งหมดทุกหมวด", "text": "รายงานสินค้าตามหมวด"},
        })
    else:
        sum_footer.append({
            "type": "button", "style": "secondary", "height": "sm",
            "action": {"type": "message", "label": "⚠️ เฉพาะสินค้าสต็อกต่ำ", "text": "รายงานสินค้า สต็อกต่ำ"},
        })
    web_btn = _ocr_btn("📊 เปิดรายงาน / ส่งออก CSV·Excel", uri=web_url, style="primary", color=BRAND)
    if web_btn:
        sum_footer.append(web_btn)

    summary_bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": sum_body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": sum_footer},
    }

    single_cat_mode = len(categories) == 1
    max_cat_bubbles = 1 if single_cat_mode else 8
    max_items_per_cat = 10 if single_cat_mode else 5

    cat_bubbles: list[dict[str, Any]] = []
    for c in categories[:max_cat_bubbles]:
        cname_raw = str(c.get("category_name") or "ไม่มีหมวดหมู่")
        cname = _short_text(cname_raw, 42)
        c_low = int(c.get("low_stock_count") or 0)
        c_q = int(c.get("total_quarantine_qty") or 0)
        c_body: list[dict[str, Any]] = [
            _txt(f"📁 {cname}", weight="bold", size="md", color=BRAND),
            _txt(
                f"{_cat_qty(c.get('sku_count'))} SKU · ขายได้ {_cat_qty(c.get('total_sellable_qty'))} หน่วย"
                + (f" · ⚠️ ต่ำ {c_low}" if c_low > 0 else ""),
                size="xs", color="#DC2626" if c_low > 0 else DARK,
            ),
            _txt(
                f"มูลค่าขาย {_ar_money(c.get('total_sale_value'))} บาท"
                + (f" · ทุน {_ar_money(c.get('total_cost_value'))}" if (can_view_cost and "total_cost_value" in c) else "")
                + (f" · พักคืน {_cat_qty(c_q)}" if c_q > 0 else ""),
                size="xxs", color=MUTED,
            ),
            {"type": "separator", "margin": "sm"},
        ]
        prods = c.get("products") or []
        for p in prods[:max_items_per_cat]:
            sku = _short_text(str(p.get("sku") or "-"), 20)
            pname = _short_text(str(p.get("name") or "-"), 32)
            unit = _short_text(str(p.get("unit") or "ชิ้น"), 10)
            qty = int(p.get("sellable_qty") or 0)
            pq = int(p.get("quarantine_qty") or 0)
            is_low = bool(p.get("is_low_stock"))
            c_body.append(_txt(f"• {sku} · {pname}", size="xs", weight="bold", margin="sm"))
            detail = f"  ขายได้ {_cat_qty(qty)} {unit} · ราคา {_ar_money(p.get('sale_price'))} บ."
            if is_low:
                detail += " ⚠️"
            if pq > 0:
                detail += f" · พักคืน {_cat_qty(pq)}"
            if can_view_cost and p.get("avg_cost") is not None:
                detail += f" · ทุน {_ar_money(p.get('avg_cost'))}"
            c_body.append(_txt(detail, size="xxs", color="#DC2626" if is_low else DARK))

        if len(prods) > max_items_per_cat:
            c_body.append(_txt(
                f"… และอีก {len(prods) - max_items_per_cat} รายการในหมวดนี้",
                size="xxs", color=MUTED, margin="sm",
            ))

        c_footer: list[dict[str, Any]] = []
        if not single_cat_mode:
            btn_label = _short_text(f"🔍 ดูหมวด {cname_raw}", 38)
            c_footer.append({
                "type": "button", "style": "secondary", "height": "sm",
                "action": {"type": "message", "label": btn_label, "text": f"รายงานสินค้า {cname_raw[:80]}"},
            })
        elif web_btn:
            c_footer.append(web_btn)

        cb: dict[str, Any] = {
            "type": "bubble",
            "size": "mega",
            "body": {"type": "box", "layout": "vertical", "contents": c_body},
        }
        if c_footer:
            cb["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": c_footer}
        cat_bubbles.append(cb)

    alt = (
        f"📦 รายงานสินค้าตามหมวดหมู่ {_cat_qty(summary.get('category_count'))} หมวด · "
        f"{_cat_qty(summary.get('sku_count'))} SKU · ขายได้ {_cat_qty(summary.get('total_sellable_qty'))} หน่วย"
    )

    if not cat_bubbles:
        return _flex(alt, summary_bubble)

    bubbles = [summary_bubble] + cat_bubbles
    msg = _flex(alt, {"type": "carousel", "contents": bubbles})
    # Strict < 30KB LINE Flex size guard: trim trailing category bubbles if needed.
    while len(bubbles) > 1 and len(json.dumps(msg, ensure_ascii=False).encode("utf-8")) > 28000:
        bubbles.pop()
        contents = {"type": "carousel", "contents": bubbles} if len(bubbles) > 1 else bubbles[0]
        msg = _flex(alt, contents)
    return msg



# ------------------------------------------------------------------ UO-24: quotation summary card
def quote_summary_card(rows: list[dict[str, Any]], counts: dict[str, int], web_url: str | None,
                       is_admin: bool = False, can_change_logo: bool | None = None) -> dict[str, Any]:
    total = sum(int(v or 0) for v in counts.values())
    body: list[dict[str, Any]] = [
        _txt("📄 ใบเสนอราคา", weight="bold", size="lg", color=BRAND),
        _txt(f"ทั้งหมด {total} ฉบับ", size="sm", color=DARK, margin="xs"),
        {"type": "separator", "margin": "md"},
    ]
    labels = [("draft", "ร่าง"), ("sent", "ส่งแล้ว"), ("approved", "อนุมัติ/สั่งซื้อ"),
              ("rejected", "ไม่อนุมัติ"), ("expired", "หมดอายุ")]
    body.append({
        "type": "box", "layout": "horizontal", "margin": "md", "spacing": "xs",
        "contents": [
            {"type": "box", "layout": "vertical", "contents": [
                _txt(str(int(counts.get(k) or 0)), size="md", weight="bold", align="center", color=DARK),
                _txt(lbl, size="xxs", align="center", color=MUTED)]}
            for k, lbl in labels
        ],
    })
    if rows:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("ใบเสนอราคาล่าสุด", weight="bold", size="sm", margin="md"))
        for r in rows[:5]:
            c = r.get("customer") or {}
            t = r.get("totals") or {}
            who = c.get("company_name") or c.get("project_name") or "-"
            body.append({
                "type": "box", "layout": "vertical", "margin": "sm", "contents": [
                    _txt(f"{r.get('quote_no')} · {_short_text(who, 40)}", size="xs", color=DARK, weight="bold"),
                    _txt(f"ยอดสุทธิ {_fmt_price(t.get('grand_total') or 0)} บาท · {r.get('status_label') or ''}",
                         size="xxs", color=MUTED),
                ],
            })
    else:
        body.append(_txt("ยังไม่มีใบเสนอราคา — กด ➕ สร้างใบเสนอราคา ด้านล่างเพื่อสร้างฉบับแรกได้เลย", size="xs", color=MUTED, margin="md"))
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    allow_logo = is_admin if can_change_logo is None else bool(can_change_logo)
    footer: list[dict[str, Any]] = [
        {"type": "button", "style": "primary", "color": BRAND, "height": "sm",
         "action": {"type": "message", "label": "➕ สร้างใบเสนอราคาใหม่", "text": "สร้างใบเสนอราคา"}},
    ]
    if web_url and web_url.startswith("https://"):
        footer.append({"type": "button", "style": "secondary", "height": "sm",
                       "action": {"type": "uri", "label": "📄 เปิดหน้าใบเสนอราคา", "uri": web_url}})
    if allow_logo:
        footer.append({"type": "button", "style": "secondary", "height": "sm",
                       "action": {"type": "message", "label": "🖼️ เปลี่ยนโลโก้ใบเสนอราคา", "text": "เปลี่ยนโลโก้"}})
    footer.append({"type": "button", "style": "secondary", "height": "sm",
                   "action": {"type": "message", "label": "☰ กลับหน้าเมนู", "text": "เมนู"}})
    bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex(f"📄 ใบเสนอราคา {total} ฉบับ", bubble)


def quote_logo_prompt_card(current_logo: str | None = None) -> dict[str, Any]:
    """UO-29: ask the admin to send the new company logo image."""
    body: list[dict[str, Any]] = [
        _txt("🖼️ เปลี่ยนโลโก้ใบเสนอราคา", weight="bold", size="lg", color=BRAND),
        _txt("ส่งรูปโลโก้บริษัทมาในแชตได้เลยครับ (แนะนำ .png หรือ .jpg สัดส่วนสี่เหลี่ยมจัตุรัส) — พิมพ์ ยกเลิก เพื่อยกเลิก",
             size="sm", color=DARK, margin="md", wrap=True),
        _txt("รองรับ JPEG, PNG, WebP ขนาดไม่เกิน 5 MB · ระบบรอรูป 30 นาที", size="xxs", color=MUTED, margin="sm", wrap=True),
    ]
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    cur = safe_https(current_logo)
    if cur:
        bubble["hero"] = {"type": "image", "url": cur, "size": "full", "aspectRatio": "2:1", "aspectMode": "fit",
                          "backgroundColor": "#FFFFFF"}
        body.append(_txt("ด้านบนคือโลโก้ปัจจุบัน", size="xxs", color=MUTED, margin="xs"))
    bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": [
        {"type": "button", "style": "secondary", "height": "sm",
         "action": {"type": "message", "label": "❌ ยกเลิก", "text": "ยกเลิก"}},
    ]}
    return _flex("🖼️ ส่งรูปโลโก้บริษัทมาในแชตได้เลยครับ", bubble)


def quote_logo_done_card(logo_url: str, web_url: str | None) -> dict[str, Any]:
    """UO-29: confirmation after the quotation logo was updated."""
    body: list[dict[str, Any]] = [
        _txt("✅ อัปเดตโลโก้ใบเสนอราคาแล้ว", weight="bold", size="lg", color=BRAND, wrap=True),
        _txt("โลโก้ใหม่จะแสดงอัตโนมัติบนหน้า /admin/quote และลิงก์ลูกค้า /quote/... (ทั้งใบเดิมและใบใหม่)",
             size="sm", color=DARK, margin="md", wrap=True),
    ]
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega",
                              "body": {"type": "box", "layout": "vertical", "contents": body}}
    hero = safe_https(logo_url)
    if hero:
        bubble["hero"] = {"type": "image", "url": hero, "size": "full", "aspectRatio": "2:1", "aspectMode": "fit",
                          "backgroundColor": "#FFFFFF"}
    footer: list[dict[str, Any]] = []
    if web_url and web_url.startswith("https://"):
        footer.append({"type": "button", "style": "primary", "color": BRAND, "height": "sm",
                       "action": {"type": "uri", "label": "📄 เปิดหน้าใบเสนอราคา", "uri": web_url}})
    footer.append({"type": "button", "style": "secondary", "height": "sm",
                   "action": {"type": "message", "label": "📑 ใบเสนอราคา", "text": "ใบเสนอราคา"}})
    bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex("✅ อัปเดตโลโก้ใบเสนอราคาแล้ว", bubble)


# ------------------------------------------------------------------ UO-26: Personal Expense & Special Menu Flex cards
EXPENSE_CAT_TH = {
    "fuel": "ค่าน้ำมัน",
    "toll": "ค่าทางด่วน",
    "parking": "ค่าจอดรถ",
    "food": "ค่าอาหารและเครื่องดื่ม",
    "lodging": "ค่าที่พัก",
    "travel": "ค่าเดินทางอื่น ๆ",
    "supplies": "ค่าอุปกรณ์/สำนักงาน",
    "other": "ค่าใช้จ่ายอื่น ๆ",
}
EXPENSE_CAT_EMOJI = {
    "fuel": "⛽",
    "toll": "🛣️",
    "parking": "🅿️",
    "food": "🍜",
    "lodging": "🏨",
    "travel": "🚕",
    "supplies": "📎",
    "other": "📦",
}
EXPENSE_STATUS_TH = {
    "draft": "ฉบับร่าง",
    "pending": "รออนุมัติ",
    "approved": "อนุมัติแล้ว",
    "reimbursed": "จ่ายคืนแล้ว",
    "rejected": "ไม่อนุมัติ",
    "cancelled": "ยกเลิก",
}
EXPENSE_STATUS_COLOR = {
    "draft": "#6B7280",
    "pending": "#D97706",
    "approved": "#0284C7",
    "reimbursed": BRAND,
    "rejected": DANGER,
    "cancelled": MUTED,
}


def special_expense_menu_card(user: dict[str, Any], start_date_th: str,
                              web_url: str | None = None, *,
                              can_approve: bool | None = None,
                              can_approvals: bool | None = None) -> dict[str, Any]:
    """Dedicated Special Menu (เมนูพิเศษ) for personal expenses — strictly separate from company accounting."""
    name = str(user.get("full_name") or user.get("username") or "ผู้ใช้")
    is_admin = user.get("role") == "admin"
    allow_approve = is_admin if can_approve is None else bool(can_approve)
    allow_approvals = is_admin if can_approvals is None else bool(can_approvals)
    body: list[dict[str, Any]] = [
        _txt("💳 เบิกค่าใช้จ่ายส่วนตัว", weight="bold", size="lg", color=BRAND),
        _txt(f"บัญชี: {name} · แยกจากบัญชีบริษัทและสต็อก", size="xs", color=MUTED, margin="xs"),
        _txt(f"📅 เริ่มเก็บยอดตั้งแต่ {start_date_th}", size="xs", color="#0284C7", weight="bold", margin="xs"),
        {"type": "separator", "margin": "md"},
        _txt("สแกนใบเสร็จด้วย AI แยกหมวดหมู่ให้ทันที (น้ำมัน, ทางด่วน, อาหาร, ที่พัก, เดินทาง, อุปกรณ์ ฯลฯ) และดูสรุปรายวัน/รายเดือน/รายปีได้ตลอดเวลา",
             size="xs", color=DARK, margin="md"),
    ]
    footer: list[dict[str, Any]] = [
        {"type": "button", "style": "primary", "color": BRAND, "height": "sm",
         "action": {"type": "message", "label": "📸 ถ่ายรูปใบเสร็จขอเบิก", "text": "เบิกค่าใช้จ่าย"}},
        {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "📅 ยอดเบิกวันนี้", "text": "สรุปเบิกวันนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "🗓️ ยอดเบิกเดือนนี้", "text": "สรุปเบิกเดือนนี้"}},
        ]},
        {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "📊 ยอดเบิกปีนี้", "text": "สรุปเบิกปีนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "🗂️ สรุปแยกหมวดหมู่", "text": "สรุปเบิกแยกหมวดเดือนนี้"}},
        ]},
        {"type": "button", "style": "secondary", "height": "sm",
         "action": {"type": "message", "label": "📋 ดูรายการเบิกของฉัน", "text": "รายการเบิก"}},
    ]
    if allow_approve:
        footer.append({"type": "button", "style": "secondary", "height": "sm",
                       "action": {"type": "message", "label": "👥 ดูสรุปเบิกรายคน", "text": "สรุปเบิกรายคนเดือนนี้"}})
    if allow_approvals:
        footer.append({"type": "button", "style": "primary", "color": "#0F766E", "height": "sm",
                       "action": {"type": "message", "label": "✅ ตรวจรายการรออนุมัติ", "text": "รออนุมัติ"}})
    if web_url and web_url.startswith("https://"):
        lbl = "🌐 จัดการเบิก (เว็บแอดมิน)" if is_admin else "🌐 ดู/ส่งออกรายการของฉัน"
        footer.append({"type": "button", "style": "link", "height": "sm",
                       "action": {"type": "uri", "label": lbl[:20], "uri": web_url}})
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex("⭐ เมนูพิเศษ ค่าใช้จ่ายส่วนตัว", bubble)


def expense_confirm_card(
    scan: dict[str, Any],
    category: str,
    description: str,
    confirm_data: str,
    cat_buttons: list[tuple[str, str]],
    cancel_data: str,
    *,
    start_date: str | None = None,
    start_date_th: str | None = None,
    web_url: str | None = None,
) -> dict[str, Any]:
    """Confirmation card before saving a personal expense claim from an OCR scan."""
    ex = scan.get("extracted") or {}
    cat_th = EXPENSE_CAT_TH.get(category, category)
    cat_ico = EXPENSE_CAT_EMOJI.get(category, "📦")
    doc_date = str(ex.get("doc_date") or "")[:10]
    total = ex.get("total")
    body: list[dict[str, Any]] = [
        _txt("🧾 ตรวจสอบก่อนบันทึกเบิกค่าใช้จ่าย", weight="bold", size="md", color=BRAND),
        _txt(f"รหัสสแกน: {scan.get('scan_id')} · ยังไม่ได้บันทึกจนกว่าจะกดยืนยัน", size="xxs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "md"},
        _kv_row("หมวดหมู่ (AI แยกให้)", f"{cat_ico} {cat_th}", bold=True, color=BRAND),
        _kv_row("ร้านค้า/ผู้รับเงิน", _short_text(ex.get("party_name") or "-", 60)),
        _kv_row("รายละเอียด", _short_text(description or "-", 80)),
        _kv_row("วันที่ใบเสร็จ", doc_date or "วันนี้ (เวลาไทย)"),
        _kv_row("เลขที่เอกสาร", _short_text(ex.get("ref_no") or "-", 40)),
        _kv_row("ยอดรวม", f"{_money(total)} บาท" if total is not None else "ไม่พบยอดรวม", bold=True, color=DARK),
    ]
    if start_date and doc_date and doc_date < start_date:
        body.append({
            "type": "box", "layout": "vertical", "margin": "md", "paddingAll": "8px",
            "backgroundColor": "#FEF3C7", "cornerRadius": "8px",
            "contents": [
                _txt(f"⚠️ วันที่ใบเสร็จ ({doc_date}) อยู่ก่อนวันที่เริ่มเก็บยอด ({start_date_th or start_date}) "
                     "หากบันทึกจะไม่ถูกนับในสรุปยอดปกติ (ต้องขยายช่วงวันที่บนหน้าเว็บ)",
                     size="xxs", color="#92400E"),
            ],
        })
    if total is None or float(total or 0) <= 0:
        body.append(_txt("⚠️ AI อ่านยอดรวมไม่ได้ กรุณาแก้ไขบนหน้าเว็บหรือส่งรูปที่ชัดขึ้น", size="xs", color=DANGER, margin="sm"))
    else:
        body.append(_txt("กดยืนยันด้านล่าง หรือแตะเปลี่ยนหมวดหมู่ก่อนบันทึกได้เลย", size="xxs", color=MUTED, margin="md"))

    footer: list[dict[str, Any]] = []
    if total is not None and float(total or 0) > 0:
        footer.append({
            "type": "button", "style": "primary", "color": BRAND, "height": "sm",
            "action": {"type": "postback", "label": f"✅ ยืนยันเบิก ({cat_th})"[:20], "data": confirm_data},
        })
    # Pair category buttons 2 per row to keep bubble compact and easy to tap on phone
    for i in range(0, len(cat_buttons), 2):
        row = cat_buttons[i:i + 2]
        footer.append({
            "type": "box", "layout": "horizontal", "spacing": "xs",
            "contents": [
                {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
                 "action": {"type": "postback", "label": lbl[:20], "data": pdata}}
                for lbl, pdata in row
            ],
        })
    footer.append({
        "type": "button", "style": "secondary", "height": "sm",
        "action": {"type": "postback", "label": "❌ ยกเลิก", "data": cancel_data},
    })
    if web_url and web_url.startswith("https://"):
        footer.append({
            "type": "button", "style": "link", "height": "sm",
            "action": {"type": "uri", "label": "✏️ แก้ไขบนเว็บ", "uri": web_url},
        })

    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "xs", "contents": footer},
    }
    url = safe_https(scan.get("image_url"))
    if url:
        bubble["hero"] = {"type": "image", "url": url, "size": "full", "aspectRatio": "4:3", "aspectMode": "cover"}
    return _flex(f"ยืนยันเบิกค่าใช้จ่าย {scan.get('scan_id')}", bubble)


def expense_claim_card(claim: dict[str, Any], *, headline: str = "✅ บันทึกเบิกค่าใช้จ่ายแล้ว",
                       cancel_data: str | None = None,
                       start_date: str | None = None,
                       start_date_th: str | None = None,
                       admin_actions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Receipt card for a saved personal expense claim."""
    cat = str(claim.get("category") or "other")
    st = str(claim.get("status") or "pending")
    body: list[dict[str, Any]] = [
        _txt(headline, weight="bold", size="md", color=BRAND),
        _txt(f"{claim.get('claim_id')} · {EXPENSE_STATUS_TH.get(st, st)}", size="xs",
             color=EXPENSE_STATUS_COLOR.get(st, MUTED), weight="bold", margin="xs"),
        {"type": "separator", "margin": "md"},
        _kv_row("หมวดหมู่", f"{EXPENSE_CAT_EMOJI.get(cat, '📦')} {EXPENSE_CAT_TH.get(cat, cat)}", bold=True),
        _kv_row("ร้านค้า", _short_text(claim.get("merchant") or "-", 60)),
        _kv_row("รายละเอียด", _short_text(claim.get("description") or claim.get("note") or "-", 80)),
        _kv_row("วันที่", str(claim.get("expense_date") or "-")),
        _kv_row("ยอดรวม", f"{_money(claim.get('total'))} บาท", bold=True, color=BRAND),
    ]
    ed = str(claim.get("expense_date") or "")[:10]
    if start_date and ed and ed < start_date:
        body.append(_txt(f"⚠️ ใบเสร็จลงวันที่ก่อน {start_date_th or start_date} จึงไม่รวมในสรุปยอดเริ่มต้น",
                         size="xxs", color="#92400E", margin="sm"))
    footer: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "📅 สรุปวันนี้", "text": "สรุปเบิกวันนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "🗓️ สรุปเดือนนี้", "text": "สรุปเบิกเดือนนี้"}},
        ]},
        {"type": "button", "style": "secondary", "height": "sm",
         "action": {"type": "message", "label": "⭐ เมนูพิเศษ", "text": "เมนูพิเศษ"}},
    ]
    if admin_actions:
        for b in admin_actions:
            if b:
                footer.insert(0, b)
    if cancel_data and st == "pending":
        footer.append({"type": "button", "style": "link", "height": "sm", "color": DANGER,
                       "action": {"type": "postback", "label": "❌ ยกเลิกรายการนี้", "data": cancel_data}})
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(f"{headline} {claim.get('claim_id')}", bubble)


def receipt_draft_claim_card(claim: dict[str, Any], *, submit_data: str | None = None,
                            edit_url: str | None = None) -> dict[str, Any]:
    """Secretary เก็บบิล result: a draft expense claim to review, edit and submit."""
    cat = str(claim.get("category") or "other")
    body: list[dict[str, Any]] = [
        _txt("🧾 เก็บบิลแล้ว · บันทึกเป็นฉบับร่างเบิกค่าใช้จ่าย", weight="bold", size="md", color=BRAND, wrap=True),
        _txt(f"{claim.get('claim_id')} · ฉบับร่าง", size="xs", color=EXPENSE_STATUS_COLOR.get("draft", MUTED),
             weight="bold", margin="xs"),
        {"type": "separator", "margin": "md"},
        _kv_row("หมวดหมู่", f"{EXPENSE_CAT_EMOJI.get(cat, '📦')} {EXPENSE_CAT_TH.get(cat, cat)}", bold=True),
        _kv_row("ร้านค้า", _short_text(claim.get("merchant") or "-", 60)),
        _kv_row("รายละเอียด", _short_text(claim.get("description") or "-", 80)),
        _kv_row("วันที่", str(claim.get("expense_date") or "-")),
        _kv_row("สาขา", str(claim.get("branch_code") or "-")),
        _kv_row("ยอดรวม", f"{_money(claim.get('total'))} บาท", bold=True, color=BRAND),
        _txt("ตรวจสอบข้อมูล แก้ไขได้ที่หน้าเบิกค่าใช้จ่าย แล้วกดส่งอนุมัติ", size="xxs", color=MUTED, wrap=True, margin="sm"),
    ]
    if float(claim.get("total") or 0) <= 0:
        body.append(_txt("⚠️ อ่านยอดเงินไม่ได้ กรุณาแก้ไขยอดก่อนส่งอนุมัติ", size="xxs", color="#92400E", wrap=True))
    footer: list[dict[str, Any]] = []
    if submit_data:
        footer.append({"type": "button", "style": "primary", "color": BRAND, "height": "sm",
                       "action": {"type": "postback", "label": "📤 ส่งอนุมัติ", "data": submit_data,
                                  "displayText": "ส่งอนุมัติรายการเบิก"}})
    if edit_url and str(edit_url).startswith("https://"):
        footer.append({"type": "button", "style": "secondary", "height": "sm",
                       "action": {"type": "uri", "label": "✏️ ตรวจสอบ/แก้ไข", "uri": str(edit_url)}})
    footer.append({"type": "button", "style": "link", "height": "sm",
                   "action": {"type": "message", "label": "🧾 ดูบิลเดือนนี้", "text": "ดูบิล"}})
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega",
                              "body": {"type": "box", "layout": "vertical", "contents": body},
                              "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}}
    return _flex(f"เก็บบิลแล้ว {claim.get('claim_id')} (ฉบับร่าง)", bubble)


def expense_summary_card(
    summary: dict[str, Any],
    *,
    title: str,
    period_label: str,
    owner_name: str,
    start_date_th: str,
    focus_category: bool = False,
    web_url: str | None = None,
) -> dict[str, Any]:
    """Personal expense summary card (daily / monthly / yearly / category-focused) with full category + item breakdown."""
    body: list[dict[str, Any]] = [
        _txt(title, weight="bold", size="md", color=BRAND),
        _txt(f"{owner_name} · {period_label}", size="xs", color=DARK, margin="xs"),
        _txt(f"📅 เริ่มเก็บยอดตั้งแต่ {start_date_th}", size="xxs", color="#0284C7", margin="xs"),
        {"type": "separator", "margin": "md"},
        _kv_row("ยอดเบิกรวม (ใช้งาน)", f"{_money(summary.get('total_active'))} บาท", bold=True, color=BRAND),
        _kv_row("จำนวนรายการ", f"{int(summary.get('claim_count') or 0)} รายการ"),
        _kv_row("รออนุมัติ / อนุมัติ / จ่ายคืน",
                f"{_money(summary.get('pending_total'))} / {_money(summary.get('approved_total'))} / {_money(summary.get('reimbursed_total'))}"),
    ]
    rej_c = int(summary.get("rejected_count") or 0)
    can_c = int(summary.get("cancelled_count") or 0)
    if rej_c or can_c:
        body.append(_txt(f"(ไม่รวม ไม่อนุมัติ {rej_c} รายการ · ยกเลิก {can_c} รายการ)", size="xxs", color=MUTED, margin="xs"))

    cats = summary.get("by_category") or []
    body.append({"type": "separator", "margin": "md"})
    body.append(_txt("🗂️ แยกตามหมวดหมู่ค่าใช้จ่าย", weight="bold", size="sm", margin="md", color=DARK))
    if not cats:
        body.append(_txt("ยังไม่มีรายการค่าใช้จ่ายในช่วงเวลานี้", size="xs", color=MUTED, margin="sm"))
    else:
        max_cats = 8 if focus_category else 6
        max_items_per_cat = 3 if focus_category else 2
        for cm in cats[:max_cats]:
            ck = cm.get("category") or "other"
            ico = EXPENSE_CAT_EMOJI.get(ck, "📦")
            body.append(_kv_row(
                f"{ico} {cm.get('label')} ({cm.get('count')})",
                f"{_money(cm.get('total'))} บ.",
                bold=True,
                color=DARK,
            ))
            for it in (cm.get("items") or [])[:max_items_per_cat]:
                what = it.get("merchant") or ""
                desc = it.get("description") or ""
                label = f"{what} · {desc}" if (what and desc and desc.lower() != what.lower()) else (what or desc or "-")
                body.append(_txt(
                    f"  • {it.get('expense_date', '')[5:]} {_short_text(label, 38)} ({_money(it.get('total'))})",
                    size="xxs", color=MUTED,
                ))
            extra = len(cm.get("items") or []) - max_items_per_cat
            if extra > 0:
                body.append(_txt(f"  … และอีก {extra} รายการในหมวดนี้", size="xxs", color=MUTED))

    # Show compact time breakdown when viewing monthly or yearly
    by_month = summary.get("by_month") or []
    by_day = summary.get("by_day") or []
    if not focus_category and len(by_month) > 1:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("📆 ยอดรายเดือน", weight="bold", size="xs", margin="sm", color=DARK))
        for m in by_month[:6]:
            body.append(_kv_row(m["month"], f"{_money(m['total'])} บ. ({m['count']})"))
    elif not focus_category and len(by_day) > 1 and len(by_month) <= 1:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("📅 ยอดรายวันล่าสุด", weight="bold", size="xs", margin="sm", color=DARK))
        for d in by_day[:5]:
            body.append(_kv_row(d["date"], f"{_money(d['total'])} บ. ({d['count']})"))

    footer: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "primary", "color": BRAND, "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "🧾 สแกนเบิก", "text": "เบิกค่าใช้จ่าย"}},
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "🗂️ แยกหมวด", "text": "สรุปเบิกแยกหมวดเดือนนี้"}},
        ]},
        {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "📅 วันนี้", "text": "สรุปเบิกวันนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "🗓️ เดือนนี้", "text": "สรุปเบิกเดือนนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "📊 ปีนี้", "text": "สรุปเบิกปีนี้"}},
        ]},
    ]
    if web_url and web_url.startswith("https://"):
        footer.append({"type": "button", "style": "link", "height": "sm",
                       "action": {"type": "uri", "label": "🌐 ดูรายละเอียดบนเว็บ", "uri": web_url}})
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(f"{title} ({period_label}): {_money(summary.get('total_active'))} บาท", bubble)


def expense_list_card(claims: list[dict[str, Any]], cancel_buttons: list[tuple[str, str]],
                      *, start_date_th: str, web_url: str | None = None) -> dict[str, Any]:
    """List of the user's own recent personal expense claims with cancel buttons for pending items."""
    body: list[dict[str, Any]] = [
        _txt("📋 รายการเบิกค่าใช้จ่ายของฉัน", weight="bold", size="md", color=BRAND),
        _txt(f"แสดงล่าสุด {min(len(claims), 8)} รายการ · เริ่มเก็บยอด {start_date_th}", size="xxs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "md"},
    ]
    if not claims:
        body.append(_txt("ยังไม่มีรายการเบิกค่าใช้จ่าย พิมพ์  เบิกค่าใช้จ่าย  แล้วส่งรูปใบเสร็จได้เลยครับ",
                         size="xs", color=MUTED, margin="md"))
    else:
        for c in claims[:8]:
            cat = str(c.get("category") or "other")
            st = str(c.get("status") or "pending")
            ico = EXPENSE_CAT_EMOJI.get(cat, "📦")
            what = c.get("merchant") or c.get("description") or "-"
            body.append({
                "type": "box", "layout": "vertical", "margin": "sm", "contents": [
                    _txt(f"{ico} {c.get('claim_id')} · {_money(c.get('total'))} บ. ({EXPENSE_STATUS_TH.get(st, st)})",
                         size="xs", weight="bold", color=EXPENSE_STATUS_COLOR.get(st, DARK)),
                    _txt(f"{c.get('expense_date')} · {EXPENSE_CAT_TH.get(cat, cat)} · {_short_text(what, 40)}",
                         size="xxs", color=MUTED),
                ],
            })
    footer: list[dict[str, Any]] = []
    for lbl, pdata in cancel_buttons[:3]:
        footer.append({"type": "button", "style": "secondary", "height": "sm",
                       "action": {"type": "postback", "label": lbl[:20], "data": pdata}})
    footer.append({"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
        {"type": "button", "style": "primary", "color": BRAND, "height": "sm", "flex": 1,
         "action": {"type": "message", "label": "🧾 สแกนเบิก", "text": "เบิกค่าใช้จ่าย"}},
        {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
         "action": {"type": "message", "label": "⭐ เมนูพิเศษ", "text": "เมนูพิเศษ"}},
    ]})
    if web_url and web_url.startswith("https://"):
        footer.append({"type": "button", "style": "link", "height": "sm",
                       "action": {"type": "uri", "label": "🌐 ดู/แก้ไขบนเว็บ", "uri": web_url}})
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(f"📋 รายการเบิกของฉัน ({len(claims)} รายการ)", bubble)


def expense_admin_summary_card(
    summary: dict[str, Any],
    *,
    period_label: str,
    start_date_th: str,
    web_url: str | None = None,
) -> dict[str, Any]:
    """Admin-only per-user + category summary card."""
    body: list[dict[str, Any]] = [
        _txt("👥 สรุปเบิกค่าใช้จ่ายรายคน (แอดมิน)", weight="bold", size="md", color=BRAND),
        _txt(f"{period_label} · เริ่มเก็บยอดตั้งแต่ {start_date_th}", size="xs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "md"},
        _kv_row("ยอดเบิกรวมทุกคน", f"{_money(summary.get('total_active'))} บาท", bold=True, color=BRAND),
        _kv_row("รออนุมัติ", f"{int(summary.get('pending_count') or 0)} รายการ ({_money(summary.get('pending_total'))} บ.)",
                bold=True, color="#D97706"),
        _kv_row("อนุมัติแล้ว / จ่ายคืนแล้ว",
                f"{_money(summary.get('approved_total'))} / {_money(summary.get('reimbursed_total'))} บ."),
        {"type": "separator", "margin": "md"},
        _txt("👤 แยกรายบุคคล", weight="bold", size="sm", margin="md"),
    ]
    users = summary.get("by_user") or []
    if not users:
        body.append(_txt("ยังไม่มีรายการเบิกในช่วงเวลานี้", size="xs", color=MUTED, margin="sm"))
    else:
        for u in users[:8]:
            cat_str = ", ".join(f"{EXPENSE_CAT_EMOJI.get(c['category'], '📦')}{_money(c['total'])}"
                                for c in (u.get("categories") or [])[:3])
            body.append(_kv_row(
                f"{_short_text(u.get('full_name') or u.get('username'), 22)} ({u.get('count')})",
                f"{_money(u.get('total'))} บ.", bold=True,
            ))
            if cat_str:
                body.append(_txt(f"  {cat_str} · รออนุมัติ {u.get('pending_count') or 0}", size="xxs", color=MUTED))
    cats = summary.get("by_category") or []
    if cats:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("🗂️ รวมตามหมวดหมู่", weight="bold", size="xs", margin="sm"))
        for cm in cats[:6]:
            ico = EXPENSE_CAT_EMOJI.get(cm.get("category") or "other", "📦")
            body.append(_kv_row(f"{ico} {cm.get('label')} ({cm.get('count')})", f"{_money(cm.get('total'))} บ."))

    footer: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "📅 วันนี้", "text": "สรุปเบิกรายคนวันนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "🗓️ เดือนนี้", "text": "สรุปเบิกรายคนเดือนนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
             "action": {"type": "message", "label": "📊 ปีนี้", "text": "สรุปเบิกรายคนปีนี้"}},
        ]},
    ]
    if web_url and web_url.startswith("https://"):
        footer.append({"type": "button", "style": "primary", "color": BRAND, "height": "sm",
                       "action": {"type": "uri", "label": "🌐 อนุมัติ/ส่งออกบนเว็บ", "uri": web_url}})
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(f"👥 สรุปเบิกรายคน ({period_label}): {_money(summary.get('total_active'))} บาท", bubble)


# ------------------------------------------------------------------ UO-27: create quotation in LINE chat
def _qw_btn(label: str, *, data: str | None = None, text: str | None = None, uri: str | None = None,
            style: str = "secondary") -> dict[str, Any] | None:
    if data:
        action: dict[str, Any] = {"type": "postback", "label": label[:40], "data": data, "displayText": label[:40]}
    elif uri and str(uri).startswith("https://"):
        action = {"type": "uri", "label": label[:40], "uri": str(uri)}
    elif text:
        action = {"type": "message", "label": label[:40], "text": text}
    else:
        return None
    b: dict[str, Any] = {"type": "button", "style": style, "height": "sm", "action": action}
    if style == "primary":
        b["color"] = BRAND
    return b


def _qw_footer(buttons: list[dict[str, Any] | None]) -> dict[str, Any]:
    return {"type": "box", "layout": "vertical", "spacing": "sm", "contents": [b for b in buttons if b]}


def quote_customer_prompt_card(customers: list[dict[str, Any]], pick_data: list[str]) -> dict[str, Any]:
    body = [
        _txt("📝 สร้างใบเสนอราคา · ขั้นที่ 1/3", weight="bold", size="lg", color=BRAND),
        _txt("👤 ลูกค้าคือใครครับ?", weight="bold", size="sm", margin="md"),
        _txt("พิมพ์ชื่อลูกค้า/บริษัทได้เลย เช่น  บริษัท เอบีซี จำกัด", size="xs", color=DARK, margin="xs"),
    ]
    if customers:
        body.append(_txt("หรือกดเลือกลูกค้าโครงการที่มีอยู่:", size="xs", color=MUTED, margin="md"))
    footer: list[dict[str, Any] | None] = []
    for c, d in zip(customers, pick_data):
        name = c.get("company_name") or c.get("project_name") or c.get("contact_name") or "-"
        proj = c.get("project_name") if c.get("company_name") else None
        label = _short_text(name, 24) + (f" ({_short_text(proj, 10)})" if proj and proj != name else "")
        footer.append(_qw_btn("🏢 " + label[:36], data=d))
    footer.append(_qw_btn("❌ ยกเลิก", text="ยกเลิก"))
    bubble = {"type": "bubble", "size": "mega", "body": {"type": "box", "layout": "vertical", "contents": body},
              "footer": _qw_footer(footer)}
    return _flex("📝 สร้างใบเสนอราคา: เลือกลูกค้า", bubble)


def _quote_customer_name(q: dict[str, Any]) -> str:
    c = q.get("customer") or {}
    return c.get("company_name") or c.get("project_name") or c.get("contact_name") or "-"


def _quote_item_line(idx: int, it: dict[str, Any]) -> dict[str, Any]:
    try:
        qty_s = f"{float(it.get('qty') or 0):g}"
    except (TypeError, ValueError):
        qty_s = str(it.get("qty"))
    info = [
        _txt(f"{idx}. {_short_text(it.get('name'), 60)}", size="xs", weight="bold", color=DARK),
        _txt(((str(it.get("sku")) + " · ") if it.get("sku") else "") +
             f"{qty_s} {it.get('unit') or 'ชิ้น'} × {_money(it.get('unit_price'))} = {_money(it.get('line_total'))} บาท",
             size="xxs", color=MUTED),
    ]
    if it.get("description"):
        info.append(_txt("📝 " + _short_text(it.get("description"), 60), size="xxs", color=MUTED))
    img = safe_https(it.get("image_url"))
    left: dict[str, Any] = ({"type": "image", "url": img, "size": "xxs", "aspectRatio": "1:1", "aspectMode": "cover",
                             "flex": 0} if img else
                            {"type": "box", "layout": "vertical", "flex": 0, "width": "40px", "height": "40px",
                             "backgroundColor": LIGHT, "cornerRadius": "4px",
                             "contents": [_txt("📦", size="sm", align="center")]})
    return {"type": "box", "layout": "horizontal", "spacing": "sm", "margin": "sm",
            "contents": [left, {"type": "box", "layout": "vertical", "contents": info, "flex": 1}]}


def _quote_totals_rows(t: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [_kv_row("รวมเป็นเงิน", _money(t.get("subtotal")) + " บาท")]
    if float(t.get("overall_discount_amount") or 0) > 0:
        dv = t.get("overall_discount_value")
        lbl = "ส่วนลด" + (f" {float(dv):g}%" if t.get("overall_discount_type") == "percent" else "")
        rows.append(_kv_row(lbl, "-" + _money(t.get("overall_discount_amount")) + " บาท"))
    mode = t.get("vat_mode")
    if mode != "none":
        rows.append(_kv_row("มูลค่าก่อน VAT", _money(t.get("amount_before_vat")) + " บาท"))
        rows.append(_kv_row("VAT 7%" + (" (รวมในยอด)" if mode == "include" else ""),
                            _money(t.get("vat_amount")) + " บาท"))
    rows.append({"type": "separator", "margin": "sm"})
    rows.append(_kv_row("ยอดสุทธิ", _money(t.get("grand_total")) + " บาท", bold=True, color=BRAND))
    return rows


QUOTE_VAT_SHORT = {"exclude": "แยก VAT 7%", "include": "รวม VAT 7% แล้ว", "none": "ไม่มี VAT"}


def quote_draft_card(draft: dict[str, Any], totals: dict[str, Any], buttons: dict[str, str], *,
                     title: str = "🧾 ร่างใบเสนอราคา", hint: str | None = None,
                     max_items: int = 8) -> dict[str, Any]:
    items = draft.get("items") or []
    pics = sum(1 for i in items if safe_https(i.get("image_url")))
    body: list[dict[str, Any]] = [
        _txt(title, weight="bold", size="lg", color=BRAND),
        _txt("👤 ลูกค้า: " + _short_text(_quote_customer_name(draft), 60), size="sm", color=DARK, margin="xs"),
        _txt(f"📦 {len(items)} รายการ · 🖼️ มีรูป {pics} รายการ · {QUOTE_VAT_SHORT.get(totals.get('vat_mode'), '')}",
             size="xxs", color=MUTED),
    ]
    if hint:
        body.append(_txt(hint, size="xs", color=DARK, margin="sm"))
    if items:
        body.append({"type": "separator", "margin": "md"})
        for idx, it in enumerate(items[:max_items], 1):
            body.append(_quote_item_line(idx, it))
        if len(items) > max_items:
            body.append(_txt(f"… และอีก {len(items) - max_items} รายการ", size="xxs", color=MUTED, margin="sm"))
        body.append({"type": "separator", "margin": "md"})
        body.extend(_quote_totals_rows(totals))
    else:
        body.append(_txt("ยังไม่มีรายการสินค้า — พิมพ์ SKU หรือชื่อสินค้าเพื่อเพิ่มได้เลย", size="xs", color=MUTED,
                         margin="md"))
    footer = [
        _qw_btn("➕ เพิ่มสินค้าอีก", text="เพิ่มสินค้าอีก") if items else None,
        _qw_btn("✍️ เพิ่มรายการเอง", text="รายการเอง"),
        _qw_btn("⚙️ ตั้งค่าส่วนลด/VAT", data=buttons.get("settings")) if items else None,
        _qw_btn("✅ ออกใบเสนอราคา", data=buttons.get("create"), style="primary") if items else None,
        _qw_btn("🗑️ ลบรายการล่าสุด", data=buttons.get("remove")) if items else None,
        _qw_btn("❌ ยกเลิก", data=buttons.get("cancel")),
    ]
    bubble = {"type": "bubble", "size": "mega", "body": {"type": "box", "layout": "vertical", "spacing": "xs",
                                                         "contents": body},
              "footer": _qw_footer(footer)}
    return _flex(title, bubble)


def quote_product_pick_carousel(query: str, products: list[dict[str, Any]], pick_data: list[str],
                                custom_data: str | None) -> dict[str, Any]:
    bubbles = []
    for p, d in zip(products, pick_data):
        img = safe_https(p.get("image_url"))
        body = [
            _txt(_short_text(p.get("name"), 60), weight="bold", size="sm", color=DARK),
            _txt(f"รหัส {p.get('sku')}" + (f" · {p.get('brand')}" if p.get("brand") else ""), size="xxs", color=MUTED),
            _txt(f"ราคาขาย {_money(p.get('sale_price'))} บาท/{p.get('unit') or 'ชิ้น'}", size="sm", color=BRAND,
                 weight="bold", margin="sm"),
            _txt(f"คงเหลือขายได้ {int(p.get('available_qty') or 0):,} {p.get('unit') or 'ชิ้น'}", size="xxs",
                 color=MUTED),
        ]
        b: dict[str, Any] = {"type": "bubble", "size": "micro",
                             "body": {"type": "box", "layout": "vertical", "contents": body},
                             "footer": _qw_footer([_qw_btn("✅ เลือกสินค้านี้", data=d, style="primary")])}
        if img:
            b["hero"] = {"type": "image", "url": img, "size": "full", "aspectRatio": "1:1", "aspectMode": "cover"}
        bubbles.append(b)
    tail_body = [_txt("ไม่เจอสินค้าที่ต้องการ?", weight="bold", size="sm", color=DARK),
                 _txt("เพิ่มเป็นรายการพิมพ์เองได้ เช่น ค่าขนส่ง ค่าติดตั้ง", size="xxs", color=MUTED, margin="sm"),
                 _txt("หรือพิมพ์ SKU/ชื่อใหม่เพื่อค้นหาอีกครั้ง", size="xxs", color=MUTED)]
    bubbles.append({"type": "bubble", "size": "micro",
                    "body": {"type": "box", "layout": "vertical", "contents": tail_body},
                    "footer": _qw_footer([_qw_btn("✍️ เพิ่มรายการเอง", data=custom_data),
                                          _qw_btn("❌ ยกเลิก", text="ยกเลิก")])})
    return _flex(f"🔎 ผลการค้นหา '{_short_text(query, 40)}'", {"type": "carousel", "contents": bubbles})


def quote_settings_card(draft: dict[str, Any], totals: dict[str, Any], validity_days: int,
                        buttons: dict[str, str]) -> dict[str, Any]:
    dv = totals.get("overall_discount_value") or 0
    disc = (f"{float(dv):g}%" if totals.get("overall_discount_type") == "percent" else f"{_money(dv)} บาท")
    body = [
        _txt("⚙️ ตั้งค่าใบเสนอราคา", weight="bold", size="lg", color=BRAND),
        _kv_row("ส่วนลดท้ายบิล", disc),
        _kv_row("VAT", QUOTE_VAT_SHORT.get(totals.get("vat_mode"), "-")),
        _kv_row("ยืนราคา", f"{validity_days} วัน"),
        _kv_row("หมายเหตุ", _short_text(draft.get("notes") or "-", 60)),
        {"type": "separator", "margin": "md"},
        _txt("ส่วนลด: พิมพ์  ส่วนลด 500  หรือ  ส่วนลด 5%", size="xs", color=DARK, margin="md"),
        _txt("ยืนราคา: พิมพ์  ยืนราคา 15  (จำนวนวัน)", size="xs", color=DARK),
        _txt("หมายเหตุ: พิมพ์  หมายเหตุ ตามด้วยข้อความ", size="xs", color=DARK),
    ]
    cur = totals.get("vat_mode")
    vat_btns = [_qw_btn(lbl, data=buttons.get("vat_" + m), style="primary" if cur == m else "secondary")
                for m, lbl in (("exclude", "VAT 7% แยกนอก"), ("include", "VAT 7% รวมในยอด"), ("none", "ไม่มี VAT"))]
    footer = vat_btns + [_qw_btn("↩️ กลับไปร่างใบเสนอราคา", text="กลับ", style="primary"),
                         _qw_btn("❌ ยกเลิก", data=buttons.get("cancel"))]
    bubble = {"type": "bubble", "size": "mega", "body": {"type": "box", "layout": "vertical", "spacing": "xs",
                                                         "contents": body},
              "footer": _qw_footer(footer)}
    return _flex("⚙️ ตั้งค่าใบเสนอราคา", bubble)


def quote_created_card(q: dict[str, Any], buttons: dict[str, str], web_url: str | None) -> dict[str, Any]:
    t = q.get("totals") or {}
    items = q.get("items") or []
    body: list[dict[str, Any]] = [
        _txt("✅ ออกใบเสนอราคาแล้ว", weight="bold", size="lg", color=BRAND),
        _txt(f"{q.get('quote_no')} · สถานะ: {q.get('status_label') or 'ร่าง'}", size="sm", weight="bold", color=DARK,
             margin="xs"),
        _txt("👤 ลูกค้า: " + _short_text(_quote_customer_name(q), 60), size="sm", color=DARK),
        _txt(f"📅 วันที่ {q.get('issue_date') or '-'} · ยืนราคาถึง {q.get('valid_until') or '-'}", size="xxs",
             color=MUTED),
        {"type": "separator", "margin": "md"},
    ]
    for idx, it in enumerate(items[:8], 1):
        body.append(_quote_item_line(idx, it))
    if len(items) > 8:
        body.append(_txt(f"… และอีก {len(items) - 8} รายการ (ดูครบในหน้าเว็บ/PDF)", size="xxs", color=MUTED,
                         margin="sm"))
    body.append({"type": "separator", "margin": "md"})
    body.extend(_quote_totals_rows(t))
    if q.get("notes"):
        body.append(_txt("📝 " + _short_text(q.get("notes"), 120), size="xxs", color=MUTED, margin="sm"))
    footer = [
        _qw_btn("🔗 สร้างลิงก์ส่งลูกค้า", data=buttons.get("share"), style="primary"),
        (_qw_btn("📱 QR พร้อมเพย์", data=buttons.get("promptpay")) if buttons.get("promptpay") else None),
        _qw_btn("📄 เปิดดู/พิมพ์ PDF", uri=web_url) if web_url else None,
        (_qw_btn("📨 ทำเครื่องหมายส่งแล้ว", data=buttons.get("sent"))
         if q.get("status") == "draft" and buttons.get("sent") else None),
        (_qw_btn("✅ อนุมัติใบเสนอราคา", data=buttons.get("approve"), style="primary")
         if q.get("status") in ("draft", "sent") and buttons.get("approve") else None),
        (uo30_btn("❌ ไม่อนุมัติใบเสนอราคา", data=buttons.get("reject"), style="link", color=DANGER)
         if q.get("status") in ("draft", "sent") and buttons.get("reject") else None),
        _qw_btn("📑 รายการใบเสนอราคา", text="ใบเสนอราคา"),
        _qw_btn("➕ สร้างใบเสนอราคาใหม่", text="สร้างใบเสนอราคา"),
    ]
    bubble = {"type": "bubble", "size": "mega", "body": {"type": "box", "layout": "vertical", "spacing": "xs",
                                                         "contents": body},
              "footer": _qw_footer(footer)}
    return _flex(f"✅ ใบเสนอราคา {q.get('quote_no')}", bubble)


# ================================================================== UO-30: Admin approval queue & LINE doc wizards
def uo30_btn(label: str, *, data: str | None = None, text: str | None = None, uri: str | None = None,
             style: str = "secondary", color: str | None = None, display_text: str | None = None) -> dict[str, Any]:
    lbl = _short_text(label, 20)
    if uri:
        act: dict[str, Any] = {"type": "uri", "label": lbl, "uri": uri}
    elif data:
        act = {"type": "postback", "label": lbl, "data": data}
        if display_text:
            act["displayText"] = _short_text(display_text, 60)
    else:
        act = {"type": "message", "label": lbl, "text": text or label}
    b: dict[str, Any] = {"type": "button", "style": style, "height": "sm", "action": act}
    if color:
        b["color"] = color
    elif style == "primary":
        b["color"] = BRAND
    return b


def approval_summary_card(
    counts: dict[str, int],
    total: int,
    filter_key: str = "all",
    filter_buttons: list[dict[str, Any]] | None = None,
    web_url: str | None = None,
) -> dict[str, Any]:
    """Summary bubble for the centralized LINE Admin Approval Center (รออนุมัติ)."""
    labels = [
        ("expense_pending", "🧾 เบิกค่าใช้จ่าย (รออนุมัติ)"),
        ("expense_reimburse", "💰 เบิกค่าใช้จ่าย (รอจ่ายคืน)"),
        ("quote", "📄 ใบเสนอราคา (ร่าง/ส่งแล้ว)"),
        ("po", "📦 ใบสั่งซื้อ PO (ร่าง)"),
        ("stocktake", "🧮 รอบตรวจนับสต็อก (รออนุมัติ)"),
        ("rma", "↩️ รับคืนสินค้า RMA (รอตรวจ/ปิด)"),
        ("ocr", "🔍 สแกนเอกสาร OCR (รอตรวจ)"),
    ]
    if total == 0:
        body: list[dict[str, Any]] = [
            _txt("📋 ศูนย์อนุมัติ (แอดมิน)", weight="bold", size="lg", color=BRAND),
            {"type": "separator", "margin": "md"},
            _txt("🎉 ไม่มีรายการรออนุมัติในขณะนี้", size="sm", weight="bold", color="#059669", margin="md"),
            _txt("ทุกรายการเบิกค่าใช้จ่าย ใบเสนอราคา PO รอบนับสต็อก รับคืน และสแกนเอกสารเรียบร้อยแล้ว",
                 size="xs", color=MUTED, margin="xs"),
        ]
    else:
        body = [
            _txt("📋 ศูนย์อนุมัติ (แอดมิน)", weight="bold", size="lg", color=BRAND),
            _txt(f"พบรายการรอดำเนินการทั้งหมด {total} รายการ", size="sm", weight="bold", color=DARK, margin="xs"),
            {"type": "separator", "margin": "md"},
        ]
        for key, lbl in labels:
            n = int(counts.get(key) or 0)
            if n > 0:
                body.append(_kv_row(lbl, f"{n} รายการ", bold=True, color=BRAND if n > 0 else MUTED))
        if filter_key and filter_key != "all":
            body.append(_txt(f"กำลังแสดงเฉพาะหมวด: {filter_key}", size="xxs", color="#0284C7", margin="sm"))
        body.append(_txt("กดปุ่มด้านล่างในการ์ดแต่ละรายการเพื่ออนุมัติหรือปฏิเสธได้ทันที",
                         size="xxs", color=MUTED, margin="sm"))

    footer: list[dict[str, Any]] = []
    if filter_buttons:
        for b in filter_buttons[:6]:
            if b:
                footer.append(b)
    footer.append(uo30_btn("🔄 รีเฟรชคิวรออนุมัติ", text="รออนุมัติ"))
    if web_url and web_url.startswith("https://"):
        footer.append(uo30_btn("🌐 เปิดหน้าจัดการเบิก", uri=web_url, style="link"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "spacing": "xs", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(f"📋 ศูนย์อนุมัติ ({total} รายการ)", bubble)


def approval_queue_carousel(items: list[dict[str, Any]], max_bytes: int = 28500) -> dict[str, Any] | None:
    """Actionable carousel of pending approval items, strictly guarded under 30KB UTF-8."""
    import json

    bubbles: list[dict[str, Any]] = []
    for it in items[:8]:
        body: list[dict[str, Any]] = [
            _txt(_short_text(str(it.get("badge") or "รออนุมัติ"), 32),
                 size="xxs", weight="bold", color=str(it.get("badge_color") or BRAND)),
            _txt(_short_text(str(it.get("title") or "-"), 50),
                 size="md", weight="bold", color=DARK, margin="xs"),
        ]
        if it.get("subtitle"):
            body.append(_txt(_short_text(str(it["subtitle"]), 70), size="xs", color=MUTED, margin="xs"))
        body.append({"type": "separator", "margin": "sm"})
        for k, v in (it.get("rows") or [])[:5]:
            body.append(_kv_row(_short_text(str(k), 22), _short_text(str(v), 60)))
        btns = [b for b in (it.get("buttons") or [])[:4] if b]
        bub: dict[str, Any] = {
            "type": "bubble",
            "size": "kilo",
            "body": {"type": "box", "layout": "vertical", "spacing": "xs", "contents": body},
        }
        if btns:
            bub["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": btns}
        bubbles.append(bub)

    if not bubbles:
        return None

    # Enforce strict < 30KB Flex payload budget
    while len(bubbles) > 1:
        cand = _flex(f"📋 รายการรออนุมัติ ({len(bubbles)} รายการ)", {"type": "carousel", "contents": bubbles})
        if len(json.dumps(cand, ensure_ascii=False).encode("utf-8")) <= max_bytes:
            return cand
        bubbles.pop()
    return _flex("📋 รายการรออนุมัติ (1 รายการ)", {"type": "carousel", "contents": bubbles})


def approval_result_card(
    title: str,
    subtitle: str,
    rows: list[tuple[str, str]],
    *,
    color: str = BRAND,
    extra_buttons: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: list[dict[str, Any]] = [
        _txt(_short_text(title, 60), weight="bold", size="md", color=color),
        _txt(_short_text(subtitle, 80), size="xs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "md"},
    ]
    for k, v in rows[:6]:
        body.append(_kv_row(_short_text(k, 24), _short_text(v, 70)))
    footer: list[dict[str, Any]] = [b for b in (extra_buttons or []) if b]
    footer.append(uo30_btn("📋 ดูคิวรออนุมัติต่อ", text="รออนุมัติ", style="primary"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "spacing": "xs", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(_short_text(title, 60), bubble)


def doc_wizard_card(
    title: str,
    step_label: str,
    hint: str,
    *,
    rows: list[tuple[str, str]] | None = None,
    quick_buttons: list[dict[str, Any]] | None = None,
    primary_button: dict[str, Any] | None = None,
    cancel_data: str | None = None,
) -> dict[str, Any]:
    body: list[dict[str, Any]] = [
        _txt(_short_text(title, 60), weight="bold", size="lg", color=BRAND),
        _txt(_short_text(step_label, 60), size="xs", weight="bold", color="#0284C7", margin="xs"),
        {"type": "separator", "margin": "md"},
    ]
    for k, v in (rows or [])[:8]:
        body.append(_kv_row(_short_text(k, 24), _short_text(v, 70)))
    if rows:
        body.append({"type": "separator", "margin": "md"})
    body.append(_txt(hint, size="xs", color=DARK, margin="sm"))

    footer: list[dict[str, Any]] = []
    if primary_button:
        footer.append(primary_button)
    for b in (quick_buttons or [])[:6]:
        if b:
            footer.append(b)
    if cancel_data:
        footer.append(uo30_btn("❌ ยกเลิก", data=cancel_data, style="link", color=DANGER))
    else:
        footer.append(uo30_btn("❌ ยกเลิก", text="ยกเลิก", style="link", color=DANGER))

    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "spacing": "xs", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(_short_text(f"{title} ({step_label})", 80), bubble)


def doc_created_card(
    title: str,
    subtitle: str,
    rows: list[tuple[str, str]],
    *,
    buttons: list[dict[str, Any]] | None = None,
    web_url: str | None = None,
    web_label: str = "📄 เปิดบนเว็บ",
) -> dict[str, Any]:
    body: list[dict[str, Any]] = [
        _txt(_short_text(title, 60), weight="bold", size="lg", color=BRAND),
        _txt(_short_text(subtitle, 80), size="xs", weight="bold", color=DARK, margin="xs"),
        {"type": "separator", "margin": "md"},
    ]
    for k, v in rows[:10]:
        body.append(_kv_row(_short_text(k, 24), _short_text(v, 80)))
    footer: list[dict[str, Any]] = [b for b in (buttons or []) if b]
    if web_url and web_url.startswith("https://"):
        footer.append(uo30_btn(web_label, uri=web_url, style="link"))
    footer.append(uo30_btn("☰ เมนู", text="เมนู"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "spacing": "xs", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(_short_text(title, 60), bubble)


# ================================================================== UO-34: PromptPay QR (locked amount)
def promptpay_qr_card(
    *,
    amount_text: str,
    promptpay_id_display: str,
    account_name: str = "",
    target_type_label: str = "",
    ref_label: str = "",
    qr_image_url: str | None = None,
    image_only_postback: str | None = None,
    web_url: str | None = None,
    web_label: str = "📄 เปิดหน้าเว็บ",
    image_error: str | None = None,
) -> dict[str, Any]:
    """LINE Flex card showing a PromptPay QR with locked exact THB amount."""
    is_https = bool(qr_image_url and qr_image_url.lower().startswith("https://") and len(qr_image_url) <= 2000)
    body: list[dict[str, Any]] = [
        _txt("📱 QR พร้อมเพย์ (ล็อกยอดอัตโนมัติ)", size="xs", weight="bold", color="#003D6A"),
        _txt(f"{amount_text} บาท", size="xxl", weight="bold", color="#003D6A", margin="xs"),
        _txt("✅ ยอดเงินใส่ให้อัตโนมัติ ลูกค้าไม่ต้องพิมพ์เอง", size="xs", color="#15803D", weight="bold", margin="xs"),
        {"type": "separator", "margin": "md"},
    ]
    rows: list[tuple[str, str]] = []
    if account_name:
        rows.append(("บัญชีรับเงิน", account_name))
    id_val = f"{promptpay_id_display} ({target_type_label})" if target_type_label else promptpay_id_display
    rows.append(("พร้อมเพย์", id_val))
    if ref_label:
        rows.append(("อ้างอิง", ref_label))
    for k, v in rows:
        body.append({
            "type": "box",
            "layout": "baseline",
            "spacing": "sm",
            "margin": "sm",
            "contents": [
                _txt(k, size="xs", color=MUTED, flex=3),
                _txt(_short_text(v, 90), size="sm", weight="bold", color="#111827", flex=7, wrap=True),
            ],
        })
    if not is_https:
        body.append(_txt(
            "หมายเหตุ: " + (
                "ไม่สามารถแสดงรูป QR ได้ เนื่องจากลิงก์รูปยาวเกินที่ LINE รองรับ กรุณาย่อหมายเหตุแล้วสร้าง QR ใหม่"
                if qr_image_url and len(qr_image_url) > 2000 else
                "ไม่สามารถแสดงรูป QR ได้ เนื่องจากลิงก์รูปไม่ใช่ https กรุณาแจ้งผู้ดูแลระบบตรวจสอบที่อยู่เว็บของบอท"
                if qr_image_url else
                image_error or "ไม่สามารถแสดงรูป QR ได้ เนื่องจากระบบยังไม่ทราบที่อยู่เว็บสาธารณะของบอท กรุณาให้ผู้ดูแลระบบตั้งค่า PUBLIC_BASE_URL"
            ),
            size="xxs", color="#B45309", margin="md", wrap=True,
        ))
    else:
        body.append(_txt("แตะที่รูป QR เพื่อเปิดภาพขนาดเต็มหรือบันทึกรูปส่งลูกค้า", size="xxs", color=MUTED, margin="md", wrap=True))

    footer: list[dict[str, Any]] = []
    if is_https and image_only_postback:
        footer.append(uo30_btn(
            "🖼️ ส่งรูป QR อย่างเดียว",
            data=image_only_postback,
            style="primary",
            color="#003D6A",
            display_text=f"ส่งรูป QR พร้อมเพย์ {amount_text} บาท",
        ))
    if web_url and web_url.lower().startswith("https://"):
        footer.append(uo30_btn(web_label, uri=web_url, style="secondary"))

    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    if is_https and qr_image_url:
        bubble["hero"] = {
            "type": "image",
            "url": qr_image_url,
            "size": "full",
            "aspectRatio": "1:1",
            "aspectMode": "fit",
            "backgroundColor": "#FFFFFF",
        }
        if len(qr_image_url) <= 1000:
            bubble["hero"]["action"] = {"type": "uri", "label": "เปิดรูป QR", "uri": qr_image_url}
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    alt = f"📱 QR พร้อมเพย์ {amount_text} บาท" + (f" ({ref_label})" if ref_label else "")
    return _flex(alt, bubble)


def promptpay_setup_card(
    cfg: dict[str, Any],
    *,
    title: str = "⚙️ ตั้งค่าพร้อมเพย์รับเงิน",
    note: str | None = None,
    web_url: str | None = None,
) -> dict[str, Any]:
    """Status / setup-guide card for PromptPay configuration."""
    configured = bool(cfg.get("configured"))
    enabled = bool(cfg.get("enabled"))
    status_txt = "✅ เปิดใช้งานแล้ว" if configured else ("⏸️ ปิดใช้งานชั่วคราว" if cfg.get("promptpay_id") and not enabled else "⚠️ ยังไม่ได้ตั้งค่า")
    status_col = "#15803D" if configured else "#B45309"
    body: list[dict[str, Any]] = [
        _txt(title, size="md", weight="bold", color="#003D6A"),
        _txt(status_txt, size="sm", weight="bold", color=status_col, margin="xs"),
    ]
    if note:
        body.append(_txt(note, size="xs", color="#374151", margin="sm", wrap=True))
    body.append({"type": "separator", "margin": "md"})
    if cfg.get("promptpay_id_display"):
        body.append(_txt(f"เลขพร้อมเพย์: {cfg['promptpay_id_display']} ({cfg.get('target_type_label') or ''})", size="sm", weight="bold", margin="sm", wrap=True))
    if cfg.get("promptpay_name"):
        body.append(_txt(f"ชื่อบัญชี: {cfg['promptpay_name']}", size="sm", margin="xs", wrap=True))
    body.append({"type": "separator", "margin": "md"})
    body.append(_txt("วิธีตั้งค่า (เฉพาะผู้ดูแลระบบ):", size="xs", weight="bold", color=MUTED, margin="sm"))
    body.append(_txt("• ตั้งพร้อมเพย์ 0812345678 | ชื่อบัญชี", size="xs", color="#111827", margin="xs", wrap=True))
    body.append(_txt("• ตั้งพร้อมเพย์ 0115560005354 | ชื่อบริษัท", size="xs", color="#111827", margin="xs", wrap=True))
    body.append(_txt("• QR ร้านค้า (K SHOP / แม่มณี ฯลฯ): ตั้งพร้อมเพย์ <วางโค้ด QR ที่ขึ้นต้นด้วย 000201> | ชื่อบัญชี", size="xs", color="#111827", margin="xs", wrap=True))
    body.append(_txt("• ปิดใช้งาน: ตั้งพร้อมเพย์ ปิด", size="xs", color="#111827", margin="xs", wrap=True))
    body.append(_txt("วิธีสร้าง QR ล็อกยอด: พร้อมเพย์ 1500.50 [หมายเหตุ]", size="xs", color="#003D6A", weight="bold", margin="sm", wrap=True))
    footer: list[dict[str, Any]] = []
    if web_url and web_url.lower().startswith("https://"):
        footer.append(uo30_btn("⚙️ ตั้งค่าบนหน้าเว็บ", uri=web_url, style="primary", color="#003D6A"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex(title, bubble)


# ================================================================== UO-39: Field-Sales Attendance Flex Cards
def _att_uri_btn(label: str, uri: str, *, style: str = "primary", color: str | None = None) -> dict[str, Any]:
    btn: dict[str, Any] = {
        "type": "button",
        "style": style,
        "height": "sm",
        "action": {"type": "uri", "label": _short_text(label, 20), "uri": uri},
    }
    if color and style == "primary":
        btn["color"] = color
    return btn


def _att_msg_btn(label: str, text: str, *, style: str = "secondary") -> dict[str, Any]:
    return {
        "type": "button",
        "style": style,
        "height": "sm",
        "action": {"type": "message", "label": _short_text(label, 20), "text": text},
    }


def _att_url_with_type(base_url: str, checkin_type: str) -> str:
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}type={checkin_type}"


def attendance_menu_card(
    user: dict[str, Any],
    checkin_url: str | None,
    today_records: list[dict[str, Any]],
    *,
    default_type: str = "",
) -> dict[str, Any]:
    """Card with direct buttons for เข้างาน / เช็คอินลูกค้า / ออกงาน using live GPS LIFF page."""
    from app import attendance as _att

    name = str(user.get("full_name") or user.get("username") or "พนักงาน")
    body: list[dict[str, Any]] = [
        _txt(
            {
                "clock_in": "🟢 ลงเวลาเข้างาน",
                "visit": "📍 เช็คอินลูกค้า",
                "clock_out": "🔴 ลงเวลาออกงาน / เช็คเอาท์",
            }.get(default_type, "🕘 ลงเวลา / เช็คอินนอกสถานที่"),
            size="md", weight="bold", color="#0F766E",
        ),
        _txt(f"ผู้ใช้งาน: {name}", size="xs", color=MUTED, margin="xs"),
        _txt(
            "🔒 จับพิกัด GPS จริงจากมือถือ + แนบรูปถ่าย 1–3 รูป\nไม่สามารถย้ายหมุดหรือเลือกสถานที่เองได้",
            size="xs", color="#374151", margin="sm", wrap=True,
        ),
    ]
    if today_records:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt(f"วันนี้บันทึกการลงเวลาแล้ว {len(today_records)} ครั้ง:", size="xs", weight="bold", color="#0F766E", margin="sm"))
        for r in today_records[:4]:
            hhmm = _att.format_hhmm(r.get("server_ts"))
            tlabel = r.get("checkin_type_label") or r.get("checkin_type") or ""
            area = r.get("area_label") or ""
            cust = f" · {r['customer_name']}" if r.get("customer_name") else ""
            body.append(_txt(f"• {hhmm} น. {tlabel} ({area}){cust}", size="xs", color="#111827", margin="xs", wrap=True))
    else:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("วันนี้ยังไม่มีประวัติลงเวลา", size="xs", color=MUTED, margin="sm"))

    footer: list[dict[str, Any]] = []
    if checkin_url and checkin_url.lower().startswith("https://"):
        if default_type == "clock_out":
            footer.append(_att_uri_btn("🔴 ลงเวลาออกงาน", _att_url_with_type(checkin_url, "clock_out"), style="primary", color="#DC2626"))
            footer.append(_att_uri_btn("📍 เช็คอินลูกค้า", _att_url_with_type(checkin_url, "visit"), style="secondary"))
            footer.append(_att_uri_btn("🟢 ลงเวลาเข้างาน", _att_url_with_type(checkin_url, "clock_in"), style="secondary"))
        elif default_type == "visit":
            footer.append(_att_uri_btn("📍 เช็คอินลูกค้า", _att_url_with_type(checkin_url, "visit"), style="primary", color="#0284C7"))
            footer.append(_att_uri_btn("🟢 ลงเวลาเข้างาน", _att_url_with_type(checkin_url, "clock_in"), style="secondary"))
            footer.append(_att_uri_btn("🔴 ลงเวลาออกงาน", _att_url_with_type(checkin_url, "clock_out"), style="secondary"))
        else:
            footer.append(_att_uri_btn("🟢 ลงเวลาเข้างาน", _att_url_with_type(checkin_url, "clock_in"), style="primary", color="#059669"))
            footer.append(_att_uri_btn("📍 เช็คอินลูกค้า", _att_url_with_type(checkin_url, "visit"), style="primary", color="#0284C7"))
            footer.append(_att_uri_btn("🔴 ลงเวลาออกงาน", _att_url_with_type(checkin_url, "clock_out"), style="primary", color="#DC2626"))
    else:
        body.append(_txt("⚠️ ระบบยังไม่ได้ตั้งค่า LIFF / URL เว็บ กรุณาแจ้งผู้ดูแลระบบ", size="xs", color="#DC2626", margin="sm", wrap=True))
    footer.append(_att_msg_btn("📜 ประวัติลงเวลา", "ประวัติลงเวลา", style="secondary"))

    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    alt_text = {
        "clock_in": "🟢 ลงเวลาเข้างาน GPS",
        "visit": "📍 เช็คอินลูกค้า GPS",
        "clock_out": "🔴 ลงเวลาออกงาน / เช็คเอาท์ GPS",
    }.get(default_type, "ลงเวลา / เช็คอิน GPS")
    return _flex(alt_text, bubble)


def attendance_location_rejected_card(checkin_url: str | None) -> dict[str, Any]:
    """Reply when a user sends a LINE location share instead of using the live GPS check-in button."""
    body: list[dict[str, Any]] = [
        _txt("⛔ ไม่รับการแชร์โลเคชันในแชต LINE", size="md", weight="bold", color="#DC2626"),
        _txt(
            "ระบบลงเวลาไม่อนุญาตให้ส่งหมุดตำแหน่งผ่านแชต LINE เพราะสามารถเลือกหรือย้ายหมุดเองได้\n\n"
            "กรุณากดปุ่มด้านล่างเพื่อเปิดหน้าเช็คอินด้วย GPS จริงจากมือถือ พร้อมถ่ายรูป 1–3 รูปครับ",
            size="sm", color="#111827", margin="sm", wrap=True,
        ),
    ]
    footer: list[dict[str, Any]] = []
    if checkin_url and checkin_url.lower().startswith("https://"):
        footer.append(_att_uri_btn("🕘 เปิดหน้าเช็คอิน GPS", checkin_url, style="primary", color="#0F766E"))
    footer.append(_att_msg_btn("🕘 เมนูลงเวลา", "ลงเวลา", style="secondary"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex("กรุณาเช็คอินผ่านปุ่ม GPS จริง", bubble)


def attendance_confirmation_card(rec: dict[str, Any], *, is_admin_alert: bool = False) -> dict[str, Any]:
    """Flex confirmation card sent to user (and optionally admins) after GPS check-in."""
    from app import attendance as _att

    ctype = str(rec.get("checkin_type") or "")
    tlabel = str(rec.get("checkin_type_label") or _att.CHECKIN_TYPES.get(ctype, ctype))
    header_color = {"clock_in": "#059669", "visit": "#0284C7", "clock_out": "#DC2626"}.get(ctype, "#0F766E")
    action = {
        "clock_in": "ลงเวลาเข้างาน",
        "visit": "เช็คอินลูกค้า",
        "clock_out": "ลงเวลาออกงาน / เช็คเอาท์",
    }.get(ctype)
    if action:
        title = f"🔔 แจ้งเตือน{action}" if is_admin_alert else f"✅ บันทึก{action}สำเร็จ"
    else:
        title = f"🔔 แจ้งเตือนการลงเวลา · {tlabel}" if is_admin_alert else f"✅ บันทึก{tlabel}สำเร็จ"
    photos = rec.get("photos") or []
    first_photo = str(photos[0].get("url") or "") if photos else ""
    has_hero = first_photo.lower().startswith("https://") and len(first_photo) <= 1000

    body: list[dict[str, Any]] = [
        _txt(title, size="md", weight="bold", color=header_color),
        _txt(f"รหัส: {rec.get('att_id') or '-'} · {_att.format_thai_dt(rec.get('server_ts'))}", size="xs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "sm"},
        _txt(f"👤 {rec.get('full_name') or rec.get('username') or '-'}", size="sm", weight="bold", margin="sm", wrap=True),
        _txt(f"📍 พื้นที่: {rec.get('area_label') or '-'} · {rec.get('province') or '-'}", size="xs", color="#0F766E", weight="bold", margin="xs", wrap=True),
        _txt(f"🗺️ {_short_text(rec.get('address') or '-', 160)}", size="xs", color="#374151", margin="xs", wrap=True),
        _txt(f"🎯 พิกัด: {rec.get('lat')}, {rec.get('lng')} (±{rec.get('accuracy_m')} ม.) · รูป {len(photos)} ภาพ", size="xxs", color=MUTED, margin="xs", wrap=True),
    ]
    if rec.get("customer_name"):
        body.append(_txt(f"🏪 ลูกค้า/สถานที่: {_short_text(rec['customer_name'], 100)}", size="xs", color="#111827", margin="xs", wrap=True))
    if rec.get("note"):
        body.append(_txt(f"📝 หมายเหตุ: {_short_text(rec['note'], 140)}", size="xs", color="#374151", margin="xs", wrap=True))

    flags = rec.get("flags") or []
    if flags:
        fl_txt = ", ".join(_att.FLAG_LABELS.get(f, f) for f in flags)
        body.append(_txt(f"⚠️ ธงตรวจสอบ: {fl_txt}", size="xs", color="#DC2626", weight="bold", margin="sm", wrap=True))

    footer: list[dict[str, Any]] = []
    maps_url = str(rec.get("maps_url") or "")
    if maps_url.lower().startswith("https://"):
        footer.append(_att_uri_btn("🗺️ เปิดดูใน Google Maps", maps_url, style="primary", color=header_color))
    if not is_admin_alert:
        footer.append(_att_msg_btn("📜 ประวัติลงเวลา", "ประวัติลงเวลา", style="secondary"))

    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    if has_hero:
        bubble["hero"] = {
            "type": "image",
            "url": first_photo,
            "size": "full",
            "aspectRatio": "16:10",
            "aspectMode": "cover",
        }
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex(f"{title} ({rec.get('full_name') or ''})", bubble)


def attendance_history_card(
    user: dict[str, Any],
    records: list[dict[str, Any]],
    daily_summary: list[dict[str, Any]],
    checkin_url: str | None,
) -> dict[str, Any]:
    """User's own recent attendance history & daily hours."""
    from app import attendance as _att

    name = str(user.get("full_name") or user.get("username") or "พนักงาน")
    body: list[dict[str, Any]] = [
        _txt("📜 ประวัติลงเวลาของฉัน", size="md", weight="bold", color="#0F766E"),
        _txt(f"ผู้ใช้งาน: {name}", size="xs", color=MUTED, margin="xs"),
    ]
    if daily_summary:
        body.append({"type": "separator", "margin": "sm"})
        body.append(_txt("สรุปรายวันล่าสุด:", size="xs", weight="bold", color="#0F766E", margin="sm"))
        for d in daily_summary[:5]:
            body.append(_txt(
                f"• {d['date_bkk']}: เข้า {d['first_in_hhmm']} · ออก {d['last_out_hhmm']} · {d['hours_label']} (เยี่ยม {d['visit_count']})",
                size="xs", color="#111827", margin="xs", wrap=True,
            ))
    if records:
        body.append({"type": "separator", "margin": "sm"})
        body.append(_txt("ประวัติลงเวลาล่าสุด:", size="xs", weight="bold", color=MUTED, margin="sm"))
        for r in records[:5]:
            dt_s = _att.format_thai_dt(r.get("server_ts"))
            tlabel = r.get("checkin_type_label") or r.get("checkin_type") or ""
            area = r.get("area_label") or ""
            body.append(_txt(f"• {dt_s} · {tlabel} ({area})", size="xxs", color="#374151", margin="xs", wrap=True))
    else:
        body.append({"type": "separator", "margin": "sm"})
        body.append(_txt("ยังไม่มีประวัติลงเวลา", size="sm", color=MUTED, margin="sm"))

    footer: list[dict[str, Any]] = []
    if checkin_url and checkin_url.lower().startswith("https://"):
        footer.append(_att_uri_btn("🕘 ลงเวลา / เช็คอิน", checkin_url, style="primary", color="#0F766E"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex("ประวัติลงเวลาของฉัน", bubble)


def attendance_report_card(
    title: str,
    daily_summary: list[dict[str, Any]],
    records: list[dict[str, Any]],
    web_url: str | None,
) -> dict[str, Any]:
    """Admin attendance report card in LINE."""
    bkk_cnt = sum(1 for r in records if r.get("area") == "bkk_metro")
    upc_cnt = sum(1 for r in records if r.get("area") == "upcountry")
    flag_cnt = sum(1 for r in records if (r.get("flags") or []))

    body: list[dict[str, Any]] = [
        _txt(f"📊 {title}", size="md", weight="bold", color="#0F766E"),
        _txt(
            f"รวม {len(records)} ครั้ง · กทม./ปริมณฑล {bkk_cnt} · ต่างจังหวัด {upc_cnt}"
            + (f" · ⚠️ ต้องสงสัย {flag_cnt}" if flag_cnt else ""),
            size="xs", color="#374151", margin="xs", wrap=True,
        ),
        {"type": "separator", "margin": "sm"},
    ]
    if daily_summary:
        for d in daily_summary[:10]:
            fl = f" ⚠️{d['flag_count']}" if d.get("flag_count") else ""
            body.append(_txt(
                f"• {d['full_name']} ({d['date_bkk']}): เข้า {d['first_in_hhmm']} ออก {d['last_out_hhmm']} "
                f"({d['hours_label']}) · เยี่ยม {d['visit_count']} · {d['area_summary']}{fl}",
                size="xs", color="#111827", margin="xs", wrap=True,
            ))
        if len(daily_summary) > 10:
            body.append(_txt(f"... และอีก {len(daily_summary) - 10} รายการ (ดูทั้งหมดบนหน้าเว็บ)", size="xxs", color=MUTED, margin="sm"))
    else:
        body.append(_txt("ไม่พบรายการลงเวลาในช่วงที่เลือก", size="sm", color=MUTED, margin="sm"))

    footer: list[dict[str, Any]] = []
    if web_url and web_url.lower().startswith("https://"):
        footer.append(_att_uri_btn("🌐 เปิดรายงานเต็มบนเว็บ", web_url, style="primary", color="#0F766E"))
    footer.append(_att_msg_btn("📅 รายงานเดือนนี้", "รายงานลงเวลา เดือนนี้", style="secondary"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(title, bubble)


# ================================================================== UO-43 / UO-44 / Promotions Flex Cards
def _fmt_baht_short(val: float | int | None) -> str:
    n = float(val or 0)
    if abs(n - round(n)) < 0.005:
        return f"{int(round(n)):,}"
    return f"{n:,.2f}"


def trip_plan_day_card(
    title: str,
    date_label: str,
    plans: list[dict[str, Any]],
    *,
    trips_url: str | None = None,
    checkin_url: str | None = None,
) -> dict[str, Any]:
    """Compact LINE Flex card showing a salesperson's trip plans for a day."""
    body: list[dict[str, Any]] = [
        _txt(f"🗓️ {title}", size="md", weight="bold", color="#1D4ED8"),
        _txt(f"วันที่ {date_label} · รวม {len(plans)} แผน", size="xs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "sm"},
    ]
    if plans:
        status_icon = {
            "visited": "✅",
            "pending": "⏳",
            "upcoming": "📅",
            "not_visited": "❌",
            "cancelled": "🚫",
        }
        for p in plans[:8]:
            ic = status_icon.get(str(p.get("actual_status") or ""), "📅")
            tm = f"[{p['plan_time']}] " if p.get("plan_time") else ""
            cust = str(p.get("customer_name") or "-")[:55]
            prov = str(p.get("province_area") or "")[:30]
            obj = str(p.get("objective") or "")[:60]
            body.append(_txt(
                f"{ic} {tm}{cust}" + (f" ({prov})" if prov else ""),
                size="sm", weight="bold", color="#111827", margin="sm", wrap=True,
            ))
            body.append(_txt(
                f"   เป้าหมาย: {obj} · {p.get('actual_label') or ''}",
                size="xs", color="#4B5563", margin="none", wrap=True,
            ))
        if len(plans) > 8:
            body.append(_txt(f"... และอีก {len(plans) - 8} รายการ (เปิดดูบนปฏิทิน)", size="xxs", color=MUTED, margin="sm"))
    else:
        body.append(_txt("ยังไม่มีแผนเดินทางในวันนี้ กดปุ่มด้านล่างเพื่อเปิดปฏิทินและเพิ่มแผนได้เลย", size="sm", color=MUTED, margin="md", wrap=True))

    footer: list[dict[str, Any]] = []
    if trips_url and trips_url.lower().startswith("https://"):
        footer.append(_att_uri_btn("🗓️ เปิดปฏิทินแผนเดินทาง", trips_url, style="primary", color="#1D4ED8"))
    if checkin_url and checkin_url.lower().startswith("https://"):
        footer.append(_att_uri_btn("📍 เช็คอินเข้าพบลูกค้า", checkin_url, style="secondary"))
    footer.append(_att_msg_btn("📅 แผนพรุ่งนี้", "แผนพรุ่งนี้", style="secondary"))

    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(f"{title} ({date_label})", bubble)


def _promo_price_line(promo: dict[str, Any]) -> str:
    parts: list[str] = []
    if promo.get("promo_price") is not None:
        parts.append(f"ราคาโปร {_fmt_baht_short(promo['promo_price'])} บ.")
    if promo.get("discount_pct") is not None:
        pct = float(promo["discount_pct"])
        pct_s = f"{int(pct)}" if abs(pct - round(pct)) < 0.01 else f"{pct:.1f}"
        parts.append(f"ลด {pct_s}%")
    return " · ".join(parts) or "ราคาพิเศษ"


def _bundle_money(v: Any) -> str:
    try:
        n = float(v or 0)
    except (TypeError, ValueError):
        n = 0.0
    return f"{n:,.0f}" if abs(n - round(n)) < 0.005 else f"{n:,.2f}"


def _bundle_pct(v: Any) -> str:
    try:
        n = float(v or 0)
    except (TypeError, ValueError):
        n = 0.0
    return f"{int(round(n))}" if abs(n - round(n)) < 0.05 else f"{n:.1f}"


def _bundle_hero(promo: dict[str, Any]) -> dict[str, Any] | None:
    cover = str(promo.get("cover_image") or "").strip()
    if str(promo.get("image_url") or "").strip() and cover.lower().startswith("https://"):
        return {"type": "image", "url": cover, "size": "full", "aspectRatio": "16:10", "aspectMode": "cover"}
    imgs = [str(u).strip() for u in (promo.get("collage_images") or []) if str(u).strip().lower().startswith("https://")][:4]
    if len(imgs) >= 2:
        def cell(u: str) -> dict[str, Any]:
            return {"type": "image", "url": u, "size": "full", "aspectRatio": "1:1", "aspectMode": "cover", "flex": 1}
        rows = [imgs[:2]] if len(imgs) < 4 else [imgs[:2], imgs[2:4]]
        if len(imgs) == 3:
            rows = [imgs[:2], imgs[2:]]
        return {
            "type": "box", "layout": "vertical", "spacing": "xs",
            "contents": [{"type": "box", "layout": "horizontal", "spacing": "xs",
                          "contents": [cell(u) for u in row]} for row in rows],
        }
    if cover.lower().startswith("https://"):
        return {"type": "image", "url": cover, "size": "full", "aspectRatio": "16:10", "aspectMode": "cover"}
    if imgs:
        return {"type": "image", "url": imgs[0], "size": "full", "aspectRatio": "16:10", "aspectMode": "cover"}
    return None


def _bundle_body_lines(promo: dict[str, Any]) -> list[dict[str, Any]]:
    b = promo.get("bundle") or {}
    lines: list[dict[str, Any]] = [
        _txt("📦 ชุดสินค้า", size="xxs", weight="bold", color="#7C3AED"),
        _txt(str(promo.get("title") or "โปรชุดสินค้า")[:60], size="md", weight="bold", color="#111827", margin="xs", wrap=True),
        _txt(f"ราคาชุด {_bundle_money(b.get('bundle_price'))} บ.", size="md", weight="bold", color="#DC2626", margin="xs"),
        _txt(
            f"ราคาปกติรวม {_bundle_money(b.get('normal_total'))} บ. · ประหยัด {_bundle_money(b.get('saving'))} บ. ({_bundle_pct(b.get('saving_pct'))}%)",
            size="xs", color="#059669", margin="xs", wrap=True,
        ),
        _txt(f"จัดได้ {int(b.get('available_sets') or 0):,} ชุด", size="xs", weight="bold", color="#1D4ED8", margin="xs"),
    ]
    if b.get("margin") is not None:
        lines.append(_txt(
            f"กำไรชุด {_bundle_money(b.get('margin'))} บ. ({_bundle_pct(b.get('margin_pct'))}%)",
            size="xxs", color="#6B7280", margin="xs",
        ))
    lines.append(_txt(f"📅 {promo.get('start_date')} ถึง {promo.get('end_date')}", size="xs", color=MUTED, margin="xs"))
    lines.append({"type": "separator", "margin": "sm"})
    items = b.get("items") or []
    for it in items[:5]:
        lines.append(_txt(
            f"• {str(it.get('name') or it.get('sku'))[:36]} x{int(it.get('qty') or 1)} "
            f"({_bundle_money(it.get('line_total'))} บ.)",
            size="xs", color="#374151", margin="xs", wrap=True,
        ))
    if len(items) > 5:
        lines.append(_txt(f"+ อีก {len(items) - 5} รายการ", size="xxs", color=MUTED, margin="xs"))
    if promo.get("conditions"):
        lines.append(_txt(f"เงื่อนไข: {str(promo['conditions'])[:110]}", size="xxs", color=MUTED, margin="sm", wrap=True))
    return lines


def promotions_carousel_card(
    promos: list[dict[str, Any]],
    *,
    promos_url: str | None = None,
) -> dict[str, Any]:
    """LINE Flex carousel of active promotions (capped to 6 bubbles, guaranteed < 30KB)."""
    if not promos:
        footer = []
        if promos_url and promos_url.lower().startswith("https://"):
            footer.append(_att_uri_btn("🌐 เปิดหน้าโปรโมชั่นบนเว็บ", promos_url, style="primary", color="#DC2626"))
        bubble: dict[str, Any] = {
            "type": "bubble",
            "body": {
                "type": "box", "layout": "vertical", "contents": [
                    _txt("🔥 สินค้าโปรโมชั่น", size="md", weight="bold", color="#DC2626"),
                    _txt("ยังไม่มีโปรโมชั่นที่กำลังจัดอยู่ในขณะนี้", size="sm", color=MUTED, margin="md", wrap=True),
                ],
            },
        }
        if footer:
            bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
        return _flex("สินค้าโปรโมชั่น", bubble)

    bubbles: list[dict[str, Any]] = []
    for pr in promos[:6]:
        if pr.get("is_bundle"):
            bb: dict[str, Any] = {
                "type": "bubble",
                "size": "kilo",
                "body": {"type": "box", "layout": "vertical", "contents": _bundle_body_lines(pr)},
            }
            hero = _bundle_hero(pr)
            if hero:
                bb["hero"] = hero
            if promos_url and promos_url.lower().startswith("https://"):
                bb["footer"] = {
                    "type": "box", "layout": "vertical",
                    "contents": [_att_uri_btn("ดูรายละเอียดโปรโมชั่น", promos_url, style="primary", color="#DC2626")],
                }
            bubbles.append(bb)
            continue
        body: list[dict[str, Any]] = [
            _txt(str(pr.get("state_label") or "🔥 โปรโมชั่น"), size="xxs", weight="bold",
                 color="#DC2626" if pr.get("is_ending_soon") else "#059669"),
            _txt(str(pr.get("title") or "โปรโมชั่น")[:60], size="md", weight="bold", color="#111827", margin="xs", wrap=True),
            _txt(_promo_price_line(pr), size="sm", weight="bold", color="#DC2626", margin="xs", wrap=True),
            _txt(f"📅 {pr.get('start_date')} ถึง {pr.get('end_date')}", size="xs", color=MUTED, margin="xs"),
            {"type": "separator", "margin": "sm"},
        ]
        for prod in (pr.get("products") or [])[:4]:
            stk = ""
            if prod.get("available_qty") is not None:
                stk = f" · คงเหลือ {int(prod['available_qty']):,} {prod.get('unit') or ''}".strip()
            body.append(_txt(
                f"• {str(prod.get('name') or prod.get('sku'))[:40]} "
                f"({_fmt_baht_short(prod.get('final_price'))} บ.{stk})",
                size="xs", color="#374151", margin="xs", wrap=True,
            ))
        if len(pr.get("products") or []) > 4:
            body.append(_txt(f"+ อีก {len(pr['products']) - 4} รายการ", size="xxs", color=MUTED, margin="xs"))
        if pr.get("conditions"):
            body.append(_txt(f"เงื่อนไข: {str(pr['conditions'])[:110]}", size="xxs", color=MUTED, margin="sm", wrap=True))

        b: dict[str, Any] = {
            "type": "bubble",
            "size": "kilo",
            "body": {"type": "box", "layout": "vertical", "contents": body},
        }
        cover = str(pr.get("cover_image") or "").strip()
        if cover.lower().startswith("https://"):
            b["hero"] = {
                "type": "image", "url": cover, "size": "full",
                "aspectRatio": "16:10", "aspectMode": "cover",
            }
        if promos_url and promos_url.lower().startswith("https://"):
            b["footer"] = {
                "type": "box", "layout": "vertical",
                "contents": [_att_uri_btn("ดูรายละเอียดโปรโมชั่น", promos_url, style="primary", color="#DC2626")],
            }
        bubbles.append(b)

    if len(bubbles) == 1:
        return _flex("🔥 สินค้าโปรโมชั่นวันนี้", bubbles[0])
    return _flex(f"🔥 สินค้าโปรโมชั่น ({len(promos)} รายการ)", {"type": "carousel", "contents": bubbles})


def promo_blast_card(promo: dict[str, Any], *, promos_url: str | None = None) -> dict[str, Any]:
    """Single compact Flex bubble for immediate admin promo push."""
    res = promotions_carousel_card([promo], promos_url=promos_url)
    res["altText"] = f"📣 แจ้งเตือนโปรโมชั่น: {str(promo.get('title') or '')[:80]}"
    return res


def daily_sales_push_card(
    *,
    user_name: str,
    date_label: str,
    quote: str,
    sales_stats: dict[str, Any] | None = None,
    own_mtd: float | None = None,
    today_plans: list[dict[str, Any]] | None = None,
    promotions: list[dict[str, Any]] | None = None,
    trips_url: str | None = None,
    promos_url: str | None = None,
) -> dict[str, Any]:
    """Personalized daily 09:24 sales-motivation push (single compact Flex bubble, well under 30KB)."""
    body: list[dict[str, Any]] = [
        _txt(f"☀️ สวัสดีตอนเช้า คุณ{user_name[:32]}", size="md", weight="bold", color="#0F766E"),
        _txt(f"วัน{date_label} · บจก. เฮ้าส์ เซรามิก", size="xs", color=MUTED, margin="xs"),
        {
            "type": "box", "layout": "vertical", "margin": "md", "paddingAll": "10px",
            "backgroundColor": "#F0FDFA", "cornerRadius": "8px",
            "contents": [_txt(f"💬 {quote[:220]}", size="xs", color="#115E59", wrap=True, weight="bold")],
        },
    ]

    if sales_stats is not None:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt(f"📈 สรุปยอดขาย ({sales_stats.get('source_label') or 'ยอดขาย'})", size="xs", weight="bold", color="#1E3A8A", margin="sm"))
        body.append(_txt(
            f"• ยอดขายเมื่อวาน: {_fmt_baht_short(sales_stats.get('yesterday_sales'))} บาท",
            size="xs", color="#111827", margin="xs", wrap=True,
        ))
        body.append(_txt(
            f"• ยอดสะสมเดือนนี้ (บริษัท): {_fmt_baht_short(sales_stats.get('mtd_sales'))} บาท",
            size="xs", color="#111827", margin="xs", wrap=True,
        ))
        if own_mtd is not None and own_mtd > 0:
            body.append(_txt(
                f"• ยอดสะสมเดือนนี้ของคุณ: {_fmt_baht_short(own_mtd)} บาท",
                size="xs", weight="bold", color="#059669", margin="xs", wrap=True,
            ))
        y_cats = sales_stats.get("yesterday_categories") or []
        if y_cats:
            cat_line = " · ".join(f"{str(c['name'])[:18]} {_fmt_baht_short(c['amount'])}" for c in y_cats[:3])
            body.append(_txt(f"• แยกหมวดเมื่อวาน: {cat_line}", size="xxs", color=MUTED, margin="xs", wrap=True))

    if today_plans is not None:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt(f"🗓️ แผนเข้าพบลูกค้าวันนี้ ({len(today_plans)} นัด)", size="xs", weight="bold", color="#1D4ED8", margin="sm"))
        if today_plans:
            for p in today_plans[:4]:
                tm = f"{p['plan_time']} " if p.get("plan_time") else ""
                body.append(_txt(
                    f"• {tm}{str(p.get('customer_name') or '')[:42]} ({str(p.get('province_area') or '')[:22]})",
                    size="xs", color="#374151", margin="xs", wrap=True,
                ))
            if len(today_plans) > 4:
                body.append(_txt(f"  + อีก {len(today_plans) - 4} นัดหมาย", size="xxs", color=MUTED))
        else:
            body.append(_txt("ยังไม่มีแผนวันนี้ — กดเพิ่มแผนได้ในปฏิทินครับ", size="xs", color=MUTED, margin="xs"))

    if promotions:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt(f"🔥 สินค้าโปรโมชั่นวันนี้ ({len(promotions)} รายการ)", size="xs", weight="bold", color="#DC2626", margin="sm"))
        for pr in promotions[:4]:
            tag = " [ใกล้หมดเขต!]" if pr.get("is_ending_soon") else (" [ใหม่!]" if pr.get("is_new") else "")
            if pr.get("is_bundle"):
                b = pr.get("bundle") or {}
                body.append(_txt(
                    f"• 📦 {str(pr.get('title') or '')[:36]}{tag} — ราคาชุด {_bundle_money(b.get('bundle_price'))} บ. "
                    f"(ประหยัด {_bundle_money(b.get('saving'))} บ.) · จัดได้ {int(b.get('available_sets') or 0):,} ชุด",
                    size="xs", color="#374151", margin="xs", wrap=True,
                ))
                continue
            body.append(_txt(
                f"• {str(pr.get('title') or '')[:40]}{tag} — {_promo_price_line(pr)} (ถึง {pr.get('end_date')})",
                size="xs", color="#374151", margin="xs", wrap=True,
            ))

    footer: list[dict[str, Any]] = []
    if trips_url and trips_url.lower().startswith("https://"):
        footer.append(_att_uri_btn("🗓️ เปิดแผนเดินทางวันนี้", trips_url, style="primary", color="#1D4ED8"))
    if promotions and promos_url and promos_url.lower().startswith("https://"):
        footer.append(_att_uri_btn("🔥 ดูสินค้าโปรโมชั่นทั้งหมด", promos_url, style="secondary"))

    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex(f"☀️ กระตุ้นยอดขายประจำวัน ({date_label})", bubble)


def sales_push_settings_card(
    cfg: dict[str, Any],
    usage: dict[str, Any],
    *,
    web_url: str | None = None,
) -> dict[str, Any]:
    """Admin summary card for daily sales-motivation push settings in LINE."""
    day_names = ["จ.", "อ.", "พ.", "พฤ.", "ศ.", "ส.", "อา."]
    days_txt = "ทุกวัน" if len(cfg.get("days") or []) == 7 else ", ".join(day_names[d] for d in (cfg.get("days") or []) if 0 <= d <= 6)
    status_txt = "🟢 เปิดใช้งาน" if cfg.get("enabled") else "🔴 ปิดใช้งาน"
    rec_txt = "พนักงานทุกคนที่เชื่อม LINE" if cfg.get("recipient_mode") == "all" else f"เฉพาะกลุ่ม ({len(cfg.get('recipient_roles') or [])} กลุ่ม)"

    body: list[dict[str, Any]] = [
        _txt("🔔 ตั้งค่าแจ้งเตือนกระตุ้นยอดขาย", size="md", weight="bold", color="#0F766E"),
        {"type": "separator", "margin": "sm"},
        _txt(f"สถานะ: {status_txt}", size="sm", weight="bold", color="#111827", margin="sm"),
        _txt(f"เวลาส่งอัตโนมัติ: {cfg.get('send_time', '09:24')} น. ({days_txt})", size="xs", color="#374151", margin="xs"),
        _txt(f"ผู้รับ: {rec_txt} ({usage.get('active_recipients', 0)} คน)", size="xs", color="#374151", margin="xs"),
        _txt(f"ข้อความกระตุ้นยอดขาย: {len(cfg.get('quotes') or [])} ข้อความ", size="xs", color="#374151", margin="xs"),
        {"type": "separator", "margin": "sm"},
        _txt(
            f"📊 โควต้า LINE Push เดือนนี้: ใช้ไป {usage.get('used', 0)} / {usage.get('free_limit', 300)} ข้อความ "
            f"(ประมาณการ {usage.get('estimated_monthly_pushes', 0)}/เดือน)",
            size="xs", color="#B45309" if usage.get("over_free_limit") else "#374151", margin="sm", wrap=True,
        ),
    ]
    footer: list[dict[str, Any]] = []
    if web_url and web_url.lower().startswith("https://"):
        footer.append(_att_uri_btn("⚙️ เปิดหน้าตั้งค่าบนเว็บ", web_url, style="primary", color="#0F766E"))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex("ตั้งค่าแจ้งเตือนกระตุ้นยอดขาย", bubble)


def shipping_kpi_card(kpi_data: dict[str, Any], web_url: str | None = None) -> dict[str, Any]:
    s = kpi_data.get("summary") or {}
    comp = kpi_data.get("completeness") or {}
    lt = kpi_data.get("lead_times") or {}
    ot = kpi_data.get("on_time") or {}
    body: list[dict[str, Any]] = [
        _txt("🚚 สรุป KPI การจัดส่ง", size="md", weight="bold", color=BRAND),
        _txt(str(kpi_data.get("period_label") or ""), size="xs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "md"},
        _txt(f"• จำนวนบิลทั้งหมด: {s.get('total_bills', 0):,} บิล ({s.get('total_boxes', 0):,} กล่อง)", size="xs", margin="sm"),
        _txt(f"• ยอดเงินรวมบิล: {_fmt_baht_short(s.get('total_amount'))} บาท", size="xs", weight="bold", color="#059669", margin="xs"),
        _txt(f"• เฉลี่ยต่อบิล: {_fmt_baht_short(s.get('avg_amount_per_bill'))} บาท", size="xs", margin="xs"),
        _txt(f"• ส่งสำเร็จ {s.get('delivered', 0)} · ค้างส่ง {s.get('pending', 0)} · ติดปัญหา {s.get('issue', 0)}", size="xs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "md"},
        _txt("📸 ความครบถ้วนรูป & กล่อง", size="xs", weight="bold", margin="sm"),
        _txt(
            f"• บิลจัดของ {comp.get('bill_photo_rate_pct') if comp.get('bill_photo_rate_pct') is not None else '-'}% · "
            f"รูปแพ็ก {comp.get('packing_photo_rate_pct') if comp.get('packing_photo_rate_pct') is not None else '-'}% · "
            f"POD {comp.get('pod_photo_rate_pct') if comp.get('pod_photo_rate_pct') is not None else '-'}%",
            size="xs", margin="xs", wrap=True,
        ),
        _txt(f"• กล่องไม่ตรงจำนวน: {s.get('box_mismatch_count', 0)} บิล", size="xs",
             color="#DC2626" if s.get("box_mismatch_count") else MUTED, margin="xs"),
    ]
    if ot.get("tracked_count"):
        body.append(_txt(f"• ส่งตรงเวลา: {ot.get('rate_pct')}% ({ot.get('on_time_count')}/{ot.get('tracked_count')})", size="xs", margin="xs"))
    if lt.get("created_to_delivered_hrs") is not None:
        body.append(_txt(f"• เวลาเฉลี่ยสร้าง→ส่งสำเร็จ: {lt['created_to_delivered_hrs']} ชม.", size="xs", color=MUTED, margin="xs"))

    footer_btns: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "สัปดาห์นี้", "text": "สรุปจัดส่ง"}},
            {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "เดือนนี้", "text": "สรุปจัดส่ง เดือนนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "ปีนี้", "text": "สรุปจัดส่ง ปีนี้"}},
        ]},
    ]
    if web_url and web_url.startswith("https://"):
        footer_btns.append({"type": "button", "style": "primary", "color": BRAND, "height": "sm",
                            "action": {"type": "uri", "label": "🌐 ดูรายละเอียด KPI บนเว็บ", "uri": web_url}})
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer_btns},
    }
    return _flex(f"สรุป KPI จัดส่ง ({kpi_data.get('period_label')})", bubble)


def kpi_summary_card(kpi_data: dict[str, Any], web_url: str | None = None) -> dict[str, Any]:
    att = kpi_data.get("attendance") or {}
    tr = kpi_data.get("trips") or {}
    sa = kpi_data.get("sales") or {}
    sh = kpi_data.get("shipping") or {}
    so = kpi_data.get("stock_ops") or {}
    scope_txt = "ทั้งบริษัท" if kpi_data.get("can_view_all") else "เฉพาะของคุณ"
    body: list[dict[str, Any]] = [
        _txt(f"📊 รายงาน KPI ({scope_txt})", size="md", weight="bold", color=BRAND),
        _txt(str(kpi_data.get("period_label") or ""), size="xs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "md"},
        _txt(f"💰 ยอดขาย: {_fmt_baht_short(sa.get('total_amount'))} บาท ({sa.get('total_qty', 0):,} ชิ้น)", size="xs", weight="bold", color="#059669", margin="sm"),
        _txt(f"🕘 ลงเวลาตรงเวลา: {att.get('on_time_rate_pct') if att.get('on_time_rate_pct') is not None else '-'}% ({att.get('on_time_clock_ins', 0)}/{att.get('clock_ins', 0)}) · เช็คอินลูกค้า {att.get('visits', 0)} ครั้ง", size="xs", margin="xs", wrap=True),
        _txt(f"🗓️ แผนเดินทาง: เข้าพบจริง {tr.get('visited', 0)}/{tr.get('planned', 0)} ({tr.get('visit_rate_pct') if tr.get('visit_rate_pct') is not None else '-'}%)", size="xs", margin="xs", wrap=True),
        _txt(f"🚚 จัดส่ง: {sh.get('total_bills', 0)} บิล · ยอด {_fmt_baht_short(sh.get('total_amount'))} บาท · กล่องไม่ตรง {sh.get('box_mismatch_count', 0)}", size="xs", margin="xs", wrap=True),
        _txt(f"📦 สต็อก: ตัด {so.get('out_count', 0)} · รับเข้า {so.get('in_count', 0)} · โอน {so.get('transfer_count', 0)} · RMA {so.get('rma_resolved', 0)}/{so.get('rma_total', 0)}", size="xs", color=MUTED, margin="xs", wrap=True),
    ]
    footer_btns: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "สัปดาห์", "text": "KPI สัปดาห์นี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "เดือนนี้", "text": "KPI เดือนนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "ปีนี้", "text": "KPI ปีนี้"}},
        ]},
    ]
    if web_url and web_url.startswith("https://"):
        footer_btns.append({"type": "button", "style": "primary", "color": BRAND, "height": "sm",
                            "action": {"type": "uri", "label": "🌐 เปิดแดชบอร์ด KPI", "uri": web_url}})
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer_btns},
    }
    return _flex(f"รายงาน KPI ({kpi_data.get('period_label')})", bubble)


def daily_sales_report_card(report: dict[str, Any], web_url: str | None = None) -> dict[str, Any]:
    gt = report.get("grand_total") or {}
    cats = report.get("by_category") or []
    groups = report.get("by_group") or []
    scope_txt = "ทุกกลุ่ม/พนักงานขาย" if report.get("can_view_all") else "ยอดขายของคุณ"
    period = report.get("period") or "day"
    ptype = report.get("period_type_label") or "รายวัน"
    plabel = report.get("period_label") or f"วันที่ {report.get('date_thai') or report.get('date')}"
    body: list[dict[str, Any]] = [
        _txt(f"📈 รายงานยอดขาย{ptype} ({scope_txt})", size="md", weight="bold", color="#1E3A8A"),
        _txt((f"วันที่ {report.get('date_thai') or report.get('date')}" if period == "day" else f"{plabel}"), size="xs", color=MUTED, margin="xs"),
        {"type": "separator", "margin": "md"},
        _txt(f"ยอดรวม: {_fmt_baht_short(gt.get('amount'))} บาท ({gt.get('qty', 0):,} ชิ้น)", size="sm", weight="bold", color="#059669", margin="sm"),
    ]
    comp = report.get("comparison") or {}
    if comp:
        prev = comp.get("previous") or {}
        pct = (comp.get("change_pct") or {}).get("amount")
        if pct is None:
            chg = "ช่วงก่อนหน้าไม่มีรายการขาย"
        else:
            arrow = "▲" if pct > 0 else ("▼" if pct < 0 else "•")
            chg = f"{arrow} {pct:+.1f}%"
        color = "#059669" if (pct or 0) > 0 else ("#DC2626" if (pct or 0) < 0 else MUTED)
        body.append(_txt(f"เทียบกับ {comp.get('prev_label')}: {_fmt_baht_short(prev.get('amount'))} บาท · {chg}",
                         size="xs", color=color, margin="xs", wrap=True))

    if report.get("can_view_all") and groups:
        body.append({"type": "separator", "margin": "md"})
        body.append(_txt("👥 แยกตามกลุ่ม", size="xs", weight="bold", margin="sm"))
        for g in groups[:5]:
            body.append(_txt(f"• {str(g['group_name'])[:40]}: {_fmt_baht_short(g['amount'])} บาท ({g['qty']:,} ชิ้น)", size="xs", margin="xs", wrap=True))
    body.append({"type": "separator", "margin": "md"})
    body.append(_txt("🗂️ แยกตามหมวดสินค้า", size="xs", weight="bold", margin="sm"))
    if cats:
        for c in cats[:6]:
            body.append(_txt(f"• {str(c['category_name'])[:30]}: {_fmt_baht_short(c['amount'])} บาท ({c['qty']:,})", size="xs", margin="xs", wrap=True))
        if len(cats) > 6:
            body.append(_txt(f"+ อีก {len(cats) - 6} หมวด — ดูทั้งหมดบนเว็บ", size="xxs", color=MUTED, margin="xs"))
    else:
        body.append(_txt("ยังไม่มีรายการตัดสต็อกขายในวันนี้" if period == "day" else "ยังไม่มีรายการตัดสต็อกขายในช่วงเวลาที่เลือก", size="xs", color=MUTED, margin="xs"))
    trend = report.get("trend") or []
    if period != "day" and any(t.get("transactions") for t in trend):
        body.append({"type": "separator", "margin": "md"})
        unit = "รายเดือน" if report.get("trend_unit") == "month" else "รายวัน"
        body.append(_txt(f"📊 แนวโน้มยอดขาย{unit}", size="xs", weight="bold", margin="sm"))
        shown = trend
        # Keep the LINE card compact; the web report contains every bar.
        if len(shown) > 12:
            shown = [t for t in shown if t.get("transactions")]
            shown = sorted(shown, key=lambda t: -float(t.get("amount") or 0))[:10]
            keys = {t["key"] for t in shown}
            shown = [t for t in trend if t["key"] in keys]
        for t in shown:
            body.append(_txt(f"• {t['full_label'] if report.get('trend_unit') == 'month' else t['label']}: {_fmt_baht_short(t['amount'])} บาท",
                             size="xxs", color="#334155", margin="xs"))
        if len(shown) < len(trend):
            body.append(_txt("แสดงเฉพาะบางส่วน — ดูแนวโน้มทั้งหมดบนเว็บ", size="xxs", color=MUTED, margin="xs"))

    if report.get("can_view_cost") and "cost_total" in gt:
        body.append(_txt(f"ต้นทุน {_fmt_baht_short(gt.get('cost_total'))} · กำไรขั้นต้น {_fmt_baht_short(gt.get('profit'))} บาท",
                         size="xs", color=MUTED, margin="sm"))
    body.append(_txt("อ้างอิงจากรายการตัดสต็อกออก (OUT) × ราคาขาย", size="xxs", color=MUTED, margin="md", wrap=True))

    footer_btns: list[dict[str, Any]] = [
        {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
            {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "วันนี้", "text": "ยอดขายวันนี้"}},
            {"type": "button", "style": "secondary", "height": "sm", "action": {"type": "message", "label": "เมื่อวาน", "text": "ยอดขายเมื่อวาน"}},
        ]},
    ]
    if web_url and web_url.startswith("https://"):
        from urllib.parse import urlencode
        d1 = report.get("date_from") or report.get("date") or ""
        d2 = report.get("date_to") or d1
        q = {"period": period, "date": d1}
        if period == "custom":
            q.update({"date_from": d1, "date_to": d2})
        web_url = web_url + ("&" if "?" in web_url else "?") + urlencode(q)
        footer_btns.append({"type": "button", "style": "primary", "color": "#1E3A8A", "height": "sm",
                            "action": {"type": "uri", "label": "🌐 ดูรายงานละเอียดบนเว็บ", "uri": web_url}})
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer_btns},
    }

    choices = [
        ("วันนี้", "ยอดขายวันนี้"),
        ("เมื่อวาน", "ยอดขายเมื่อวาน"),
        ("สัปดาห์นี้", "ยอดขายสัปดาห์นี้"),
        ("สัปดาห์ก่อน", "ยอดขายสัปดาห์ก่อน"),
        ("เดือนนี้", "ยอดขายเดือนนี้"),
        ("เดือนก่อน", "ยอดขายเดือนก่อน"),
        ("ปีนี้", "ยอดขายปีนี้"),
    ]

    def period_cmd(a: str, b: str) -> str:
        if period == "day":
            return f"ยอดขาย {a}"
        if period == "week":
            return f"ยอดขาย สัปดาห์ {a}"
        if period == "month":
            return f"ยอดขาย {a[:7]}"
        if period == "year":
            return f"ยอดขาย ปี {a[:4]}"
        return f"ยอดขาย {a}-{b}"

    if report.get("prev_from") and report.get("next_from"):
        choices.append(("◀ ช่วงก่อนหน้า", period_cmd(report["prev_from"], report["prev_to"])))
        choices.append(("ช่วงถัดไป ▶", period_cmd(report["next_from"], report["next_to"])))

    alt = f"ยอดขาย {plabel}: {_fmt_baht_short(gt.get('amount'))} บาท" if period != "day" else f"ยอดขายวันที่ {report.get('date')}: {_fmt_baht_short(gt.get('amount'))} บาท"
    msg = _flex(alt, bubble)
    msg["quickReply"] = {"items": [
        {"type": "action", "action": {"type": "message", "label": label, "text": text}}
        for label, text in choices[:13]
    ]}
    import json
    while len(json.dumps(msg, ensure_ascii=False).encode("utf-8")) >= 29000 and len(body) > 6:
        body.pop(-3)
    return msg


def branch_switch_card(
    active_code: str | None,
    branches_list: list[dict[str, Any]],
) -> dict[str, Any]:
    """UO-49: Compact Flex card showing active company branch and quick-switch buttons."""
    rows: list[dict[str, Any]] = [
        {"type": "text", "text": "🏢 เลือกสาขาที่ทำงานอยู่", "weight": "bold", "size": "lg", "color": "#1E3A8A"},
    ]
    active_name = "-"
    for b in branches_list:
        if b.get("code") == active_code:
            active_name = f"{b.get('name')} ({b.get('code')})"
            break
    rows.append({
        "type": "text",
        "text": f"สาขาปัจจุบัน: {active_name}",
        "size": "sm",
        "color": "#047857",
        "weight": "bold",
        "margin": "sm",
        "wrap": True,
    })
    rows.append({"type": "separator", "margin": "md"})
    for b in branches_list[:10]:
        code = str(b.get("code") or "")
        name = str(b.get("name") or code)
        tax = str(b.get("tax_branch_no") or "")
        is_cur = code == active_code
        perms = []
        if b.get("canView"):
            perms.append("ดู")
        if b.get("canEdit"):
            perms.append("แก้ไข")
        if b.get("canDelete"):
            perms.append("ลบ")
        lbl = f"{'✅ ' if is_cur else ''}{name} ({code})"[:20]
        rows.append({
            "type": "box",
            "layout": "vertical",
            "margin": "sm",
            "contents": [
                {
                    "type": "text",
                    "text": f"{name} · รหัส {code}" + (f" · สาขา {tax}" if tax else "") + f" [{'/'.join(perms)}]",
                    "size": "xs",
                    "color": "#334155",
                    "wrap": True,
                },
                {
                    "type": "button",
                    "style": "primary" if is_cur else "secondary",
                    "color": "#059669" if is_cur else "#E2E8F0",
                    "height": "sm",
                    "margin": "xs",
                    "action": {"type": "message", "label": lbl, "text": f"เลือกสาขา {code}"},
                },
            ],
        })
    return {
        "type": "flex",
        "altText": f"🏢 สาขาปัจจุบัน: {active_name}"[:300],
        "contents": {
            "type": "bubble",
            "size": "mega",
            "body": {"type": "box", "layout": "vertical", "contents": rows},
        },
    }


def ai_answer_card(
    answer: str,
    *,
    tools_used: list[str] | None = None,
    suggestions: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Compact LINE Flex card (or text fallback) for AI assistant replies (<30KB) with quick replies."""
    import json

    text = (answer or "").strip()
    if len(text) > 1800:
        text = text[:1790] + "…"
    body: list[dict[str, Any]] = [
        _txt("🤖 ผู้ช่วย AI (อ่านอย่างเดียว)", size="sm", weight="bold", color="#1E3A8A"),
        {"type": "separator", "margin": "sm"},
        _txt(text or "ไม่พบคำตอบ", size="sm", color="#0F172A", margin="sm", wrap=True),
    ]
    used = sorted(set(tools_used or []))
    if used:
        body.append(_txt("ข้อมูลจาก: " + ", ".join(used[:6]), size="xxs", color=MUTED, margin="md", wrap=True))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    alt = ("🤖 " + " ".join(text.splitlines()))[:390]
    msg = _flex(alt, bubble)
    if suggestions:
        msg["quickReply"] = {
            "items": [
                {"type": "action", "action": {"type": "message", "label": lb[:20], "text": tx[:300]}}
                for lb, tx in suggestions[:8]
            ]
        }
    if len(json.dumps(msg, ensure_ascii=False).encode("utf-8")) >= 29000:
        msg = text_message("🤖 " + text[:1800])
        if suggestions:
            msg["quickReply"] = {
                "items": [
                    {"type": "action", "action": {"type": "message", "label": lb[:20], "text": tx[:300]}}
                    for lb, tx in suggestions[:6]
                ]
            }
    return msg


# ------------------------------------------------------------------ UO-57: AI Personal Secretary Flex Cards
def secretary_menu_card(
    user: dict[str, Any],
    shortcuts: list[dict[str, str]],
    *,
    web_url: str | None = None,
) -> dict[str, Any]:
    """Compact 2-column Flex grid of permission-filtered personal secretary shortcuts (<30KB)."""
    from app import permissions
    name = _short_text(user.get("full_name") or user.get("username") or "-", 30)
    glabel = _short_text(permissions.user_group_label(user), 24)
    body: list[dict[str, Any]] = [
        _txt("🤵 เลขาส่วนตัว AI", weight="bold", size="lg", color=BRAND),
        {
            "type": "box", "layout": "horizontal", "margin": "xs", "contents": [
                _txt(f"👤 {name}", size="xs", color=DARK, flex=3),
                _txt(glabel, size="xs", weight="bold", align="end", color=BRAND, flex=2),
            ],
        },
        _txt("เลือกคำสั่งด่วน หรือพิมพ์สั่งเป็นภาษาไทยได้เลย", size="xxs", color=MUTED, wrap=True, margin="xs"),
        {"type": "separator", "margin": "sm"},
    ]
    # 2-column grid of compact clickable cards
    rows: list[dict[str, Any]] = []
    for i in range(0, len(shortcuts), 2):
        pair = shortcuts[i:i + 2]
        cells: list[dict[str, Any]] = []
        for it in pair:
            cells.append({
                "type": "box",
                "layout": "vertical",
                "flex": 1,
                "backgroundColor": "#F8FAFC",
                "borderColor": "#E2E8F0",
                "borderWidth": "1px",
                "cornerRadius": "8px",
                "paddingAll": "8px",
                "action": {"type": "message", "label": str(it["label"])[:20], "text": str(it["text"])[:200]},
                "contents": [
                    _txt(f"{it.get('icon', '•')} {it['label']}", size="xs", weight="bold", color=DARK, wrap=True),
                    _txt(str(it.get("sub") or ""), size="xxs", color=MUTED, wrap=True, margin="xs"),
                ],
            })
        if len(cells) == 1:
            cells.append({"type": "box", "layout": "vertical", "flex": 1, "contents": []})
        rows.append({"type": "box", "layout": "horizontal", "spacing": "sm", "margin": "sm", "contents": cells})
    body.extend(rows)

    footer: list[dict[str, Any]] = []
    if web_url and str(web_url).startswith("https://"):
        footer.append({
            "type": "button", "style": "primary", "color": BRAND, "height": "sm",
            "action": {"type": "uri", "label": "🌐 เปิดหน้าเลขาส่วนตัวบนเว็บ", "uri": str(web_url)},
        })
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex("เลขาส่วนตัว AI", bubble)


def quote_draft_preview_card(draft: dict[str, Any], edit_url: str | None = None) -> dict[str, Any]:
    """Flex preview of a DRAFT quotation with product thumbnails & Confirm/Edit/Cancel buttons (<30KB)."""
    did = str(draft.get("draft_id") or "")
    cust = draft.get("customer") or {}
    cust_name = _short_text(cust.get("name") or "ลูกค้าทั่วไป", 45)
    branch_label = _short_text(draft.get("branch_label") or draft.get("branch_code") or "สำนักงานใหญ่", 32)
    items = draft.get("items") or []

    body: list[dict[str, Any]] = [
        _txt("📝 ร่างใบเสนอราคา (รอยืนยัน)", weight="bold", size="md", color=BRAND),
        _txt(f"ลูกค้า: {cust_name}", size="sm", weight="bold", color=DARK, wrap=True, margin="xs"),
        _txt(f"🏢 สาขา: {branch_label} · รหัสร่าง: {did}", size="xxs", color=MUTED, wrap=True),
        {"type": "separator", "margin": "sm"},
    ]

    for it in items[:8]:
        img_url = str(it.get("image_url") or "")
        row_contents: list[dict[str, Any]] = []
        if img_url.startswith("https://"):
            row_contents.append({
                "type": "image", "url": img_url, "size": "xxs", "aspectMode": "cover",
                "aspectRatio": "1:1", "flex": 0,
            })
        qty_s = f"{float(it.get('qty') or 0):g}"
        unit_s = str(it.get("unit") or "ชิ้น")
        up_s = f"{float(it.get('unit_price') or 0):,.2f}"
        lt_s = f"{float(it.get('line_total') or 0):,.2f}"
        row_contents.append({
            "type": "box", "layout": "vertical", "flex": 1, "paddingStart": "sm" if img_url.startswith("https://") else "none",
            "contents": [
                _txt(_short_text(it.get("name") or "-", 44), size="xs", weight="bold", color=DARK, wrap=True),
                _txt(f"{qty_s} {unit_s} x ฿{up_s} = ฿{lt_s}", size="xxs", color=MUTED, wrap=True),
            ],
        })
        body.append({"type": "box", "layout": "horizontal", "margin": "sm", "alignItems": "center", "contents": row_contents})

    if len(items) > 8:
        body.append(_txt(f"... และอีก {len(items) - 8} รายการ", size="xxs", color=MUTED, margin="xs"))

    body.append({"type": "separator", "margin": "sm"})
    sub = float(draft.get("subtotal") or 0)
    disc = float(draft.get("discount_amount") or 0)
    vat = float(draft.get("vat_amount") or 0)
    grand = float(draft.get("grand_total") or 0)
    body.append(_txt(f"รวมสินค้า: ฿{sub:,.2f}", size="xs", color=DARK, margin="sm"))
    if disc > 0:
        body.append(_txt(f"ส่วนลด: -฿{disc:,.2f}", size="xs", color="#DC2626"))
    if vat > 0:
        body.append(_txt(f"VAT 7%: ฿{vat:,.2f}", size="xs", color=MUTED))
    body.append(_txt(f"ยอดสุทธิ: ฿{grand:,.2f}", size="md", weight="bold", color=BRAND, margin="xs"))

    if draft.get("unmatched"):
        body.append(_txt("⚠️ ไม่พบสินค้า: " + ", ".join(draft["unmatched"][:3]), size="xxs", color="#B45309", wrap=True, margin="xs"))

    # Ambiguous product disambiguation quick buttons
    amb = draft.get("ambiguous") or []
    if amb:
        a0 = amb[0]
        body.append(_txt(f"🔎 พบหลายสินค้าใกล้เคียง '{a0.get('query')}' (กดเปลี่ยนได้):", size="xxs", color="#1D4ED8", wrap=True, margin="sm"))
        for c in (a0.get("candidates") or [])[:3]:
            body.append({
                "type": "button", "style": "secondary", "height": "sm", "margin": "xs",
                "action": {
                    "type": "message",
                    "label": _short_text(f"เลือก {c.get('name')}", 38),
                    "text": f"เลือกสินค้าร่าง {did} {c.get('id')} {a0.get('query')}",
                },
            })

    footer: list[dict[str, Any]] = [
        {
            "type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
                {
                    "type": "button", "style": "primary", "color": "#16A34A", "height": "sm", "flex": 1,
                    "action": {"type": "message", "label": "✅ ยืนยันสร้าง", "text": f"ยืนยันใบเสนอราคา {did}"},
                },
                {
                    "type": "button", "style": "secondary", "height": "sm", "flex": 1,
                    "action": {"type": "message", "label": "❌ ยกเลิก", "text": f"ยกเลิกใบเสนอราคา {did}"},
                },
            ],
        },
        (
            {
                "type": "button", "style": "secondary", "height": "sm",
                "action": {"type": "uri", "label": "✏️ แก้ไขในฟอร์ม", "uri": edit_url},
            }
            if edit_url and str(edit_url).startswith("https://")
            else {
                "type": "button", "style": "secondary", "height": "sm",
                "action": {"type": "message", "label": "✏️ แก้ไขร่าง", "text": f"วิธีแก้ร่าง {did}"},
            }
        ),
    ]

    bubble = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }
    return _flex(f"ร่างใบเสนอราคา {cust_name} ยอด {grand:,.2f} บาท", bubble)


def esign_card(
    doc: dict[str, Any],
    *,
    customer_url: str,
    internal_url: str | None = None,
) -> dict[str, Any]:
    """Flex card for an e-signature document (quotation or uploaded contract)."""
    title = _short_text(doc.get("title") or doc.get("doc_id") or "เอกสารเซ็นชื่อ", 60)
    status = str(doc.get("status") or "รอเซ็น")
    cust = _short_text(doc.get("customer_name") or "-", 40)
    status_color = "#16A34A" if status == "เซ็นครบ" else "#D97706"

    body: list[dict[str, Any]] = [
        _txt("✍️ เอกสารเซ็นชื่อดิจิทัล", weight="bold", size="md", color=BRAND),
        _txt(title, size="sm", weight="bold", color=DARK, wrap=True, margin="xs"),
        _txt(f"รหัส: {doc.get('doc_id')} · ลูกค้า: {cust}", size="xs", color=MUTED, wrap=True, margin="xs"),
        _txt(f"สถานะ: {status}", size="sm", weight="bold", color=status_color, margin="sm"),
    ]
    if doc.get("customer_sig"):
        cs = doc["customer_sig"]
        body.append(_txt(f"✅ ลูกค้าเซ็นแล้ว: {cs.get('signer_name')} ({str(cs.get('signed_at') or '')[:16].replace('T', ' ')})", size="xxs", color="#15803D", wrap=True, margin="xs"))
    else:
        body.append(_txt("⏳ ลูกค้า: ยังไม่เซ็น", size="xxs", color=MUTED, margin="xs"))
    if doc.get("internal_sig"):
        isig = doc["internal_sig"]
        body.append(_txt(f"✅ ฝั่งเราเซ็นแล้ว: {isig.get('signer_name')} ({str(isig.get('signed_at') or '')[:16].replace('T', ' ')})", size="xxs", color="#15803D", wrap=True, margin="xs"))
    else:
        body.append(_txt("⏳ ฝั่งเรา: ยังไม่เซ็น", size="xxs", color=MUTED, margin="xs"))

    footer: list[dict[str, Any]] = []
    if customer_url.startswith("https://"):
        lbl = "📄 ดู/พิมพ์ PDF (เซ็นครบ)" if status == "เซ็นครบ" else "🔗 ลิงก์ให้ลูกค้าเซ็น"
        footer.append({
            "type": "button", "style": "primary", "color": BRAND, "height": "sm",
            "action": {"type": "uri", "label": lbl, "uri": customer_url},
        })
    if internal_url and internal_url.startswith("https://") and not doc.get("internal_sig"):
        footer.append({
            "type": "button", "style": "secondary", "height": "sm",
            "action": {"type": "uri", "label": "🖋️ เซ็นฝั่งเรา", "uri": internal_url},
        })
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex(f"เอกสารเซ็นชื่อ {doc.get('doc_id')} ({status})", bubble)


def secretary_info_card(
    title: str,
    subtitle: str,
    lines: list[str],
    *,
    uri_buttons: list[tuple[str, str]] | None = None,
    msg_buttons: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Reusable clean Flex card for secretary reports & lists (<30KB)."""
    body: list[dict[str, Any]] = [
        _txt(_short_text(title, 50), weight="bold", size="md", color=BRAND, wrap=True),
    ]
    if subtitle:
        body.append(_txt(_short_text(subtitle, 80), size="xs", color=MUTED, wrap=True, margin="xs"))
    body.append({"type": "separator", "margin": "sm"})
    for ln in (lines or [])[:20]:
        body.append(_txt(_short_text(ln, 180), size="xs", color=DARK, wrap=True, margin="xs"))

    footer: list[dict[str, Any]] = []
    for lbl, uri in (uri_buttons or [])[:4]:
        if uri and str(uri).startswith("https://"):
            footer.append({
                "type": "button", "style": "primary", "color": BRAND, "height": "sm",
                "action": {"type": "uri", "label": _short_text(lbl, 38), "uri": str(uri)},
            })
    for lbl, txt in (msg_buttons or [])[:3]:
        footer.append({
            "type": "button", "style": "secondary", "height": "sm",
            "action": {"type": "message", "label": _short_text(lbl, 38), "text": str(txt)[:200]},
        })
    bubble: dict[str, Any] = {
        "type": "bubble", "size": "mega",
        "body": {"type": "box", "layout": "vertical", "contents": body},
    }
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return _flex(_short_text(title, 60), bubble)
