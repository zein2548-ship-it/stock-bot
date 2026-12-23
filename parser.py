"""Parse Thai / English chat commands."""
from __future__ import annotations

import re
from dataclasses import dataclass

THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")

HELP_WORDS = {"ช่วยเหลือ", "help", "วิธีใช้", "คำสั่ง", "เมนู", "menu", "?"}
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

    if low in HELP_WORDS:
        return Command("help")
    if low in LOGOUT_WORDS:
        return Command("logout")
    if low in LOGIN_WORDS:
        return Command("login")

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
