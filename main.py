"""FastAPI application: LINE webhook + LIFF login API + web admin user management."""
from __future__ import annotations

import base64
import hashlib
import hmac
import binascii
import json
import logging
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from app import db, flex, storage
from app.config import ConfigError, Settings, get_settings
from app.line_client import LineApiError, LineClient, LineContentTooLarge
from app.parser import parse_message, validate_ref_no
from app.security import (
    DUMMY_PASSWORD_HASH,
    ActionTokenError,
    ActionTokenExpired,
    ActionTokenTooLong,
    create_stock_token,
    verify_stock_token,
    create_deduct_token,
    generate_session_token,
    hash_password,
    hash_token,
    new_idempotency_key,
    password_needs_rehash,
    verify_deduct_token,
    verify_line_signature,
    verify_password,
)

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"

DEDUCT_ROLES = ("admin", "warehouse")


# ------------------------------------------------------------------ simple login rate limit
class LoginRateLimiter:
    def __init__(self, max_attempts: int = 8, window_seconds: int = 300) -> None:
        self.max_attempts = max_attempts
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.time()
        q = self._hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.max_attempts:
            return False
        q.append(now)
        return True

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)


login_limiter = LoginRateLimiter()
admin_ip_limiter = LoginRateLimiter(max_attempts=30, window_seconds=300)


