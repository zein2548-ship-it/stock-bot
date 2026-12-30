"""UO-34: Thai PromptPay EMVCo QR payload builder & pure-Python ISO/IEC 18004 QR renderer.

Zero external dependencies: builds BOT/EMVCo Merchant-Presented Thai QR Payment payloads
(Dynamic QR tag 01=12 with locked exact THB amount in tag 54, CRC-16/CCITT-FALSE in tag 63)
and renders scannable PNG (via stdlib zlib/struct) and SVG directly.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import struct
import time
import zlib
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from urllib.parse import urlencode

PROMPTPAY_AID = "A000000677010111"
BILL_PAYMENT_AID = "A000000677010112"
MAX_PROMPTPAY_AMOUNT = Decimal("99999999.99")
# Max stored length of a PromptPay target (raw EMVCo merchant QR strings are ~300-500 chars).
MAX_PROMPTPAY_TARGET_LEN = 600

TARGET_TYPE_TH = {
    "mobile": "เบอร์มือถือ",
    "tax_id": "เลขบัตรประชาชน / เลขผู้เสียภาษี",
    "ewallet": "e-Wallet ID",
    "bill_payment": "QR ร้านค้า / Bill Payment",
}

_BAD_QR_MSG = "โค้ด QR ไม่ถูกต้องหรือไม่ใช่ Thai QR Payment (พร้อมเพย์ / QR ร้านค้า Bill Payment)"


class PromptPayError(ValueError):
    """Raised when PromptPay target ID or amount is invalid."""


# ------------------------------------------------------------------ EMVCo Payload
def _digits_target(digits: str) -> tuple[str, str]:
    if len(digits) == 10:
        if not digits.startswith("0"):
            raise PromptPayError("เบอร์มือถือพร้อมเพย์ต้องขึ้นต้นด้วย 0 และมี 10 หลัก")
        return digits, "mobile"
    if len(digits) == 13:
        return digits, "tax_id"
    if len(digits) == 15:
        return digits, "ewallet"
    raise PromptPayError("เลขพร้อมเพย์ต้องเป็นเบอร์มือถือ 10 หลัก, เลข 13 หลัก หรือ e-Wallet 15 หลัก")


# ------------------------------------------------------------------ EMVCo TLV parser / validator (UO-35)
def parse_emv_tlv(data: str, *, label: str = "QR") -> list[tuple[str, str]]:
    """Parse an EMVCo TLV string ("TTLLVALUE"...) into an ordered list of (tag, value)."""
    s = str(data or "")
    out: list[tuple[str, str]] = []
    i = 0
    n = len(s)
    while i < n:
        if i + 4 > n:
            raise PromptPayError(_BAD_QR_MSG)
        tag, ln = s[i:i + 2], s[i + 2:i + 4]
        if not (tag.isascii() and tag.isdigit() and ln.isascii() and ln.isdigit()):
            raise PromptPayError(_BAD_QR_MSG)
        length = int(ln)
        val = s[i + 4:i + 4 + length]
        if len(val) != length:
            raise PromptPayError(_BAD_QR_MSG)
        out.append((tag, val))
        i += 4 + length
    if not out:
        raise PromptPayError(_BAD_QR_MSG)
    return out


def _tlv_map(items: list[tuple[str, str]]) -> dict[str, str]:
    m: dict[str, str] = {}
    for tag, val in items:
        if tag in m:
            raise PromptPayError(_BAD_QR_MSG)
        m[tag] = val
    return m


def validate_emv_qr(payload: str) -> dict[str, Any]:
    """Validate a Thai QR Payment EMVCo string and describe its PromptPay target.

    Returns dict with keys: tags (ordered list), map, crc_ok, kind ('bill_payment' | 'promptpay'),
    and for bill_payment: biller_id, ref1, ref2, merchant_name; for promptpay: target, target_type.
    """
    s = str(payload or "").strip()  # keep inner spaces (e.g. merchant name "HOUSE CERAMIC")
    if len(s) > MAX_PROMPTPAY_TARGET_LEN + 8:
        raise PromptPayError("โค้ด QR ยาวเกินกำหนด")
    try:
        s.encode("ascii")
    except UnicodeEncodeError:
        raise PromptPayError(_BAD_QR_MSG) from None
    items = parse_emv_tlv(s)
    m = _tlv_map(items)
    if m.get("00") != "01":
        raise PromptPayError(_BAD_QR_MSG)
    crc_ok: bool | None = None
    if "63" in m:
        if items[-1][0] != "63" or len(m["63"]) != 4 or not s[-8:-4] == "6304":
            raise PromptPayError(_BAD_QR_MSG)
        crc_ok = verify_promptpay_crc(s)
        if not crc_ok:
            raise PromptPayError("โค้ด QR ตรวจสอบ CRC ไม่ผ่าน (คัดลอกไม่ครบหรือถูกแก้ไข) กรุณาวางโค้ดใหม่ทั้งชุด")
    info: dict[str, Any] = {"tags": items, "map": m, "crc_ok": crc_ok, "merchant_name": m.get("59", "").strip()}
    if "30" in m:
        sub = _tlv_map(parse_emv_tlv(m["30"]))
        if sub.get("00", "").upper() == BILL_PAYMENT_AID:
            biller = sub.get("01", "").strip()
            ref1 = sub.get("02", "").strip()
            ref2 = sub.get("03", "").strip()
            if not biller or not ref1:
                raise PromptPayError("QR ร้านค้า (Bill Payment) ไม่มี Biller ID หรือ Ref1")
            if m.get("53") not in (None, "764"):
                raise PromptPayError("QR ร้านค้านี้ไม่ได้ใช้สกุลเงินบาท (THB)")
            info.update({"kind": "bill_payment", "biller_id": biller, "ref1": ref1, "ref2": ref2})
            return info
    if "29" in m:
        sub = _tlv_map(parse_emv_tlv(m["29"]))
        if sub.get("00", "").upper() == PROMPTPAY_AID:
            if "01" in sub:
                mob = sub["01"].strip()
                if len(mob) == 13 and mob.startswith("0066"):
                    mob = "0" + mob[4:]
                target, ttype = _digits_target(mob)
            elif "02" in sub:
                target, ttype = _digits_target(sub["02"].strip())
            elif "03" in sub:
                target, ttype = _digits_target(sub["03"].strip())
            else:
                raise PromptPayError(_BAD_QR_MSG)
            if ttype == "mobile" and len(target) != 10:
                raise PromptPayError(_BAD_QR_MSG)
            info.update({"kind": "promptpay", "target": target, "target_type": ttype})
            return info
    raise PromptPayError("โค้ด QR นี้ไม่มีข้อมูลพร้อมเพย์ (Tag 29) หรือ QR ร้านค้า Bill Payment (Tag 30)")


_BILL_KEEP_ORDER = ("52", "53", "58", "59", "60", "62")


def _bill_template_from_map(m: dict[str, str], tag30: str) -> str:
    parts = [_tlv("00", "01"), _tlv("01", "11"), _tlv("30", tag30)]
    for tag in _BILL_KEEP_ORDER:
        if tag == "53":
            parts.append(_tlv("53", "764"))
        elif tag == "58":
            parts.append(_tlv("58", "TH"))
        elif m.get(tag):
            parts.append(_tlv(tag, m[tag]))
    body = "".join(parts) + "6304"
    return f"{body}{crc16_ccitt_false(body.encode('ascii')):04X}"


def _normalize_bill_payment(payload: str) -> str:
    info = validate_emv_qr(payload)
    if info["kind"] != "bill_payment":
        raise PromptPayError(_BAD_QR_MSG)
    m = info["map"]
    # Rebuild Tag 30 compactly: AID + Biller ID + Ref1 (+ Ref2), dropping terminal-only subtags.
    sub = _tlv_map(parse_emv_tlv(m["30"]))
    tag30 = _tlv("00", BILL_PAYMENT_AID) + _tlv("01", info["biller_id"]) + _tlv("02", info["ref1"])
    if info["ref2"]:
        tag30 += _tlv("03", info["ref2"])
    for t, v in sub.items():
        if t not in ("00", "01", "02", "03"):
            tag30 += _tlv(t, v)
    if len(tag30) > 99:
        raise PromptPayError("ข้อมูล QR ร้านค้ายาวเกินกำหนด")
    tpl = _bill_template_from_map(m, tag30)
    if len(tpl) > MAX_PROMPTPAY_TARGET_LEN:
        raise PromptPayError("ข้อมูล QR ร้านค้ายาวเกินกำหนด")
    return tpl


def _looks_like_emv(text: str) -> bool:
    s = re.sub(r"\s+", "", text)
    return len(s) >= 20 and s.startswith("0002")


def clean_promptpay_id(raw: Any) -> tuple[str, str]:
    """Validate and normalize a Thai PromptPay target.

    Returns (normalized_id, target_type) where target_type is one of:
    'mobile' (10 digits starting with 0), 'tax_id' (13 digits), 'ewallet' (15 digits),
    or 'bill_payment' (normalized compact EMVCo Bill Payment template, UO-35).

    Accepts: 10/13/15-digit PromptPay IDs, a raw EMVCo Thai QR string (Tag 30 Bill Payment
    such as K SHOP / Mae Manee merchant QR, or Tag 29 PromptPay), or the shorthand
    'biller:<biller_id>:<ref1>[:<ref2>]'.
    """
    text = str(raw or "").strip()
    if not text:
        raise PromptPayError(
            "กรุณาระบุเลขพร้อมเพย์ (เบอร์มือถือ 10 หลัก, เลขประจำตัว 13 หลัก หรือ e-Wallet 15 หลัก) "
            "หรือวางโค้ด QR ร้านค้า (ขึ้นต้นด้วย 000201)"
        )
    if len(text) > MAX_PROMPTPAY_TARGET_LEN + 64:
        raise PromptPayError("โค้ด QR ยาวเกินกำหนด")
    if _looks_like_emv(text):
        info = validate_emv_qr(text)
        if info["kind"] == "bill_payment":
            return _normalize_bill_payment(text), "bill_payment"
        return info["target"], info["target_type"]
    if text.lower().startswith("biller:"):
        parts = [x.strip() for x in text.split(":")]
        if len(parts) not in (3, 4) or not parts[1] or not parts[2] or (len(parts) == 4 and not parts[3]):
            raise PromptPayError("รูปแบบ Bill Payment ต้องเป็น biller:<Biller ID>:<Ref1>[:<Ref2>]")
        biller, ref1 = parts[1], parts[2]
        ref2 = parts[3] if len(parts) == 4 else ""
        for v, lim in ((biller, 15), (ref1, 20), (ref2, 20)):
            if v and (not re.fullmatch(r"[0-9A-Za-z]+", v) or len(v) > lim):
                raise PromptPayError("Biller ID / Ref1 / Ref2 ต้องเป็นตัวอักษรหรือตัวเลข และยาวไม่เกินกำหนด")
        tag30 = _tlv("00", BILL_PAYMENT_AID) + _tlv("01", biller) + _tlv("02", ref1)
        if ref2:
            tag30 += _tlv("03", ref2)
        return _bill_template_from_map({}, tag30), "bill_payment"
    digits = re.sub(r"[\s\-().]+", "", text)
    if digits.startswith("+66") and len(digits) == 12 and digits[3:].isdigit():
        digits = "0" + digits[3:]
    elif digits.startswith("66") and len(digits) == 11 and digits.isdigit():
        digits = "0" + digits[2:]
    if not digits.isdigit():
        raise PromptPayError(
            "เลขพร้อมเพย์ต้องเป็นตัวเลข หรือวางโค้ด QR ร้านค้า (Thai QR ที่ขึ้นต้นด้วย 000201)"
        )
    return _digits_target(digits)


def bill_payment_info(template: str) -> dict[str, str]:
    """Extract biller_id / ref1 / ref2 / merchant_name from a normalized Bill Payment template."""
    info = validate_emv_qr(template)
    if info.get("kind") != "bill_payment":
        raise PromptPayError(_BAD_QR_MSG)
    return {
        "biller_id": info["biller_id"],
        "ref1": info["ref1"],
        "ref2": info["ref2"],
        "merchant_name": info.get("merchant_name") or "",
    }


def _mask_mid(s: str) -> str:
    if len(s) <= 6:
        return s
    return s[:3] + "x" * (len(s) - 6) + s[-3:]


def format_promptpay_id(raw: str, *, masked: bool = False) -> str:
    """Human-readable Thai formatting for PromptPay IDs / Bill Payment merchant QR."""
    try:
        digits, kind = clean_promptpay_id(raw)
    except PromptPayError:
        return str(raw or "")
    if kind == "bill_payment":
        try:
            bi = bill_payment_info(digits)
        except PromptPayError:
            return "QR ร้านค้า"
        ref = bi["ref2"] or bi["ref1"]
        if masked:
            return f"Biller {_mask_mid(bi['biller_id'])} · {_mask_mid(ref)}"
        return f"Biller {bi['biller_id']} · {ref}"
    if kind == "mobile":
        if masked:
            return f"{digits[:2]}x-xxx-{digits[6:]}"
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    if kind == "tax_id":
        if masked:
            return f"{digits[:1]}-xxxx-xxxxx-{digits[10:12]}-{digits[12:]}"
        return f"{digits[0]}-{digits[1:5]}-{digits[5:10]}-{digits[10:12]}-{digits[12]}"
    if masked:
        return f"{digits[:3]}-xxxx-xxxx-{digits[11:]}"
    return f"{digits[:5]}-{digits[5:10]}-{digits[10:]}"


def normalize_amount(raw: Any) -> Decimal:
    """Parse and validate a strictly positive THB amount rounded to 2 decimal places."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise PromptPayError("กรุณาระบุยอดเงิน")
    s = str(raw).strip()
    s = re.sub(r"(?:บาท|฿|thb)$", "", s, flags=re.IGNORECASE).strip()
    s = s.replace(",", "")
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        raise PromptPayError("ยอดเงินต้องเป็นตัวเลข เช่น 1500 หรือ 1500.50") from None
    if not d.is_finite():
        raise PromptPayError("ยอดเงินไม่ถูกต้อง")
    d = d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if d <= Decimal("0.00"):
        raise PromptPayError("ยอดเงินต้องมากกว่า 0 บาท")
    if d > MAX_PROMPTPAY_AMOUNT:
        raise PromptPayError("ยอดเงินสูงเกินขีดจำกัดพร้อมเพย์")
    return d


