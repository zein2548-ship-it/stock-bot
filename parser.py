"""Parse Thai / English chat commands."""
from __future__ import annotations

import re
from dataclasses import dataclass

THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")

HELP_WORDS = {"ช่วยเหลือ", "help", "วิธีใช้", "คำสั่ง", "เมนู", "menu", "?", "สิทธิ์", "สิทธิ์ของฉัน",
              "ทำอะไรได้บ้าง", "commands", "permissions"}
LOGOUT_WORDS = {"ออกจากระบบ", "logout", "log out", "ล็อกเอาท์", "ออกระบบ"}
LOGIN_WORDS = {"ล็อกอิน", "login", "log in", "เข้าสู่ระบบ", "ล็อคอิน", "ลงชื่อเข้าใช้"}
CHECK_PREFIXES = ("เช็กสต็อก", "เช็คสต็อก", "เช็ก", "เช็ค", "ดูสต็อก", "สต็อก", "stock", "check")
DEDUCT_PREFIXES = ("ตัดสต็อก", "ตัดของ", "ตัด", "เบิก", "deduct", "out")

# คำที่ขึ้นต้นเหมือนคำสั่งตัดสต็อก แต่จริง ๆ เป็นชื่อสินค้า/คำค้นหา
NOT_DEDUCT_WORDS = ("ตัดเสื้อ", "ตัดผม", "ตัดเล็บ", "ตัดหญ้า", "ตัดกระดาษ")

WAREHOUSE_RE = re.compile(r"^(?:คลัง|warehouse|wh)[-_ ]?0*([1-9]\d?)$", re.IGNORECASE)
QTY_RE = re.compile(r"^[xX×*]?(\d+)(?:ชิ้น|อัน|หน่วย|ขวด|กล่อง|ถุง|กระป๋อง|แพ็ค|แพ็ก)?$")

DEDUCT_USAGE = "รูปแบบไม่ถูกต้อง พิมพ์เช่น: ตัด SKU-101 คลัง2 5"


@dataclass(frozen=True)
class Command:
    kind: str  # help | login | logout | deduct | receive | adjust | search | empty
    query: str = ""
    sku: str = ""
    warehouse_code: str = ""
    qty: int = 0
    ref_no: str | None = None
    error: str | None = None
    note: str | None = None
    fields: tuple[tuple[str, str], ...] = ()
    to_warehouse_code: str = ""
    dest_warehouse_code: str = ""


def normalize_warehouse(token: str) -> str | None:
    """'คลัง2', 'คลัง 02', 'WH-02', 'wh2', 'warehouse2' -> 'WH-02'."""
    m = WAREHOUSE_RE.match(token.strip())
    if not m:
        return None
    return f"WH-{int(m.group(1)):02d}"


def _starts_with_prefix(text: str, prefixes: tuple[str, ...]) -> str | None:
    """Return the remainder after a command prefix, or None if no prefix matches."""
    low = text.lower()
    for p in prefixes:
        if low == p:
            return ""
        if not low.startswith(p):
            continue
        rest = text[len(p):]
        if rest[:1].isspace():
            return rest.strip()
        if not p.isascii():
            # Thai prefixes may be written without a space: "ตัดSKU-101 ..."
            # but only when followed by something that is not a Thai letter continuation
            if not ("\u0e00" <= rest[:1] <= "\u0e7f") or rest[:1] in "๐๑๒๓๔๕๖๗๘๙":
                return rest.strip()
    return None


