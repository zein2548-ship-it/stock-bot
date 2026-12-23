"""Core tests (no real database or LINE API needed)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CHANNEL_SECRET = "test-channel-secret"
ACTION_SECRET = "a" * 48

os.environ.update(
    {
        "DATABASE_URL": "postgresql://unused:unused@127.0.0.1:1/unused",
        "LINE_CHANNEL_SECRET": CHANNEL_SECRET,
        "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
        "LIFF_ID": "1234567890-AbCdEfGh",
        "LIFF_CHANNEL_ID": "",
        "ACTION_SIGNING_SECRET": ACTION_SECRET,
        "SESSION_TTL_HOURS": "24",
        "PUBLIC_BASE_URL": "https://example.test",
    }
)

from fastapi.testclient import TestClient  # noqa: E402

from app import db, flex  # noqa: E402
from app.config import ConfigError, Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.parser import normalize_warehouse, parse_message  # noqa: E402
from app.security import (  # noqa: E402
    ActionTokenError,
    ActionTokenExpired,
    compute_line_signature,
    create_deduct_token,
    generate_session_token,
    hash_password,
    hash_token,
    verify_deduct_token,
    verify_line_signature,
    verify_password,
)


# ===================================================================== passwords
def test_argon2id_hash_and_verify():
    h = hash_password("S3cret-password")
    assert h.startswith("$argon2id$")
    assert "S3cret-password" not in h
    assert verify_password(h, "S3cret-password") is True


def test_argon2id_wrong_password():
    h = hash_password("correct horse")
    assert verify_password(h, "wrong horse") is False
    assert verify_password("", "x") is False
    assert verify_password("not-a-hash", "x") is False
    assert hash_password("same") != hash_password("same")  # random salt


def test_session_token_hashing():
    t1, t2 = generate_session_token(), generate_session_token()
    assert t1 != t2 and len(t1) >= 32
    assert hash_token(t1) == hashlib.sha256(t1.encode()).hexdigest()
    assert hash_token(t1) != t1


# ===================================================================== LINE signature
def test_line_signature_valid():
    body = json.dumps({"events": []}).encode()
    sig = base64.b64encode(hmac.new(CHANNEL_SECRET.encode(), body, hashlib.sha256).digest()).decode()
    assert compute_line_signature(CHANNEL_SECRET, body) == sig
    assert verify_line_signature(CHANNEL_SECRET, body, sig) is True


def test_line_signature_invalid():
    body = b'{"events":[]}'
    sig = compute_line_signature(CHANNEL_SECRET, body)
    assert verify_line_signature(CHANNEL_SECRET, body + b" ", sig) is False
    assert verify_line_signature("other-secret", body, sig) is False
    assert verify_line_signature(CHANNEL_SECRET, body, None) is False
    assert verify_line_signature(CHANNEL_SECRET, body, "garbage") is False
    assert verify_line_signature("", body, sig) is False


# ===================================================================== action tokens
def _token(**kw):
    args = dict(sku="SKU-101", warehouse_code="WH-02", qty=5, user_id=7, idempotency_key="abc123", ttl_seconds=600)
    args.update(kw)
    return create_deduct_token(ACTION_SECRET, **args)


def test_action_token_valid():
    tok = _token(ref_no="SO-1")
    assert len(tok) < 280  # leaves room for "a=confirm&t=" within LINE's 300 char postback limit
    act = verify_deduct_token(ACTION_SECRET, tok)
    assert (act.sku, act.warehouse_code, act.qty, act.user_id, act.idempotency_key, act.ref_no) == (
        "SKU-101", "WH-02", 5, 7, "abc123", "SO-1")


def test_action_token_tampered():
    tok = _token()
    payload, sig = tok.split(".")
    decoded = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    decoded["q"] = 500
    forged_payload = base64.urlsafe_b64encode(json.dumps(decoded, separators=(",", ":")).encode()).rstrip(b"=").decode()
    with pytest.raises(ActionTokenError):
        verify_deduct_token(ACTION_SECRET, f"{forged_payload}.{sig}")
    with pytest.raises(ActionTokenError):
        verify_deduct_token(ACTION_SECRET, f"{payload}.{sig[:-2]}xx")
    with pytest.raises(ActionTokenError):
        verify_deduct_token("b" * 48, tok)  # different secret
    for bad in ["", "abc", "a.b.c", "!!.??"]:
        with pytest.raises(ActionTokenError):
            verify_deduct_token(ACTION_SECRET, bad)


def test_action_token_expired():
    tok = _token(ttl_seconds=60, now=int(time.time()) - 3600)
    with pytest.raises(ActionTokenExpired):
        verify_deduct_token(ACTION_SECRET, tok)


# ===================================================================== parser
@pytest.mark.parametrize(
    "text,sku,wh,qty,ref",
    [
        ("ตัด SKU-101 คลัง2 5", "SKU-101", "WH-02", 5, None),
        ("ตัดสต็อก SKU-101 WH-02 5", "SKU-101", "WH-02", 5, None),
        ("out SKU-101 WH-02 5", "SKU-101", "WH-02", 5, None),
        ("ตัด SKU-101 คลัง 3 2 SO-1", "SKU-101", "WH-03", 2, "SO-1"),
        ("deduct SKU-101 wh5 3", "SKU-101", "WH-05", 3, None),
        ("ตัด SKU-101 ๕ คลัง๒", "SKU-101", "WH-02", 5, None),
        ("OUT sku-102 WH-01 10 ลูกค้า A", "sku-102", "WH-01", 10, "ลูกค้า A"),
    ],
)
def test_parse_deduct(text, sku, wh, qty, ref):
    cmd = parse_message(text)
    assert cmd.kind == "deduct" and cmd.error is None
    assert (cmd.sku, cmd.warehouse_code, cmd.qty, cmd.ref_no) == (sku, wh, qty, ref)


def test_parse_deduct_incomplete_reports_error():
    cmd = parse_message("ตัด SKU-101 คลัง2")
    assert cmd.kind == "deduct" and cmd.error


def test_parse_help_login_logout():
    for t in ("ช่วยเหลือ", "help", "HELP"):
        assert parse_message(t).kind == "help"
    for t in ("ออกจากระบบ", "logout"):
        assert parse_message(t).kind == "logout"
    for t in ("ล็อกอิน", "login", "เข้าสู่ระบบ"):
        assert parse_message(t).kind == "login"


def test_parse_search_fallback():
    assert parse_message("SKU-101").kind == "search"
    assert parse_message("น้ำดื่ม").query == "น้ำดื่ม"
    assert parse_message("เช็ก กาแฟ").query == "กาแฟ"
    assert parse_message("outer space").kind == "search"  # 'out' prefix must not match 'outer'
    assert parse_message("ตัดเสื้อ").kind == "search"
    assert parse_message("  ").kind == "empty"


def test_normalize_warehouse():
    assert normalize_warehouse("คลัง1") == "WH-01"
    assert normalize_warehouse("WH-03") == "WH-03"
    assert normalize_warehouse("wh4") == "WH-04"
    assert normalize_warehouse("warehouse 5") == "WH-05"
    assert normalize_warehouse("คลัง") is None


# ===================================================================== flex
PRODUCT = {
    "id": 1, "sku": "SKU-101", "name": "น้ำดื่ม 600 มล.", "brand": "อควาเพียว", "unit": "ขวด",
    "sale_price": 7, "min_stock_level": 50,
    "image_url": "https://placehold.co/1024x1024/png?text=SKU-101",
    "thumbnail_url": "https://placehold.co/512x512/png?text=SKU-101",
}
STOCK = [
    {"code": f"WH-0{i}", "name": f"คลัง {i}", "on_hand_qty": 10 * i, "reserved_qty": i, "incoming_qty": 0,
     "available_qty": 9 * i}
    for i in range(1, 6)
]


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _assert_valid_flex(msg):
    json.dumps(msg, ensure_ascii=False)  # must be JSON serialisable
    assert msg["type"] == "flex" and msg["altText"]
    for n in _walk(msg["contents"]):
        if n.get("type") == "image":
            assert n["url"].startswith("https://")
        if n.get("type") == "text":
            assert isinstance(n["text"], str) and n["text"] != ""


def test_login_card():
    msg = flex.login_prompt_card("https://liff.line.me/1234567890-AbCdEfGh")
    _assert_valid_flex(msg)
    actions = [n["action"] for n in _walk(msg) if "action" in n]
    assert actions[0]["type"] == "uri" and actions[0]["uri"].startswith("https://liff.line.me/")


def test_product_card_with_image_all_warehouses_and_buttons_by_role():
    msg = flex.product_stock_card(PRODUCT, STOCK, "admin")
    _assert_valid_flex(msg)
    assert msg["contents"]["hero"]["url"] == PRODUCT["thumbnail_url"]
    texts = [n["text"] for n in _walk(msg) if n.get("type") == "text"]
    for label in ("พร้อมขาย", "มีจริง", "ติดจอง", "กำลังเข้า"):
        assert label in texts
    for i in range(1, 6):
        assert f"คลัง {i}" in texts
    assert "footer" in msg["contents"]

    viewer = flex.product_stock_card(PRODUCT, STOCK, "viewer")
    assert "footer" not in viewer["contents"]


def test_product_card_fallback_without_image_or_http_image():
    p = dict(PRODUCT, image_url=None, thumbnail_url=None)
    msg = flex.product_stock_card(p, STOCK, "sales")
    _assert_valid_flex(msg)
    assert "hero" not in msg["contents"]

    p2 = dict(PRODUCT, image_url="http://insecure.example/a.png", thumbnail_url="http://insecure.example/t.png")
    msg2 = flex.product_stock_card(p2, STOCK, "sales")
    _assert_valid_flex(msg2)
    assert "hero" not in msg2["contents"]


def test_deduct_confirm_card_has_signed_postback():
    tok = _token()
    msg = flex.deduct_confirm_card(PRODUCT, {"code": "WH-02", "name": "คลัง 2"}, 5, 70, tok, "SO-1")
    _assert_valid_flex(msg)
    postbacks = [n["action"] for n in _walk(msg) if n.get("type") == "button" and n["action"]["type"] == "postback"]
    assert len(postbacks) == 2
    confirm = next(a for a in postbacks if a["data"].startswith("a=confirm"))
    assert len(confirm["data"]) <= 300
    from urllib.parse import parse_qs
    sent = parse_qs(confirm["data"])["t"][0]
    assert verify_deduct_token(ACTION_SECRET, sent).qty == 5
    texts = [n["text"] for n in _walk(msg) if n.get("type") == "text"]
    assert "70 ขวด" in texts and "65 ขวด" in texts


def test_receipt_and_suggestions_cards():
    ok = flex.deduct_receipt_card(True, "ตัดสต็อกเรียบร้อย", product=PRODUCT, warehouse={"name": "คลัง 2"},
                                  qty=5, on_hand_after=65, available_after=65)
    _assert_valid_flex(ok)
    bad = flex.deduct_receipt_card(False, "สต็อกพร้อมขายไม่พอ (เหลือ 2)", product=dict(PRODUCT, thumbnail_url=None,
                                                                                     image_url=None))
    _assert_valid_flex(bad)
    sug = flex.suggestions_card("น้ำ", [PRODUCT, dict(PRODUCT, sku="SKU-102", thumbnail_url=None, image_url=None)])
    _assert_valid_flex(sug)
    assert sug["contents"]["type"] == "carousel" and len(sug["contents"]["contents"]) == 2


# ===================================================================== config
def test_config_fail_fast(monkeypatch):
    for k in ("DATABASE_URL", "LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN", "LIFF_ID", "ACTION_SIGNING_SECRET"):
        monkeypatch.delenv(k, raising=False)
    s = Settings(_env_file=None)
    with pytest.raises(ConfigError):
        s.validate_required()
    s2 = Settings(_env_file=None, DATABASE_URL="x", LINE_CHANNEL_SECRET="x", LINE_CHANNEL_ACCESS_TOKEN="x",
                  LIFF_ID="111-abc", ACTION_SIGNING_SECRET="short")
    with pytest.raises(ConfigError):
        s2.validate_required()
    s3 = Settings(_env_file=None, DATABASE_URL="x", LINE_CHANNEL_SECRET="x", LINE_CHANNEL_ACCESS_TOKEN="x",
                  LIFF_ID="111-abc", ACTION_SIGNING_SECRET="k" * 32)
    s3.validate_required()
    assert s3.effective_liff_channel_id == "111"


# ===================================================================== FastAPI endpoints (mocked DB / LINE)
class FakeLine:
    def __init__(self, claims=None):
        self.replies = []
        self.claims = claims

    async def reply_message(self, reply_token, messages):
        self.replies.append((reply_token, messages))
        return True

    async def verify_id_token(self, id_token, client_id):
        return self.claims if id_token == "good-id-token" else None

    async def aclose(self):
        pass


class FakeDB:
    """In-memory stand-in for app.db."""

    def __init__(self):
        self.users = {}
        self.sessions = {}
        self.logs = []
        self.movements = {}
        self.stock = {("SKU-101", f"WH-0{i}"): 10 * i for i in range(1, 6)}
        self.products = {
            "SKU-101": dict(PRODUCT),
            "SKU-102": dict(PRODUCT, id=2, sku="SKU-102", name="กาแฟกระป๋อง 180 มล."),
            "SKU-201": dict(PRODUCT, id=3, sku="SKU-201", name="น้ำผลไม้"),
        }

    def install(self, monkeypatch):
        async def noop(*a, **k):
            return None

        monkeypatch.setattr(db, "open_pool", noop)
        monkeypatch.setattr(db, "close_pool", noop)
        for name in ("get_user_by_username", "get_user_by_line_id", "link_line_user", "touch_last_login",
                     "create_session", "get_session_user", "revoke_session", "revoke_user_sessions",
                     "unlink_line_user", "find_product_exact", "search_products", "get_product_by_sku",
                     "get_stock_by_warehouse", "get_warehouse_by_code", "get_user_warehouse_permissions",
                     "deduct_stock", "log_chat", "update_password_hash"):
            monkeypatch.setattr(db, name, getattr(self, name))

    async def get_user_by_username(self, username):
        return self.users.get(username.lower())

    async def get_user_by_line_id(self, lid):
        return next((u for u in self.users.values() if u["line_user_id"] == lid and u["is_active"]), None)

    async def link_line_user(self, uid, lid):
        for u in self.users.values():
            if u["line_user_id"] == lid:
                u["line_user_id"] = None
        next(u for u in self.users.values() if u["id"] == uid)["line_user_id"] = lid

    async def touch_last_login(self, uid):
        pass

    async def update_password_hash(self, uid, h):
        pass

    async def create_session(self, uid, th, ttl, platform="line_liff", device_info=None):
        self.sessions[th] = {"uid": uid, "revoked": False}

    async def get_session_user(self, th):
        s = self.sessions.get(th)
        if not s or s["revoked"]:
            return None
        return next(u for u in self.users.values() if u["id"] == s["uid"])

    async def revoke_session(self, th):
        if th in self.sessions:
            self.sessions[th]["revoked"] = True
        return 1

    async def revoke_user_sessions(self, uid):
        for s in self.sessions.values():
            if s["uid"] == uid:
                s["revoked"] = True
        return 1

    async def unlink_line_user(self, uid):
        next(u for u in self.users.values() if u["id"] == uid)["line_user_id"] = None

    async def find_product_exact(self, q):
        return self.products.get(q.strip().upper())

    async def get_product_by_sku(self, sku):
        return self.products.get(sku.strip().upper())

    async def search_products(self, q, limit=5):
        if q in ("น้ำ",):
            return [self.products["SKU-101"], self.products["SKU-201"]]
        return [p for p in self.products.values() if q.lower() in p["name"].lower() or q.upper() == p["sku"]]

    async def get_stock_by_warehouse(self, pid):
        sku = next(p["sku"] for p in self.products.values() if p["id"] == pid)
        return [{"code": f"WH-0{i}", "name": f"คลัง {i}", "on_hand_qty": self.stock[(sku, f"WH-0{i}")],
                 "reserved_qty": 0, "incoming_qty": 0, "available_qty": self.stock[(sku, f"WH-0{i}")]}
                for i in range(1, 6)] if (sku, "WH-01") in self.stock else [
            {"code": f"WH-0{i}", "name": f"คลัง {i}", "on_hand_qty": 5, "reserved_qty": 0, "incoming_qty": 0,
             "available_qty": 5} for i in range(1, 6)]

    async def get_warehouse_by_code(self, code):
        code = code.upper()
        if code in {f"WH-0{i}" for i in range(1, 6)}:
            return {"id": int(code[-1]), "code": code, "name": f"คลัง {int(code[-1])}"}
        return None

    async def get_user_warehouse_permissions(self, uid):
        return [{"code": "WH-02", "can_deduct": True, "can_receive": True, "can_transfer": False}] if uid == 2 else []

    async def deduct_stock(self, user_id, sku, warehouse_code, qty, ref_no=None, note=None, idempotency_key=None):
        if idempotency_key in self.movements:
            return {"success": True, "message": "รายการนี้ถูกตัดสต็อกไปแล้วก่อนหน้านี้",
                    "on_hand_after": self.stock[(sku, warehouse_code)],
                    "available_after": self.stock[(sku, warehouse_code)], "already_done": True}
        self.stock[(sku, warehouse_code)] -= qty
        self.movements[idempotency_key] = qty
        left = self.stock[(sku, warehouse_code)]
        return {"success": True, "message": "ตัดสต็อกเรียบร้อย", "on_hand_after": left, "available_after": left,
                "already_done": False}

    async def log_chat(self, raw_query, user_id=None, line_user_id=None, matched_product_id=None, response_type=None):
        self.logs.append(response_type)


@pytest.fixture
def env(monkeypatch):
    fake = FakeDB()
    pw = hash_password("AdminPass123")
    fake.users = {
        "admin": {"id": 1, "username": "admin", "email": None, "password_hash": pw, "full_name": "แอดมิน",
                  "role": "admin", "line_user_id": "U-admin", "is_active": True},
        "staff": {"id": 2, "username": "staff", "email": None, "password_hash": hash_password("StaffPass123"),
                  "full_name": "พนักงาน", "role": "warehouse", "line_user_id": "U-staff", "is_active": True},
        "sale": {"id": 3, "username": "sale", "email": None, "password_hash": hash_password("SalePass123"),
                 "full_name": "ฝ่ายขาย", "role": "sales", "line_user_id": "U-sale", "is_active": True},
    }
    fake.install(monkeypatch)
    from app.main import login_limiter
    login_limiter._hits.clear()
    app = create_app()
    with TestClient(app) as client:
        line = FakeLine(claims={"sub": "U-new", "aud": "1234567890"})
        app.state.line = line
        yield client, fake, line


def _signed_post(client, payload, secret=CHANNEL_SECRET):
    body = json.dumps(payload).encode()
    return client.post("/webhook/line", content=body,
                       headers={"X-Line-Signature": compute_line_signature(secret, body),
                                "Content-Type": "application/json"})


def _text_event(text, user="U-admin", token="rt1"):
    return {"events": [{"type": "message", "replyToken": token, "source": {"type": "user", "userId": user},
                        "message": {"type": "text", "text": text}}]}


def test_health(env):
    client, _, _ = env
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_public_config_only_liff_id(env):
    client, _, _ = env
    r = client.get("/api/config/public")
    assert r.status_code == 200
    assert r.json() == {"liffId": "1234567890-AbCdEfGh"}
    assert CHANNEL_SECRET not in r.text and ACTION_SECRET not in r.text


def test_liff_login_page_injects_liff_id(env):
    client, _, _ = env
    r = client.get("/liff/login")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert '"1234567890-AbCdEfGh"' in r.text
    assert '"__LIFF_ID__"' not in r.text
    assert "static.line-scdn.net/liff/edge/2/sdk.js" in r.text
    assert CHANNEL_SECRET not in r.text


def test_webhook_rejects_bad_or_missing_signature(env):
    client, _, line = env
    body = json.dumps(_text_event("SKU-101")).encode()
    r = client.post("/webhook/line", content=body, headers={"X-Line-Signature": "invalid"})
    assert r.status_code == 401
    r = client.post("/webhook/line", content=body)
    assert r.status_code == 401
    r = client.post("/webhook/line", content=body,
                    headers={"X-Line-Signature": compute_line_signature("wrong", body)})
    assert r.status_code == 401
    assert line.replies == []


def test_webhook_verify_request_with_empty_events(env):
    client, _, _ = env
    assert _signed_post(client, {"events": []}).status_code == 200


def test_webhook_requires_login(env):
    client, fake, line = env
    r = _signed_post(client, _text_event("SKU-101", user="U-unknown"))
    assert r.status_code == 200
    msg = line.replies[-1][1][0]
    assert msg["type"] == "flex" and "เข้าสู่ระบบ" in msg["altText"]


def test_webhook_stock_check_by_sku_and_suggestions(env):
    client, fake, line = env
    _signed_post(client, _text_event("SKU-101"))
    msg = line.replies[-1][1][0]
    _assert_valid_flex(msg)
    assert msg["contents"]["hero"]["url"].startswith("https://")
    _signed_post(client, _text_event("น้ำ"))
    msgs = line.replies[-1][1]
    assert msgs[-1]["contents"]["type"] == "carousel"
    _signed_post(client, _text_event("ช่วยเหลือ"))
    assert line.replies[-1][1][0]["type"] == "text"
    assert "stock" in fake.logs and "suggestions" in fake.logs


def test_deduct_flow_confirm_and_idempotent_double_click(env):
    client, fake, line = env
    _signed_post(client, _text_event("ตัด SKU-101 คลัง2 5"))
    card = line.replies[-1][1][0]
    _assert_valid_flex(card)
    confirm = next(n["action"] for n in _walk(card) if n.get("type") == "button"
                   and n["action"].get("type") == "postback" and n["action"]["data"].startswith("a=confirm"))
    before = fake.stock[("SKU-101", "WH-02")]

    pb = {"events": [{"type": "postback", "replyToken": "rt2", "source": {"type": "user", "userId": "U-admin"},
                      "postback": {"data": confirm["data"]}}]}
    _signed_post(client, pb)
    receipt = line.replies[-1][1][0]
    assert "สำเร็จ" in receipt["altText"]
    assert fake.stock[("SKU-101", "WH-02")] == before - 5

    # pressing confirm again must not deduct twice
    _signed_post(client, pb)
    assert fake.stock[("SKU-101", "WH-02")] == before - 5


def test_deduct_postback_tampered_token_rejected(env):
    client, fake, line = env
    tok = create_deduct_token("z" * 40, sku="SKU-101", warehouse_code="WH-02", qty=5, user_id=1,
                              idempotency_key="k")
    pb = {"events": [{"type": "postback", "replyToken": "rt3", "source": {"type": "user", "userId": "U-admin"},
                      "postback": {"data": "a=confirm&t=" + tok}}]}
    before = fake.stock[("SKU-101", "WH-02")]
    _signed_post(client, pb)
    assert fake.stock[("SKU-101", "WH-02")] == before
    assert "ไม่ถูกต้อง" in line.replies[-1][1][0]["text"]


def test_deduct_token_of_other_user_rejected(env):
    client, fake, line = env
    tok = create_deduct_token(ACTION_SECRET, sku="SKU-101", warehouse_code="WH-02", qty=1, user_id=1,
                              idempotency_key="k2")
    pb = {"events": [{"type": "postback", "replyToken": "rt4", "source": {"type": "user", "userId": "U-staff"},
                      "postback": {"data": "a=confirm&t=" + tok}}]}
    before = fake.stock[("SKU-101", "WH-02")]
    _signed_post(client, pb)
    assert fake.stock[("SKU-101", "WH-02")] == before


def test_deduct_permissions(env):
    client, fake, line = env
    _signed_post(client, _text_event("ตัด SKU-101 คลัง2 1", user="U-sale"))
    assert "ไม่มีสิทธิ์ตัดสต็อก" in line.replies[-1][1][0]["text"]
    _signed_post(client, _text_event("ตัด SKU-101 คลัง1 1", user="U-staff"))
    assert "ไม่มีสิทธิ์" in line.replies[-1][1][0]["text"]
    _signed_post(client, _text_event("ตัด SKU-101 คลัง2 1", user="U-staff"))
    assert line.replies[-1][1][0]["type"] == "flex"


def test_logout_unlinks_line(env):
    client, fake, line = env
    _signed_post(client, _text_event("ออกจากระบบ"))
    assert fake.users["admin"]["line_user_id"] is None
    _signed_post(client, _text_event("SKU-101"))
    assert "เข้าสู่ระบบ" in line.replies[-1][1][0]["altText"]


def test_login_api_links_line_and_creates_hashed_session(env):
    client, fake, line = env
    r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
    assert r.status_code == 401
    r = client.post("/api/auth/login", json={"username": "nobody", "password": "whatever1"})
    assert r.status_code == 401
    r = client.post("/api/auth/login", json={"username": "admin", "password": "AdminPass123", "idToken": "bad"})
    assert r.status_code == 401

    r = client.post("/api/auth/login", json={"username": "staff", "password": "StaffPass123",
                                             "idToken": "good-id-token"})
    assert r.status_code == 200
    data = r.json()
    assert data["lineLinked"] is True and data["user"]["role"] == "warehouse"
    assert fake.users["staff"]["line_user_id"] == "U-new"
    assert hash_token(data["sessionToken"]) in fake.sessions
    assert data["sessionToken"] not in fake.sessions

    r = client.post("/api/auth/logout", json={"sessionToken": data["sessionToken"]})
    assert r.status_code == 200
    assert fake.sessions[hash_token(data["sessionToken"])]["revoked"] is True
    assert fake.users["staff"]["line_user_id"] is None
