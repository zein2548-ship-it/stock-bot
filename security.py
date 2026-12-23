"""Security helpers: password hashing, session tokens, LINE signatures, signed action tokens."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from argon2.low_level import Type

# Argon2id parameters (OWASP-recommended minimums or stronger)
_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2, hash_len=32, salt_len=16, type=Type.ID)


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    if not password:
        raise ValueError("password must not be empty")
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    if not password_hash or not password:
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


# A fixed dummy hash used to equalise timing when the username does not exist.
DUMMY_PASSWORD_HASH = _hasher.hash(secrets.token_urlsafe(16))


# ---------------------------------------------------------------- sessions
def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """SHA-256 hex digest; only the hash is stored in the database."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- LINE signature
def compute_line_signature(channel_secret: str, body: bytes) -> str:
    digest = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_line_signature(channel_secret: str, body: bytes, signature: str | None) -> bool:
    if not channel_secret or not signature:
        return False
    expected = compute_line_signature(channel_secret, body)
    return hmac.compare_digest(expected.encode("ascii"), signature.strip().encode("utf-8", "ignore"))


# ---------------------------------------------------------------- signed action tokens
class ActionTokenError(ValueError):
    """Invalid, tampered or malformed action token."""


class ActionTokenExpired(ActionTokenError):
    """Action token is valid but expired."""


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def _sign(secret: str, payload_b64: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64e(mac[:16])  # 128-bit truncated MAC keeps LINE postback data < 300 chars


@dataclass(frozen=True)
class DeductAction:
    sku: str
    warehouse_code: str
    qty: int
    user_id: int
    exp: int
    idempotency_key: str
    ref_no: str | None = None


def create_deduct_token(
    secret: str,
    *,
    sku: str,
    warehouse_code: str,
    qty: int,
    user_id: int,
    idempotency_key: str,
    ref_no: str | None = None,
    ttl_seconds: int = 600,
    now: int | None = None,
) -> str:
    now = int(time.time()) if now is None else now
    payload: dict[str, Any] = {
        "a": "d",
        "s": sku,
        "w": warehouse_code,
        "q": int(qty),
        "u": int(user_id),
        "e": now + int(ttl_seconds),
        "k": idempotency_key,
    }
    if ref_no:
        payload["r"] = ref_no[:64]
    payload_b64 = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    return f"{payload_b64}.{_sign(secret, payload_b64)}"


def verify_deduct_token(secret: str, token: str, now: int | None = None) -> DeductAction:
    now = int(time.time()) if now is None else now
    if not token or len(token) > 1000 or token.count(".") != 1:
        raise ActionTokenError("malformed token")
    payload_b64, sig = token.split(".", 1)
    try:
        expected = _sign(secret, payload_b64)
    except UnicodeEncodeError as exc:
        raise ActionTokenError("malformed token") from exc
    if not hmac.compare_digest(expected, sig):
        raise ActionTokenError("bad signature")
    try:
        payload = json.loads(_b64d(payload_b64).decode("utf-8"))
        if payload.get("a") != "d":
            raise ActionTokenError("wrong action")
        action = DeductAction(
            sku=str(payload["s"]),
            warehouse_code=str(payload["w"]),
            qty=int(payload["q"]),
            user_id=int(payload["u"]),
            exp=int(payload["e"]),
            idempotency_key=str(payload["k"]),
            ref_no=str(payload["r"]) if payload.get("r") else None,
        )
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise ActionTokenError("malformed payload") from exc
    if action.qty <= 0 or not action.sku or not action.warehouse_code or not action.idempotency_key:
        raise ActionTokenError("invalid payload values")
    if action.exp < now:
        raise ActionTokenExpired("token expired")
    return action


def new_idempotency_key() -> str:
    return secrets.token_hex(12)


# ---------------------------------------------------------------- signed stock action tokens (receive / adjust)
LINE_POSTBACK_MAX_CHARS = 300
_STOCK_ACTION_CODES = {"r": "receive", "j": "adjust"}
_STOCK_ACTION_LETTERS = {v: k for k, v in _STOCK_ACTION_CODES.items()}


class ActionTokenTooLong(ActionTokenError):
    """Signed token would exceed LINE's postback data limit."""


@dataclass(frozen=True)
class StockAction:
    action: str  # receive | adjust
    sku: str
    warehouse_code: str
    qty: int  # receive: quantity to add; adjust: new on-hand count
    user_id: int
    exp: int
    idempotency_key: str
    ref_no: str
    note: str | None = None


def _postback_len(token: str, action_code: str) -> int:
    from urllib.parse import urlencode

    return len(urlencode({"a": action_code, "t": token}))


def create_stock_token(
    secret: str,
    *,
    action: str,
    sku: str,
    warehouse_code: str,
    qty: int,
    user_id: int,
    idempotency_key: str,
    ref_no: str,
    note: str | None = None,
    ttl_seconds: int = 600,
    now: int | None = None,
    postback_action: str = "cs",
) -> str:
    """Compact, zlib-compressed, signed token for receive/adjust confirmations (fits LINE postback <= 300 chars)."""
    if action not in _STOCK_ACTION_LETTERS:
        raise ValueError("unknown stock action")
    import zlib

    now = int(time.time()) if now is None else now
    payload = [
        _STOCK_ACTION_LETTERS[action],
        sku,
        warehouse_code,
        int(qty),
        int(user_id),
        now + int(ttl_seconds),
        idempotency_key,
        ref_no,
        note or "",
    ]
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    payload_b64 = _b64e(b"z" + zlib.compress(raw, 9))
    token = f"{payload_b64}.{_sign(secret, payload_b64)}"
    if _postback_len(token, postback_action) > LINE_POSTBACK_MAX_CHARS:
        raise ActionTokenTooLong("postback data too long")
    return token


def verify_stock_token(secret: str, token: str, now: int | None = None) -> StockAction:
    import zlib

    now = int(time.time()) if now is None else now
    if not token or len(token) > 1000 or token.count(".") != 1:
        raise ActionTokenError("malformed token")
    payload_b64, sig = token.split(".", 1)
    try:
        expected = _sign(secret, payload_b64)
    except UnicodeEncodeError as exc:
        raise ActionTokenError("malformed token") from exc
    if not hmac.compare_digest(expected, sig):
        raise ActionTokenError("bad signature")
    try:
        blob = _b64d(payload_b64)
        if not blob.startswith(b"z"):
            raise ActionTokenError("wrong action")
        d = zlib.decompressobj()
        raw = d.decompress(blob[1:], 4096)
        if d.unconsumed_tail:
            raise ActionTokenError("payload too large")
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, list) or len(payload) != 9 or payload[0] not in _STOCK_ACTION_CODES:
            raise ActionTokenError("wrong action")
        act = StockAction(
            action=_STOCK_ACTION_CODES[payload[0]],
            sku=str(payload[1]),
            warehouse_code=str(payload[2]),
            qty=int(payload[3]),
            user_id=int(payload[4]),
            exp=int(payload[5]),
            idempotency_key=str(payload[6]),
            ref_no=str(payload[7]),
            note=str(payload[8]) or None,
        )
    except ActionTokenError:
        raise
    except (ValueError, TypeError, IndexError, zlib.error) as exc:
        raise ActionTokenError("malformed payload") from exc
    if not act.sku or not act.warehouse_code or not act.idempotency_key or not act.ref_no:
        raise ActionTokenError("invalid payload values")
    if act.action == "receive" and act.qty <= 0:
        raise ActionTokenError("invalid payload values")
    if act.action == "adjust" and act.qty < 0:
        raise ActionTokenError("invalid payload values")
    if act.exp < now:
        raise ActionTokenExpired("token expired")
    return act