# ------------------------------------------------------------------ app factory
def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or get_settings()
        s.validate_required()
        logging.basicConfig(level=s.log_level)
        app.state.settings = s
        await db.open_pool(s.database_url, s.db_pool_min, s.db_pool_max)
        app.state.line = LineClient(s.line_channel_access_token)
        try:
            yield
        finally:
            await app.state.line.aclose()
            await db.close_pool()

    app = FastAPI(title="LINE OA Stock Bot", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)

    # ---------------------------------------------------------- basic routes
    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok"}

    @app.get("/api/config/public")
    async def public_config(request: Request) -> dict[str, Any]:
        s: Settings = request.app.state.settings
        return {"liffId": s.liff_id}

    @app.get("/liff/login", response_class=HTMLResponse)
    async def liff_login(request: Request) -> HTMLResponse:
        s: Settings = request.app.state.settings
        html = (STATIC_DIR / "liff-login.html").read_text(encoding="utf-8")
        # json.dumps produces a safe JS string literal; additionally escape "</" to avoid breaking out of <script>
        injected = json.dumps(s.liff_id).replace("</", "<\\/")
        html = html.replace('"__LIFF_ID__"', injected)
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    # ---------------------------------------------------------- auth
    @app.post("/api/auth/login")
    async def login(payload: LoginRequest, request: Request) -> JSONResponse:
        s: Settings = request.app.state.settings
        line: LineClient = request.app.state.line
        ip = request.client.host if request.client else "unknown"
        key = f"{ip}:{payload.username.lower()}"
        if not login_limiter.allow(key):
            raise HTTPException(status_code=429, detail="พยายามเข้าสู่ระบบบ่อยเกินไป กรุณารอสักครู่แล้วลองใหม่")

        # If a LIFF ID token is supplied it must be valid (never trust a raw LINE user id from the client)
        line_user_id: str | None = None
        if payload.id_token:
            claims = await line.verify_id_token(payload.id_token, s.effective_liff_channel_id)
            if not claims:
                raise HTTPException(status_code=401, detail="ยืนยันตัวตน LINE ไม่สำเร็จ กรุณาเปิดหน้านี้จากแอป LINE อีกครั้ง")
            line_user_id = str(claims["sub"])

        user = await db.get_user_by_username(payload.username)
        if user is None:
            verify_password(DUMMY_PASSWORD_HASH, payload.password)  # equalise timing
            raise HTTPException(status_code=401, detail="ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")
        if not verify_password(user["password_hash"], payload.password):
            raise HTTPException(status_code=401, detail="ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")
        if not user["is_active"]:
            raise HTTPException(status_code=403, detail="บัญชีนี้ถูกระงับการใช้งาน")

        if password_needs_rehash(user["password_hash"]):
            await db.update_password_hash(user["id"], hash_password(payload.password))

        if line_user_id:
            await db.link_line_user(user["id"], line_user_id)
        else:
            await db.touch_last_login(user["id"])

        token = generate_session_token()
        platform = "line_liff" if line_user_id else "web"
        device = (request.headers.get("user-agent") or "")[:250] or None
        await db.create_session(user["id"], hash_token(token), s.session_ttl_hours, platform, device)
        login_limiter.reset(key)

        return JSONResponse(
            {
                "ok": True,
                "sessionToken": token,
                "expiresInHours": s.session_ttl_hours,
                "lineLinked": bool(line_user_id),
                "user": {"username": user["username"], "fullName": user["full_name"], "role": user["role"]},
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/auth/logout")
    async def logout(payload: LogoutRequest, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        token = payload.session_token
        if not token and authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        if not token:
            raise HTTPException(status_code=401, detail="ไม่พบ session token")
        th = hash_token(token)
        user = await db.get_session_user(th)
        await db.revoke_session(th)
        if user and payload.unlink_line:
            await db.revoke_user_sessions(user["id"])
            await db.unlink_line_user(user["id"])
        return {"ok": True}

    # ---------------------------------------------------------- LINE webhook
    @app.post("/webhook/line")
    async def line_webhook(request: Request, x_line_signature: str | None = Header(default=None)) -> dict[str, Any]:
        s: Settings = request.app.state.settings
        body = await request.body()
        if not verify_line_signature(s.line_channel_secret, body, x_line_signature):
            raise HTTPException(status_code=401, detail="invalid signature")
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="invalid json")

        for event in payload.get("events", []) or []:
            try:
                messages = await handle_event(event, s, request.app.state.line)
            except Exception:
                log.exception("error handling LINE event")
                messages = [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่อีกครั้ง")]
            reply_token = event.get("replyToken")
            if messages and reply_token:
                await request.app.state.line.reply_message(reply_token, messages)
        return {"ok": True}


    # ---------------------------------------------------------- web admin: user management
    async def require_admin(request: Request) -> dict[str, Any]:
        token = request.cookies.get(ADMIN_COOKIE)
        if not token or len(token) > 256:
            raise _admin_error(401, "กรุณาเข้าสู่ระบบผู้ดูแล")
        user = await db.get_web_session_user(hash_token(token))
        if user is None:
            raise _admin_error(401, "เซสชันหมดอายุหรือถูกยกเลิก กรุณาเข้าสู่ระบบใหม่")
        if user["role"] != "admin":
            raise _admin_error(403, "หน้านี้สำหรับผู้ดูแลระบบเท่านั้น")
        return user

    async def require_product_editor(request: Request) -> dict[str, Any]:
        """Signed-in, active user whose role may manage products and photos (admin / warehouse / sales)."""
        token = request.cookies.get(ADMIN_COOKIE)
        if not token or len(token) > 256:
            raise _admin_error(401, "กรุณาเข้าสู่ระบบ")
        user = await db.get_web_session_user(hash_token(token))
        if user is None:
            raise _admin_error(401, "เซสชันหมดอายุหรือถูกยกเลิก กรุณาเข้าสู่ระบบใหม่")
        if user["role"] not in PRODUCT_EDITOR_ROLES:
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์จัดการสินค้า")
        return user

    @app.get("/admin/users", response_class=HTMLResponse)
    async def admin_users_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-users.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.post("/api/admin/login")
    async def admin_login(payload: AdminLoginRequest, request: Request) -> JSONResponse:
        s: Settings = request.app.state.settings
        _check_admin_csrf(request)
        username = payload.username.strip()
        ip_key = f"admin-ip:{_client_ip(request)}"
        key = f"admin:{_client_ip(request)}:{username.lower()}"
        if not admin_ip_limiter.allow(ip_key) or not login_limiter.allow(key):
            raise _admin_error(429, "พยายามเข้าสู่ระบบบ่อยเกินไป กรุณารอสักครู่แล้วลองใหม่")

        user = await db.get_user_by_username(username) if username else None
        if user is None:
            verify_password(DUMMY_PASSWORD_HASH, payload.password)  # equalise timing
            raise _admin_error(401, "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")
        if not verify_password(user["password_hash"], payload.password):
            raise _admin_error(401, "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")
        if not user["is_active"]:
            raise _admin_error(403, "บัญชีนี้ถูกปิดใช้งาน")
        if user["role"] not in PRODUCT_EDITOR_ROLES:
            if user["role"] == "viewer":
                raise _admin_error(403, "บัญชีนี้เป็นสิทธิ์ผู้ดูข้อมูล (viewer) ไม่สามารถเข้าใช้งานหน้าจัดการได้")
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์เข้าใช้งานหน้าจัดการ")

        if password_needs_rehash(user["password_hash"]):
            await db.update_password_hash(user["id"], hash_password(payload.password))
        await db.touch_last_login(user["id"])

        token = generate_session_token()
        device = (request.headers.get("user-agent") or "")[:250] or None
        await db.create_session(user["id"], hash_token(token), s.session_ttl_hours, "web", device)
        login_limiter.reset(key)

        resp = JSONResponse(
            {"ok": True, "user": {"id": user["id"], "username": user["username"],
                                  "full_name": user["full_name"], "role": user["role"]}},
            headers={"Cache-Control": "no-store"},
        )
        resp.set_cookie(
            ADMIN_COOKIE, token,
            max_age=int(s.session_ttl_hours) * 3600,
            httponly=True, samesite="lax", secure=_request_is_https(request), path="/",
        )
        return resp

    @app.post("/api/admin/logout")
    async def admin_logout(request: Request) -> JSONResponse:
        _check_admin_csrf(request)
        token = request.cookies.get(ADMIN_COOKIE)
        if token and len(token) <= 256:
            await db.revoke_session(hash_token(token))
        resp = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
        resp.delete_cookie(ADMIN_COOKIE, path="/", httponly=True, samesite="lax", secure=_request_is_https(request))
        return resp

    @app.get("/api/admin/me")
    async def admin_me(request: Request) -> JSONResponse:
        user = await require_product_editor(request)
        is_admin = user["role"] == "admin"
        return JSONResponse(
            {"ok": True, "user": {"id": user["id"], "username": user["username"],
                                  "full_name": user["full_name"], "role": user["role"]},
             "canManageUsers": is_admin, "canManageStock": is_admin,
             "canManageProducts": user["role"] in PRODUCT_EDITOR_ROLES,
             "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]),
             "storageUploadEnabled": request.app.state.settings.storage_upload_enabled},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/admin/warehouses")
    async def admin_warehouses(request: Request) -> JSONResponse:
        await require_admin(request)
        rows = await db.list_warehouses()
        return JSONResponse(
            {"ok": True, "warehouses": [{"id": w["id"], "code": w["code"], "name": w["name"]} for w in rows]},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/admin/users")
    async def admin_list_users(request: Request) -> JSONResponse:
        me = await require_admin(request)
        rows = await db.list_users_with_warehouses()
        return JSONResponse(
            {"ok": True, "me": me["id"], "users": [_admin_user_summary(r) for r in rows]},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/admin/users")
    async def admin_create_user(payload: AdminCreateUserRequest, request: Request) -> JSONResponse:
        await require_admin(request)
        _check_admin_csrf(request)
        username = payload.username.strip()
        if not USERNAME_RE.match(username):
            raise _admin_error(400, "ชื่อผู้ใช้ต้องเป็น a-z, A-Z, 0-9, . _ - ยาว 3-64 ตัวอักษร")
        full_name = _validate_full_name(payload.full_name)
        email = _validate_email(payload.email)
        role = _validate_role(payload.role)
        password = _validate_password(payload.password)
        codes = _validate_codes(payload.warehouse_codes)
        try:
            created = await db.create_user(username, email, hash_password(password), full_name, role, codes)
        except db.AdminUserError as exc:
            raise _db_admin_error(exc) from exc
        return JSONResponse({"ok": True, "user": _admin_user_summary(created)}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/users/{user_id}")
    async def admin_update_user(user_id: int, payload: AdminUpdateUserRequest, request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        full_name = _validate_full_name(payload.full_name)
        email = _validate_email(payload.email)
        role = _validate_role(payload.role)
        codes = _validate_codes(payload.warehouse_codes)
        if user_id == me["id"] and role != "admin":
            raise _admin_error(400, "ไม่สามารถเปลี่ยนตำแหน่งของบัญชีตัวเองออกจากผู้ดูแลระบบได้")
        try:
            updated = await db.update_user(user_id, full_name, email, role, codes)
        except db.AdminUserError as exc:
            raise _db_admin_error(exc) from exc
        return JSONResponse({"ok": True, "user": _admin_user_summary(updated)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/users/{user_id}/active")
    async def admin_set_active(user_id: int, payload: AdminActiveRequest, request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        if user_id == me["id"] and not payload.is_active:
            raise _admin_error(400, "ไม่สามารถปิดใช้งานบัญชีที่กำลังเข้าสู่ระบบอยู่ได้")
        updated = await db.set_user_active(user_id, payload.is_active)
        if updated is None:
            raise _admin_error(404, "ไม่พบผู้ใช้นี้")
        return JSONResponse({"ok": True, "user": _admin_user_summary(updated)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/users/{user_id}/password")
    async def admin_reset_password(user_id: int, payload: AdminPasswordRequest, request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        password = _validate_password(payload.password)
        updated = await db.reset_user_password(user_id, hash_password(password))
        if updated is None:
            raise _admin_error(404, "ไม่พบผู้ใช้นี้")
        resp = JSONResponse({"ok": True, "user": _admin_user_summary(updated), "self": user_id == me["id"]},
                            headers={"Cache-Control": "no-store"})
        if user_id == me["id"]:
            # own sessions were revoked -> clear the cookie so the UI asks to log in again
            resp.delete_cookie(ADMIN_COOKIE, path="/", httponly=True, samesite="lax",
                               secure=_request_is_https(request))
        return resp


    # ---------------------------------------------------------- web admin: stock receive / adjust / history
    @app.get("/admin/stock", response_class=HTMLResponse)
    async def admin_stock_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-stock.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/admin/products")
    async def admin_products(request: Request, search: str | None = None, limit: int = 200) -> JSONResponse:
        await require_admin(request)
        rows = await db.list_products_for_stock(search, limit)
        return JSONResponse({"ok": True, "products": [
            {"id": p["id"], "sku": p["sku"], "name": p["name"], "unit": p["unit"]} for p in rows
        ]}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/inventory")
    async def admin_inventory(request: Request, search: str | None = None, warehouse_code: str | None = None,
                              limit: int = 500) -> JSONResponse:
        await require_admin(request)
        rows = await db.list_inventory_items(search, warehouse_code, limit)
        return JSONResponse({"ok": True, "items": [_inventory_item(r) for r in rows]},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stock/receive")
    async def admin_stock_receive(payload: AdminReceiveRequest, request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        sku, wh = _validate_sku_wh(payload.sku, payload.warehouse_code)
        qty = _validate_int(payload.qty, "จำนวนรับเข้า", minimum=1)
        ref_no = _validate_ref_no(payload.ref_no)
        note = _validate_note(payload.note)
        key = _validate_idem_key(payload.idempotency_key) or ("web-" + new_idempotency_key())
        result = await db.receive_stock(me["id"], sku, wh, qty, ref_no, note, key)
        return _stock_result_response(result, key)

    @app.post("/api/admin/stock/adjust")
    async def admin_stock_adjust(payload: AdminAdjustRequest, request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        sku, wh = _validate_sku_wh(payload.sku, payload.warehouse_code)
        new_on_hand = _validate_int(payload.new_on_hand, "ยอดใหม่", minimum=0)
        ref_no = _validate_ref_no(payload.ref_no)
        note = _validate_note(payload.note)
        key = _validate_idem_key(payload.idempotency_key) or ("web-" + new_idempotency_key())
        result = await db.adjust_stock(me["id"], sku, wh, new_on_hand, ref_no, note, key)
        return _stock_result_response(result, key)

    @app.get("/api/admin/stock/movements")
    async def admin_stock_movements(request: Request, search: str | None = None, warehouse_code: str | None = None,
                                    movement_type: str | None = None, ref_no: str | None = None,
                                    limit: int = 100) -> JSONResponse:
        await require_admin(request)
        if movement_type and movement_type.strip() and movement_type.strip().upper() not in db.MOVEMENT_TYPES:
            raise _admin_error(400, "ประเภทความเคลื่อนไหวไม่ถูกต้อง")
        rows = await db.list_stock_movements(search, warehouse_code, movement_type, ref_no, limit)
        return JSONResponse({"ok": True, "movements": [_movement_item(r) for r in rows]},
                            headers={"Cache-Control": "no-store"})


    # ---------------------------------------------------------- web admin: product master + photos
    @app.get("/admin/products", response_class=HTMLResponse)
    async def admin_products_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-products.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PRODUCTS_PAGE_HEADERS)

    @app.get("/api/admin/categories")
    async def admin_categories(request: Request) -> JSONResponse:
        await require_product_editor(request)
        rows = await db.list_categories()
        return JSONResponse({"ok": True, "categories": [
            {"id": c["id"], "name": c["name"], "product_count": int(c.get("product_count") or 0)} for c in rows
        ]}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/categories")
    async def admin_create_category(payload: AdminCategoryRequest, request: Request) -> JSONResponse:
        await require_product_editor(request)
        _check_admin_csrf(request)
        name = _clean_text(payload.name, "ชื่อหมวดหมู่", 150, required=True) or ""
        cat = await db.create_category(name)
        return JSONResponse({"ok": True, "category": {"id": cat["id"], "name": cat["name"]},
                             "created": bool(cat.get("created"))},
                            status_code=201 if cat.get("created") else 200, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/catalog")
    async def admin_catalog_list(request: Request, search: str | None = None, category_id: int | None = None,
                                 missing_image: bool = False, include_inactive: bool = True,
                                 limit: int = 500) -> JSONResponse:
        s: Settings = request.app.state.settings
        await require_product_editor(request)
        rows = await db.list_products_admin(search, category_id, missing_image, include_inactive, limit)
        counts = await db.count_products_admin()
        return JSONResponse({"ok": True, "products": [_catalog_item(p) for p in rows], "counts": counts,
                             "storageUploadEnabled": s.storage_upload_enabled, "maxUploadMb": s.max_upload_mb},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/catalog/{product_id}")
    async def admin_catalog_get(product_id: int, request: Request) -> JSONResponse:
        await require_product_editor(request)
        product = await db.get_product_admin(product_id)
        if not product:
            raise _admin_error(404, "ไม่พบสินค้านี้")
        return _catalog_response(product)

    @app.post("/api/admin/catalog")
    async def admin_catalog_create(payload: AdminProductRequest, request: Request) -> JSONResponse:
        await require_product_editor(request)
        _check_admin_csrf(request)
        fields = _product_fields(payload)
        try:
            product = await db.create_product(**fields)
        except db.CatalogError as exc:
            raise _catalog_error(exc) from exc
        return _catalog_response(product, 201)

    @app.put("/api/admin/catalog/{product_id}")
    async def admin_catalog_update(product_id: int, payload: AdminProductRequest, request: Request) -> JSONResponse:
        await require_product_editor(request)
        _check_admin_csrf(request)
        fields = _product_fields(payload)
        try:
            product = await db.update_product(product_id, **fields)
        except db.CatalogError as exc:
            raise _catalog_error(exc) from exc
        return _catalog_response(product)

    @app.post("/api/admin/catalog/{product_id}/images/upload")
    async def admin_catalog_upload_image(product_id: int, payload: AdminImageUploadRequest,
                                         request: Request) -> JSONResponse:
        s: Settings = request.app.state.settings
        await require_product_editor(request)
        _check_admin_csrf(request)
        if not s.storage_upload_enabled:
            raise _admin_error(503, STORAGE_NOT_CONFIGURED_MSG)
        product = await db.get_product_admin(product_id)
        if not product:
            raise _admin_error(404, "ไม่พบสินค้านี้")
        max_bytes = s.max_upload_bytes
        if len(payload.data_base64) > (max_bytes * 4) // 3 + 1024:
            raise _admin_error(413, f"ไฟล์รูปใหญ่เกิน {s.max_upload_mb} MB")
        data = _decode_base64_image(payload.data_base64)
        if not data:
            raise _admin_error(400, "ไม่พบข้อมูลรูป")
        if len(data) > max_bytes:
            raise _admin_error(413, f"ไฟล์รูปใหญ่เกิน {s.max_upload_mb} MB")
        if storage.detect_image_type(data) is None:
            raise _admin_error(400, "ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
        alt_text = _clean_text(payload.alt_text, "คำอธิบายรูป", 255)
        try:
            url = await storage.upload_product_image(s, product["sku"], data)
        except storage.StorageError as exc:
            raise _admin_error(502, exc.message) from exc
        try:
            added = await db.add_product_image(product_id, url, alt_text, bool(payload.is_primary))
        except db.CatalogError as exc:
            await storage.delete_product_image_if_owned(s, url)
            raise _catalog_error(exc) from exc
        except Exception:
            await storage.delete_product_image_if_owned(s, url)
            raise
        return _catalog_response(added["product"], 201, image_id=added["image_id"], image_url=url)

    @app.post("/api/admin/catalog/{product_id}/images")
    async def admin_catalog_add_image_url(product_id: int, payload: AdminImageUrlRequest,
                                          request: Request) -> JSONResponse:
        await require_product_editor(request)
        _check_admin_csrf(request)
        url = _validate_https_url(payload.image_url)
        alt_text = _clean_text(payload.alt_text, "คำอธิบายรูป", 255)
        try:
            added = await db.add_product_image(product_id, url, alt_text, bool(payload.is_primary))
        except db.CatalogError as exc:
            raise _catalog_error(exc) from exc
        return _catalog_response(added["product"], 201, image_id=added["image_id"], image_url=url)

    @app.post("/api/admin/catalog/{product_id}/images/{image_id}/primary")
    async def admin_catalog_set_primary(product_id: int, image_id: int, request: Request) -> JSONResponse:
        await require_product_editor(request)
        _check_admin_csrf(request)
        try:
            product = await db.set_primary_product_image(product_id, image_id)
        except db.CatalogError as exc:
            raise _catalog_error(exc) from exc
        if product is None:
            raise _admin_error(404, "ไม่พบรูปนี้ของสินค้า")
        return _catalog_response(product)

    @app.delete("/api/admin/catalog/{product_id}/images/{image_id}")
    async def admin_catalog_delete_image(product_id: int, image_id: int, request: Request) -> JSONResponse:
        s: Settings = request.app.state.settings
        await require_product_editor(request)
        _check_admin_csrf(request)
        try:
            deleted = await db.delete_product_image(product_id, image_id)
        except db.CatalogError as exc:
            raise _catalog_error(exc) from exc
        if deleted is None:
            raise _admin_error(404, "ไม่พบรูปนี้ของสินค้า")
        await storage.delete_product_image_if_owned(s, deleted["image_url"])
        if deleted.get("thumbnail_url") and deleted["thumbnail_url"] != deleted["image_url"]:
            await storage.delete_product_image_if_owned(s, deleted["thumbnail_url"])
        return _catalog_response(deleted["product"])

    return app


# ------------------------------------------------------------------ request models
class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    id_token: str | None = Field(default=None, max_length=4096, alias="idToken")

    model_config = {"populate_by_name": True}


class LogoutRequest(BaseModel):
    session_token: str | None = Field(default=None, max_length=256, alias="sessionToken")
    unlink_line: bool = Field(default=True, alias="unlinkLine")

    model_config = {"populate_by_name": True}


# ------------------------------------------------------------------ web admin: user management (/admin/users)
ADMIN_COOKIE = "stockbot_admin_session"
ADMIN_CSRF_HEADER_VALUE = "stockbot-admin"
ADMIN_ROLES = ("admin", "warehouse", "sales", "viewer")
PRODUCT_EDITOR_ROLES = frozenset({"admin", "warehouse", "sales"})
USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,64}$")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128

ADMIN_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
}


def _admin_error(status: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status, detail=detail, headers={"Cache-Control": "no-store"})


def _request_is_https(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _check_admin_csrf(request: Request) -> None:
    """Require the custom header and (if present) a same-origin Origin header."""
    if request.headers.get("x-requested-with") != ADMIN_CSRF_HEADER_VALUE:
        raise _admin_error(403, "คำขอไม่ถูกต้อง (CSRF) กรุณารีเฟรชหน้าแล้วลองใหม่")
    origin = request.headers.get("origin")
    if origin:
        s: Settings = request.app.state.settings
        allowed = {(request.headers.get("host") or "").lower(), (request.url.netloc or "").lower()}
        if s.public_base_url:
            allowed.add(urlparse(s.public_base_url).netloc.lower())
        allowed.discard("")
        if urlparse(origin).netloc.lower() not in allowed:
            raise _admin_error(403, "คำขอมาจากแหล่งที่ไม่ได้รับอนุญาต (Origin ไม่ตรงกัน)")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _admin_user_summary(u: dict[str, Any]) -> dict[str, Any]:
    def iso(v: Any) -> str | None:
        return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v else None)

    return {
        "id": u["id"],
        "username": u["username"],
        "email": u.get("email"),
        "full_name": u["full_name"],
        "role": u["role"],
        "is_active": bool(u["is_active"]),
        "line_linked": bool(u.get("line_linked")),
        "warehouse_codes": list(u.get("warehouse_codes") or []),
        "last_login_at": iso(u.get("last_login_at")),
        "created_at": iso(u.get("created_at")),
        "updated_at": iso(u.get("updated_at")),
    }


def _validate_role(role: Any) -> str:
    if role not in ADMIN_ROLES:
        raise _admin_error(400, "ตำแหน่งไม่ถูกต้อง (เลือกได้: admin, warehouse, sales, viewer)")
    return str(role)


def _validate_full_name(v: Any) -> str:
    name = str(v or "").strip()
    if not name or len(name) > 150:
        raise _admin_error(400, "กรุณากรอกชื่อ-สกุล (ไม่เกิน 150 ตัวอักษร)")
    return name


def _validate_email(v: Any) -> str | None:
    if v is None:
        return None
    email = str(v).strip()
    if not email:
        return None
    if len(email) > 255 or not EMAIL_RE.match(email):
        raise _admin_error(400, "รูปแบบอีเมลไม่ถูกต้อง")
    return email


def _validate_password(v: Any) -> str:
    if not isinstance(v, str) or len(v) < MIN_PASSWORD_LEN:
        raise _admin_error(400, f"รหัสผ่านต้องยาวอย่างน้อย {MIN_PASSWORD_LEN} ตัวอักษร")
    if len(v) > MAX_PASSWORD_LEN:
        raise _admin_error(400, f"รหัสผ่านต้องยาวไม่เกิน {MAX_PASSWORD_LEN} ตัวอักษร")
    return v


def _validate_codes(v: Any) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > 50 or not all(isinstance(c, str) and len(c) <= 32 for c in v):
        raise _admin_error(400, "รายการคลังไม่ถูกต้อง")
    return [c.strip() for c in v if c.strip()]


def _db_admin_error(exc: db.AdminUserError) -> HTTPException:
    status = {"duplicate_username": 409, "duplicate_email": 409, "not_found": 404}.get(exc.code, 400)
    return _admin_error(status, exc.message)


# ------------------------------------------------------------------ web admin: stock helpers
def _validate_sku_wh(sku: Any, wh: Any) -> tuple[str, str]:
    sku_s = str(sku or "").strip()
    wh_s = str(wh or "").strip()
    if not sku_s or len(sku_s) > 64:
        raise _admin_error(400, "กรุณาระบุรหัสสินค้า (SKU)")
    if not wh_s or len(wh_s) > 32:
        raise _admin_error(400, "กรุณาระบุคลัง")
    return sku_s, wh_s


def _validate_int(v: Any, label: str, minimum: int) -> int:
    if isinstance(v, bool) or v is None:
        raise _admin_error(400, f"{label}ต้องเป็นจำนวนเต็ม")
    if isinstance(v, float) and not v.is_integer():
        raise _admin_error(400, f"{label}ต้องเป็นจำนวนเต็ม")
    try:
        n = int(str(v).strip()) if isinstance(v, str) else int(v)
    except (TypeError, ValueError):
        raise _admin_error(400, f"{label}ต้องเป็นจำนวนเต็ม") from None
    if n < minimum:
        raise _admin_error(400, f"{label}ต้อง{'มากกว่า 0' if minimum == 1 else 'ไม่ติดลบ'}")
    if n > 1_000_000:
        raise _admin_error(400, f"{label}มากเกินไป (ไม่เกิน 1,000,000)")
    return n


def _validate_ref_no(v: Any) -> str:
    ref, err = validate_ref_no(v if isinstance(v, str) or v is None else str(v))
    if err or ref is None:
        raise _admin_error(400, (err or "กรุณาระบุเลขที่เอกสาร") + " (เลขที่เอกสารจำเป็นสำหรับรับเข้าและปรับยอด)")
    return ref


def _validate_note(v: Any) -> str | None:
    if v is None:
        return None
    note = str(v).strip()
    if len(note) > 500:
        raise _admin_error(400, "หมายเหตุยาวเกิน 500 ตัวอักษร")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in note):
        raise _admin_error(400, "หมายเหตุมีอักขระที่ไม่อนุญาต")
    return note or None


def _validate_idem_key(v: Any) -> str | None:
    if v is None:
        return None
    key = str(v).strip()
    if not key:
        return None
    if len(key) > 128 or not re.fullmatch(r"[A-Za-z0-9._:\-]+", key):
        raise _admin_error(400, "idempotency_key ไม่ถูกต้อง")
    return key


def _iso(v: Any) -> str | None:
    return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v else None)


def _inventory_item(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "product_id": r["product_id"], "sku": r["sku"], "name": r["name"], "unit": r["unit"],
        "min_stock_level": r.get("min_stock_level"),
        "warehouse_code": r["warehouse_code"], "warehouse_name": r["warehouse_name"],
        "on_hand_qty": int(r["on_hand_qty"]), "reserved_qty": int(r["reserved_qty"]),
        "incoming_qty": int(r["incoming_qty"]), "available_qty": int(r["available_qty"]),
        "has_inventory_row": bool(r["has_inventory_row"]), "has_image": bool(r["has_image"]),
        "updated_at": _iso(r.get("updated_at")),
    }


def _movement_item(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": r["id"], "created_at": _iso(r["created_at"]), "movement_type": r["movement_type"],
        "qty_change": int(r["qty_change"]), "ref_no": r["ref_no"], "note": r["note"],
        "sku": r["sku"], "product_name": r["product_name"], "unit": r["unit"],
        "warehouse_code": r["warehouse_code"], "warehouse_name": r["warehouse_name"],
        "username": r["username"], "full_name": r["full_name"],
    }


def _stock_result_response(result: dict[str, Any], key: str) -> JSONResponse:
    msg = str(result.get("message") or "")
    if not result.get("success"):
        status = 403 if ("ไม่มีสิทธิ์" in msg or "เฉพาะผู้ดูแล" in msg) else 400
        if "กำลังถูกประมวลผล" in msg:
            status = 409
        raise _admin_error(status, msg or "บันทึกไม่สำเร็จ")
    body = {
        "ok": True,
        "message": msg,
        "sku": result.get("sku"),
        "warehouse_code": result.get("warehouse_code"),
        "ref_no": result.get("ref_no"),
        "on_hand_before": result.get("on_hand_before"),
        "on_hand_after": result.get("on_hand_after"),
        "available_after": result.get("available_after"),
        "qty_change": result.get("qty_change"),
        "already_done": bool(result.get("already_done")),
        "unchanged": bool(result.get("unchanged")),
        "movement_id": result.get("movement_id"),
        "idempotency_key": key,
    }
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ web admin: product master + photos
ADMIN_PRODUCTS_PAGE_HEADERS = {
    **ADMIN_PAGE_HEADERS,
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' https: data: blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'self'"
    ),
}
STORAGE_NOT_CONFIGURED_MSG = (
    "ยังไม่ได้ตั้งค่าอัปโหลดรูปจากเครื่อง: กรุณาเพิ่ม SUPABASE_URL และ SUPABASE_SERVICE_ROLE_KEY "
    "ใน Environment ของ Render ก่อน (ระหว่างนี้ใช้วิธีวางลิงก์รูป https:// ได้)"
)
SKU_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{1,64}$")


def _catalog_error(exc: db.CatalogError) -> HTTPException:
    status = {"duplicate_sku": 409, "duplicate_barcode": 409, "not_found": 404}.get(exc.code, 400)
    return _admin_error(status, exc.message)


def _clean_text(v: Any, label: str, max_len: int, required: bool = False) -> str | None:
    s = "" if v is None else str(v)
    s = "".join(ch for ch in s if ch in "\n\t" or ord(ch) >= 32).strip()
    if required and not s:
        raise _admin_error(400, f"กรุณากรอก{label}")
    if len(s) > max_len:
        raise _admin_error(400, f"{label}ยาวเกิน {max_len} ตัวอักษร")
    return s or None


def _validate_sku(v: Any) -> str:
    sku = str(v or "").strip()
    if not sku:
        raise _admin_error(400, "กรุณากรอกรหัสสินค้า (SKU)")
    if not SKU_RE.match(sku):
        raise _admin_error(400, "รหัสสินค้า (SKU) ต้องยาวไม่เกิน 64 ตัว และไม่มีช่องว่าง")
    return sku


def _validate_price(v: Any) -> Decimal:
    if v is None or (isinstance(v, str) and not v.strip()):
        return Decimal("0")
    if isinstance(v, bool):
        raise _admin_error(400, "ราคาขายต้องเป็นตัวเลข")
    try:
        d = Decimal(str(v).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        raise _admin_error(400, "ราคาขายต้องเป็นตัวเลข") from None
    if not d.is_finite() or d < 0:
        raise _admin_error(400, "ราคาขายต้องไม่ติดลบ")
    if d > Decimal("9999999999.99"):
        raise _admin_error(400, "ราคาขายสูงเกินไป")
    return d.quantize(Decimal("0.01"))


def _validate_category_id(v: Any) -> int | None:
    if v is None or v == "":
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise _admin_error(400, "หมวดหมู่ไม่ถูกต้อง") from None
    return n if n > 0 else None


def _validate_https_url(v: Any) -> str:
    url = str(v or "").strip()
    if not url.lower().startswith("https://") or len(url) > 2000 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise _admin_error(400, "ลิงก์รูปต้องขึ้นต้นด้วย https:// และไม่มีช่องว่าง")
    parsed = urlparse(url)
    if not parsed.netloc:
        raise _admin_error(400, "ลิงก์รูปไม่ถูกต้อง")
    return url


def _product_fields(payload: Any) -> dict[str, Any]:
    return {
        "sku": _validate_sku(payload.sku),
        "name": _clean_text(payload.name, "ชื่อสินค้า", 255, required=True),
        "barcode": _clean_text(payload.barcode, "บาร์โค้ด", 64),
        "brand": _clean_text(payload.brand, "แบรนด์", 120),
        "category_id": _validate_category_id(payload.category_id),
        "unit": _clean_text(payload.unit, "หน่วยนับ", 32) or "ชิ้น",
        "sale_price": _validate_price(payload.sale_price),
        "min_stock_level": _validate_int(payload.min_stock_level if payload.min_stock_level is not None else 0,
                                         "จุดแจ้งเตือนสต็อกต่ำ", minimum=0),
        "search_keywords": _clean_text(payload.search_keywords, "คำค้นหาเพิ่มเติม", 2000) or "",
        "is_active": bool(payload.is_active),
    }


def _num(v: Any) -> float | None:
    return float(v) if v is not None else None


def _image_item(r: dict[str, Any]) -> dict[str, Any]:
    return {"id": r["id"], "image_url": r["image_url"], "thumbnail_url": r.get("thumbnail_url"),
            "alt_text": r.get("alt_text"), "is_primary": bool(r["is_primary"]),
            "sort_order": r.get("sort_order"), "created_at": _iso(r.get("created_at"))}


def _catalog_item(p: dict[str, Any]) -> dict[str, Any]:
    out = {
        "id": p["id"], "sku": p["sku"], "barcode": p.get("barcode"), "name": p["name"], "brand": p.get("brand"),
        "search_keywords": p.get("search_keywords") or "", "category_id": p.get("category_id"),
        "category_name": p.get("category_name"), "unit": p.get("unit"), "sale_price": _num(p.get("sale_price")),
        "min_stock_level": p.get("min_stock_level"), "is_active": bool(p["is_active"]),
        "image_count": int(p.get("image_count") or 0), "primary_image_url": p.get("primary_image_url"),
        "total_on_hand": int(p.get("total_on_hand") or 0),
        "created_at": _iso(p.get("created_at")), "updated_at": _iso(p.get("updated_at")),
    }
    if "images" in p:
        out["images"] = [_image_item(i) for i in p["images"]]
    return out


def _catalog_response(product: dict[str, Any] | None, status: int = 200, **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": True, "product": _catalog_item(product) if product else None, **extra},
                        status_code=status, headers={"Cache-Control": "no-store"})


def _decode_base64_image(v: Any) -> bytes:
    s = str(v or "").strip()
    if s.startswith("data:"):
        comma = s.find(",")
        if comma == -1 or ";base64" not in s[:comma]:
            raise _admin_error(400, "ข้อมูลรูปไม่ถูกต้อง")
        s = s[comma + 1:]
    s = "".join(s.split())
    try:
        return base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        raise _admin_error(400, "ข้อมูลรูปไม่ถูกต้อง (base64)") from None


# ------------------------------------------------------------------ LINE: create product / bind photo
LINE_PRODUCT_FORBIDDEN = "บัญชีของคุณไม่มีสิทธิ์สร้างสินค้าหรือเพิ่มรูปสินค้า (สำหรับ admin, พนักงานคลัง และฝ่ายขายเท่านั้น)"
LINE_STORAGE_NOT_CONFIGURED = ("ยังไม่ได้ตั้งค่าอัปโหลดรูป: กรุณาเพิ่ม SUPABASE_URL และ SUPABASE_SERVICE_ROLE_KEY "
                              "ใน Environment ของ Render ก่อนครับ")
LINE_NO_PHOTO_TARGET = "ยังไม่ได้เลือกรหัสสินค้า หรือหมดเวลา 10 นาทีแล้วครับ พิมพ์ เพิ่มรูป <SKU> ก่อนแล้วค่อยส่งรูปตามมาได้เลยครับ"
_DRAFT_SIG_LEN = 22


def _draft_sig(secret: str, act: str, log_id: int) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"prod-draft:{act}:{log_id}".encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:_DRAFT_SIG_LEN]


def draft_postback_data(secret: str, act: str, log_id: int) -> str:
    return f"act={act}&id={int(log_id)}&sig={_draft_sig(secret, act, log_id)}"


def _can_edit_products(user: dict[str, Any] | None) -> bool:
    return bool(user) and user.get("role") in PRODUCT_EDITOR_ROLES


async def handle_create_product_request(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                        s: Settings) -> list[dict[str, Any]]:
    if not _can_edit_products(user):
        await _log(raw, user, line_user_id, None, "prod_create_forbidden")
        return [flex.text_message(LINE_PRODUCT_FORBIDDEN)]
    if cmd.error:
        await _log(raw, user, line_user_id, None, "prod_create_bad_format")
        return [flex.text_message("⚠️ " + cmd.error)]
    if not line_user_id:
        return [flex.text_message("ใช้คำสั่งนี้ได้เฉพาะในแชทส่วนตัวกับบอทครับ")]
    draft = dict(cmd.fields)
    existing = await db.get_product_by_sku_any(draft["sku"])
    if existing:
        await _log(raw, user, line_user_id, existing["id"], "prod_create_duplicate")
        return [flex.text_message(f"⚠️ รหัสสินค้า (SKU) \"{draft['sku']}\" มีอยู่แล้ว: {existing['name']}\n"
                                  f"ถ้าต้องการเพิ่มรูป พิมพ์  เพิ่มรูป {existing['sku']}")]
    log_id = await db.create_pending_product_draft(user["id"], line_user_id, draft)
    return [flex.product_draft_confirm_card(
        draft,
        draft_postback_data(s.action_signing_secret, "cp_ok", log_id),
        draft_postback_data(s.action_signing_secret, "cp_no", log_id),
    )]


async def handle_product_draft_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                        line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    raw_id = (params.get("id") or [""])[0]
    sig = (params.get("sig") or [""])[0]
    if not raw_id.isdigit() or len(raw_id) > 18 or not line_user_id:
        return [flex.text_message("รายการยืนยันไม่ถูกต้อง กรุณาพิมพ์คำสั่งสร้างสินค้าใหม่อีกครั้ง")]
    log_id = int(raw_id)
    if not hmac.compare_digest(sig, _draft_sig(s.action_signing_secret, act, log_id)):
        await _log("[postback] product draft invalid sig", user, line_user_id, None, "prod_draft_bad_sig")
        return [flex.text_message("รายการยืนยันไม่ถูกต้อง กรุณาพิมพ์คำสั่งสร้างสินค้าใหม่อีกครั้ง")]
    if not _can_edit_products(user):
        await _log("[postback] product draft forbidden", user, line_user_id, None, "prod_draft_forbidden")
        return [flex.text_message(LINE_PRODUCT_FORBIDDEN)]

    if act == "cp_no":
        status = await db.cancel_product_draft(log_id, line_user_id, user["id"])
        if status == "cancelled":
            return [flex.text_message("ยกเลิกการสร้างสินค้าแล้ว ❌ ไม่มีการเพิ่มสินค้า")]
        if status == "done":
            return [flex.text_message("รายการนี้สร้างสินค้าไปแล้ว ไม่สามารถยกเลิกจากการ์ดนี้ได้")]
        if status == "already_cancelled":
            return [flex.text_message("รายการนี้ถูกยกเลิกไปแล้ว")]
        return [flex.text_message("ไม่พบรายการสร้างสินค้านี้ หรือรายการนี้ไม่ใช่ของคุณ")]

    result = await db.confirm_product_draft(log_id, line_user_id, user["id"])
    status = result["status"]
    if status == "ok":
        product = result["product"]
        await _log("[postback] product draft confirmed", user, line_user_id, product["id"], "prod_created")
        return [flex.product_created_card(product)]
    if status == "done":
        return [flex.text_message("ℹ️ รายการนี้สร้างสินค้าไปแล้ว (กดยืนยันซ้ำ) ไม่มีการสร้างซ้ำครับ")]
    if status == "cancelled":
        return [flex.text_message("รายการนี้ถูกยกเลิกไปแล้ว กรุณาพิมพ์คำสั่งสร้างสินค้าใหม่อีกครั้ง")]
    if status == "expired":
        return [flex.text_message("⌛ รายการยืนยันนี้หมดอายุแล้ว (เกิน 15 นาที) กรุณาพิมพ์คำสั่งสร้างสินค้าใหม่อีกครั้ง")]
    if status == "duplicate_sku":
        return [flex.text_message(f"⚠️ รหัสสินค้า (SKU) \"{result.get('sku', '')}\" มีอยู่แล้ว จึงไม่ได้สร้างซ้ำ")]
    if status == "bad_draft":
        return [flex.text_message("ข้อมูลรายการสร้างสินค้าไม่ถูกต้อง กรุณาพิมพ์คำสั่งใหม่อีกครั้ง")]
    return [flex.text_message("ไม่พบรายการสร้างสินค้านี้ หรือรายการนี้ไม่ใช่ของคุณ")]


async def handle_bind_photo_request(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                    s: Settings) -> list[dict[str, Any]]:
    if not _can_edit_products(user):
        await _log(raw, user, line_user_id, None, "photo_bind_forbidden")
        return [flex.text_message(LINE_PRODUCT_FORBIDDEN)]
    if cmd.error:
        await _log(raw, user, line_user_id, None, "photo_bind_bad_format")
        return [flex.text_message("⚠️ " + cmd.error)]
    if not line_user_id:
        return [flex.text_message("ใช้คำสั่งนี้ได้เฉพาะในแชทส่วนตัวกับบอทครับ")]
    if not s.storage_upload_enabled:
        await _log(raw, user, line_user_id, None, "photo_storage_off")
        return [flex.text_message("⚠️ " + LINE_STORAGE_NOT_CONFIGURED)]
    if s.supabase_url_problem:
        return [flex.text_message("⚠️ " + s.supabase_url_problem)]
    product = await db.get_product_by_sku_any(cmd.sku)
    if not product:
        await _log(raw, user, line_user_id, None, "photo_bind_not_found")
        return [flex.text_message(f"ไม่พบรหัสสินค้า \"{cmd.sku}\" 🔍\nสร้างสินค้าใหม่ได้ด้วย:  สร้างสินค้า {cmd.sku} <ชื่อสินค้า>")]
    await db.start_pending_photo(user["id"], line_user_id, product["id"], product["sku"])
    inactive = "" if product.get("is_active", True) else "\n(สินค้านี้ถูกปิดใช้งานอยู่)"
    return [flex.text_message(
        f"📸 พร้อมรับรูปสำหรับ {product['sku']} ({product['name']}) แล้วครับ — "
        f"ส่งรูปมาได้เลยภายใน 10 นาที (ส่งได้หลายรูปต่อเนื่อง พิมพ์ เสร็จ หรือ ยกเลิก เพื่อจบ){inactive}"
    )]


async def handle_image(event: dict[str, Any], line_user_id: str | None, s: Settings,
                       line: Any) -> list[dict[str, Any]]:
    message = event.get("message") or {}
    user = await db.get_user_by_line_id(line_user_id) if line_user_id else None
    if user is None:
        return [flex.login_prompt_card(s.liff_url)]
    if not _can_edit_products(user):
        await _log("[image]", user, line_user_id, None, "photo_forbidden")
        return [flex.text_message(LINE_PRODUCT_FORBIDDEN)]
    pending = await db.get_pending_photo(line_user_id, user["id"])
    if not pending:
        await _log("[image]", user, line_user_id, None, "photo_no_target")
        return [flex.text_message(LINE_NO_PHOTO_TARGET)]
    product_id = int(pending["matched_product_id"])
    sku = str(pending["sku"])
    if not s.storage_upload_enabled:
        return [flex.text_message("⚠️ " + LINE_STORAGE_NOT_CONFIGURED)]
    if line is None:
        return [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่อีกครั้ง")]
    message_id = str(message.get("id") or "")
    try:
        data, _ctype = await line.get_message_content(message_id, max_bytes=s.max_upload_bytes)
    except LineContentTooLarge:
        await _log("[image]", user, line_user_id, product_id, "photo_too_large")
        return [flex.text_message(f"⚠️ รูปใหญ่เกิน {s.max_upload_mb} MB กรุณาส่งรูปที่เล็กลง (ระบบยังรอรูปสำหรับ {sku} อยู่)")]
    except LineApiError:
        await _log("[image]", user, line_user_id, product_id, "photo_download_failed")
        return [flex.text_message("⚠️ ดาวน์โหลดรูปจาก LINE ไม่สำเร็จ กรุณาส่งรูปใหม่อีกครั้ง")]
    if storage.detect_image_type(data) is None:
        await _log("[image]", user, line_user_id, product_id, "photo_bad_format")
        return [flex.text_message("⚠️ ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP (ระบบยังรอรูปสำหรับ " + sku + " อยู่)")]
    try:
        url = await storage.upload_product_image(s, sku, data)
    except storage.StorageError as exc:
        await _log("[image]", user, line_user_id, product_id, "photo_upload_failed")
        return [flex.text_message("⚠️ " + exc.message + f"\n(ระบบยังรอรูปสำหรับ {sku} อยู่ ส่งใหม่ได้เลย)")]
    try:
        added = await db.add_product_image(product_id, url, alt_text=f"LINE upload by {user['username']}", is_primary=False)
    except db.CatalogError as exc:
        await storage.delete_product_image_if_owned(s, url)
        return [flex.text_message("⚠️ บันทึกรูปไม่สำเร็จ: " + exc.message)]
    except Exception:
        await storage.delete_product_image_if_owned(s, url)
        raise
    product = added["product"] or {}
    image = next((i for i in product.get("images", []) if i["id"] == added["image_id"]), None)
    is_primary = bool(image and image.get("is_primary"))
    # keep the photo session alive for 10 more minutes after each successful upload
    await db.start_pending_photo(user["id"], line_user_id, product_id, sku)
    await _log("[image]", user, line_user_id, product_id, "photo_uploaded")
    return [flex.photo_uploaded_card({**product, "sku": product.get("sku", sku)}, url, is_primary)]


# ------------------------------------------------------------------ bot logic
async def handle_event(event: dict[str, Any], s: Settings, line: Any = None) -> list[dict[str, Any]]:
    etype = event.get("type")
    source = event.get("source") or {}
    line_user_id = source.get("userId")

    if etype == "follow":
        return [flex.login_prompt_card(s.liff_url, "ยินดีต้อนรับ! กรุณาเข้าสู่ระบบเพื่อเริ่มเช็กสต็อกสินค้า")]

    if etype == "message" and (event.get("message") or {}).get("type") == "text":
        return await handle_text(event, line_user_id, s)

    if etype == "message" and (event.get("message") or {}).get("type") == "image":
        return await handle_image(event, line_user_id, s, line)

    if etype == "postback":
        return await handle_postback(event, line_user_id, s)

    return []


async def _log(text: str, user: dict[str, Any] | None, line_user_id: str | None,
               product_id: int | None, response_type: str) -> None:
    await db.log_chat(text, user["id"] if user else None, line_user_id, product_id, response_type)


async def handle_text(event: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    text = str((event.get("message") or {}).get("text") or "")
    cmd = parse_message(text)
    user = await db.get_user_by_line_id(line_user_id) if line_user_id else None

    if cmd.kind == "login":
        if user:
            await _log(text, user, line_user_id, None, "login_already")
            return [flex.text_message(f"คุณเข้าสู่ระบบอยู่แล้วในชื่อ {user['full_name']} ({flex.ROLE_LABELS.get(user['role'], user['role'])})")]
        await _log(text, None, line_user_id, None, "login_prompt")
        return [flex.login_prompt_card(s.liff_url)]

    if user is None:
        await _log(text, None, line_user_id, None, "not_logged_in")
        return [flex.login_prompt_card(s.liff_url)]

    if cmd.kind == "help":
        await _log(text, user, line_user_id, None, "help")
        return [flex.help_message(user["role"])]

    if cmd.kind == "logout":
        await db.revoke_user_sessions(user["id"])
        await db.unlink_line_user(user["id"])
        await _log(text, user, line_user_id, None, "logout")
        return [flex.text_message("ออกจากระบบเรียบร้อยแล้ว ✅\nพิมพ์ \"ล็อกอิน\" เพื่อเข้าสู่ระบบอีกครั้ง")]

    if cmd.kind == "empty":
        return [flex.help_message(user["role"])]

    if cmd.kind == "create_product":
        return await handle_create_product_request(cmd, text, user, line_user_id, s)

    if cmd.kind == "bind_photo":
        return await handle_bind_photo_request(cmd, text, user, line_user_id, s)

    if cmd.kind == "photo_done":
        pending = await db.get_pending_photo(line_user_id, user["id"]) if line_user_id else None
        if pending:
            await db.clear_pending_photo(user["id"], line_user_id)
            await _log(text, user, line_user_id, pending["matched_product_id"], "photo_cleared_cmd")
            return [flex.text_message(f"✅ จบการเพิ่มรูปสำหรับ {pending['sku']} แล้วครับ")]
        await _log(text, user, line_user_id, None, "photo_done_none")
        return [flex.text_message("ไม่มีรายการค้างอยู่ครับ")]

    if cmd.kind in ("receive", "adjust"):
        return await handle_stock_request(cmd, text, user, line_user_id, s)

    if cmd.kind == "deduct":
        return await handle_deduct_request(cmd, text, user, line_user_id, s)

    return await handle_search(cmd.query, text, user, line_user_id)


async def handle_search(query: str, raw: str, user: dict[str, Any], line_user_id: str | None) -> list[dict[str, Any]]:
    product = await db.find_product_exact(query)
    matches: list[dict[str, Any]] = []
    if product is None:
        matches = await db.search_products(query, limit=6)
        if len(matches) == 1:
            product = matches[0]
        elif len(matches) > 1:
            # exact name match wins
            exact = [m for m in matches if str(m.get("name", "")).strip().lower() == query.strip().lower()]
            if len(exact) == 1:
                product = exact[0]

    if product is None and not matches:
        await _log(raw, user, line_user_id, None, "not_found")
        return [flex.text_message(f"ไม่พบสินค้า \"{query}\" 🔍\nลองพิมพ์รหัส SKU, บาร์โค้ด หรือชื่อสินค้าบางส่วน")]

    if product is None:
        await _log(raw, user, line_user_id, None, "suggestions")
        return [
            flex.text_message(f"พบสินค้าที่ใกล้เคียงกับ \"{query}\" {len(matches)} รายการ เลือกดูสต็อกได้เลย"),
            flex.suggestions_card(query, matches),
        ]

    stock = await db.get_stock_by_warehouse(product["id"])
    await _log(raw, user, line_user_id, product["id"], "stock")
    return [flex.product_stock_card(product, stock, user["role"])]


async def handle_deduct_request(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                s: Settings) -> list[dict[str, Any]]:
    if user["role"] not in DEDUCT_ROLES:
        await _log(raw, user, line_user_id, None, "deduct_forbidden")
        return [flex.text_message("บัญชีของคุณไม่มีสิทธิ์ตัดสต็อก (สำหรับผู้ดูแลระบบและพนักงานคลังเท่านั้น)")]
    if cmd.error:
        await _log(raw, user, line_user_id, None, "deduct_bad_format")
        return [flex.text_message("⚠️ " + cmd.error)]

    product = await db.find_product_exact(cmd.sku) or await db.get_product_by_sku(cmd.sku)
    if product is None:
        await _log(raw, user, line_user_id, None, "deduct_product_not_found")
        return [flex.text_message(f"ไม่พบรหัสสินค้า \"{cmd.sku}\"")]

    warehouse = await db.get_warehouse_by_code(cmd.warehouse_code)
    if warehouse is None:
        await _log(raw, user, line_user_id, product["id"], "deduct_wh_not_found")
        return [flex.text_message(f"ไม่พบคลัง {cmd.warehouse_code}")]

    if user["role"] != "admin":
        perms = await db.get_user_warehouse_permissions(user["id"])
        if not any(p["code"] == warehouse["code"] and p["can_deduct"] for p in perms):
            await _log(raw, user, line_user_id, product["id"], "deduct_no_wh_permission")
            return [flex.text_message(f"คุณไม่มีสิทธิ์ตัดสต็อกใน{warehouse['name']} ({warehouse['code']})")]

    stock = await db.get_stock_by_warehouse(product["id"])
    row = next((r for r in stock if r["code"] == warehouse["code"]), None)
    before = int(row["available_qty"]) if row else 0
    if before < cmd.qty:
        await _log(raw, user, line_user_id, product["id"], "deduct_insufficient")
        return [flex.deduct_receipt_card(False, f"สต็อกพร้อมขายไม่พอ (เหลือ {before})", product=product,
                                         warehouse=warehouse, available_after=before)]

    token = create_deduct_token(
        s.action_signing_secret,
        sku=product["sku"],
        warehouse_code=warehouse["code"],
        qty=cmd.qty,
        user_id=user["id"],
        idempotency_key=new_idempotency_key(),
        ref_no=cmd.ref_no,
        ttl_seconds=s.action_token_ttl_seconds,
    )
    await _log(raw, user, line_user_id, product["id"], "deduct_confirm_prompt")
    return [flex.deduct_confirm_card(product, warehouse, cmd.qty, before, token, cmd.ref_no)]


async def handle_postback(event: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    data = str((event.get("postback") or {}).get("data") or "")
    params = parse_qs(data, keep_blank_values=False)
    action = (params.get("a") or [""])[0]
    user = await db.get_user_by_line_id(line_user_id) if line_user_id else None

    if user is None:
        return [flex.login_prompt_card(s.liff_url)]

    pact = (params.get("act") or [""])[0]
    if pact in ("cp_ok", "cp_no"):
        return await handle_product_draft_postback(pact, params, user, line_user_id, s)

    if action == "cancel":
        await _log("[postback] cancel", user, line_user_id, None, "deduct_cancelled")
        return [flex.text_message("ยกเลิกการตัดสต็อกแล้ว ไม่มีการเปลี่ยนแปลงสต็อก")]

    if action == "xs":
        kind = (params.get("k") or [""])[0]
        label = "การรับเข้าสต็อก" if kind == "r" else ("การปรับยอด" if kind == "j" else "รายการ")
        await _log("[postback] stock cancel", user, line_user_id, None, "stock_cancelled")
        return [flex.text_message(f"ยกเลิก{label}แล้ว ไม่มีการเปลี่ยนแปลงสต็อก")]

    if action == "cs":
        return await handle_stock_postback((params.get("t") or [""])[0], user, line_user_id, s)

    if action != "confirm":
        return []

    token = (params.get("t") or [""])[0]
    try:
        act = verify_deduct_token(s.action_signing_secret, token)
    except ActionTokenExpired:
        await _log("[postback] confirm expired", user, line_user_id, None, "deduct_token_expired")
        return [flex.text_message("⌛ รายการยืนยันนี้หมดอายุแล้ว กรุณาพิมพ์คำสั่งตัดสต็อกใหม่อีกครั้ง")]
    except ActionTokenError:
        await _log("[postback] confirm invalid", user, line_user_id, None, "deduct_token_invalid")
        return [flex.text_message("รายการยืนยันไม่ถูกต้อง กรุณาพิมพ์คำสั่งตัดสต็อกใหม่อีกครั้ง")]

    # The token must belong to the LINE user who presses the button
    if act.user_id != user["id"]:
        await _log("[postback] confirm wrong user", user, line_user_id, None, "deduct_token_wrong_user")
        return [flex.text_message("รายการยืนยันนี้ไม่ใช่ของคุณ")]

    result = await db.deduct_stock(
        user_id=user["id"],
        sku=act.sku,
        warehouse_code=act.warehouse_code,
        qty=act.qty,
        ref_no=act.ref_no,
        note="ตัดผ่าน LINE OA",
        idempotency_key=act.idempotency_key,
    )
    product = await db.get_product_by_sku(act.sku)
    warehouse = await db.get_warehouse_by_code(act.warehouse_code)
    success = bool(result.get("success"))
    await _log(f"[postback] confirm {act.sku} {act.warehouse_code} {act.qty}", user, line_user_id,
               product["id"] if product else None, "deduct_success" if success else "deduct_failed")
    return [
        flex.deduct_receipt_card(
            success,
            str(result.get("message") or ""),
            product=product,
            warehouse=warehouse or {"code": act.warehouse_code},
            qty=act.qty,
            on_hand_after=result.get("on_hand_after"),
            available_after=result.get("available_after"),
        )
    ]


# ------------------------------------------------------------------ web admin request models
class AdminLoginRequest(BaseModel):
    username: str = Field(default="", max_length=64)
    password: str = Field(default="", max_length=256)


class AdminCreateUserRequest(BaseModel):
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=256)
    full_name: str = Field(default="", max_length=300)
    email: str | None = Field(default=None, max_length=300)
    role: str = Field(default="viewer", max_length=32)
    warehouse_codes: list[str] | None = Field(default=None)


class AdminUpdateUserRequest(BaseModel):
    full_name: str = Field(default="", max_length=300)
    email: str | None = Field(default=None, max_length=300)
    role: str = Field(default="viewer", max_length=32)
    warehouse_codes: list[str] | None = Field(default=None)


class AdminActiveRequest(BaseModel):
    is_active: bool


class AdminPasswordRequest(BaseModel):
    password: str = Field(default="", max_length=256)



# ------------------------------------------------------------------ LINE: receive (IN) / adjust (ADJUST)
RECEIVE_ROLES = ("admin", "warehouse")
STOCK_TOKEN_TOO_LONG_MSG = (
    "เลขที่เอกสาร/หมายเหตุ/รหัสสินค้ายาวเกินไปสำหรับปุ่มยืนยันใน LINE "
    "กรุณาใช้เลขที่เอกสารที่สั้นลง หรือทำรายการผ่านหน้าเว็บแอดมิน จัดการสต็อก"
)


async def _line_stock_permission(kind: str, user: dict[str, Any], warehouse: dict[str, Any]) -> str | None:
    if kind == "adjust":
        if user["role"] != "admin":
            return "การปรับยอดคงเหลือทำได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น"
        return None
    if user["role"] not in RECEIVE_ROLES:
        return "บัญชีของคุณไม่มีสิทธิ์รับเข้าสต็อก (สำหรับผู้ดูแลระบบและพนักงานคลังเท่านั้น)"
    if user["role"] != "admin":
        perms = await db.get_user_warehouse_permissions(user["id"])
        if not any(p["code"] == warehouse["code"] and p["can_receive"] for p in perms):
            return f"คุณไม่มีสิทธิ์รับเข้าสต็อกใน{warehouse['name']} ({warehouse['code']})"
    return None


async def handle_stock_request(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                               s: Settings) -> list[dict[str, Any]]:
    kind = cmd.kind  # receive | adjust
    if cmd.error:
        await _log(raw, user, line_user_id, None, f"{kind}_bad_format")
        return [flex.text_message("⚠️ " + cmd.error)]

    product = await db.find_product_exact(cmd.sku) or await db.get_product_by_sku(cmd.sku)
    if product is None:
        await _log(raw, user, line_user_id, None, f"{kind}_product_not_found")
        return [flex.text_message(f"ไม่พบรหัสสินค้า \"{cmd.sku}\"")]
    warehouse = await db.get_warehouse_by_code(cmd.warehouse_code)
    if warehouse is None:
        await _log(raw, user, line_user_id, product["id"], f"{kind}_wh_not_found")
        return [flex.text_message(f"ไม่พบคลัง {cmd.warehouse_code}")]

    denied = await _line_stock_permission(kind, user, warehouse)
    if denied:
        await _log(raw, user, line_user_id, product["id"], f"{kind}_forbidden")
        return [flex.text_message(denied)]

    ref_no, err = validate_ref_no(cmd.ref_no)
    if err or not ref_no:
        await _log(raw, user, line_user_id, product["id"], f"{kind}_bad_ref")
        return [flex.text_message("⚠️ " + (err or "กรุณาระบุเลขที่เอกสาร"))]

    stock = await db.get_stock_by_warehouse(product["id"])
    row = next((r for r in stock if r["code"] == warehouse["code"]), None)
    on_hand = int(row["on_hand_qty"]) if row else 0
    reserved = int(row["reserved_qty"]) if row else 0

    if kind == "adjust":
        if cmd.qty < reserved:
            await _log(raw, user, line_user_id, product["id"], "adjust_below_reserved")
            return [flex.adjust_result_card(
                False,
                f"ปรับยอดไม่ได้: ยอดใหม่ {cmd.qty} น้อยกว่ายอดที่ถูกจองไว้ {reserved} (คงเหลือปัจจุบัน {on_hand})",
                product=product, warehouse=warehouse, ref_no=ref_no, on_hand_before=None, on_hand_after=None,
                available_after=None, qty_change=None)]
        if cmd.qty == on_hand:
            await _log(raw, user, line_user_id, product["id"], "adjust_unchanged")
            return [flex.adjust_result_card(
                True, "ยอดคงเหลือตรงกับที่ระบุอยู่แล้ว ไม่มีการเปลี่ยนแปลง",
                product=product, warehouse=warehouse, ref_no=ref_no, on_hand_before=on_hand, on_hand_after=on_hand,
                available_after=on_hand - reserved, qty_change=0)]

    try:
        token = create_stock_token(
            s.action_signing_secret,
            action=kind,
            sku=product["sku"],
            warehouse_code=warehouse["code"],
            qty=cmd.qty,
            user_id=user["id"],
            idempotency_key=new_idempotency_key(),
            ref_no=ref_no,
            note=cmd.note,
            ttl_seconds=s.action_token_ttl_seconds,
        )
    except ActionTokenTooLong:
        await _log(raw, user, line_user_id, product["id"], f"{kind}_token_too_long")
        return [flex.text_message("⚠️ " + STOCK_TOKEN_TOO_LONG_MSG)]

    await _log(raw, user, line_user_id, product["id"], f"{kind}_confirm_prompt")
    if kind == "receive":
        return [flex.receive_confirm_card(product, warehouse, cmd.qty, on_hand, token, ref_no, cmd.note)]
    return [flex.adjust_confirm_card(product, warehouse, cmd.qty, on_hand, reserved, token, ref_no, cmd.note)]


async def handle_stock_postback(token: str, user: dict[str, Any], line_user_id: str | None,
                                s: Settings) -> list[dict[str, Any]]:
    try:
        act = verify_stock_token(s.action_signing_secret, token)
    except ActionTokenExpired:
        await _log("[postback] stock confirm expired", user, line_user_id, None, "stock_token_expired")
        return [flex.text_message("⌛ รายการยืนยันนี้หมดอายุแล้ว กรุณาพิมพ์คำสั่งใหม่อีกครั้ง")]
    except ActionTokenError:
        await _log("[postback] stock confirm invalid", user, line_user_id, None, "stock_token_invalid")
        return [flex.text_message("รายการยืนยันไม่ถูกต้อง กรุณาพิมพ์คำสั่งใหม่อีกครั้ง")]

    kind = act.action
    card = flex.receive_result_card if kind == "receive" else flex.adjust_result_card

    if act.user_id != user["id"]:
        await _log("[postback] stock confirm wrong user", user, line_user_id, None, f"{kind}_token_wrong_user")
        return [flex.text_message("รายการยืนยันนี้ไม่ใช่ของคุณ")]

    product = await db.get_product_by_sku(act.sku)
    warehouse = await db.get_warehouse_by_code(act.warehouse_code)
    if warehouse is None:
        return [flex.text_message(f"ไม่พบคลัง {act.warehouse_code}")]

    # Re-check permissions at confirmation time (role / warehouse rights may have changed)
    denied = await _line_stock_permission(kind, user, warehouse)
    if denied:
        await _log("[postback] stock confirm forbidden", user, line_user_id, None, f"{kind}_forbidden")
        return [flex.text_message(denied)]
    ref_no, err = validate_ref_no(act.ref_no)
    if err or not ref_no:
        return [flex.text_message("รายการยืนยันไม่ถูกต้อง (เลขที่เอกสารไม่ถูกต้อง)")]

    if kind == "receive":
        result = await db.receive_stock(user["id"], act.sku, act.warehouse_code, act.qty, ref_no,
                                        act.note or "รับเข้าผ่าน LINE OA", act.idempotency_key)
    else:
        result = await db.adjust_stock(user["id"], act.sku, act.warehouse_code, act.qty, ref_no,
                                       act.note, act.idempotency_key)
    success = bool(result.get("success"))
    await _log(f"[postback] {kind} confirm {act.sku} {act.warehouse_code} {act.qty} {ref_no}", user, line_user_id,
               product["id"] if product else None, f"{kind}_{'success' if success else 'failed'}")
    return [card(
        success,
        str(result.get("message") or ""),
        product=product,
        warehouse=warehouse,
        ref_no=ref_no,
        on_hand_before=result.get("on_hand_before"),
        on_hand_after=result.get("on_hand_after"),
        available_after=result.get("available_after"),
        qty_change=result.get("qty_change"),
        already_done=bool(result.get("already_done")),
    )]


class AdminReceiveRequest(BaseModel):
    sku: str = Field(default="", max_length=128)
    warehouse_code: str = Field(default="", max_length=64)
    qty: Any = None
    ref_no: str | None = Field(default=None, max_length=300)
    note: str | None = Field(default=None, max_length=2000)
    idempotency_key: str | None = Field(default=None, max_length=300)


class AdminAdjustRequest(BaseModel):
    sku: str = Field(default="", max_length=128)
    warehouse_code: str = Field(default="", max_length=64)
    new_on_hand: Any = None
    ref_no: str | None = Field(default=None, max_length=300)
    note: str | None = Field(default=None, max_length=2000)
    idempotency_key: str | None = Field(default=None, max_length=300)



class AdminCategoryRequest(BaseModel):
    name: str = Field(default="", max_length=300)


class AdminProductRequest(BaseModel):
    sku: str = Field(default="", max_length=128)
    name: str = Field(default="", max_length=500)
    barcode: str | None = Field(default=None, max_length=128)
    brand: str | None = Field(default=None, max_length=300)
    category_id: Any = None
    unit: str | None = Field(default=None, max_length=64)
    sale_price: Any = None
    min_stock_level: Any = 0
    search_keywords: str | None = Field(default=None, max_length=4000)
    is_active: bool = True


class AdminImageUrlRequest(BaseModel):
    image_url: str = Field(default="", max_length=4000)
    alt_text: str | None = Field(default=None, max_length=500)
    is_primary: bool = False


class AdminImageUploadRequest(BaseModel):
    filename: str | None = Field(default=None, max_length=300)
    data_base64: str = Field(default="")
    alt_text: str | None = Field(default=None, max_length=500)
    is_primary: bool = False


app = create_app()