def _split_warehouse_tokens(tokens: list[str]) -> list[str]:
    """Merge 'คลัง 2' / 'WH 2' written with a space into one token."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.lower() in {"คลัง", "wh", "warehouse"} and i + 1 < len(tokens) and tokens[i + 1].isdigit():
            out.append(t + tokens[i + 1])
            i += 2
            continue
        out.append(t)
        i += 1
    return out


def parse_deduct(rest: str) -> Command:
    tokens = _split_warehouse_tokens(rest.split())
    if len(tokens) < 3:
        return Command("deduct", error=DEDUCT_USAGE)

    wh_positions = [i for i, t in enumerate(tokens) if normalize_warehouse(t)]
    if not wh_positions or wh_positions[0] == 0:
        return Command("deduct", error="ไม่พบรหัสคลัง พิมพ์เช่น: ตัด SKU-101 คลัง2 5 (คลัง1-คลัง5 หรือ WH-01-WH-05)")
    wh_idx = wh_positions[0]
    warehouse_code = normalize_warehouse(tokens[wh_idx]) or ""

    qty_idx: int | None = None
    for i in range(wh_idx + 1, len(tokens)):
        if QTY_RE.match(tokens[i]):
            qty_idx = i
            break
    if qty_idx is None and wh_idx >= 2 and QTY_RE.match(tokens[wh_idx - 1]):
        # qty before warehouse: ตัด SKU-101 5 คลัง2
        qty_idx = wh_idx - 1
    if qty_idx is None:
        return Command("deduct", error="ไม่พบจำนวนที่ต้องการตัด พิมพ์เช่น: ตัด SKU-101 คลัง2 5")

    m = QTY_RE.match(tokens[qty_idx])
    qty = int(m.group(1)) if m else 0
    sku = " ".join(tokens[: min(wh_idx, qty_idx)]).strip()
    if not sku:
        return Command("deduct", error="ไม่พบรหัสสินค้า " + DEDUCT_USAGE)
    if qty <= 0:
        return Command("deduct", error="จำนวนต้องมากกว่า 0")
    if qty > 1_000_000:
        return Command("deduct", error="จำนวนมากเกินไป")

    ref_tokens = tokens[max(wh_idx, qty_idx) + 1:]
    ref_no = " ".join(ref_tokens).strip()[:64] or None
    return Command("deduct", sku=sku, warehouse_code=warehouse_code, qty=qty, ref_no=ref_no)


def parse_message(text: str | None) -> Command:
    if text is None:
        return Command("empty")
    cleaned = " ".join(text.translate(THAI_DIGITS).split())
    if not cleaned:
        return Command("empty")
    low = cleaned.lower()

    # UO-50: เพิ่มหมวด <ชื่อหมวด>
    m_cadd = re.match(r"^(?:เพิ่มหมวดหมู่|เพิ่มหมวด)\s+(.+)$", cleaned)
    if m_cadd:
        return Command(kind="category_add", query=m_cadd.group(1).strip())

    # UO-54: AI assistant toggle and explicit ask prefix
    if low in ("ai เปิด", "เปิด ai", "ai on", "เปิดai", "aiเปิด"):
        return Command(kind="ai_toggle", query="on")
    if low in ("ai ปิด", "ปิด ai", "ai off", "ปิดai", "aiปิด"):
        return Command(kind="ai_toggle", query="off")
    m_ai = re.match(r"^(?:ถาม|ai|🤖)(?:\s+(.*))?$", cleaned, flags=re.IGNORECASE)
    if m_ai:
        return Command(kind="ai_ask", query=(m_ai.group(1) or "").strip())

    # UO-53: admin-only branch permissions
    m_bp = re.match(r"^สิทธิ์สาขา(?:\s+(.*))?$", cleaned)
    if m_bp:
        return Command(kind="branch_permission_view", query=(m_bp.group(1) or "").strip())
    m_bs = re.match(r"^ตั้งสาขา(?:\s+(.*))?$", cleaned)
    if m_bs:
        return Command(kind="branch_permission_set", query=(m_bs.group(1) or "").strip())

    # UO-49: สาขา / เลือกสาขา [รหัสหรือชื่อสาขา]
    if cleaned in ("สาขา", "เลือกสาขา", "สาขาของฉัน", "เปลี่ยนสาขา"):
        return Command(kind="branch_switch", query="")
    m_br = re.match(r"^(?:เลือกสาขา|เปลี่ยนสาขา|สาขา)\s+(.+)$", cleaned)
    if m_br:
        return Command(kind="branch_switch", query=m_br.group(1).strip())


    if cleaned in ("📱 พร้อมเพย์", "📱พร้อมเพย์"):
        return Command("promptpay_qr", query="")

    # UO-69: Wholesale & customer AR lookup (ยอดค้างลูกค้า <ชื่อ>, ขายส่ง)
    if cleaned in ("ขายส่ง", "ระบบขายส่ง", "ลูกหนี้ขายส่ง"):
        return Command(kind="ws_ar", query="")
    m_ws = re.match(r"^(?:ยอดค้างลูกค้า|ยอดค้าง|ลูกหนี้ขายส่ง|ขายส่ง)\s+(.+)$", cleaned)
    if m_ws:
        return Command(kind="ws_ar", query=m_ws.group(1).strip())

    # UO-23: AR aging / overdue bills (checked before search).
    if low in AR_WORDS:
        return Command("ar_aging")

    # UO-29: change the quotation company logo by sending an image in LINE (exact phrases only).
    if low in QUOTE_LOGO_WORDS:
        return Command("quote_logo")

    # UO-27: create quotation in LINE chat (checked before the plain ใบเสนอราคา summary).
    _u27 = _parse_quote_create(cleaned, low)
    if _u27 is not None:
        return _u27

    # UO-24: quotations
    if low in QUOTE_WORDS:
        return Command("quote_list")

    # UO-30: admin approval queue + LINE document creation (PO, AR customer/invoice/payment, manual accounting).
    _u30 = _parse_uo30(cleaned, low)
    if _u30 is not None:
        return _u30

    # UO-32: AR Outstanding Balance Report (รายงานลูกหนี้คงเหลือ).
    _u32 = _parse_uo32(cleaned, low)
    if _u32 is not None:
        return _u32

    # UO-33: Full Product Report Grouped by Category (รายงานสินค้าทั้งหมดแบ่งตามหมวดหมู่).
    _u33 = _parse_uo33(cleaned, low)
    if _u33 is not None:
        return _u33
    _u34 = _parse_uo34(cleaned, low)
    if _u34 is not None:
        return _u34
    _u39 = _parse_uo39_attendance(cleaned, low)
    if _u39 is not None:
        return _u39
    _u46 = _parse_uo46_sales_suite(cleaned, low)
    if _u46 is not None:
        return _u46

    # UO-22: PO / incoming stock commands (checked before search).
    _u22 = _parse_uo22(cleaned, low)
    if _u22 is not None:
        return _u22

    # UO-21: RMA / stock take commands (checked before search).
    _u21 = _parse_uo21(cleaned, low)
    if _u21 is not None:
        return _u21

    # UO-26: Personal expense reimbursement & Special Menu (checked before OCR/search).
    _u26 = _parse_uo26(cleaned, low)
    if _u26 is not None:
        return _u26

    # UO-20: OCR / accounting / guide commands (checked before search).
    _oc = _parse_ocr(cleaned, low)
    if _oc is not None:
        return _oc

    # UO-19: logistics commands (checked before search).
    _lg = _parse_logistics(cleaned, low)
    if _lg is not None:
        return _lg

    # UO-18: reservations / daily summary / spec share (checked before search and other prefixes).
    if low in SUMMARY_WORDS:
        return Command("summary")
    if low in RESERVATION_LIST_WORDS:
        return Command("reservations")
    rest = _starts_with_prefix(cleaned, RESERVATION_LIST_PREFIXES)
    if rest is not None:
        return Command("reservations", query=rest)
    rest = _starts_with_prefix(cleaned, RELEASE_PREFIXES)
    if rest is not None:
        return _parse_reservation("release", rest)
    rest = _starts_with_prefix(cleaned, RESERVE_PREFIXES)
    if rest is not None:
        return _parse_reservation("reserve", rest)
    rest = _starts_with_prefix(cleaned, SPEC_PREFIXES)
    if rest is not None:
        toks = rest.split()
        if not toks:
            return Command("spec", error=SPEC_USAGE)
        if len(toks) > 1:
            return Command("spec", error="รหัสสินค้า (SKU) ต้องไม่มีช่องว่าง พิมพ์เช่น: สเปก SKU-001")
        return Command("spec", sku=toks[0])

    if low in HELP_WORDS:
        return Command("help")
    if low in LOGOUT_WORDS:
        return Command("logout")
    if low in LOGIN_WORDS:
        return Command("login")

    # UO-16: transfer / low-stock commands are checked before search.
    if low in LOW_STOCK_WORDS:
        return Command("low_stock")
    rest = _starts_with_prefix(cleaned, TRANSFER_PREFIXES)
    if rest is not None:
        return parse_transfer(rest)

    # Product master commands must be checked BEFORE receive ("เพิ่มสินค้า"/"เพิ่มรูป" start with "เพิ่ม").
    if low in PHOTO_DONE_WORDS:
        return Command("photo_done", query=cleaned)
    rest = _starts_with_prefix(cleaned, CREATE_PRODUCT_PREFIXES)
    if rest is not None:
        return parse_create_product(rest)
    rest = _starts_with_prefix(cleaned, BIND_PHOTO_PREFIXES)
    if rest is not None:
        return parse_bind_photo(rest)

    rest = _starts_with_prefix(cleaned, DELETE_PHOTO_PREFIXES)
    if rest is not None:
        return parse_delete_photo(rest)

    rest = _starts_with_prefix(cleaned, DELETE_PRODUCT_PREFIXES)
    if rest is not None:
        return parse_sku_command("delete_product", rest, DELETE_PRODUCT_USAGE)
    rest = _starts_with_prefix(cleaned, EDIT_PRICE_PREFIXES)
    if rest is not None:
        return parse_edit_price(rest)
    rest = _starts_with_prefix(cleaned, EDIT_PRODUCT_PREFIXES)
    if rest is not None:
        return parse_edit_product(rest)

    if not cleaned.startswith(NOT_DEDUCT_WORDS):
        rest = _starts_with_prefix(cleaned, DEDUCT_PREFIXES)
        if rest is not None:
            return parse_deduct(rest) if rest else Command("deduct", error=DEDUCT_USAGE)

    if not cleaned.startswith(NOT_RECEIVE_WORDS):
        rest = _starts_with_prefix(cleaned, RECEIVE_PREFIXES)
        if rest is not None:
            return _parse_stock_command("receive", rest) if rest else Command("receive", error=RECEIVE_USAGE)

    rest = _starts_with_prefix(cleaned, ADJUST_PREFIXES)
    if rest is not None:
        return _parse_stock_command("adjust", rest) if rest else Command("adjust", error=ADJUST_USAGE)

    if low in REPORT_WORDS:
        return Command("report")
    rest = _starts_with_prefix(cleaned, REPORT_PREFIXES)
    if rest is not None:
        return Command("report", query=rest)

    rest = _starts_with_prefix(cleaned, CHECK_PREFIXES)
    if rest:
        return Command("search", query=rest)

    return Command("search", query=cleaned)


# ------------------------------------------------------------------ receive (IN) / adjust (ADJUST)
# Longer prefixes first so e.g. "รับเข้า" wins over "รับ".
RECEIVE_PREFIXES = ("รับเข้า", "เพิ่มสต็อก", "รับของ", "receive", "รับ", "เพิ่ม", "in")
ADJUST_PREFIXES = ("ปรับยอด", "ปรับสต็อก", "ปรับ", "adjust")

# คำที่ขึ้นต้นเหมือนคำสั่ง แต่จริง ๆ เป็นชื่อสินค้า/คำค้นหา
NOT_RECEIVE_WORDS = ("รับประกัน", "รับสมัคร", "รับจ้าง", "เพิ่มเติม")

RECEIVE_USAGE = "รูปแบบไม่ถูกต้อง พิมพ์เช่น: รับเข้า SKU-101 คลัง2 10 PO-001"
ADJUST_USAGE = "รูปแบบไม่ถูกต้อง พิมพ์เช่น: ปรับยอด SKU-101 คลัง2 95 CC-2569-01"

# เลขที่เอกสาร: ไทย/อังกฤษ/ตัวเลข และ - _ / . เท่านั้น (ไม่มีช่องว่างหรืออักขระควบคุม)
REF_NO_RE = re.compile(r"^[A-Za-z0-9\u0E00-\u0E7F._/\-]+$")
REF_NO_MAX = 64
NOTE_MAX = 500
_PLAIN_INT_RE = re.compile(r"^\d+$")


def validate_ref_no(value: str | None) -> tuple[str | None, str | None]:
    """Return (clean_ref_no, error_message)."""
    ref = (value or "").strip()
    if not ref:
        return None, "กรุณาระบุเลขที่เอกสาร"
    if len(ref) > REF_NO_MAX:
        return None, f"เลขที่เอกสารยาวเกิน {REF_NO_MAX} ตัวอักษร"
    if not REF_NO_RE.match(ref):
        return None, "เลขที่เอกสารใช้ได้เฉพาะตัวอักษรไทย/อังกฤษ ตัวเลข และ - _ / . (ห้ามมีช่องว่าง)"
    return ref, None


def _parse_stock_command(kind: str, rest: str) -> Command:
    usage = RECEIVE_USAGE if kind == "receive" else ADJUST_USAGE
    verb = "รับเข้า" if kind == "receive" else "ปรับยอด"
    tokens = _split_warehouse_tokens(rest.split())
    if len(tokens) < 3:
        return Command(kind, error=usage)

    wh_positions = [i for i, t in enumerate(tokens) if normalize_warehouse(t)]
    if not wh_positions or wh_positions[0] == 0:
        return Command(kind, error=f"ไม่พบรหัสคลัง พิมพ์เช่น: {verb} SKU-101 คลัง2 " + ("10" if kind == "receive" else "95")
                       + " PO-001 (คลัง1-คลัง5 หรือ WH-01-WH-05)")
    wh_idx = wh_positions[0]
    warehouse_code = normalize_warehouse(tokens[wh_idx]) or ""
    sku = " ".join(tokens[:wh_idx]).strip()
    if not sku:
        return Command(kind, error="ไม่พบรหัสสินค้า " + usage)

    qty_label = "จำนวนรับเข้า" if kind == "receive" else "ยอดใหม่"
    if len(tokens) <= wh_idx + 1:
        return Command(kind, error=f"ไม่พบ{qty_label} พิมพ์เช่น: {usage.split('เช่น: ')[1]}")
    qty_tok = tokens[wh_idx + 1]
    if not _PLAIN_INT_RE.match(qty_tok):
        return Command(kind, error=f"{qty_label}ต้องเป็นตัวเลข พิมพ์เช่น: {usage.split('เช่น: ')[1]}")
    qty = int(qty_tok)
    if kind == "receive" and qty <= 0:
        return Command(kind, error="จำนวนรับเข้าต้องมากกว่า 0")
    if qty > 1_000_000:
        return Command(kind, error="จำนวนมากเกินไป")

    if len(tokens) <= wh_idx + 2:
        example = usage.split("เช่น: ")[1]
        return Command(kind, error=f"กรุณาระบุเลขที่เอกสาร (บังคับ) ต่อท้าย{qty_label} พิมพ์เช่น: {example}")
    ref_no, err = validate_ref_no(tokens[wh_idx + 2])
    if err:
        return Command(kind, error=err)

    note = " ".join(tokens[wh_idx + 3:]).strip() or None
    if note and len(note) > NOTE_MAX:
        return Command(kind, error=f"หมายเหตุยาวเกิน {NOTE_MAX} ตัวอักษร")
    return Command(kind, sku=sku, warehouse_code=warehouse_code, qty=qty, ref_no=ref_no, note=note)


# ------------------------------------------------------------------ create product / bind photo (LINE)
CREATE_PRODUCT_PREFIXES = ("สร้างสินค้า", "เพิ่มสินค้า", "ลงสินค้า", "สินค้าใหม่", "newproduct", "addproduct")
BIND_PHOTO_PREFIXES = ("เพิ่มรูป", "ผูกรูป", "ผูกภาพ", "ใส่รูป", "อัปรูป", "uploadimage", "photo")
PHOTO_DONE_WORDS = {"เสร็จ", "เสร็จแล้ว", "ยกเลิก", "cancel", "done"}

CREATE_PRODUCT_USAGE = (
    "วิธีสร้างสินค้าใหม่:\nสร้างสินค้า <SKU> <ชื่อสินค้า> [| ตัวเลือก]\n"
    "เช่น  สร้างสินค้า SKU-001 ชื่อสินค้า\n"
    "หรือ  เพิ่มสินค้า TTM-WC-001 สุขภัณฑ์ชักโครก | ราคา:18,900 | หน่วย:ชุด | แบรนด์:Tatumo | หมวด:สุขภัณฑ์\n"
    "ตัวเลือก (คั่นด้วย |): ราคา, หน่วย, แบรนด์, หมวด, บาร์โค้ด, สต็อกต่ำ, คำค้น"
)
# LINE: delete photo command (checked before search; does not collide with เพิ่มรูป / รับเข้า / สร้างสินค้า).
DELETE_PHOTO_PREFIXES = ("deletephoto", "removephoto", "delphoto", "ลบรูปภาพ", "ลบรูป", "ลบภาพ")
DELETE_PHOTO_USAGE = "กรุณาระบุรหัสสินค้า พิมพ์เช่น: ลบรูป SKU-001"


def parse_delete_photo(rest: str) -> Command:
    tokens = rest.split()
    if not tokens:
        return Command("delete_photo", error=DELETE_PHOTO_USAGE)
    if len(tokens) > 1:
        return Command("delete_photo", error="รหัสสินค้า (SKU) ต้องไม่มีช่องว่าง พิมพ์เช่น: ลบรูป SKU-001")
    return Command("delete_photo", sku=tokens[0])


BIND_PHOTO_USAGE = "กรุณาระบุรหัสสินค้า พิมพ์เช่น: เพิ่มรูป SKU-001 แล้วส่งรูปตามมา"

_SKU_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{1,64}$")
_FIELD_KEYS = {
    "หน่วย": "unit", "unit": "unit",
    "ราคา": "sale_price", "ราคาขาย": "sale_price", "price": "sale_price",
    "แบรนด์": "brand", "ยี่ห้อ": "brand", "brand": "brand",
    "หมวด": "category", "หมวดหมู่": "category", "category": "category",
    "บาร์โค้ด": "barcode", "barcode": "barcode",
    "สต็อกต่ำ": "min_stock_level", "จุดแจ้งเตือนสต็อกต่ำ": "min_stock_level", "min": "min_stock_level",
    "คำค้น": "search_keywords", "คีย์เวิร์ด": "search_keywords", "keywords": "search_keywords",
}
_FIELD_LABELS = {"unit": "หน่วย", "sale_price": "ราคา", "brand": "แบรนด์", "category": "หมวด",
                 "barcode": "บาร์โค้ด", "min_stock_level": "สต็อกต่ำ", "search_keywords": "คำค้น"}
_FIELD_MAX = {"unit": 32, "brand": 120, "category": 150, "barcode": 64, "search_keywords": 2000}
_PRICE_RE = re.compile(r"^\d{1,10}(?:\.\d{1,2})?$")
_INT_RE = re.compile(r"^\d{1,9}$")


def _check_sku(sku: str) -> str | None:
    if not _SKU_RE.match(sku):
        return "รหัสสินค้า (SKU) ต้องยาวไม่เกิน 64 ตัว และไม่มีช่องว่าง"
    return None


def parse_create_product(rest: str) -> Command:
    rest = rest.strip()
    if not rest:
        return Command("create_product", error=CREATE_PRODUCT_USAGE)
    parts = [p.strip() for p in rest.split("|")]
    head = parts[0].split(None, 1)
    sku = head[0]
    name = " ".join(head[1].split()) if len(head) > 1 else ""
    err = _check_sku(sku)
    if err:
        return Command("create_product", error=err)
    if not name:
        return Command("create_product", error="กรุณาระบุชื่อสินค้า\n" + CREATE_PRODUCT_USAGE)
    if len(name) > 255:
        return Command("create_product", error="ชื่อสินค้ายาวเกิน 255 ตัวอักษร")
    fields: dict[str, str] = {"sku": sku, "name": name}
    for part in parts[1:]:
        if not part:
            continue
        m = re.match(r"^([^:：=]+)\s*[:：=]\s*(.*)$", part)
        if not m:
            return Command("create_product", error=f"ตัวเลือก \"{part}\" ต้องอยู่ในรูปแบบ ชื่อ:ค่า เช่น ราคา:199\n" + CREATE_PRODUCT_USAGE)
        key = _FIELD_KEYS.get(m.group(1).strip().lower())
        value = " ".join(m.group(2).split())
        if key is None:
            return Command("create_product", error=f"ไม่รู้จักตัวเลือก \"{m.group(1).strip()}\" (ใช้ได้: ราคา, หน่วย, แบรนด์, หมวด, บาร์โค้ด, สต็อกต่ำ, คำค้น)")
        if key in fields:
            return Command("create_product", error=f"ระบุ{_FIELD_LABELS[key]}ซ้ำ")
        if not value:
            return Command("create_product", error=f"กรุณาระบุค่าของ{_FIELD_LABELS[key]}")
        if key == "sale_price":
            v = value.replace(",", "").replace("บาท", "").strip()
            if not _PRICE_RE.match(v):
                return Command("create_product", error="ราคาต้องเป็นตัวเลขไม่ติดลบ เช่น ราคา:18,900 หรือ ราคา:18900.50")
            value = v
        elif key == "min_stock_level":
            if not _INT_RE.match(value):
                return Command("create_product", error="สต็อกต่ำต้องเป็นจำนวนเต็มไม่ติดลบ เช่น สต็อกต่ำ:5")
        elif len(value) > _FIELD_MAX[key]:
            return Command("create_product", error=f"{_FIELD_LABELS[key]}ยาวเกิน {_FIELD_MAX[key]} ตัวอักษร")
        fields[key] = value
    return Command("create_product", sku=sku, query=name, fields=tuple(fields.items()))


def parse_bind_photo(rest: str) -> Command:
    rest = rest.strip()
    if not rest:
        return Command("bind_photo", error=BIND_PHOTO_USAGE)
    tokens = rest.split()
    if len(tokens) > 1:
        return Command("bind_photo", error="รหัสสินค้า (SKU) ต้องไม่มีช่องว่าง พิมพ์เช่น: เพิ่มรูป SKU-001")
    err = _check_sku(tokens[0])
    if err:
        return Command("bind_photo", error=err)
    return Command("bind_photo", sku=tokens[0])


# ------------------------------------------------------------------ stock movement report (LINE)
REPORT_WORDS = {"รายงาน", "รายงานเข้าออก", "รายงานสินค้าเข้าออก", "ประวัติ", "ประวัติเข้าออก", "เข้าออก",
                "report", "history"}
# Longer prefixes first.
REPORT_PREFIXES = ("รายงานสินค้าเข้าออก", "รายงานเข้าออก", "ประวัติเข้าออก", "รายงาน", "ประวัติ", "เข้าออก",
                   "report", "history")


# ------------------------------------------------------------------ UO-15: edit / delete product commands
DELETE_PRODUCT_PREFIXES = ("deleteproduct", "ลบรายการสินค้า", "ลบสินค้า", "ลบ")
DELETE_PRODUCT_USAGE = "กรุณาระบุรหัสสินค้า พิมพ์เช่น: ลบสินค้า SKU-001"
EDIT_PRICE_PREFIXES = ("แก้ราคา", "แก้ไขราคา", "editprice")
EDIT_PRODUCT_PREFIXES = ("editproduct", "แก้ไขสินค้า", "แก้สินค้า", "แก้ไข", "แก้")
EDIT_PRODUCT_USAGE = "กรุณาระบุรหัสสินค้า พิมพ์เช่น: แก้สินค้า SKU-001"


def parse_sku_command(kind: str, rest: str, usage: str) -> Command:
    tokens = rest.split()
    if not tokens:
        return Command(kind, error=usage)
    if len(tokens) > 1:
        return Command(kind, error="รหัสสินค้า (SKU) ต้องไม่มีช่องว่าง")
    return Command(kind, sku=tokens[0])


def parse_edit_price(rest: str) -> Command:
    tokens = rest.split()
    if len(tokens) != 2:
        return Command("edit_product", error="รูปแบบ: แก้ราคา <SKU> <ราคา> เช่น แก้ราคา SKU-001 1200")
    return Command("edit_product", sku=tokens[0], query="ราคา=" + tokens[1])


def parse_edit_product(rest: str) -> Command:
    tokens = rest.split(maxsplit=1)
    if not tokens:
        return Command("edit_product", error=EDIT_PRODUCT_USAGE)
    sku = tokens[0]
    extra = tokens[1].strip() if len(tokens) > 1 else ""
    return Command("edit_product", sku=sku, query=extra)


# ------------------------------------------------------------------ UO-16: transfer / low stock
LOW_STOCK_WORDS = {"ของใกล้หมด", "สินค้าใกล้หมด", "แจ้งเตือนสต็อก", "สต็อกใกล้หมด", "ของใกล้จะหมด", "lowstock", "low stock"}
TRANSFER_PREFIXES = ("โอนย้ายสินค้า", "โอนย้าย", "โอนคลัง", "โอนสินค้า", "transfer", "โอน")
TRANSFER_USAGE = ("รูปแบบไม่ถูกต้อง พิมพ์เช่น:\n"
                  "โอน SKU-101 จาก คลัง1 ไป คลัง2 5 TF-001\n"
                  "หรือ  โอน SKU-101 5 จาก คลัง1 ไป คลัง2 TF-001\n"
                  "หรือพิมพ์  โอนย้าย  เพื่อให้ระบบถามทีละขั้น")


def parse_transfer(rest: str) -> Command:
    tokens = _split_warehouse_tokens(rest.split())
    if not tokens:
        return Command("transfer_start")
    sku = tokens[0]
    if normalize_warehouse(sku) or sku in ("จาก", "ไป"):
        return Command("transfer", error="กรุณาระบุรหัสสินค้า (SKU) ต่อจากคำว่า โอน\n" + TRANSFER_USAGE)
    body = tokens[1:]
    if not body:
        return Command("transfer_start", sku=sku)
    if "จาก" not in body or "ไป" not in body:
        return Command("transfer", sku=sku, error=TRANSFER_USAGE)
    i_from = body.index("จาก")
    i_to = body.index("ไป")
    if i_to < i_from or i_from + 1 >= len(body) or i_to + 1 >= len(body):
        return Command("transfer", sku=sku, error=TRANSFER_USAGE)
    src_tok = body[i_from + 1]
    dst_tok = body[i_to + 1]
    src = normalize_warehouse(src_tok) or src_tok
    dst = normalize_warehouse(dst_tok) or dst_tok
    before = body[:i_from]
    between = body[i_from + 2:i_to]
    after = body[i_to + 2:]
    if between:
        return Command("transfer", sku=sku, error=TRANSFER_USAGE)
    qty_tok = None
    tail: list[str] = []
    if before:
        # โอน SKU <qty> จาก A ไป B <ref>
        qty_tok = before[0]
        if len(before) > 1:
            return Command("transfer", sku=sku, error=TRANSFER_USAGE)
        tail = after
    else:
        # โอน SKU จาก A ไป B <qty> <ref>
        if not after:
            return Command("transfer", sku=sku, error="ไม่พบจำนวนที่ต้องการโอน\n" + TRANSFER_USAGE)
        qty_tok = after[0]
        tail = after[1:]
    qty_tok = qty_tok.replace(",", "")
    if not _PLAIN_INT_RE.match(qty_tok):
        return Command("transfer", sku=sku, error="จำนวนโอนย้ายต้องเป็นตัวเลข\n" + TRANSFER_USAGE)
    qty = int(qty_tok)
    if qty <= 0:
        return Command("transfer", sku=sku, error="จำนวนโอนย้ายต้องมากกว่า 0")
    if qty > 1_000_000:
        return Command("transfer", sku=sku, error="จำนวนมากเกินไป")
    if not tail:
        return Command("transfer", sku=sku, error="กรุณาระบุเลขที่เอกสาร (บังคับ) พิมพ์เช่น: โอน SKU-101 จาก คลัง1 ไป คลัง2 5 TF-001")
    ref_no, err = validate_ref_no(tail[0])
    if err:
        return Command("transfer", sku=sku, error=err)
    note = " ".join(tail[1:]).strip() or None
    if note and len(note) > NOTE_MAX:
        return Command("transfer", sku=sku, error=f"หมายเหตุยาวเกิน {NOTE_MAX} ตัวอักษร")
    return Command("transfer", sku=sku, warehouse_code=src, dest_warehouse_code=dst, qty=qty, ref_no=ref_no, note=note)


# ------------------------------------------------------------------ UO-18: reservation / summary / spec commands
RESERVE_PREFIXES = ("จองสต็อก", "จองสินค้า", "จอง")
RELEASE_PREFIXES = ("ปลดจองสต็อก", "ยกเลิกจอง", "ปลดจอง")
RESERVATION_LIST_WORDS = {"รายการจอง", "ดูจอง", "รายการที่จอง", "รายการจองทั้งหมด", "reservations"}
RESERVATION_LIST_PREFIXES = ("รายการจอง", "ดูรายการจอง", "ดูจอง")
SUMMARY_WORDS = {"สรุปวันนี้", "สรุปสต็อก", "รายงานวันนี้", "สรุปสต็อกวันนี้", "สรุปยอดวันนี้", "summary"}
SPEC_PREFIXES = ("สเปกสินค้า", "แชร์สเปก", "สเปคสินค้า", "สเปก", "สเปค", "แชร์")
RESERVE_USAGE = ("รูปแบบไม่ถูกต้อง พิมพ์เช่น:\n"
                 "จอง SKU-101 5 คลัง1 PO-001 ชื่อโครงการ\n"
                 "หรือ  จอง SKU-101 คลัง1 5 PO-001")
RELEASE_USAGE = ("รูปแบบไม่ถูกต้อง พิมพ์เช่น:\n"
                 "ปลดจอง SKU-101 5 คลัง1 PO-001\n"
                 "หรือ  ปลดจอง SKU-101 คลัง1 5 PO-001")
SPEC_USAGE = "กรุณาระบุรหัสสินค้า พิมพ์เช่น: สเปก SKU-001"


def _parse_reservation(kind: str, rest: str) -> Command:
    usage = RESERVE_USAGE if kind == "reserve" else RELEASE_USAGE
    verb = "จอง" if kind == "reserve" else "ปลดจอง"
    tokens = _split_warehouse_tokens(rest.split())
    if len(tokens) < 4:
        return Command(kind, error=usage)
    wh_positions = [i for i, t in enumerate(tokens) if normalize_warehouse(t)]
    if not wh_positions or wh_positions[0] == 0:
        return Command(kind, error="ไม่พบรหัสคลัง " + usage)
    wh_idx = wh_positions[0]
    warehouse_code = normalize_warehouse(tokens[wh_idx]) or ""
    before = tokens[:wh_idx]
    after = tokens[wh_idx + 1:]
    qty_tok = None
    if len(before) >= 2 and _PLAIN_INT_RE.match(before[-1].replace(",", "")) and len(before) == 2:
        # จอง SKU qty คลัง ...
        sku = before[0]
        qty_tok = before[1]
        tail = after
    elif len(before) == 1:
        # จอง SKU คลัง qty ...
        sku = before[0]
        if not after:
            return Command(kind, error=f"ไม่พบจำนวนที่ต้องการ{verb}\n" + usage)
        qty_tok = after[0]
        tail = after[1:]
    else:
        return Command(kind, error=usage)
    qty_tok = qty_tok.replace(",", "")
    if not _PLAIN_INT_RE.match(qty_tok):
        return Command(kind, error=f"จำนวน{verb}ต้องเป็นตัวเลข\n" + usage)
    qty = int(qty_tok)
    if qty <= 0:
        return Command(kind, error=f"จำนวน{verb}ต้องมากกว่า 0")
    if qty > 1_000_000:
        return Command(kind, error="จำนวนมากเกินไป")
    if not tail:
        return Command(kind, error=f"กรุณาระบุเลขที่เอกสาร PO/QT (บังคับ) พิมพ์เช่น: {verb} SKU-101 5 คลัง1 PO-001")
    ref_no, err = validate_ref_no(tail[0])
    if err:
        return Command(kind, error=err)
    project = " ".join(tail[1:]).strip() or None
    if project and len(project) > 200:
        return Command(kind, error="ชื่อโครงการยาวเกิน 200 ตัวอักษร")
    return Command(kind, sku=sku, warehouse_code=warehouse_code, qty=qty, ref_no=ref_no, note=project)



# ------------------------------------------------------------------ UO-19: logistics (packing / delivery tracking)
LOGI_LIST_WORDS = {"แพ็ก", "แพ็ค", "รายการแพ็ก", "รายการแพ็ค", "จัดส่ง", "รายการส่ง", "รายการจัดส่ง", "logistics"}
LOGI_CREATE_PREFIXES = ("สร้างส่ง", "สร้างจัดส่ง", "สร้างรายการส่ง")
LOGI_STATUS_PREFIXES = ("สถานะส่ง", "สถานะจัดส่ง", "สถานะแพ็ก")
LOGI_PHOTO_PACK_PREFIXES = ("แนบรูปแพ็ก", "แนบรูปแพ็ค", "แนบรูปการแพ็ก")
LOGI_PHOTO_POD_PREFIXES = ("แนบรูปส่ง", "แนบรูปส่งของ", "แนบรูปจัดส่ง", "แนบpod")
LOGI_PHOTO_BILL_PREFIXES = ("แนบบิลจัดของ", "แนบรูปบิลจัดของ", "แนบรูปบิล", "เพิ่มบิลจัดของ")
LOGI_BOX_PREFIXES = ("จำนวนกล่อง", "ตั้งจำนวนกล่อง")
LOGI_BOX_RECV_PREFIXES = ("กล่องที่ได้รับ", "รับกล่อง", "ยืนยันจำนวนกล่อง")
LOGI_SETTINGS_WORDS = {"ตั้งค่าจัดส่ง", "ตั้งค่าการจัดส่ง", "ตั้งค่าบิลจัดของ"}
LOGI_AMOUNT_PREFIXES = ("ยอดบิล", "ยอดเงินบิล", "ตั้งยอดบิล", "ยอดเงินส่ง")
LOGI_KPI_WORDS = {"สรุปจัดส่ง", "สรุปส่งของ", "สรุปแพ็ก", "kpiจัดส่ง", "kpi จัดส่ง"}
LOGI_CREATE_USAGE = "รูปแบบไม่ถูกต้อง พิมพ์เช่น: สร้างส่ง PO-001 โครงการบ้านคุณเอ"
LOGI_STATUS_USAGE = "กรุณาระบุเลขที่เอกสารหรือรหัสจัดส่ง พิมพ์เช่น: สถานะส่ง PO-001 หรือ สถานะส่ง SHP-261224-AB12"


def _parse_logistics(cleaned: str, low: str) -> Command | None:
    if low in LOGI_LIST_WORDS:
        return Command("logi_list")
    rest = _starts_with_prefix(cleaned, LOGI_CREATE_PREFIXES)
    if rest is not None:
        toks = rest.split()
        if not toks:
            return Command("logi_create", error=LOGI_CREATE_USAGE)
        return Command("logi_create", ref_no=toks[0], note=" ".join(toks[1:]) or None)
    rest = _starts_with_prefix(cleaned, LOGI_STATUS_PREFIXES)
    if rest is not None:
        toks = rest.split()
        if not toks:
            return Command("logi_status", error=LOGI_STATUS_USAGE)
        return Command("logi_status", query=toks[0])
    if low in LOGI_SETTINGS_WORDS or any(low.startswith(w + " ") for w in LOGI_SETTINGS_WORDS):
        return Command("logi_settings")
    if low in LOGI_KPI_WORDS or any(low.startswith(w + " ") for w in LOGI_KPI_WORDS):
        period = "week"
        if "ปี" in low or "year" in low:
            period = "year"
        elif "เดือน" in low or "month" in low:
            period = "month"
        return Command("logi_kpi", query=period)
    rest = _starts_with_prefix(cleaned, LOGI_AMOUNT_PREFIXES)
    if rest is not None:
        toks = rest.split()
        if len(toks) < 2:
            return Command("logi_amount", error="รูปแบบไม่ถูกต้อง พิมพ์เช่น: ยอดบิล SHP-... 12500")
        return Command("logi_amount", ref_no=toks[0], note=toks[1])
    for kind, prefixes in (("box", LOGI_BOX_PREFIXES), ("boxrecv", LOGI_BOX_RECV_PREFIXES)):
        rest = _starts_with_prefix(cleaned, prefixes)
        if rest is not None:
            toks = rest.split()
            if len(toks) < 2:
                return Command("logi_boxes", error="รูปแบบไม่ถูกต้อง พิมพ์เช่น: จำนวนกล่อง SHP-... 3", query=kind)
            return Command("logi_boxes", query=kind, ref_no=toks[0], note=toks[1])
    for kind, prefixes in (("packing", LOGI_PHOTO_PACK_PREFIXES), ("pod", LOGI_PHOTO_POD_PREFIXES),
                           ("bill", LOGI_PHOTO_BILL_PREFIXES)):
        rest = _starts_with_prefix(cleaned, prefixes)
        if rest is not None:
            toks = rest.split()
            if not toks:
                verb = {"packing": "แนบรูปแพ็ก", "pod": "แนบรูปส่ง", "bill": "แนบบิลจัดของ"}[kind]
                return Command("logi_photo", error=f"กรุณาระบุเลขที่เอกสารหรือรหัสจัดส่ง พิมพ์เช่น: {verb} PO-001",
                               query=kind)
            return Command("logi_photo", query=kind, ref_no=toks[0])
    return None


# ------------------------------------------------------------------ UO-20: OCR scan / accounting summary / user guide
GUIDE_WORDS = {"คู่มือ", "วิธีใช้", "คู่มือวิธีใช้", "วิธีสแกน", "คู่มือการใช้งาน", "สอนใช้งาน", "guide", "วิธีใช้งาน"}
OCR_START_WORDS = {"สแกนเอกสาร", "สแกนสลิป", "สแกนใบเสร็จ", "ocr", "สแกนใบกำกับภาษี", "สแกน po", "สแกนpo",
                   "อ่านเอกสาร", "สแกนใบส่งของ"}
OCR_LIST_WORDS = {"รายการสแกน", "รายการเอกสาร", "เอกสารที่สแกน"}
ACCOUNTING_SUMMARY_WORDS = {"สรุปบัญชี", "สรุปบัญชีวันนี้", "สรุปบัญชีเดือนนี้", "สรุปรายรับรายจ่าย", "บัญชี"}


def _parse_ocr(cleaned: str, low: str) -> Command | None:
    if low in GUIDE_WORDS:
        return Command("guide")
    if low in OCR_START_WORDS:
        hint = {"สแกนสลิป": "bank_slip", "สแกนใบเสร็จ": "receipt", "สแกนใบกำกับภาษี": "tax_invoice",
                "สแกน po": "po", "สแกนpo": "po", "สแกนใบส่งของ": "delivery_note"}.get(low)
        return Command("ocr_start", query=hint or "")
    if low in OCR_LIST_WORDS:
        return Command("ocr_list")
    if low in ACCOUNTING_SUMMARY_WORDS or low.startswith("สรุปบัญชี "):
        rest = low[len("สรุปบัญชี"):].strip() if low.startswith("สรุปบัญชี") else ""
        period = "month" if ("เดือน" in rest) else "today"
        if rest in ("ทั้งหมด", "all"):
            period = "all"
        return Command("accounting_summary", query=period)
    return None


# ------------------------------------------------------------------ UO-21: RMA / damaged returns + stock take
RMA_LIST_WORDS = {"รับคืน", "ของชำรุด", "สินค้าชำรุด", "rma", "รายการคืน", "รายการรับคืน", "ของคืน"}
RMA_QUARANTINE_WORDS = {
    "คลังพัก", "คลังพักสินค้า", "คลังพักรับคืน", "รอตรวจคืน", "สถานะรับคืน",
    "สินค้าพักคืน", "ของพักคืน", "quarantine", "wh-rtn",
}
RMA_CREATE_PREFIXES = ("สร้างคืน", "เปิดเคสคืน", "แจ้งคืน", "สร้างรับคืน")
RMA_PHOTO_PREFIXES = ("แนบรูปคืน", "แนบรูปรับคืน", "แนบรูปชำรุด", "แนบรูปของคืน")
RMA_CREATE_USAGE = "รูปแบบ: สร้างคืน <เลขเอกสาร> <SKU> <จำนวน> [เหตุผล] เช่น  สร้างคืน INV-001 SKU-101 2 ชำรุด"
STOCKTAKE_LIST_WORDS = {"นับสต็อก", "ตรวจนับ", "stocktake", "นับสต๊อก", "ตรวจนับสต็อก"}
STOCKTAKE_OPEN_PREFIXES = ("เปิดนับ", "เริ่มนับ")
STOCKTAKE_COUNT_PREFIXES = ("นับ",)
STOCKTAKE_SUBMIT_PREFIXES = ("ส่งอนุมัติ", "ส่งขอนุมัติ", "ส่งอนุมัตินับ")
STOCKTAKE_COUNT_USAGE = "รูปแบบ: นับ <ST-... หรือ WH-01> <SKU> <จำนวน> เช่น  นับ WH-01 SKU-101 12"


def _parse_uo21(cleaned: str, low: str) -> Command | None:
    if low in RMA_QUARANTINE_WORDS:
        return Command("rma_quarantine")
    if low in RMA_LIST_WORDS:
        return Command("rma_list")
    rest = _starts_with_prefix(cleaned, RMA_PHOTO_PREFIXES)
    if rest is not None:
        toks = rest.split()
        if not toks:
            return Command("rma_photo", error="กรุณาระบุรหัสเคส เช่น  แนบรูปคืน RMA-261224-AB12")
        return Command("rma_photo", query=toks[0])
    rest = _starts_with_prefix(cleaned, RMA_CREATE_PREFIXES)
    if rest is not None:
        toks = rest.split()
        if len(toks) < 3:
            return Command("rma_create", error=RMA_CREATE_USAGE)
        m = QTY_RE.match(toks[2])
        if not m:
            return Command("rma_create", error="จำนวนต้องเป็นตัวเลข · " + RMA_CREATE_USAGE)
        return Command("rma_create", ref_no=toks[0], sku=toks[1], qty=int(m.group(1)),
                       note=" ".join(toks[3:]) or None)
    if low in STOCKTAKE_LIST_WORDS:
        return Command("st_list")
    rest = _starts_with_prefix(cleaned, STOCKTAKE_OPEN_PREFIXES)
    if rest is not None:
        toks = rest.split()
        if not toks:
            return Command("st_open", error="กรุณาระบุคลัง เช่น  เปิดนับ WH-01")
        wh = normalize_warehouse(toks[0]) or toks[0].upper()
        return Command("st_open", warehouse_code=wh, note=" ".join(toks[1:]) or None)
    rest = _starts_with_prefix(cleaned, STOCKTAKE_SUBMIT_PREFIXES)
    if rest is not None:
        toks = rest.split()
        if not toks:
            return Command("st_submit", error="กรุณาระบุรหัสรอบนับ เช่น  ส่งอนุมัติ ST-261224-AB12")
        return Command("st_submit", query=toks[0])
    rest = _starts_with_prefix(cleaned, STOCKTAKE_COUNT_PREFIXES)
    if rest is not None:
        toks = rest.split()
        if len(toks) < 3:
            return Command("st_count", error=STOCKTAKE_COUNT_USAGE)
        m = QTY_RE.match(toks[2])
        if not m:
            return Command("st_count", error="จำนวนที่นับต้องเป็นตัวเลข · " + STOCKTAKE_COUNT_USAGE)
        target = normalize_warehouse(toks[0]) or toks[0].upper()
        return Command("st_count", query=target, sku=toks[1], qty=int(m.group(1)), note=" ".join(toks[3:]) or None)
    return None


# ------------------------------------------------------------------ UO-22: purchase orders / incoming stock
PO_LIST_WORDS = {"ของกำลังเข้า", "po", "ใบสั่งซื้อ", "รายการ po", "รายการpo", "รายการใบสั่งซื้อ", "ของเข้า",
                 "purchase order", "purchase orders"}
PO_RECEIVE_PREFIXES = ("รับpo", "รับ po", "รับใบสั่งซื้อ", "รับของ po", "รับของpo")
PO_RECEIVE_USAGE = "รูปแบบ: รับpo <PO-...> [SKU] [จำนวน] เช่น  รับpo PO-261224-AB12 SKU-101 5"


def _parse_uo22(cleaned: str, low: str) -> Command | None:
    if low in PO_LIST_WORDS:
        return Command("po_list")
    rest = _starts_with_prefix(cleaned, PO_RECEIVE_PREFIXES)
    if rest is None and low.startswith("รับpo") and len(low) > 4 and low[4] not in " " and not ("\u0e00" <= low[4] <= "\u0e7f"):
        rest = cleaned[4:].strip()
    if rest is not None:
        toks = rest.split()
        if not toks:
            return Command("po_receive", error=PO_RECEIVE_USAGE)
        qty = 0
        sku = ""
        if len(toks) >= 3:
            m = QTY_RE.match(toks[2])
            if not m:
                return Command("po_receive", error="จำนวนต้องเป็นตัวเลข · " + PO_RECEIVE_USAGE)
            qty = int(m.group(1))
            if qty <= 0:
                return Command("po_receive", error="จำนวนต้องมากกว่า 0 · " + PO_RECEIVE_USAGE)
            sku = toks[1]
        elif len(toks) == 2:
            if toks[1].isdigit():
                qty = int(toks[1])
            else:
                sku = toks[1]
        return Command("po_receive", ref_no=toks[0].upper(), sku=sku, qty=qty)
    parts = cleaned.split()
    if len(parts) == 2 and parts[0] == "ใบสั่งซื้อ" and parts[1].upper().startswith("PO-"):
        return Command("po_list", query=parts[1].upper())
    return None


# ------------------------------------------------------------------ UO-23: AR aging
QUOTE_WORDS = {"ใบเสนอราคา", "เสนอราคา", "quote", "quotes", "quotation", "ใบเสนอราคาล่าสุด"}

# ------------------------------------------------------------------ UO-29: quotation company logo via LINE chat
QUOTE_LOGO_WORDS = {"เปลี่ยนโลโก้", "ตั้งโลโก้", "อัปโหลดโลโก้", "อัพโหลดโลโก้", "แก้ไขโลโก้", "โลโก้ใบเสนอราคา",
                   "เปลี่ยนโลโก้ใบเสนอราคา", "ตั้งโลโก้ใบเสนอราคา",
                   "upload logo", "set logo", "change logo", "logo"}


# ------------------------------------------------------------------ UO-27: create quotation in LINE chat
QUOTE_CREATE_PREFIXES = ("สร้างใบเสนอราคา", "ออกใบเสนอราคา", "ทำใบเสนอราคา",
                         "new quote", "create quote", "new quotation", "create quotation")


def _parse_quote_create(cleaned: str, low: str) -> Command | None:
    for p in sorted(QUOTE_CREATE_PREFIXES, key=len, reverse=True):
        if low == p:
            return Command("quote_create")
        if low.startswith(p + " "):
            rest = cleaned[len(p):].strip()
        elif low.startswith(p) and not p[0].isascii():
            rest = cleaned[len(p):].strip()
        else:
            continue
        if rest.startswith("ให้"):
            rest = rest[len("ให้"):].strip()
        return Command("quote_create", query=rest[:200])
    return None
AR_WORDS = {"บิลค้างชำระ", "ลูกหนี้", "ar", "บิลเกินกำหนด", "อายุหนี้", "บิลค้าง", "ar aging"}


# ------------------------------------------------------------------ UO-26: Personal expense reimbursement & Special Menu
EXPENSE_MENU_WORDS = {
    "เมนูพิเศษ", "เมนูค่าใช้จ่าย", "เมนูส่วนตัว", "เมนูเบิก", "ค่าใช้จ่ายส่วนตัว", "special menu",
}
EXPENSE_START_WORDS = {
    "เบิกค่าใช้จ่าย", "เบิก", "สแกนเบิก", "ส่งใบเสร็จเบิก", "เบิกค่าน้ำมัน",
    "สแกนใบเสร็จเบิก", "บันทึกค่าใช้จ่าย", "เบิกเงิน",
}
EXPENSE_LIST_WORDS = {
    "รายการเบิก", "เบิกของฉัน", "ประวัติเบิก", "ค่าใช้จ่ายของฉัน", "รายการค่าใช้จ่าย",
}
EXPENSE_ADMIN_PREFIXES = ("สรุปเบิกรายคน", "สรุปเบิกทั้งหมด", "สรุปเบิกทุกคน")
EXPENSE_CAT_PREFIXES = (
    "สรุปเบิกแยกหมวด", "สรุปแยกหมวด", "แยกหมวด", "ค่าใช้จ่ายแยกหมวด",
)
EXPENSE_SUMMARY_PREFIXES = (
    "สรุปเบิก", "เบิกวันนี้", "เบิกเดือนนี้", "เบิกปีนี้",
    "ค่าใช้จ่ายวันนี้", "ค่าใช้จ่ายเดือนนี้", "ค่าใช้จ่ายปีนี้",
)


def _norm_be_year(y: int) -> int:
    return y - 543 if y >= 2400 else y


def _parse_expense_period(rest: str) -> str:
    """Parse period specifier into 'today' | 'month' | 'year' | 'month:YYYY-MM' | 'year:YYYY'."""
    s = re.sub(r"\s+", " ", (rest or "").strip().lower())
    if not s:
        return "month"
    if "วันนี้" in s or s == "today":
        return "today"
    if "เดือนนี้" in s or s == "month":
        return "month"
    if "ปีนี้" in s or s == "year":
        return "year"
    # YYYY-MM or YYYY/MM (with BE support e.g. 2569-12)
    m = re.fullmatch(r"(\d{4})[-/](\d{1,2})", s)
    if m:
        y, mo = _norm_be_year(int(m.group(1))), int(m.group(2))
        if 1 <= mo <= 12 and 2000 <= y <= 2100:
            return f"month:{y:04d}-{mo:02d}"
    # MM/YYYY or MM-YYYY (with BE support e.g. 12/2569)
    m = re.fullmatch(r"(\d{1,2})[-/](\d{4})", s)
    if m:
        mo, y = int(m.group(1)), _norm_be_year(int(m.group(2)))
        if 1 <= mo <= 12 and 2000 <= y <= 2100:
            return f"month:{y:04d}-{mo:02d}"
    # YYYY (with BE support e.g. 2569 -> 2026)
    m = re.fullmatch(r"(\d{4})", s)
    if m:
        y = _norm_be_year(int(m.group(1)))
        if 2000 <= y <= 2100:
            return f"year:{y:04d}"
    return "month"


def _parse_uo26(cleaned: str, low: str) -> Command | None:
    compact = re.sub(r"\s+", " ", low).strip()
    if compact in EXPENSE_MENU_WORDS:
        return Command("expense_menu")
    if compact in EXPENSE_START_WORDS:
        return Command("expense_start")
    if compact in EXPENSE_LIST_WORDS:
        return Command("expense_list")

    # Admin per-user summaries: สรุปเบิกรายคน [วันนี้|เดือนนี้|ปีนี้|MM/YYYY|YYYY-MM|YYYY]
    for pref in EXPENSE_ADMIN_PREFIXES:
        if compact == pref or compact.startswith(pref):
            rest = compact[len(pref):].strip()
            return Command("expense_admin_summary", query=_parse_expense_period(rest))

    # Category-focused personal summaries: สรุปเบิกแยกหมวด / สรุปแยกหมวด / แยกหมวด
    for pref in EXPENSE_CAT_PREFIXES:
        if compact == pref or compact.startswith(pref):
            rest = compact[len(pref):].strip()
            return Command("expense_summary", query="cat|" + _parse_expense_period(rest))

    # Personal summaries: สรุปเบิกวันนี้ / สรุปเบิกเดือนนี้ / สรุปเบิกปีนี้ / สรุปเบิก 12/2569 / สรุปเบิก 2569
    if compact in ("เบิกวันนี้", "ค่าใช้จ่ายวันนี้"):
        return Command("expense_summary", query="today")
    if compact in ("เบิกเดือนนี้", "ค่าใช้จ่ายเดือนนี้"):
        return Command("expense_summary", query="month")
    if compact in ("เบิกปีนี้", "ค่าใช้จ่ายปีนี้"):
        return Command("expense_summary", query="year")
    if compact == "สรุปเบิก" or compact.startswith("สรุปเบิก"):
        rest = compact[len("สรุปเบิก"):].strip()
        return Command("expense_summary", query=_parse_expense_period(rest))
    return None


# ------------------------------------------------------------------ UO-30: LINE document creation & admin approval center
APPROVAL_QUEUE_WORDS = {
    "รออนุมัติ", "รายการรออนุมัติ", "อนุมัติ", "คิวอนุมัติ", "รอตรวจ",
    "pending", "approvals", "pending approvals",
}
APPROVAL_FILTER_MAP = {
    "เบิก": "expense", "ค่าใช้จ่าย": "expense", "expense": "expense", "expenses": "expense",
    "ใบเสนอราคา": "quote", "เสนอราคา": "quote", "quote": "quote", "quotes": "quote",
    "po": "po", "ใบสั่งซื้อ": "po",
    "นับสต็อก": "stocktake", "ตรวจนับ": "stocktake", "stocktake": "stocktake", "st": "stocktake",
    "รับคืน": "rma", "คืนสินค้า": "rma", "rma": "rma",
    "สแกน": "ocr", "เอกสาร": "ocr", "ocr": "ocr",
}
PO_CREATE_PREFIXES = (
    "สร้างใบสั่งซื้อ", "ออกใบสั่งซื้อ", "ทำใบสั่งซื้อ",
    "สร้าง po", "สร้างpo", "create po", "new po",
)
SUPPLIER_CREATE_PREFIXES = (
    "สร้างซัพพลายเออร์", "เพิ่มซัพพลายเออร์", "ซัพพลายเออร์ใหม่",
    "create supplier", "new supplier",
)
AR_CUSTOMER_CREATE_PREFIXES = (
    "สร้างลูกค้า", "เพิ่มลูกค้า", "ลูกค้าใหม่",
    "create customer", "new customer",
)
AR_INVOICE_CREATE_PREFIXES = (
    "สร้างใบแจ้งหนี้", "ออกใบแจ้งหนี้", "สร้างบิลลูกหนี้", "ออกบิลลูกหนี้", "สร้างบิลค้างชำระ",
    "create invoice", "new invoice",
)
AR_PAYMENT_CREATE_PREFIXES = (
    "บันทึกรับชำระ", "รับชำระ", "ชำระบิล", "ตัดชำระ",
    "record payment", "ar payment",
)
ACCT_INCOME_PREFIXES = ("บันทึกรายรับ", "เพิ่มรายรับ", "ลงรายรับ", "record income")
ACCT_EXPENSE_PREFIXES = ("บันทึกรายจ่าย", "เพิ่มรายจ่าย", "ลงรายจ่าย", "record expense")


def _match_doc_prefix(cleaned: str, low: str, prefixes: tuple[str, ...]) -> str | None:
    for p in sorted(prefixes, key=len, reverse=True):
        if low == p:
            return ""
        if low.startswith(p + " "):
            return cleaned[len(p):].strip()
        if low.startswith(p) and not p[0].isascii() and len(cleaned) > len(p):
            # Allow Thai prefix without space only when followed by non-Thai or whitespace
            nxt = cleaned[len(p)]
            if not ("\u0e00" <= nxt <= "\u0e7f"):
                return cleaned[len(p):].strip()
    return None


def _parse_uo30(cleaned: str, low: str) -> Command | None:
    compact = re.sub(r"\s+", " ", low).strip()
    if compact in APPROVAL_QUEUE_WORDS:
        return Command("approval_queue", query="all")
    for pref in ("รออนุมัติ ", "รายการรออนุมัติ ", "คิวอนุมัติ ", "approvals "):
        if compact.startswith(pref):
            flt = compact[len(pref):].strip()
            return Command("approval_queue", query=APPROVAL_FILTER_MAP.get(flt, "all"))

    rest = _match_doc_prefix(cleaned, low, PO_CREATE_PREFIXES)
    if rest is not None:
        return Command("po_create", query=rest[:200])

    rest = _match_doc_prefix(cleaned, low, SUPPLIER_CREATE_PREFIXES)
    if rest is not None:
        return Command("supplier_create", query=rest[:300])

    rest = _match_doc_prefix(cleaned, low, AR_CUSTOMER_CREATE_PREFIXES)
    if rest is not None:
        return Command("ar_customer_create", query=rest[:300])

    rest = _match_doc_prefix(cleaned, low, AR_INVOICE_CREATE_PREFIXES)
    if rest is not None:
        return Command("ar_invoice_create", query=rest[:300])

    rest = _match_doc_prefix(cleaned, low, AR_PAYMENT_CREATE_PREFIXES)
    if rest is not None:
        return Command("ar_payment_create", query=rest[:300])

    rest = _match_doc_prefix(cleaned, low, ACCT_INCOME_PREFIXES)
    if rest is not None:
        return Command("acct_create", query="income|" + rest[:300])

    rest = _match_doc_prefix(cleaned, low, ACCT_EXPENSE_PREFIXES)
    if rest is not None:
        return Command("acct_create", query="expense|" + rest[:300])

    return None


# ================================================================== UO-32: AR Outstanding Balance Report
AR_OUTSTANDING_REPORT_PREFIXES = (
    "รายงานลูกหนี้คงเหลือ",
    "รายงานลูกหนี้ค้างชำระ",
    "รายงานลูกหนี้",
    "ลูกหนี้คงเหลือ",
    "สรุปลูกหนี้คงเหลือ",
    "สรุปลูกหนี้",
    "ยอดค้างชำระ",
    "ar outstanding",
    "ar report",
    "aging",
)
AR_OVERDUE_FILTER_WORDS = {"เกินกำหนด", "ค้างเกินกำหนด", "เลยกำหนด", "overdue"}


def _parse_uo32(cleaned: str, low: str) -> Command | None:
    rest = _match_doc_prefix(cleaned, low, AR_OUTSTANDING_REPORT_PREFIXES)
    if rest is None:
        return None
    tail = rest.strip()
    if not tail:
        return Command("ar_outstanding_report", query="")
    tail_low = tail.lower()
    if tail_low in AR_OVERDUE_FILTER_WORDS:
        return Command("ar_outstanding_report", query="overdue")
    for w in AR_OVERDUE_FILTER_WORDS:
        if tail_low.startswith(w + " "):
            sub = tail[len(w):].strip()[:100]
            return Command("ar_outstanding_report", query=("overdue|" + sub) if sub else "overdue")
    return Command("ar_outstanding_report", query="q|" + tail[:100])


# ================================================================== UO-33: Full Product Report Grouped by Category
PRODUCT_CATEGORY_REPORT_PREFIXES = (
    "รายงานสินค้าทั้งหมดแบ่งตามหมวดหมู่",
    "รายงานสินค้าแบ่งตามหมวดหมู่",
    "รายงานสินค้าทั้งหมดตามหมวดหมู่",
    "รายงานสินค้าทั้งหมดตามหมวด",
    "รายงานสินค้าตามหมวดหมู่",
    "รายงานสินค้าแยกหมวดหมู่",
    "รายงานสินค้าตามหมวด",
    "รายงานสินค้าแยกหมวด",
    "รายงานสินค้าทั้งหมด",
    "รายงานหมวดหมู่สินค้า",
    "รายงานสินค้า",
    "สินค้าแบ่งตามหมวดหมู่",
    "สินค้าตามหมวดหมู่",
    "สินค้าแยกหมวดหมู่",
    "สินค้าตามหมวด",
    "สินค้าแยกหมวด",
    "product category report",
    "product report",
    "catalog report",
)
PRODUCT_LOW_STOCK_FILTER_WORDS = {"สต็อกต่ำ", "ใกล้หมด", "สินค้าใกล้หมด", "low", "lowstock", "low stock"}


def _parse_uo33(cleaned: str, low: str) -> Command | None:
    # Do not hijack movement report commands like "รายงานสินค้าเข้าออก".
    if low.startswith("รายงานสินค้าเข้าออก"):
        return None
    rest = _match_doc_prefix(cleaned, low, PRODUCT_CATEGORY_REPORT_PREFIXES)
    if rest is None:
        return None
    tail = rest.strip()
    if not tail:
        return Command("product_category_report", query="")
    tail_low = tail.lower()
    if tail_low in PRODUCT_LOW_STOCK_FILTER_WORDS:
        return Command("product_category_report", query="low")
    for w in PRODUCT_LOW_STOCK_FILTER_WORDS:
        if tail_low.startswith(w + " "):
            sub = tail[len(w):].strip()[:100]
            return Command("product_category_report", query=("low|" + sub) if sub else "low")
    return Command("product_category_report", query="cat|" + tail[:100])


# ================================================================== UO-34: PromptPay QR (locked amount)
PROMPTPAY_SETUP_PREFIXES = (
    "ตั้งค่าพร้อมเพย์",
    "ตั้งพร้อมเพย์",
    "เปลี่ยนพร้อมเพย์",
    "พร้อมเพย์ตั้งค่า",
    "promptpay setup",
    "promptpay config",
)
PROMPTPAY_QR_PREFIXES = (
    "qr พร้อมเพย์",
    "qrพร้อมเพย์",
    "สร้าง qr พร้อมเพย์",
    "สร้างqrพร้อมเพย์",
    "สร้าง qr",
    "สร้างqr",
    "พร้อมเพย์",
    "promptpay",
)
_PP_NUMERIC_START_RE = re.compile(r"^(?:\d[\d,]*(?:\.\d{1,2})?|\.\d{1,2})(?:\s*(?:บาท|฿|thb))?(?:\s+.*)?$", re.IGNORECASE)


def _parse_uo34(cleaned: str, low: str) -> Command | None:
    compact = re.sub(r"\s+", " ", low).strip()
    if compact in ("ปิดพร้อมเพย์", "ปิดใช้งานพร้อมเพย์"):
        return Command("promptpay_setup", query="off")
    if compact in ("เปิดพร้อมเพย์", "เปิดใช้งานพร้อมเพย์"):
        return Command("promptpay_setup", query="on")

    rest = _match_doc_prefix(cleaned, low, PROMPTPAY_SETUP_PREFIXES)
    if rest is not None:
        return Command("promptpay_setup", query=rest.strip()[:800])

    rest = _match_doc_prefix(cleaned, low, PROMPTPAY_QR_PREFIXES)
    if rest is not None:
        return Command("promptpay_qr", query=rest.strip()[:200])

    # Bare "qr <amount> [note]": ONLY match when followed by a numeric amount so "qr SKU-101" is never hijacked
    if low.startswith("qr "):
        tail = cleaned[3:].strip()
        if tail and _PP_NUMERIC_START_RE.match(tail):
            return Command("promptpay_qr", query=tail[:200])

    return None


# ================================================================== UO-39: Field-Sales Attendance & GPS Check-in
_ATT_MENU_EXACT = {
    "ลงเวลา", "🕘 ลงเวลา / เช็คอิน", "🕘ลงเวลา/เช็คอิน", "ลงเวลา / เช็คอิน", "ลงเวลา/เช็คอิน",
    "เช็คอิน", "เช็กอิน", "checkin", "check-in", "check in", "attendance",
}
_ATT_CLOCK_IN_EXACT = {"เข้างาน", "ลงเวลาเข้า", "ลงเวลาเข้างาน", "เช็คอินเข้างาน", "clock in", "clockin"}
_ATT_VISIT_EXACT = {"เช็คอินลูกค้า", "เช็คอินหน้างาน", "เช็กอินลูกค้า", "เช็กอินหน้างาน"}
_ATT_CLOCK_OUT_EXACT = {"เช็คเอาท์", "เช็กเอาท์", "ออกงาน", "ลงเวลาออก", "ลงเวลาออกงาน", "checkout", "check-out", "check out", "clock out"}
_ATT_HISTORY_EXACT = {"ประวัติลงเวลา", "ประวัติเช็คอิน", "ประวัติเช็กอิน", "ดูประวัติลงเวลา", "📜 ประวัติลงเวลา"}
_ATT_REPORT_PREFIXES = ("รายงานลงเวลา", "รายงานเช็คอิน", "รายงานเช็กอิน", "สรุปลงเวลา")


def _parse_uo39_attendance(cleaned: str, low: str) -> Command | None:
    if cleaned in _ATT_MENU_EXACT or low in _ATT_MENU_EXACT:
        return Command("attendance_menu", query="")
    if cleaned in _ATT_CLOCK_IN_EXACT or low in _ATT_CLOCK_IN_EXACT:
        return Command("attendance_menu", query="clock_in")
    if cleaned in _ATT_VISIT_EXACT or low in _ATT_VISIT_EXACT:
        return Command("attendance_menu", query="visit")
    if cleaned in _ATT_CLOCK_OUT_EXACT or low in _ATT_CLOCK_OUT_EXACT:
        return Command("attendance_menu", query="clock_out")
    if cleaned in _ATT_HISTORY_EXACT or low in _ATT_HISTORY_EXACT:
        return Command("attendance_history")
    for pref in _ATT_REPORT_PREFIXES:
        if low == pref:
            return Command("attendance_report", query="")
        if low.startswith(pref + " "):
            return Command("attendance_report", query=cleaned[len(pref):].strip()[:120])
    return None


# ================================================================== UO-42/43/44/Promo: Categories, Trip Plans, Promotions & Daily Sales Push
_TRIP_MENU_EXACT = {
    "แผนเดินทาง", "🗓️ แผนเดินทาง", "🗓 แผนเดินทาง", "แผนการเดินทาง",
    "ปฏิทินเซลล์", "ปฏิทินเดินทาง", "แผนงานเซลล์", "trip plan", "trips",
}
_TRIP_TODAY_EXACT = {"แผนวันนี้", "แผนเดินทางวันนี้", "ตารางวันนี้"}
_TRIP_TOMORROW_EXACT = {"แผนพรุ่งนี้", "แผนเดินทางพรุ่งนี้", "ตารางพรุ่งนี้"}
_PROMO_EXACT = {
    "โปรโมชั่น", "โปรโมชัน", "🔥 โปรโมชั่น", "🔥 สินค้าโปรโมชั่น",
    "สินค้าโปรโมชั่น", "ดูโปรโมชั่น", "โปร", "promo", "promotions",
}
_SALES_PUSH_EXACT = {
    "ตั้งค่าแจ้งเตือนยอดขาย", "แจ้งเตือนยอดขาย", "ตั้งแจ้งเตือนยอดขาย",
    "กระตุ้นยอดขาย", "แจ้งเตือนกระตุ้นยอดขาย",
}
_CAT_LIST_EXACT = {"จัดการหมวดหมู่", "หมวดหมู่สินค้า", "ดูหมวดหมู่"}


def _parse_uo46_sales_suite(cleaned: str, low: str) -> Command | None:
    if cleaned in _TRIP_MENU_EXACT or low in _TRIP_MENU_EXACT:
        return Command("trip_plan_menu", query="")
    if cleaned in _TRIP_TODAY_EXACT or low in _TRIP_TODAY_EXACT:
        return Command("trip_plan_day", query="today")
    if cleaned in _TRIP_TOMORROW_EXACT or low in _TRIP_TOMORROW_EXACT:
        return Command("trip_plan_day", query="tomorrow")
    if cleaned in _PROMO_EXACT or low in _PROMO_EXACT:
        return Command("promotions_list", query="")
    if cleaned in _SALES_PUSH_EXACT or low in _SALES_PUSH_EXACT:
        return Command("sales_push_settings", query="")
    if cleaned in _CAT_LIST_EXACT or low in _CAT_LIST_EXACT:
        return Command("category_list", query="")
    for pref in ("แก้หมวด ", "แก้ไขหมวด ", "แก้หมวดหมู่ ", "เปลี่ยนชื่อหมวด "):
        if cleaned.startswith(pref):
            return Command("category_rename", query=cleaned[len(pref):].strip()[:240])
    for pref in ("ลบหมวด ", "ลบหมวดหมู่ "):
        if cleaned.startswith(pref):
            return Command("category_delete", query=cleaned[len(pref):].strip()[:240])
    if low in ("kpi", "รายงาน kpi", "รายงานkpi", "ดู kpi", "ดูkpi", "สรุป kpi", "สรุปkpi") or any(
        low.startswith(p + " ") for p in ("kpi", "รายงาน kpi", "ดู kpi", "สรุป kpi")
    ):
        period = "month"
        if "สัปดาห์" in low or "week" in low:
            period = "week"
        elif "ปี" in low or "year" in low:
            period = "year"
        return Command("kpi_summary", query=period)
    sales = re.sub(r"^📈\s*", "", cleaned).strip()
    sales_low = sales.lower()
    if sales_low in ("ยอดขายวันนี้", "รายงานยอดขายวันนี้", "รายงานยอดขาย", "ยอดขายรายวัน",
                     "ยอดขายแยกหมวด", "ยอดขายรายวันแยกหมวด", "รายงานยอดขายแยกหมวด"):
        return Command("sales_daily_report", query="today")
    if sales_low in ("ยอดขายเมื่อวาน", "รายงานยอดขายเมื่อวาน"):
        return Command("sales_daily_report", query="yesterday")
    m_sales = re.fullmatch(r"(?:รายงานยอดขาย|ยอดขาย)\s*(สัปดาห์นี้|สัปดาห์ก่อน|สัปดาห์ที่แล้ว|อาทิตย์นี้|อาทิตย์ก่อน|เดือนนี้|เดือนก่อน|เดือนที่แล้ว|ปีนี้|ปีก่อน|ปีที่แล้ว)", sales)
    if m_sales:
        return Command("sales_daily_report", query=m_sales.group(1))
    for pref in ("รายงานยอดขาย", "ยอดขาย"):
        if sales.startswith(pref):
            arg = sales[len(pref):].strip()
            if arg:
                # Preserve compatibility: unspaced numeric dates and Thai month names are accepted too.
                if sales.startswith(pref + " ") or re.match(r"[\d๐-๙]|เดือน|ปี|สัปดาห์", arg) or any(
                    arg.startswith(mn) for mn in ("ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.",
                                                  "มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน", "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม")
                ):
                    return Command("sales_daily_report", query=arg[:160])
    return None