def _tlv(tag: str, value: str) -> str:
    return f"{tag}{len(value):02d}{value}"


def crc16_ccitt_false(data: bytes) -> int:
    """CRC-16/CCITT-FALSE (poly=0x1021, init=0xFFFF, no reflect, xorout=0x0000)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def _build_bill_payment_payload(template: str, amount: Any | None) -> str:
    items = parse_emv_tlv(template)
    m = _tlv_map(items)
    amt_dec: Decimal | None = None
    if amount is not None:
        amt_dec = normalize_amount(amount)
    parts = [_tlv("00", "01"), _tlv("01", "12" if amt_dec is not None else "11"), _tlv("30", m["30"])]
    if m.get("52"):
        parts.append(_tlv("52", m["52"]))
    parts.append(_tlv("53", "764"))
    if amt_dec is not None:
        parts.append(_tlv("54", f"{amt_dec:.2f}"))
    parts.append(_tlv("58", "TH"))
    for tag in ("59", "60", "62"):
        if m.get(tag):
            parts.append(_tlv(tag, m[tag]))
    body = "".join(parts) + "6304"
    crc = crc16_ccitt_false(body.encode("ascii"))
    return f"{body}{crc:04X}"


def build_promptpay_payload(target_id: str, amount: Any | None = None) -> str:
    """Build EMVCo Merchant-Presented Thai QR Payment (PromptPay) payload string.

    When amount is provided (> 0), emits Dynamic QR (tag 01 = '12') with locked
    2-decimal THB amount in tag 54 so the payer's banking app pre-fills the exact amount.
    Supports PromptPay IDs (Tag 29) and merchant Bill Payment QR templates (Tag 30, UO-35).
    """
    digits, kind = clean_promptpay_id(target_id)
    if kind == "bill_payment":
        return _build_bill_payment_payload(digits, amount)
    if kind == "mobile":
        target_subtag = _tlv("01", "0066" + digits[1:])
    elif kind == "tax_id":
        target_subtag = _tlv("02", digits)
    else:
        target_subtag = _tlv("03", digits)

    merchant_info = _tlv("00", PROMPTPAY_AID) + target_subtag

    amt_dec: Decimal | None = None
    if amount is not None:
        amt_dec = normalize_amount(amount)

    parts = [
        _tlv("00", "01"),                          # Payload Format Indicator
        _tlv("01", "12" if amt_dec is not None else "11"),  # 12=Dynamic (locked amount), 11=Static
        _tlv("29", merchant_info),                 # PromptPay Merchant Account Info
        _tlv("53", "764"),                         # Currency: THB (ISO 4217)
    ]
    if amt_dec is not None:
        parts.append(_tlv("54", f"{amt_dec:.2f}"))  # Locked Transaction Amount
    parts.append(_tlv("58", "TH"))                 # Country Code: TH

    body = "".join(parts) + "6304"
    crc = crc16_ccitt_false(body.encode("ascii"))
    return f"{body}{crc:04X}"


def render_promptpay_png(target_id: str, amount: Any | None = None, *, scale: int = 8, border: int = 4) -> bytes:
    """Build the locked-amount payload for a target and render it as PNG."""
    return render_qr_png(build_promptpay_payload(target_id, amount), scale=scale, border=border)


def verify_promptpay_crc(payload: str) -> bool:
    """Verify the trailing EMVCo tag 63 CRC-16/CCITT-FALSE checksum."""
    if not payload or len(payload) < 12 or payload[-8:-4] != "6304":
        return False
    expected = f"{crc16_ccitt_false(payload[:-4].encode('ascii')):04X}"
    return payload[-4:].upper() == expected


# ------------------------------------------------------------------ HMAC Signed Public QR URL
def sign_promptpay_qr_params(secret: str, amount_str: str, ref: str, exp: int) -> str:
    msg = f"ppqr|{amount_str}|{ref}|{exp}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]


def verify_promptpay_qr_params(
    secret: str,
    amount_str: str,
    ref: str,
    exp: int,
    sig: str,
    *,
    now: int | None = None,
) -> bool:
    if not secret or not sig or not amount_str:
        return False
    cur = int(time.time()) if now is None else int(now)
    if exp < cur:
        return False
    expected = sign_promptpay_qr_params(secret, amount_str, ref, exp)
    return hmac.compare_digest(expected, str(sig))


def build_signed_qr_url(
    base_url: str,
    secret: str,
    amount: Any,
    ref: str = "",
    *,
    ttl_seconds: int = 86400,
    now: int | None = None,
) -> str:
    """Build a signed /api/public/promptpay-qr.png URL for LINE Flex hero images."""
    amt_str = f"{normalize_amount(amount):.2f}"
    clean_ref = str(ref or "").strip()[:80]
    exp = (int(time.time()) if now is None else int(now)) + int(ttl_seconds)
    sig = sign_promptpay_qr_params(secret, amt_str, clean_ref, exp)
    qs = urlencode({"amt": amt_str, "ref": clean_ref, "exp": str(exp), "sig": sig})
    return f"{base_url.rstrip('/')}/api/public/promptpay-qr.png?{qs}"


# ------------------------------------------------------------------ Pure-Python ISO/IEC 18004 QR Encoder
# Versions 1..12, Error Correction Level M (15% recovery), Byte Mode (ECC L fallback for long payloads).
# PromptPay EMVCo payloads are 55..95 ASCII bytes (typically Version 4..6).
# Spec table: version -> (total_data_cw, ec_cw_per_block, ((num_blocks, data_cw), ...))
_QR_M_SPECS: dict[int, tuple[int, int, tuple[tuple[int, int], ...]]] = {
    1:  (16,  10, ((1, 16),)),
    2:  (28,  16, ((1, 28),)),
    3:  (44,  26, ((1, 44),)),
    4:  (64,  18, ((2, 32),)),
    5:  (86,  24, ((2, 43),)),
    6:  (108, 16, ((4, 27),)),
    7:  (124, 18, ((4, 31),)),
    8:  (154, 22, ((2, 38), (2, 39))),
    9:  (182, 22, ((3, 36), (2, 37))),
    10: (216, 26, ((4, 43), (1, 44))),
    11: (254, 30, ((1, 50), (4, 51))),
    12: (290, 22, ((6, 36), (2, 37))),
}

# ECC Level L (7% recovery) — fallback only for payloads too long for Level M (UO-35).
_QR_L_SPECS: dict[int, tuple[int, int, tuple[tuple[int, int], ...]]] = {
    1:  (19,  7,  ((1, 19),)),
    2:  (34,  10, ((1, 34),)),
    3:  (55,  15, ((1, 55),)),
    4:  (80,  20, ((1, 80),)),
    5:  (108, 26, ((1, 108),)),
    6:  (136, 18, ((2, 68),)),
    7:  (156, 20, ((2, 78),)),
    8:  (194, 24, ((2, 97),)),
    9:  (232, 30, ((2, 116),)),
    10: (274, 18, ((2, 68), (2, 69))),
    11: (324, 20, ((4, 81),)),
    12: (370, 24, ((2, 92), (2, 93))),
}

# Format-info ECC indicator bits
_ECC_FORMAT_BITS = {"L": 0b01, "M": 0b00}

_ALIGN_POS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
    11: (6, 30, 54),
    12: (6, 32, 58),
}

# GF(256) with primitive polynomial 0x11d (x^8 + x^4 + x^3 + x^2 + 1)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, c in enumerate(poly):
            nxt[j] ^= c
            nxt[j + 1] ^= _gf_mul(c, root)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


def _bch_format_bits(ecc_bits: int, mask_id: int) -> int:
    """Compute 15-bit format info for (ecc_bits, mask_id), masked with 0x5412."""
    data = (ecc_bits << 3) | mask_id
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _bch_version_bits(version: int) -> int:
    """Compute 18-bit version info for versions 7..40."""
    rem = version << 12
    for i in range(5, -1, -1):
        if rem & (1 << (i + 12)):
            rem ^= 0x1F25 << i
    return (version << 12) | rem


def _capacity_bytes(specs: dict[int, tuple[int, int, tuple[tuple[int, int], ...]]], v: int) -> int:
    header_bits = 4 + (8 if v <= 9 else 16)
    return (specs[v][0] * 8 - header_bits) // 8


def _select_version_m(data_len: int) -> int:
    for v in sorted(_QR_M_SPECS):
        if data_len <= _capacity_bytes(_QR_M_SPECS, v):
            return v
    raise PromptPayError("ข้อมูล QR ยาวเกินกว่าที่รองรับ")


def _select_version(data_len: int) -> tuple[int, str]:
    """Pick the smallest version at ECC M; fall back to ECC L (up to V12) for longer payloads."""
    for v in sorted(_QR_M_SPECS):
        if data_len <= _capacity_bytes(_QR_M_SPECS, v):
            return v, "M"
    for v in sorted(_QR_L_SPECS):
        if data_len <= _capacity_bytes(_QR_L_SPECS, v):
            return v, "L"
    raise PromptPayError("ข้อมูล QR ยาวเกินกว่าที่รองรับ")


def _encode_codewords(payload_bytes: bytes, version: int, ecc: str = "M") -> list[int]:
    specs = _QR_M_SPECS if ecc == "M" else _QR_L_SPECS
    total_data_cw, ec_len, groups = specs[version]
    bits: list[int] = []

    def push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(payload_bytes), 8 if version <= 9 else 16)
    for b in payload_bytes:
        push(b, 8)

    cap_bits = total_data_cw * 8
    term = min(4, cap_bits - len(bits))
    push(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_cw = [0] * (len(bits) // 8)
    for i in range(len(data_cw)):
        byte = 0
        for j in range(8):
            byte = (byte << 1) | bits[i * 8 + j]
        data_cw[i] = byte

    pad_cycle = (0xEC, 0x11)
    pi = 0
    while len(data_cw) < total_data_cw:
        data_cw.append(pad_cycle[pi & 1])
        pi += 1

    # Split into RS blocks & interleave
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, cw_len in groups:
        for _ in range(count):
            blk = data_cw[offset:offset + cw_len]
            offset += cw_len
            data_blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_len))

    out: list[int] = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ec_len):
        for blk in ec_blocks:
            out.append(blk[i])
    return out


def _mask_fn(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty(mat: list[list[int]]) -> int:
    n = len(mat)
    score = 0
    # N1: 5+ consecutive same-color modules in rows/cols
    for r in range(n):
        run_c = mat[r][0]
        run_len = 1
        for c in range(1, n):
            if mat[r][c] == run_c:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_c = mat[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for c in range(n):
        run_c = mat[0][c]
        run_len = 1
        for r in range(1, n):
            if mat[r][c] == run_c:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_c = mat[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    # N2: 2x2 blocks
    for r in range(n - 1):
        row0, row1 = mat[r], mat[r + 1]
        for c in range(n - 1):
            v = row0[c]
            if v == row0[c + 1] == row1[c] == row1[c + 1]:
                score += 3
    # N3: finder-like 1:1:3:1:1 with 4 light modules on either side
    pat1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pat2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(n):
        row = tuple(mat[r])
        for c in range(n - 10):
            seg = row[c:c + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    for c in range(n):
        col = tuple(mat[r][c] for r in range(n))
        for r in range(n - 10):
            seg = col[r:r + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    # N4: dark ratio deviation from 50%
    dark = sum(sum(row) for row in mat)
    pct = (dark * 100) // (n * n)
    dev = max(abs(pct - 50) // 5, abs((pct + 1) - 50) // 5)
    score += dev * 10
    return score


def _place_format_info(mat: list[list[int]], mask_id: int, ecc: str = "M") -> None:
    n = len(mat)
    # ECC Level M = 00, L = 01
    fbits = _bch_format_bits(_ECC_FORMAT_BITS[ecc], mask_id)
    # Bit 14 (MSB) -> index 0 in standard placement, bit 0 (LSB) -> index 14
    def bit(i: int) -> int:
        return (fbits >> (14 - i)) & 1

    # Around top-left finder
    tl_coords = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    for i, (r, c) in enumerate(tl_coords):
        mat[r][c] = bit(i)

    # Bottom-left (bits 0..6) and top-right (bits 7..14)
    for i in range(7):
        mat[n - 1 - i][8] = bit(i)
    for i in range(7, 15):
        mat[8][n - 15 + i] = bit(i)


def encode_qr_matrix(text: str) -> list[list[int]]:
    """Encode an ASCII/UTF-8 string into an ISO/IEC 18004 QR matrix (0=light, 1=dark)."""
    payload_bytes = text.encode("utf-8")
    version, ecc = _select_version(len(payload_bytes))
    n = 17 + 4 * version
    mat = [[0] * n for _ in range(n)]
    func = [[False] * n for _ in range(n)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < n and 0 <= c < n:
            mat[r][c] = val
            func[r][c] = True

    # Finder patterns + 1-module white separators
    for fr, fc in ((0, 0), (0, n - 7), (n - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if not (0 <= r < n and 0 <= c < n):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    set_func(r, c, 0)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    set_func(r, c, 1)
                else:
                    set_func(r, c, 0)

    # Timing patterns
    for i in range(8, n - 8):
        v = 1 if i % 2 == 0 else 0
        set_func(6, i, v)
        set_func(i, 6, v)

    # Alignment patterns
    centers = _ALIGN_POS[version]
    for ar in centers:
        for ac in centers:
            # Skip only alignment patterns overlapping the three finder patterns.
            # (Centers on the timing line, e.g. (6, 22) from version 7 up, ARE placed.)
            if (ar <= 8 and ac <= 8) or (ar <= 8 and ac >= n - 8) or (ar >= n - 8 and ac <= 8):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if max(abs(dr), abs(dc)) in (0, 2) else 0
                    set_func(ar + dr, ac + dc, val)

    # Reserve format info modules
    for i in range(9):
        if i != 6:
            func[8][i] = True
            func[i][8] = True
    for i in range(8):
        func[8][n - 1 - i] = True
        func[n - 1 - i][8] = True

    # Dark module
    set_func(4 * version + 9, 8, 1)

    # Version info (versions 7..10)
    if version >= 7:
        vbits = _bch_version_bits(version)
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = n - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    # Place data + EC codewords in zig-zag order
    codewords = _encode_codewords(payload_bytes, version, ecc)
    data_bits: list[int] = []
    for cw in codewords:
        for s in range(7, -1, -1):
            data_bits.append((cw >> s) & 1)

    bit_idx = 0
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if upward else range(n)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    mat[r][c] = data_bits[bit_idx] if bit_idx < len(data_bits) else 0
                    bit_idx += 1
        col -= 2
        upward = not upward

    # Pick optimal mask 0..7
    best_mat: list[list[int]] | None = None
    best_score = 10**12
    for mask_id in range(8):
        cand = [row[:] for row in mat]
        for r in range(n):
            for c in range(n):
                if not func[r][c] and _mask_fn(mask_id, r, c):
                    cand[r][c] ^= 1
        _place_format_info(cand, mask_id, ecc)
        sc = _penalty(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand

    assert best_mat is not None
    return best_mat


# ------------------------------------------------------------------ PNG & SVG Renderers
def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def render_qr_png(text: str, *, scale: int = 8, border: int = 4) -> bytes:
    """Render QR code as a crisp black-on-white PNG (stdlib zlib + struct only)."""
    mat = encode_qr_matrix(text)
    n = len(mat)
    scale = max(2, min(int(scale), 20))
    border = max(4, min(int(border), 12))
    total_mods = n + 2 * border
    size_px = total_mods * scale

    white_row = b"\x00" + (b"\xff" * size_px)
    rows: list[bytes] = [white_row] * (border * scale)
    pad_bytes = b"\xff" * (border * scale)
    dark_mod = b"\x00" * scale
    light_mod = b"\xff" * scale
    for r in range(n):
        line = b"\x00" + pad_bytes + b"".join(dark_mod if v else light_mod for v in mat[r]) + pad_bytes
        rows.extend([line] * scale)
    rows.extend([white_row] * (border * scale))

    raw = b"".join(rows)
    ihdr = struct.pack(">IIBBBBB", size_px, size_px, 8, 0, 0, 0, 0)  # 8-bit grayscale
    idat = zlib.compress(raw, level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def render_qr_svg(text: str, *, border: int = 4) -> str:
    """Render QR code as a crisp, scalable inline SVG."""
    mat = encode_qr_matrix(text)
    n = len(mat)
    border = max(4, min(int(border), 12))
    size = n + 2 * border
    cmds: list[str] = []
    for r in range(n):
        c = 0
        row = mat[r]
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                cmds.append(f"M{start + border},{r + border}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    path_d = "".join(cmds)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
        f'shape-rendering="crispEdges" role="img" aria-label="PromptPay QR">'
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#000000"/>'
        f"</svg>"
    )
