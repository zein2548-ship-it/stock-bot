"""FastAPI application: LINE webhook + LIFF login API + web admin user management."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import binascii
import json
import logging
import os
import re
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from app import warehouse_admin, stock_breakdown, ai_agent, attendance, branches, companies, db, esign, exports, flex, imports, kpi, ocr, permissions, promptpay, quotes, sales_suite, secretary, storage, quote_pdf, chat_archive, backup_system, pos, pos_render, wholesale, wholesale_pdf
from app.config import ConfigError, Settings, get_settings
from app.line_client import LineApiError, LineClient, LineContentTooLarge
from app.parser import THAI_DIGITS, Command, parse_message, validate_ref_no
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

DEDUCT_ROLES = ("admin", "warehouse", "sales")
SALES_NO_WAREHOUSE_MSG = "ยังไม่ได้กำหนดคลังให้บัญชีนี้ กรุณาให้ผู้ดูแลระบบกำหนดคลังที่หน้า /admin/users"


async def _sales_warehouse_scope(user: dict[str, Any]) -> tuple[set[int] | None, set[str] | None]:
    """Returns (allowed_ids, allowed_codes) for users with custom warehouse scope or built-in sales; (None, None) for all."""
    if not user or user.get("role") == "admin":
        return None, None
    await permissions.ensure_loaded()
    vis_codes = permissions.visible_warehouse_codes(user)
    if vis_codes is not None:
        if not vis_codes:
            return set(), set()
        all_whs = await db.list_warehouses(include_quarantine=True)
        matched = [w for w in all_whs if str(w["code"]).upper() in vis_codes]
        return {int(w["id"]) for w in matched}, {str(w["code"]).upper() for w in matched}
    if user.get("role") != "sales":
        return None, None
    whs = await db.list_user_assigned_warehouses(int(user["id"]))
    return {int(w["id"]) for w in whs}, {str(w["code"]).upper() for w in whs}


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
async def _require_branch(user: dict[str, Any], branch_code: Any, action: str = "view") -> str:
    await branches.ensure_loaded()
    code = branches.normalize_branch_code(branch_code)
    if not branches.can_branch(user, code, action):
        act_th = {"view": "ดู", "edit": "แก้ไข/เพิ่ม", "delete": "ลบ"}.get(action, action)
        raise _admin_error(403, f"บัญชีนี้ไม่มีสิทธิ์{act_th}ข้อมูลของสาขา {branches.branch_label(code)}")
    return code


async def _require_branch_move(user: dict[str, Any], old_code: Any, new_code: Any) -> str:
    await branches.ensure_loaded()
    oc = branches.normalize_branch_code(old_code)
    nc = branches.normalize_branch_code(new_code) if new_code else oc
    if not branches.can_move_branch(user, oc, nc):
        if oc != nc:
            raise _admin_error(403, "การย้ายรายการไปสาขาอื่นต้องมีสิทธิ์แก้ไขทั้งสาขาต้นทางและสาขาปลายทาง")
        raise _admin_error(403, f"บัญชีนี้ไม่มีสิทธิ์แก้ไขข้อมูลของสาขา {branches.branch_label(oc)}")
    return nc


async def _resolve_create_branch(user: dict[str, Any], requested: Any = None) -> str:
    await branches.ensure_loaded()
    if requested is not None and str(requested).strip():
        code = branches.normalize_branch_code(requested)
        if not branches.get_branch(code):
            raise _admin_error(400, f"ไม่พบสาขา {code}")
        if not branches.can_branch(user, code, "edit"):
            raise _admin_error(403, f"บัญชีนี้ไม่มีสิทธิ์สร้างหรือแก้ไขข้อมูลในสาขา {branches.branch_label(code)}")
        return code
    default_code = branches.default_branch_for_user(user, require_edit=True)
    if not default_code:
        raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์แก้ไข/เพิ่มข้อมูลในสาขาใดเลย กรุณาติดต่อผู้ดูแลระบบ")
    return default_code


async def _sign_pdf_response(token: str, request: Request) -> Response:
    doc = await esign.get_by_token(token)
    if not doc:
        raise HTTPException(status_code=404, detail="ไม่พบเอกสารเซ็นชื่อนี้ หรือลิงก์ไม่ถูกต้อง")
    s_pdf: Settings = request.app.state.settings
    payload = await esign.build_public_payload(
        doc, base_url=_web_base(s_pdf) or "",
        env_promptpay_id=s_pdf.promptpay_id, env_promptpay_name=s_pdf.promptpay_name,
    )
    if payload.get("quote"):
        data = await quote_pdf.render_quotation_pdf(payload["quote"], signatures={
            "customer": payload.get("customer_sig"),
            "internal": payload.get("internal_sig"),
        })
        name = str(payload.get("quote_no") or payload.get("doc_id") or "signed") + ".pdf"
    else:
        data = await quote_pdf.render_contract_pdf(payload)
        name = str(payload.get("doc_id") or "document") + ".pdf"
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="{name}"',
        "Cache-Control": "no-store",
        "X-Robots-Tag": "noindex, nofollow",
    })


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or get_settings()
        s.validate_required()
        logging.basicConfig(level=s.log_level)
        app.state.settings = s
        await db.open_pool(s.database_url, s.db_pool_min, s.db_pool_max)
        await esign.ensure_repaired()
        app.state.line = LineClient(s.line_channel_access_token)
        _LINE_CLIENT["settings"] = s
        _push_stop = asyncio.Event()
        _push_task: asyncio.Task[Any] | None = None

        async def _daily_push_loop() -> None:
            while not _push_stop.is_set():
                try:
                    await asyncio.wait_for(_push_stop.wait(), timeout=60.0)
                    break
                except asyncio.TimeoutError:
                    pass
                try:
                    base = _web_base(s) or ""
                    await sales_suite.run_daily_sales_push(app.state.line, trigger="background", base_url=base)
                    await secretary.run_due_reminders(app.state.line, trigger="background")
                except Exception:
                    log.debug("daily push background check skipped", exc_info=True)

        if os.environ.get("DISABLE_PUSH_SCHEDULER", "").strip().lower() not in ("1", "true", "yes") and "PYTEST_CURRENT_TEST" not in os.environ:
            _push_task = asyncio.create_task(_daily_push_loop())

        try:
            yield
        finally:
            _push_stop.set()
            if _push_task is not None:
                _push_task.cancel()
                try:
                    await _push_task
                except BaseException:
                    pass
            await storage.stop_image_maintenance()
            await app.state.line.aclose()
            await db.close_pool()

    app = FastAPI(title="LINE OA Stock Bot", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)

    _opp_push_state = {"last_check": 0.0}

    @app.middleware("http")
    async def learn_public_base(request: Request, call_next):
        if not _RUNTIME_WEB_BASE.get("verified"):
            _remember_request_base(request)
        now_ts = time.time()
        if (
            "PYTEST_CURRENT_TEST" not in os.environ
            and not request.url.path.startswith("/cron/")
            and now_ts - _opp_push_state["last_check"] >= 60.0
        ):
            _opp_push_state["last_check"] = now_ts
            try:
                _s = request.app.state.settings
                _lc = request.app.state.line
                _base = _web_base(_s) or ""
                asyncio.create_task(sales_suite.run_daily_sales_push(_lc, trigger="opportunistic", base_url=_base))
                asyncio.create_task(secretary.run_due_reminders(_lc, trigger="opportunistic"))
            except Exception:
                pass
        return await call_next(request)

    @app.middleware("http")
    async def uo37_permission_guard(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/") or path.startswith("/admin/"):
            await permissions.ensure_loaded()
            feat = _uo37_api_feature(request.method, path)
            if feat:
                token = request.cookies.get(ADMIN_COOKIE)
                user = None
                if token and len(token) <= 256:
                    try:
                        user = await db.get_web_session_user(hash_token(token))
                    except Exception:
                        user = None
                if user is not None and not any(permissions.can(user, f) for f in feat):
                    return JSONResponse({"detail": "⛔ บัญชีนี้ไม่มีสิทธิ์ใช้เมนูนี้ (ผู้ดูแลระบบปิดสิทธิ์ไว้)"},
                                        status_code=403, headers={"Cache-Control": "no-store"})
        return await call_next(request)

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

        await permissions.ensure_loaded()
        return JSONResponse(
            {
                "ok": True,
                "sessionToken": token,
                "expiresInHours": s.session_ttl_hours,
                "lineLinked": bool(line_user_id),
                "user": {"username": user["username"], "fullName": user["full_name"], "role": user["role"], "groupLabel": permissions.user_group_label(user)},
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
        _remember_request_base(request, verified=True)
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="invalid json")

        for event in payload.get("events", []) or []:
            try:
                if (isinstance(event, dict) and payload.get("destination")
                        and (event.get("source") or {}).get("type") in ("group", "room")):
                    event = {**event, "_bot_user_id": str(payload["destination"])}
                _LINE_CLIENT["client"] = request.app.state.line
                messages = await handle_event(event, s, request.app.state.line)
            except Exception:
                log.exception("error handling LINE event")
                messages = [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่อีกครั้ง")]
            reply_token = event.get("replyToken")
            if messages and reply_token:
                await request.app.state.line.reply_message(reply_token, messages)
        return {"ok": True}



    # ---------------------------------------------------------- UO-37: admin permission settings
    async def _uo37_admin(request: Request) -> dict[str, Any]:
        user = await _logistics_session_user(request)
        if not (user.get("role") == "admin" and user.get("is_active", True)):
            raise _admin_error(403, "ตั้งค่าสิทธิ์ได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น")
        return user

    @app.get("/api/admin/permissions/features")
    async def uo37_features(request: Request) -> JSONResponse:
        await _uo37_admin(request)
        return JSONResponse({"ok": True, "features": permissions.features_public(),
                             "roles": list(permissions.ROLES), "editableRoles": list(permissions.EDITABLE_ROLES),
                             "roleLabels": permissions.ROLE_LABELS}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/permissions/roles")
    async def uo37_roles_get(request: Request) -> JSONResponse:
        await _uo37_admin(request)
        await permissions.ensure_loaded(force=True)
        return JSONResponse({"ok": True, "matrix": permissions.role_matrix(),
                             "features": permissions.features_public()}, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/permissions/roles")
    async def uo37_roles_put(request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        try:
            body = await request.json()
        except Exception:
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง") from None
        if not isinstance(body, dict):
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง")
        changes = body.get("roles") or {}
        reset = body.get("reset") or []
        if isinstance(reset, str):
            reset = [reset]
        if not isinstance(changes, dict) or not isinstance(reset, list):
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง")
        try:
            await permissions.save_roles(changes, int(me["id"]), [str(r) for r in reset])
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, "matrix": permissions.role_matrix(), "message": "บันทึกสิทธิ์ตามกลุ่มแล้ว"},
                            headers={"Cache-Control": "no-store"})

    async def _uo37_user_payload(target: dict[str, Any]) -> dict[str, Any]:
        await permissions.ensure_loaded()
        items = []
        for f in permissions.FEATURES:
            e = permissions.explain(target, f["key"])
            items.append({"key": f["key"], "allowed": e["allowed"], "source": e["source"],
                          "setting": "inherit" if target.get("role") == "admin" else permissions.user_setting(int(target["id"]), f["key"])})
        all_whs = [{"id": w["id"], "code": w["code"], "name": w["name"]}
                   for w in await db.list_warehouses(include_quarantine=True)]
        wh_setting = {"mode": "inherit", "warehouses": {}} if target.get("role") == "admin" else permissions.user_wh_setting(int(target["id"]))
        eff_wh = permissions.effective_warehouses(target)
        await branches.ensure_loaded(force=True)
        return {"ok": True, "branchAccess": branches.user_branch_summary(dict(target), permissions.user_group_id(int(target["id"])) or target["role"]),
                "branchConfig": _uo53_branch_config(),
                "user": {"id": target["id"], "username": target["username"],
                                     "full_name": target.get("full_name"), "role": target["role"], "groupLabel": permissions.user_group_label(target),
                                     "is_active": bool(target.get("is_active", True))},
                "items": items, "features": permissions.features_public(),
                "group": permissions.user_group_id(int(target["id"])),
                "groupLabel": permissions.user_group_label(target),
                "roleLabel": permissions.role_label(target["role"]),
                "groups": [{"id": g["id"], "name": g["name"], "base": g["base"],
                            "warehouses": g.get("warehouses") or {}} for g in permissions.groups_public()],
                "warehouseSetting": wh_setting,
                "effectiveWarehouses": eff_wh,
                "allWarehouses": all_whs,
                "whActions": list(permissions.WH_ACTIONS),
                "whActionLabels": dict(permissions.WH_ACTION_LABELS)}

    @app.get("/api/admin/permissions/users/{user_id}")
    async def uo37_user_get(user_id: int, request: Request) -> JSONResponse:
        await _uo37_admin(request)
        await permissions.ensure_loaded(force=True)
        target = await db.get_admin_user(user_id)
        if not target:
            raise _admin_error(404, "ไม่พบผู้ใช้นี้")
        return JSONResponse(await _uo37_user_payload(target), headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/permissions/users/{user_id}")
    async def uo37_user_put(user_id: int, request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        target = await db.get_admin_user(user_id)
        if not target:
            raise _admin_error(404, "ไม่พบผู้ใช้นี้")
        if target["role"] == "admin":
            raise _admin_error(400, "ผู้ดูแลระบบ (admin) มีสิทธิ์เต็มเสมอ ไม่ต้องกำหนดสิทธิ์")
        try:
            body = await request.json()
        except Exception:
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง") from None
        if not isinstance(body, dict):
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง")
        changes = body.get("features") or {}
        if not isinstance(changes, dict):
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง")
        if "branchOverride" in body and not body.get("reset"):
            _uo53_validate_branch(body.get("branchOverride"))
        try:
            if body.get("reset"):
                await permissions.save_user(user_id, changes, int(me["id"]), True)
                await permissions.save_user_warehouses(user_id, "inherit", None, int(me["id"]))
                if body.get("resetBranches"):
                    await branches.save_user_branch_override(user_id, "inherit", None, int(me["id"]))
            else:
                if "features" in body or not ("warehouseOverride" in body or "branchOverride" in body):
                    await permissions.save_user(user_id, changes, int(me["id"]), False)
                if "branchOverride" in body:
                    bo = body["branchOverride"]
                    await branches.save_user_branch_override(user_id, bo["mode"], bo.get("branches") or {}, int(me["id"]))
                if "warehouseOverride" in body:
                    wo = body.get("warehouseOverride")
                    if not isinstance(wo, dict):
                        raise ValueError("ข้อมูลสิทธิ์คลังไม่ถูกต้อง")
                    await permissions.save_user_warehouses(
                        user_id, str(wo.get("mode") or "inherit"), wo.get("warehouses"), int(me["id"]))
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        target = await db.get_admin_user(user_id)
        out = await _uo37_user_payload(target)
        out["message"] = "บันทึกสิทธิ์ของผู้ใช้แล้ว"
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    # ---------------------------------------------------------- UO-38: custom permission groups / positions
    async def _uo38_groups_payload() -> dict[str, Any]:
        await permissions.ensure_loaded(force=True)
        users = await db.list_users_with_warehouses()
        members = permissions.members_by_group()
        groups = permissions.groups_public()
        for g in groups:
            ids = set(members.get(g["id"], []))
            g["members"] = [{"id": u["id"], "username": u["username"], "full_name": u.get("full_name"),
                             "role": u["role"], "groupLabel": permissions.user_group_display(u)} for u in users if int(u["id"]) in ids]
            g["memberCount"] = len(g["members"])
        builtin = []
        for role in permissions.ROLES:
            cnt = 0
            for u in users:
                if u["role"] != role:
                    continue
                if role != "admin" and permissions.user_group_id(int(u["id"])):
                    continue
                cnt += 1
            builtin.append({"id": role, "name": permissions.role_label(role),
                            "defaultName": permissions.ROLE_LABELS[role], "memberCount": cnt,
                            "renameable": role in permissions.EDITABLE_ROLES})
        all_whs = [{"id": w["id"], "code": w["code"], "name": w["name"]}
                   for w in await db.list_warehouses(include_quarantine=True)]
        await branches.ensure_loaded(force=True)
        return {"ok": True, "branchConfig": _uo53_branch_config(), "groups": groups, "builtin": builtin, "features": permissions.features_public(),
                "roleLabels": permissions.role_labels(), "matrix": permissions.role_matrix(),
                "baseRoles": list(permissions.EDITABLE_ROLES),
                "warehouses": all_whs,
                "whActions": list(permissions.WH_ACTIONS),
                "whActionLabels": dict(permissions.WH_ACTION_LABELS)}

    async def _uo38_body(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง") from None
        if not isinstance(body, dict):
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง")
        return body

    # ---------------------------------------------------------- UO-49: Company Branches & Branch Access Control
    async def _require_branch(user: dict[str, Any], branch_code: Any, action: str = "view") -> str:
        await branches.ensure_loaded()
        code = branches.normalize_branch_code(branch_code)
        if not branches.can_branch(user, code, action):
            act_th = {"view": "ดู", "edit": "แก้ไข/เพิ่ม", "delete": "ลบ"}.get(action, action)
            raise _admin_error(403, f"บัญชีนี้ไม่มีสิทธิ์{act_th}ข้อมูลของสาขา {branches.branch_label(code)}")
        return code

    async def _require_branch_move(user: dict[str, Any], old_code: Any, new_code: Any) -> str:
        await branches.ensure_loaded()
        oc = branches.normalize_branch_code(old_code)
        nc = branches.normalize_branch_code(new_code) if new_code else oc
        if not branches.can_move_branch(user, oc, nc):
            if oc != nc:
                raise _admin_error(403, "การย้ายรายการไปสาขาอื่นต้องมีสิทธิ์แก้ไขทั้งสาขาต้นทางและสาขาปลายทาง")
            raise _admin_error(403, f"บัญชีนี้ไม่มีสิทธิ์แก้ไขข้อมูลของสาขา {branches.branch_label(oc)}")
        return nc

    async def _resolve_create_branch(user: dict[str, Any], requested: Any = None) -> str:
        await branches.ensure_loaded()
        if requested is not None and str(requested).strip():
            code = branches.normalize_branch_code(requested)
            if not branches.get_branch(code):
                raise _admin_error(400, f"ไม่พบสาขา {code}")
            if not branches.can_branch(user, code, "edit"):
                raise _admin_error(403, f"บัญชีนี้ไม่มีสิทธิ์สร้างหรือแก้ไขข้อมูลในสาขา {branches.branch_label(code)}")
            return code
        default_code = branches.default_branch_for_user(user, require_edit=True)
        if not default_code:
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์แก้ไข/เพิ่มข้อมูลในสาขาใดเลย กรุณาติดต่อผู้ดูแลระบบ")
        return default_code

    @app.get("/admin/ai", response_class=HTMLResponse)
    async def admin_ai_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-ai.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    async def _ai_admin_payload() -> dict[str, Any]:
        await permissions.ensure_loaded(force=True)
        cfg = await ai_agent.get_ai_config(get_settings(), force=True)
        usage = await ai_agent.get_usage_report(days=14)
        users = await db.list_users_with_warehouses()
        eligible = []
        for u in users:
            if not u.get("is_active", True):
                continue
            if permissions.can(dict(u), "ai.assistant"):
                eligible.append({
                    "id": int(u["id"]),
                    "username": u["username"],
                    "full_name": u.get("full_name") or u["username"],
                    "role": u["role"], "groupLabel": permissions.user_group_display(u),
                    "aiEnabled": await ai_agent.is_user_ai_enabled(int(u["id"])),
                })
        return {"ok": True, **cfg, "usage": usage, "eligibleUsers": eligible}

    @app.get("/api/admin/ai/settings")
    async def admin_ai_settings_get(request: Request) -> JSONResponse:
        await _uo37_admin(request)
        return JSONResponse(await _ai_admin_payload(), headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/ai/settings")
    async def admin_ai_settings_put(request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        body = await _uo38_body(request)
        await ai_agent.save_ai_config(
            enabled=bool(body.get("enabled", True)),
            model=str(body.get("model") or "").strip() or None,
            daily_limit=body.get("daily_limit"),
            actor_id=int(me["id"]),
            settings=get_settings(),
        )
        return JSONResponse(await _ai_admin_payload(), headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/ai/test")
    async def admin_ai_test(request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        body = await _uo38_body(request)
        question = str(body.get("question") or "").strip()
        if not question:
            raise _admin_error(400, "กรุณาพิมพ์คำถามที่ต้องการทดสอบ")
        res = await ai_agent.ask(
            question,
            user=me,
            settings=get_settings(),
            source="admin_test",
            check_user_pref=False,
        )
        return JSONResponse({
            "ok": res.ok,
            "answer": res.answer,
            "toolsUsed": res.tools_used,
            "rounds": res.rounds,
            "totalTokens": res.total_tokens,
            "latencyMs": res.latency_ms,
            "model": res.model,
            "status": res.status,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/admin/branches", response_class=HTMLResponse)
    async def admin_branches_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-branches.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/admin/branches")
    async def admin_branches_list(request: Request, include_inactive: bool = False) -> JSONResponse:
        user = await _logistics_session_user(request)
        await branches.ensure_loaded()
        is_admin = user.get("role") == "admin"
        all_items = branches.list_branches(include_inactive=bool(include_inactive and is_admin)) if is_admin else branches.user_visible_branches(user)
        vis = branches.user_visible_branches(user)
        ed = branches.user_editable_branches(user)
        wh_rows = await db.fetch_all("SELECT code, name FROM warehouses WHERE is_active ORDER BY id")
        return JSONResponse({
            "ok": True,
            "isAdmin": is_admin,
            "branches": all_items,
            "visibleBranches": vis,
            "editableBranches": ed,
            "defaultBranch": branches.default_branch_for_user(user, require_edit=True),
            "activeBranch": branches.get_active_line_branch(user),
            "warehouses": [{"code": w["code"], "name": w["name"]} for w in wh_rows],
            "actions": list(branches.BRANCH_ACTIONS),
            "actionLabels": dict(branches.BRANCH_ACTION_LABELS),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/branches")
    async def admin_branches_create(request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        body = await _uo38_body(request)
        try:
            br = await branches.create_branch(body, int(me["id"]))
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, "branch": br, "branches": branches.list_branches(include_inactive=True)},
                            status_code=201, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/branches/{code}")
    async def admin_branches_update(code: str, request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        body = await _uo38_body(request)
        try:
            br = await branches.update_branch(code, body, int(me["id"]))
        except LookupError as exc:
            raise _admin_error(404, str(exc)) from None
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, "branch": br, "branches": branches.list_branches(include_inactive=True)},
                            headers={"Cache-Control": "no-store"})

    @app.delete("/api/admin/branches/{code}")
    async def admin_branches_delete(code: str, request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        try:
            removed = await branches.delete_branch(code, int(me["id"]))
        except LookupError as exc:
            raise _admin_error(404, str(exc)) from None
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, "deleted": removed, "branches": branches.list_branches(include_inactive=True)},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/branches/permissions")
    async def admin_branches_permissions_get(request: Request) -> JSONResponse:
        await _uo37_admin(request)
        await branches.ensure_loaded(force=True)
        groups = [
            {"key": r, "name": permissions.role_label(r), "builtin": True}
            for r in permissions.EDITABLE_ROLES
        ] + [
            {"key": g["id"], "name": g["name"], "builtin": False}
            for g in permissions.groups_public()
        ]
        return JSONResponse({
            "ok": True,
            "branches": branches.list_branches(),
            "groups": groups,
            "groupPermissions": branches.all_group_branch_configs(),
            "actions": list(branches.BRANCH_ACTIONS),
            "actionLabels": dict(branches.BRANCH_ACTION_LABELS),
        }, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/branches/groups/{group_key}")
    async def admin_branches_group_put(group_key: str, request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        body = await _uo38_body(request)
        try:
            cfg = await branches.save_group_branch_config(group_key, body.get("branches") or {}, int(me["id"]))
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, "group": group_key, "branches": cfg}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/branches/users/{user_id}")
    async def admin_branches_user_get(user_id: int, request: Request) -> JSONResponse:
        await _uo37_admin(request)
        target = await db.get_admin_user(user_id)
        if not target:
            raise _admin_error(404, "ไม่พบผู้ใช้นี้")
        await branches.ensure_loaded(force=True)
        return JSONResponse({
            "ok": True,
            "userId": user_id,
            "role": target["role"],
            "branches": branches.list_branches(),
            "override": branches.user_branch_override(user_id),
            "effective": branches.effective_branch_matrix(target),
            "actions": list(branches.BRANCH_ACTIONS),
            "actionLabels": dict(branches.BRANCH_ACTION_LABELS),
        }, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/branches/users/{user_id}")
    async def admin_branches_user_put(user_id: int, request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        target = await db.get_admin_user(user_id)
        if not target:
            raise _admin_error(404, "ไม่พบผู้ใช้นี้")
        if target["role"] == "admin":
            raise _admin_error(400, "ผู้ดูแลระบบ (admin) มีสิทธิ์ทุกสาขาเสมอ")
        body = await _uo38_body(request)
        mode = "custom" if body.get("mode") == "custom" else "inherit"
        ov = await branches.save_user_branch_override(user_id, mode, body.get("branches") or {}, int(me["id"]))
        return JSONResponse({
            "ok": True,
            "userId": user_id,
            "override": ov,
            "effective": branches.effective_branch_matrix(target),
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/permissions/groups")
    async def uo38_groups_get(request: Request) -> JSONResponse:
        await _uo37_admin(request)
        return JSONResponse(await _uo38_groups_payload(), headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/permissions/groups")
    async def uo38_groups_create(request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        body = await _uo38_body(request)
        try:
            gid = await permissions.create_group(body.get("name"), body.get("base"), int(me["id"]),
                                                 body.get("copyFrom") or None,
                                                 body.get("warehouses") if "warehouses" in body else None)
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        out = await _uo38_groups_payload()
        out.update({"id": gid, "message": "สร้างกลุ่มแล้ว"})
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/permissions/groups/{gid}")
    async def uo38_groups_update(gid: str, request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        body = await _uo38_body(request)
        feats = body.get("features") or {}
        if not isinstance(feats, dict):
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง")
        try:
            if gid in permissions.EDITABLE_ROLES:
                if "name" not in body:
                    raise ValueError("ไม่มีชื่อกลุ่ม")
                await permissions.rename_builtin(gid, body.get("name"), int(me["id"]))
            elif gid == "admin":
                raise ValueError("กลุ่มผู้ดูแลระบบเปลี่ยนชื่อหรือแก้ไขไม่ได้")
            else:
                await permissions.update_group(gid, int(me["id"]), body.get("name") if "name" in body else None,
                                               feats, bool(body.get("resetToBase")),
                                               body.get("warehouses") if "warehouses" in body else None)
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        out = await _uo38_groups_payload()
        out["message"] = "บันทึกกลุ่มแล้ว"
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    @app.delete("/api/admin/permissions/groups/{gid}")
    async def uo38_groups_delete(gid: str, request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        if gid in permissions.ROLES:
            raise _admin_error(400, "กลุ่มพื้นฐานลบไม่ได้ (เปลี่ยนชื่อได้เฉพาะ ฝ่ายขาย / พนักงานคลัง / ผู้ดูข้อมูล)")
        try:
            moved = await permissions.delete_group(gid, int(me["id"]))
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        out = await _uo38_groups_payload()
        out["moved"] = len(moved)
        out["message"] = ("ลบกลุ่มแล้ว" + (f" · ย้ายสมาชิก {len(moved)} คนกลับไปใช้สิทธิ์ตามตำแหน่งเดิม" if moved else ""))
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/permissions/users/{user_id}/group")
    async def uo38_user_group_put(user_id: int, request: Request) -> JSONResponse:
        me = await _uo37_admin(request)
        _check_admin_csrf(request)
        target = await db.get_admin_user(user_id)
        if not target:
            raise _admin_error(404, "ไม่พบผู้ใช้นี้")
        if target["role"] == "admin":
            raise _admin_error(400, "ผู้ดูแลระบบ (admin) มีสิทธิ์เต็มเสมอ ไม่ต้องกำหนดกลุ่ม")
        body = await _uo38_body(request)
        gid = body.get("group")
        if gid is not None and not isinstance(gid, str):
            raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง")
        builtin = body.get("role")
        if builtin is not None and (not isinstance(builtin, str) or builtin not in permissions.EDITABLE_ROLES):
            raise _admin_error(400, "ตำแหน่งไม่ถูกต้อง (เลือกได้เฉพาะกลุ่มที่ไม่ใช่ผู้ดูแลระบบ)")
        await permissions.ensure_loaded(force=True)
        try:
            if gid:
                resolved = permissions.resolve_group_ref(gid)
                if resolved is None:
                    raise ValueError("ไม่พบกลุ่มนี้ (อาจถูกลบไปแล้ว) กรุณาเลือกกลุ่มใหม่")
                await permissions.set_user_group_with_base(user_id, resolved, int(me["id"]))
            elif builtin is not None:
                await permissions.set_user_group_with_base(user_id, None, int(me["id"]), builtin)
            else:
                await permissions.assign_user_group(user_id, None, int(me["id"]))
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        target = await db.get_admin_user(user_id)
        out = await _uo37_user_payload(target)
        out["message"] = "บันทึกกลุ่มของผู้ใช้แล้ว"
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    # ---------------------------------------------------------- web admin: user management
    async def require_feature(request: Request, feature: str) -> dict[str, Any]:
        """UO-37: signed-in user allowed the feature by the admin-editable permission matrix."""
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if not any(permissions.can(user, f) for f in feature.split("|")):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ใช้เมนูนี้ (ผู้ดูแลระบบปิดสิทธิ์ไว้)")
        return user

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
        perms = await db.get_product_permissions(int(user["id"]), user["role"])
        if not (perms["can_edit_products"] or perms["can_delete_products"]):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์จัดการสินค้า")
        user = dict(user, **perms)
        return user


    async def require_product_edit(request: Request) -> dict[str, Any]:
        user = await require_product_editor(request)
        if not user.get("can_edit_products"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์แก้ไขสินค้า/รูป (ติดต่อผู้ดูแลระบบ)")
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
        _login_perms = await db.get_product_permissions(int(user["id"]), user["role"])
        _login_logi = await db.can_manage_logistics(user)
        # UO-20: an explicitly granted OCR permission also allows web login (role defaults alone do not,
        # so existing login rules for users without product/logistics permission are unchanged).
        _ocr_perm = await db.get_ocr_permission(int(user["id"]), user["role"])
        _login_ocr = bool(_ocr_perm["can_manage_ocr"] and _ocr_perm["ocr_overridden"])
        await permissions.ensure_loaded()
        _login_extra = any(permissions.can(user, f) for f in (
            "stock.web", "ar.view", "ar.manage", "quote.use", "products.import", "products.categories",
            "po.manage", "trips.view_all", "promo.manage", "admin.sales_push"))
        if not (_login_perms["can_edit_products"] or _login_perms["can_delete_products"] or _login_logi
                or _login_ocr or _login_extra):
            if user["role"] == "viewer" and not permissions.user_group_id(int(user["id"])):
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
                                  "full_name": user["full_name"], "role": user["role"], "groupLabel": permissions.user_group_label(user)}},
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
        try:
            user = await require_product_editor(request)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            user, _adm = await _logistics_me(request)
            if not user.get("canManageLogistics") and not await db.can_manage_ocr(user):
                raise
            user = dict(user, **(await db.get_product_permissions(int(user["id"]), user["role"])))
        is_admin = user["role"] == "admin"
        _can_logi = await db.can_manage_logistics(user)
        await permissions.ensure_loaded()
        return JSONResponse(
            {"ok": True, "user": {"id": user["id"], "username": user["username"],
                                  "full_name": user["full_name"], "role": user["role"], "groupLabel": permissions.user_group_label(user)},
             "canManageUsers": is_admin, "canManageStock": permissions.can(user, "stock.web"),
             "permissions": {f["key"]: permissions.can(user, f["key"]) for f in permissions.FEATURES},
             "canManageProducts": bool(user.get("can_edit_products")),
             "canEditProducts": bool(user.get("can_edit_products")),
             "canDeleteProducts": bool(user.get("can_delete_products")),
             "canManageLogistics": bool(_can_logi),
             "canManageOcr": bool(await db.can_manage_ocr(user)),
             "canViewCost": bool(await db.can_view_cost(user)),
             "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]), "groupLabel": permissions.user_group_label(user),
             "storageUploadEnabled": request.app.state.settings.storage_upload_enabled},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/static/admin-nav.js")
    async def admin_nav_js() -> Response:
        js = (STATIC_DIR / "admin-nav.js").read_text(encoding="utf-8")
        return Response(content=js, media_type="application/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @app.get("/api/me/permissions")
    async def me_permissions(request: Request) -> JSONResponse:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        feat_map = {f["key"]: permissions.can(user, f["key"]) for f in permissions.FEATURES}

        def _any(*keys: str) -> bool:
            return True if not keys else any(feat_map.get(k, False) for k in keys)

        nav_group_meta = [
            ("sales", "💰 ขาย"),
            ("stock", "📦 สต็อก"),
            ("purchase", "🛒 ซื้อ/ค่าใช้จ่าย"),
            ("accounting", "📊 บัญชี/การเงิน"),
            ("ai", "🤖 เลขา AI"),
            ("settings", "⚙️ ตั้งค่า/สำรอง"),
        ]
        nav_group_label = dict(nav_group_meta)
        nav_defs = [
            # 1. ขาย (หน้าร้าน / ขายส่ง / ใบเสนอราคา)
            ("sales", "/pos", "🧾 ขายหน้าร้าน POS", "ขายเงินสด ออกใบกำกับภาษีอย่างย่อ และตัดสต็อกทันที", ("pos.sell",)),
            ("sales", "/admin/pos", "📋 รายการใบเสร็จ POS", "ค้นหาใบเสร็จ พิมพ์ซ้ำ ยกเลิก สรุปปิดยอด และออกใบกำกับเต็มรูป", ("pos.sell", "pos.void", "pos.settings")),
            ("sales", "/admin/pos-settings", "🎨 ออกแบบใบเสร็จ POS", "ตั้งค่าขนาดกระดาษ 80/58mm, ภ.พ.06, QR และคูปองท้ายใบเสร็จ", ("pos.settings",)),
            ("sales", "/admin/wholesale", "🏭 ขายส่งและลูกหนี้การค้า", "ลูกค้าขายส่ง ราคาส่ง SO → ใบส่งของ → ใบแจ้งหนี้ → วางบิล → ใบเสร็จ → ลดหนี้/เพิ่มหนี้", ("wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")),
            ("sales", "/admin/quote", "📄 ใบเสนอราคา", "สร้าง แก้ไข และพิมพ์ใบเสนอราคา", ("quote.use",)),
            ("sales", "/admin/ar", "💰 ลูกค้าโครงการและลูกหนี้", "จัดการลูกค้าโครงการ ใบแจ้งหนี้ และยอดค้างชำระ", ("ar.view", "ar.manage")),
            ("sales", "/admin/promotions", "🔥 สินค้าโปรโมชั่น", "ดูและจัดการสินค้าโปรโมชั่นและแจ้งเตือนผ่าน LINE", ("promo.view", "promo.manage")),
            ("sales", "/admin/sales-report", "📈 ยอดขายแยกหมวด", "รายงานยอดขายแยกหมวดของฝ่ายขายและเถ้าแก่น้อย รายวัน สัปดาห์ เดือน ปี หรือกำหนดเอง", ("sales.daily_report", "kpi.view_all")),
            ("sales", "/admin/sales-push", "🔔 แจ้งเตือนกระตุ้นยอดขาย", "ตั้งค่าส่งข้อความกระตุ้นยอดขายอัตโนมัติ 09:24 น.", ("admin.sales_push",)),
            ("sales", "/admin/trips", "🗓️ แผนเดินทางเซลล์", "ปฏิทินวางแผนเข้าพบลูกค้าและเทียบผลเช็คอิน GPS", ("trips.own", "trips.view_all")),
            # 2. สต็อก
            ("stock", "/admin/products", "🏷️ จัดการสินค้าและรูป", "เพิ่ม แก้ไขสินค้า หมวดหมู่ และจัดการรูปภาพ", ("products.edit", "products.delete", "products.import", "products.categories", "reports.category")),
            ("stock", "/admin/stock", "📦 สต็อกและประวัติเข้า-ออก", "ดูยอดสต็อก รับเข้า โอนย้าย และประวัติเข้า-ออก", ("stock.web",)),
            ("stock", "/admin/logistics", "🚚 แพ็กและจัดส่งสินค้า", "ติดตามสถานะแพ็กของและจัดส่งให้ลูกค้า", ("logistics.view", "logistics.manage")),
            ("stock", "/admin/rma", "↩️ รับคืนและของชำรุด", "จัดการเคสรับคืนสินค้าและคลังพักของชำรุด", ("rma.view", "rma.create", "rma.manage")),
            ("stock", "/admin/stocktake", "🧮 นับสต็อกตรวจยอด", "เปิดรอบตรวจนับสต็อกและตรวจผลต่าง", ("stocktake.view", "stocktake.count", "stocktake.approve")),
            ("stock", "/admin/warehouses", "🏬 จัดการคลังสินค้า", "เพิ่มหรือแก้ไขข้อมูลคลังสินค้า", ("admin.warehouses",)),
            ("stock", "/liff/scan", "📷 สแกนบาร์โค้ดสินค้า", "เปิดกล้องสแกนบาร์โค้ดเพื่อเช็กสต็อก", ("stock.view",)),
            # 3. ซื้อ/ค่าใช้จ่าย
            ("purchase", "/admin/po", "🛒 ใบสั่งซื้อและรับของเข้า", "ดูใบสั่งซื้อซัพพลายเออร์และรับของเข้าคลัง", ("po.view", "po.receive", "po.manage")),
            ("purchase", "/admin/expenses", "💳 เบิกค่าใช้จ่ายส่วนตัว", "ดูและจัดการรายการเบิกค่าใช้จ่าย", ("expenses.use", "expenses.approve")),
            # 4. บัญชี/การเงิน
            ("accounting", "/admin/ocr", "🧾 สแกนเอกสารและบัญชี", "สแกนใบเสร็จ สลิป PO และดูสรุปบัญชี", ("ocr.manage",)),
            ("accounting", "/admin/kpi", "📊 รายงาน KPI", "แดชบอร์ด KPI การจัดส่ง ลงเวลา แผนเดินทาง ยอดขาย และสต็อก", ("kpi.own", "kpi.view_all")),
            # 5. เลขา AI
            ("ai", "/admin/secretary", "🤵 เลขาส่วนตัว AI", "เซ็นเอกสาร 2 ฝ่าย, ตั้งเตือน, ความจำ AI และกลุ่มงาน LINE", ("ai.secretary", "admin.users")),
            ("ai", "/admin/ai", "🤖 ผู้ช่วย AI", "ตั้งค่า ทดสอบ และดูสถิติผู้ช่วย AI ภาษาธรรมชาติ", ("admin.users", "admin.permissions")),
            ("ai", "/admin/chat-archive", "🗂️ คลังแชท", "ค้นหาข้อความ รูปภาพ และไฟล์จากกลุ่มงาน LINE", ("chat.archive.view",)),
            # 6. ตั้งค่า/สำรองข้อมูล
            ("settings", "/admin/companies", "🏛️ หัวบิลบริษัท (หลายบริษัท)", "จัดการชื่อบริษัท เลขผู้เสียภาษี โลโก้ และเลขรันเอกสารแยกตามบริษัท", ("companies.manage", "admin.users")),
            ("settings", "/admin/branches", "🏢 สาขาบริษัท", "จัดการสาขาของบริษัทและสิทธิ์การเข้าถึงแต่ละสาขา", ("admin.users", "admin.permissions")),
            ("settings", "/admin/users", "👥 ผู้ใช้และสิทธิ์ใช้งาน", "จัดการบัญชีผู้ใช้ กลุ่ม และสิทธิ์การเข้าถึง", ("admin.users", "admin.permissions")),
            ("settings", "/admin/user-menus", "🎛️ ตารางสิทธิ์เมนูรายคน", "ดูและเปิด/ปิดสิทธิ์เมนูรายบุคคล พร้อมตัวอย่างเมนูและประวัติแก้ไข", ("admin.permissions", "admin.users")),
            ("settings", "/admin/attendance", "🕘 รายงานลงเวลาพนักงาน", "ดูสรุปเวลาเข้า-ออกงานและเช็คอิน GPS", ("attendance.view_all",)),
            ("settings", "/admin/backup", "💾 สำรองข้อมูล", "สำรองฐานข้อมูล Excel และซอร์สโค้ดโปรแกรม", ("admin.audit", "admin.users")),
            ("settings", "/admin/audit", "📜 ประวัติการใช้งานระบบ", "ตรวจสอบบันทึกการใช้งานและสำรองข้อมูล", ("admin.audit",)),
            ("settings", "/admin/guide", "📖 คู่มือวิธีใช้งาน", "ดูคำอธิบายการใช้งานระบบ", ()),
        ]
        nav = [
            {"href": href, "label": label, "desc": desc, "group": grp, "groupLabel": nav_group_label.get(grp, grp)}
            for grp, href, label, desc, req in nav_defs
            if _any(*req)
        ]
        nav_groups = [
            {
                "key": gkey,
                "label": glabel,
                "items": [it for it in nav if it["group"] == gkey],
            }
            for gkey, glabel in nav_group_meta
            if any(it["group"] == gkey for it in nav)
        ]
        vis_wh = permissions.visible_warehouse_codes(user)
        eff_wh = permissions.effective_warehouses(user)
        return JSONResponse(
            {
                "ok": True,
                "user": {
                    "id": user["id"],
                    "username": user["username"],
                    "full_name": user["full_name"],
                    "role": user["role"],
                    "groupLabel": permissions.user_group_label(user),
                },
                "permissions": feat_map,
                "warehouses": {
                    "custom": permissions.has_custom_warehouse_scope(user),
                    "visible": sorted(vis_wh) if vis_wh is not None else None,
                    "effective": eff_wh,
                },
                "nav": nav,
                "nav_groups": nav_groups,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _inactive_history_warehouses(user: dict[str, Any]) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            "SELECT id, code, name FROM warehouses WHERE NOT is_active ORDER BY code")
        if not rows or user.get("role") == "admin":
            return rows
        await permissions.ensure_loaded()
        vis = permissions.visible_warehouse_codes(user)
        if vis is not None:
            return [w for w in rows if str(w["code"]).upper() in vis]
        if user.get("role") != "sales":
            return rows
        assigned = await db.fetch_all(
            "SELECT warehouse_id FROM user_warehouses WHERE user_id=%s", (int(user["id"]),))
        ids = {int(w["warehouse_id"]) for w in assigned}
        return [w for w in rows if int(w["id"]) in ids]

    @app.get("/api/admin/warehouses")
    async def admin_warehouses(request: Request, include_quarantine: bool = False,
                               history: bool = False) -> JSONResponse:
        me = await require_feature(request, "stock.web|admin.users")
        wh_ids, wh_codes = await _sales_warehouse_scope(me)
        want_q = bool(include_quarantine) or (wh_codes is not None and "WH-RTN" in wh_codes)
        rows = await (db.list_warehouses(include_quarantine=True) if want_q else db.list_warehouses())
        if wh_codes is not None:
            rows = [w for w in rows if str(w["code"]).upper() in wh_codes]
        items = [{"id": w["id"], "code": w["code"], "name": w["name"]} for w in rows]
        if history:
            items.extend({"id": w["id"], "code": w["code"], "name": w["name"], "is_active": False}
                         for w in await _inactive_history_warehouses(me))
        return JSONResponse(
            {"ok": True, "warehouses": items},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/admin/users")
    async def admin_list_users(request: Request) -> JSONResponse:
        me = await require_admin(request)
        rows = await db.list_users_with_warehouses()
        overrides = await db.list_product_permission_overrides()
        logi_overrides = await db.list_logistics_permission_overrides()
        ocr_overrides = await db.list_ocr_permission_overrides()
        cost_overrides = await db.list_cost_permission_overrides()
        await permissions.ensure_loaded(force=True)
        try:
            await branches.ensure_loaded(force=True)
        except RuntimeError:
            # Legacy deployments/tests may replace user listing without a database pool.
            if getattr(db, "_pool", None) is not None:
                raise
        users_out = []
        for r in rows:
            item = _admin_user_summary(r)
            is_admin = r["role"] == "admin"
            item["permission_group"] = None if is_admin else permissions.user_group_id(int(r["id"]))
            item["groupLabel"] = permissions.user_group_display(r)
            item["groupName"] = permissions.user_group_label(r)
            item["branchAccess"] = branches.user_branch_summary(dict(r), item["permission_group"] or r["role"])
            item["branchVisible"] = [{"code": b["code"], "name": b["name"]} for b in branches.user_visible_branches(dict(r))]
            if not is_admin and item["permission_group"]:
                # UO-42: let the edit-user form show/set warehouses for custom-group members
                item["warehouseSetting"] = permissions.user_wh_setting(int(r["id"]))
                item["effectiveWarehouses"] = permissions.effective_warehouses(r)
            ov = overrides.get(int(r["id"]))
            item.update(db.effective_product_permissions(r["role"], ov))
            item["productPermsOverridden"] = bool(ov) and r["role"] != "admin"
            lov = logi_overrides.get(int(r["id"]))
            item["can_manage_logistics"] = True if r["role"] == "admin" else (
                lov if isinstance(lov, bool) else db.default_logistics_permission(r["role"]))
            item["logisticsPermOverridden"] = isinstance(lov, bool) and r["role"] != "admin"
            oov = ocr_overrides.get(int(r["id"]))
            item["can_manage_ocr"] = True if r["role"] == "admin" else (
                oov if isinstance(oov, bool) else db.default_ocr_permission(r["role"]))
            item["ocrPermOverridden"] = isinstance(oov, bool) and r["role"] != "admin"
            cov = cost_overrides.get(int(r["id"]))
            item["can_view_cost"] = True if r["role"] == "admin" else (
                cov if isinstance(cov, bool) else db.default_cost_permission(r["role"]))
            item["costPermOverridden"] = isinstance(cov, bool) and r["role"] != "admin"
            users_out.append(item)
        return JSONResponse(
            {"ok": True, "me": me["id"], "users": users_out, "branchConfig": _uo53_branch_config(),
             "roleLabels": permissions.role_labels(),
             "baseRoleLabels": dict(permissions.ROLE_LABELS),
             "groups": [{"id": g["id"], "name": g["name"], "base": g["base"],
                         "baseLabel": permissions.ROLE_LABELS.get(g["base"], ""),
                         "warehouses": g.get("warehouses") or {}}
                        for g in permissions.groups_public()]},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/admin/users/{user_id}/permissions")
    async def admin_set_user_permissions(user_id: int, payload: AdminProductPermRequest,
                                         request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        target = await db.get_admin_user(user_id)
        if not target:
            raise _admin_error(404, "ไม่พบผู้ใช้นี้")
        if target["role"] == "admin":
            raise _admin_error(400, "ผู้ดูแลระบบ (admin) มีสิทธิ์เต็มเสมอ ไม่ต้องกำหนดสิทธิ์")
        fields_set = set(payload.model_fields_set)
        product_keys = {"can_edit_products", "can_delete_products"} & fields_set
        other_keys = {"can_manage_logistics", "can_manage_ocr", "can_view_cost"} & fields_set
        cur_perms = await db.get_product_permissions(user_id, target["role"])
        if product_keys:
            # UO-22: partial updates preserve an omitted product flag (current effective value)
            edit_v = bool(payload.can_edit_products) if "can_edit_products" in fields_set else bool(cur_perms["can_edit_products"])
            del_v = bool(payload.can_delete_products) if "can_delete_products" in fields_set else bool(cur_perms["can_delete_products"])
            await db.set_product_permissions(user_id, int(me["id"]), edit_v, del_v)
        elif not other_keys:
            # legacy (UO-15) semantics for an empty body: product flags default to False
            await db.set_product_permissions(user_id, int(me["id"]), bool(payload.can_edit_products),
                                             bool(payload.can_delete_products))
        if payload.can_manage_logistics is not None:
            await db.set_logistics_permission(user_id, int(me["id"]), bool(payload.can_manage_logistics))
        if payload.can_manage_ocr is not None:
            await db.set_ocr_permission(user_id, int(me["id"]), bool(payload.can_manage_ocr))
        if payload.can_view_cost is not None:
            await db.set_cost_permission(user_id, int(me["id"]), bool(payload.can_view_cost))
        perms = await db.get_product_permissions(user_id, target["role"])
        logi = await db.get_logistics_permission(user_id, target["role"])
        ocrp = await db.get_ocr_permission(user_id, target["role"])
        costp = await db.get_cost_permission(user_id, target["role"])
        return JSONResponse({"ok": True, "user": dict(_admin_user_summary(target), **perms, productPermsOverridden=True,
                                                     can_manage_logistics=logi["can_manage_logistics"],
                                                     logisticsPermOverridden=logi["logistics_overridden"],
                                                     can_manage_ocr=ocrp["can_manage_ocr"],
                                                     ocrPermOverridden=ocrp["ocr_overridden"],
                                                     can_view_cost=costp["can_view_cost"],
                                                     costPermOverridden=costp["cost_overridden"])},
                            headers={"Cache-Control": "no-store"})

    async def _uo40_resolve_user_group(payload: Any, actor_id: int) -> tuple[str, dict[str, Any]]:
        """Resolve the group chosen in the add/edit user form. The custom group's base sets the role."""
        await permissions.ensure_loaded(force=True)
        specified = "permission_group" in payload.model_fields_set
        gid = None
        ref = (payload.permission_group or "").strip()
        role = payload.role
        if not specified and role.startswith("group:"):
            specified = True
            ref = role[len("group:"):]
            role = ""
            if not ref:
                raise _admin_error(400, "กรุณาเลือกกลุ่ม")
        if specified and ref:
            gid = permissions.resolve_group_ref(ref)
            if gid is None:
                raise _admin_error(400, "ไม่พบกลุ่มนี้ (อาจถูกลบไปแล้ว) กรุณาเลือกกลุ่มใหม่")
            if role == "admin":
                raise _admin_error(400, "ผู้ดูแลระบบ (admin) มีสิทธิ์เต็มเสมอ ไม่ต้องกำหนดกลุ่ม")
            gobj = next((g for g in permissions.groups_public() if g["id"] == gid), None)
            gbase = gobj.get("base") if gobj else None
            if gbase in permissions.EDITABLE_ROLES:
                role = gbase
            elif role not in permissions.EDITABLE_ROLES:
                role = "sales"
        return _validate_role(role), {"specified": specified, "group": gid, "actor": int(actor_id)}

    def _uo53_branch_config() -> dict[str, Any]:
        keys = list(permissions.ROLES) + [g["id"] for g in permissions.groups_public()]
        return {
            "branches": [{"code": b["code"], "name": b["name"]} for b in branches.list_branches()],
            "groups": {k: branches.inherited_branch_matrix(k) for k in keys},
            "configured": sorted(branches.all_group_branch_configs().keys()),
            "saved": branches.all_group_branch_configs(),
        }

    def _uo53_validate_branch(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict) or value.get("mode") not in ("inherit", "custom"):
            raise _admin_error(400, "ข้อมูลสิทธิ์สาขาไม่ถูกต้อง")
        mp = value.get("branches") or {}
        if not isinstance(mp, dict) or any(not isinstance(v, dict) for v in mp.values()):
            raise _admin_error(400, "ข้อมูลสิทธิ์สาขาไม่ถูกต้อง")
        return {"mode": value["mode"], "branches": mp}

    async def _uo53_apply_form_branches(user_id: int, payload: Any, actor_id: int) -> None:
        value = payload.branch_override
        if value is None:
            return
        target = await db.get_admin_user(user_id)
        if target and target["role"] != "admin":
            await branches.save_user_branch_override(int(user_id), value["mode"], value.get("branches") or {}, actor_id)

    async def _uo42_apply_form_warehouses(user_id: int, payload: Any, actor_id: int) -> None:
        """UO-42: the add/edit user form can set warehouses for a member of a custom group.

        Saved as the per-user warehouse override (perm_user_wh), which effective_warehouses honours.
        """
        if "warehouse_override" not in payload.model_fields_set or payload.warehouse_override is None:
            return
        permissions.invalidate()
        await permissions.ensure_loaded(force=True)
        target = await db.get_admin_user(user_id)
        if not target or target["role"] == "admin" or permissions.user_group_id(int(user_id)) is None:
            return
        wo = payload.warehouse_override
        mode = str(wo.get("mode") or "inherit")
        try:
            await permissions.save_user_warehouses(int(user_id), mode, wo.get("warehouses"), int(actor_id))
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None

    async def _uo40_user_response(user: dict[str, Any]) -> dict[str, Any]:
        permissions.invalidate()
        await permissions.ensure_loaded(force=True)
        item = _admin_user_summary(user)
        item["permission_group"] = None if user["role"] == "admin" else permissions.user_group_id(int(user["id"]))
        item["groupLabel"] = permissions.user_group_display(user)
        item["groupName"] = permissions.user_group_label(user)
        return item

    @app.post("/api/admin/users")
    async def admin_create_user(payload: AdminCreateUserRequest, request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        username = payload.username.strip()
        if not USERNAME_RE.match(username):
            raise _admin_error(400, "ชื่อผู้ใช้ต้องเป็น a-z, A-Z, 0-9, . _ - ยาว 3-64 ตัวอักษร")
        full_name = _validate_full_name(payload.full_name)
        email = _validate_email(payload.email)
        role, group_change = await _uo40_resolve_user_group(payload, int(me["id"]))
        password = _validate_password(payload.password)
        codes = _validate_codes(payload.warehouse_codes)
        if payload.branch_override is not None:
            _uo53_validate_branch(payload.branch_override)
        try:
            created = await db.create_user(username, email, hash_password(password), full_name, role, codes,
                                           **({"permission_change": group_change}
                                              if getattr(db, "_pool", None) is not None else {}))
        except db.AdminUserError as exc:
            raise _db_admin_error(exc) from exc
        await _uo42_apply_form_warehouses(int(created["id"]), payload, int(me["id"]))
        await _uo53_apply_form_branches(int(created["id"]), payload, int(me["id"]))
        return JSONResponse({"ok": True, "user": await _uo40_user_response(created)}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/users/{user_id}")
    async def admin_update_user(user_id: int, payload: AdminUpdateUserRequest, request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        full_name = _validate_full_name(payload.full_name)
        email = _validate_email(payload.email)
        role, group_change = await _uo40_resolve_user_group(payload, int(me["id"]))
        codes = _validate_codes(payload.warehouse_codes)
        await permissions.ensure_loaded(force=True)
        if payload.branch_override is not None:
            _uo53_validate_branch(payload.branch_override)
        uo42_prev_group = permissions.user_group_id(int(user_id))
        if user_id == me["id"] and (role != "admin" or group_change["group"]):
            raise _admin_error(400, "ไม่สามารถเปลี่ยนตำแหน่งของบัญชีตัวเองออกจากผู้ดูแลระบบได้")
        try:
            updated = await db.update_user(user_id, full_name, email, role, codes,
                                           **({"permission_change": group_change}
                                              if getattr(db, "_pool", None) is not None else {}))
        except db.AdminUserError as exc:
            raise _db_admin_error(exc) from exc
        permissions.invalidate()
        await permissions.ensure_loaded(force=True)
        if (uo42_prev_group is not None and permissions.user_group_id(int(user_id)) is None
                and permissions.user_wh_setting(int(user_id))["mode"] == "custom"):
            # UO-42: leaving a custom group drops a per-user warehouse override made for that group,
            # so the built-in role's own warehouse list applies again.
            await permissions.save_user_warehouses(user_id, "inherit", None, int(me["id"]))
        await _uo42_apply_form_warehouses(user_id, payload, int(me["id"]))
        await _uo53_apply_form_branches(user_id, payload, int(me["id"]))
        return JSONResponse({"ok": True, "user": await _uo40_user_response(updated)}, headers={"Cache-Control": "no-store"})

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
        await require_feature(request, "stock.web")
        rows = await db.list_products_for_stock(search, limit)
        return JSONResponse({"ok": True, "products": [
            {"id": p["id"], "sku": p["sku"], "name": p["name"], "unit": p["unit"]} for p in rows
        ]}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/inventory")
    async def admin_inventory(request: Request, search: str | None = None, warehouse_code: str | None = None,
                              limit: int = 500) -> JSONResponse:
        me = await require_feature(request, "stock.web")
        _, wh_codes = await _sales_warehouse_scope(me)
        rows = await db.list_inventory_items(search, warehouse_code, limit)
        if wh_codes is not None:
            rows = [r for r in rows if str(r.get("warehouse_code") or "").upper() in wh_codes]
        inv_items = [_inventory_item(r) for r in rows]
        await _attach_incoming_eta(inv_items)
        return JSONResponse({"ok": True, "items": inv_items},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stock/receive")
    async def admin_stock_receive(payload: AdminReceiveRequest, request: Request) -> JSONResponse:
        me = await require_feature(request, "stock.web")
        _check_admin_csrf(request)
        sku, wh = _validate_sku_wh(payload.sku, payload.warehouse_code)
        qty = _validate_int(payload.qty, "จำนวนรับเข้า", minimum=1)
        ref_no = _validate_ref_no(payload.ref_no)
        note = _validate_note(payload.note)
        key = _validate_idem_key(payload.idempotency_key) or ("web-" + new_idempotency_key())
        result = await db.receive_stock(me["id"], sku, wh, qty, ref_no, note, key)
        resp = _stock_result_response(result, key)
        return await _with_low_stock(resp, result, sku, push=False, include=False)

    @app.post("/api/admin/stock/adjust")
    async def admin_stock_adjust(payload: AdminAdjustRequest, request: Request) -> JSONResponse:
        me = await require_feature(request, "stock.adjust")
        await require_feature(request, "stock.web")
        _check_admin_csrf(request)
        sku, wh = _validate_sku_wh(payload.sku, payload.warehouse_code)
        new_on_hand = _validate_int(payload.new_on_hand, "ยอดใหม่", minimum=0)
        ref_no = _validate_ref_no(payload.ref_no)
        note = _validate_note(payload.note)
        key = _validate_idem_key(payload.idempotency_key) or ("web-" + new_idempotency_key())
        result = await db.adjust_stock(me["id"], sku, wh, new_on_hand, ref_no, note, key)
        resp = _stock_result_response(result, key)
        return await _with_low_stock(resp, result, sku, push=not result.get("already_done"))

    @app.get("/api/admin/stock/movements")
    async def admin_stock_movements(request: Request, search: str | None = None, warehouse_code: str | None = None,
                                    movement_type: str | None = None, ref_no: str | None = None,
                                    limit: int = 100) -> JSONResponse:
        me = await require_feature(request, "stock.web")
        if movement_type and movement_type.strip() and movement_type.strip().upper() not in db.MOVEMENT_TYPES:
            raise _admin_error(400, "ประเภทความเคลื่อนไหวไม่ถูกต้อง")
        _, wh_codes = await _sales_warehouse_scope(me)
        if wh_codes is not None:
            wh_codes = set(wh_codes) | {
                str(w["code"]).upper() for w in await _inactive_history_warehouses(me)}
        rows = await db.list_stock_movements(search, warehouse_code, movement_type, ref_no, limit)
        if wh_codes is not None:
            rows = [r for r in rows if str(r.get("warehouse_code") or "").upper() in wh_codes]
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
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        need_cat_only = bool(payload.reject_duplicate)
        if not (permissions.can(user, "products.categories") or (not need_cat_only and permissions.can(user, "products.edit"))):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์เพิ่มหมวดหมู่สินค้า")
        _check_admin_csrf(request)
        name = _clean_text(payload.name, "ชื่อหมวดหมู่", 150, required=True) or ""
        try:
            try:
                cat = await db.create_category(name, actor=user, reject_duplicate=bool(payload.reject_duplicate))
            except TypeError:
                cat = await db.create_category(name)
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, "category": {"id": cat["id"], "name": cat["name"]},
                             "created": bool(cat.get("created"))},
                            status_code=201 if cat.get("created") else 200, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/categories/{cat_id}")
    async def admin_rename_category(cat_id: int, payload: AdminCategoryRequest, request: Request) -> JSONResponse:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "products.categories"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์แก้ไขหมวดหมู่สินค้า")
        _check_admin_csrf(request)
        name = _clean_text(payload.name, "ชื่อหมวดหมู่ใหม่", 150, required=True) or ""
        try:
            res = await db.rename_category(cat_id, name, actor=user)
        except LookupError as e:
            raise _admin_error(404, str(e)) from None
        except ValueError as e:
            raise _admin_error(400, str(e)) from None
        return JSONResponse({"ok": True, "category": res}, headers={"Cache-Control": "no-store"})

    @app.delete("/api/admin/categories/{cat_id}")
    async def admin_delete_category(
        cat_id: int,
        request: Request,
        move_to_category_id: int | None = None,
        confirm: bool = False,
    ) -> JSONResponse:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "products.categories"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ลบหมวดหมู่สินค้า")
        _check_admin_csrf(request)
        if not confirm:
            raise _admin_error(400, "กรุณายืนยันการลบหมวดหมู่ (confirm=true)")
        try:
            res = await db.delete_category(cat_id, move_to_category_id=move_to_category_id, actor=user)
        except LookupError as e:
            raise _admin_error(404, str(e)) from None
        except ValueError as e:
            raise _admin_error(400, str(e)) from None
        return JSONResponse({"ok": True, "deleted": res}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/products/category-report")
    async def admin_products_category_report(
        request: Request,
        category: str | None = None,
        q: str | None = None,
        low_stock_only: bool = False,
        include_inactive: bool = False,
        format: str | None = "json",
        branch: str | None = None,
        warehouse: str | None = None,
    ) -> Response:
        user = await _logistics_session_user(request)
        fmt = (format or "json").strip().lower()
        if fmt not in ("json", "csv", "xlsx"):
            raise _admin_error(400, "รูปแบบไฟล์ไม่ถูกต้อง (ใช้ json, csv หรือ xlsx)")
        wh_ids, _ = await _sales_warehouse_scope(user)
        show_cost = await db.can_view_cost(user)
        _scope = await _product_stock_scope(user, branch, warehouse)
        if _scope is not None and _scope["restricted"]:
            wh_ids = set(_scope["ids"])
        include_q = wh_ids is None
        if _scope is not None and not _scope["is_admin"] and include_q:
            _full = await _product_stock_scope(user, export_all=True)
            include_q = bool(_full and any(w["code"].upper() == "WH-RTN" for w in _full["warehouses"]))
        report = await db.product_category_report(
            category=(category or "").strip()[:100] or None,
            q=(q or "").strip()[:100] or None,
            low_stock_only=low_stock_only,
            include_inactive=include_inactive,
            include_cost=show_cost,
            include_quarantine=include_q,
            warehouse_ids=sorted(wh_ids) if wh_ids is not None else None,
        )
        _cat_products = [p for cat in report["categories"] for p in cat["products"]]
        if _scope is not None:
            await stock_breakdown.attach(_cat_products, _scope)
        if fmt == "json":
            if _scope is not None:
                return JSONResponse({"ok": True, "report": report, "stockScope": stock_breakdown.public(_scope)},
                                    headers={"Cache-Control": "no-store"})
            return JSONResponse({"ok": True, "report": report}, headers={"Cache-Control": "no-store"})

        show_quarantine = include_q
        _report_wh = _scope["warehouses"] if _scope is not None else []
        headers: list[str] = [
            "หมวดหมู่", "ประเภทแถว", "SKU", "ชื่อสินค้า", "แบรนด์", "หน่วย",
            "ราคาขาย (บาท)", "สต็อกขายได้", "จุดแจ้งเตือนสต็อกต่ำ", "สถานะสต็อก", "มูลค่าขาย (บาท)",
        ]
        if show_quarantine:
            headers.append("คลังพักรับคืน (WH-RTN)")
        if show_cost:
            headers += ["ต้นทุน/หน่วย (บาท)", "มูลค่าต้นทุน (บาท)"]
        headers.append("สถานะสินค้า")
        for _w in _report_wh:
            _label = f"{_w['branch_name']} / {flex._stock_warehouse_label(_w['code'], _w['name'])}"
            headers += [f"{_label} คงเหลือจริง", f"{_label} ติดจอง", f"{_label} ขายได้จริง"]

        out: list[list[Any]] = []
        for cat in report["categories"]:
            cname = cat["category_name"]
            for p in cat["products"]:
                status_stock = "สต็อกต่ำ" if p["is_low_stock"] else ("หมด" if int(p["sellable_qty"]) <= 0 else "ปกติ")
                row: list[Any] = [
                    cname,
                    "สินค้า",
                    p["sku"],
                    p["name"],
                    p["brand"],
                    p["unit"],
                    p["sale_price"],
                    p["sellable_qty"],
                    p["min_stock_level"],
                    status_stock,
                    p["sale_value"],
                ]
                if show_quarantine:
                    row.append(p["quarantine_qty"])
                if show_cost:
                    row += [
                        "" if p.get("avg_cost") is None else p["avg_cost"],
                        "" if p.get("cost_value") is None else p["cost_value"],
                    ]
                row.append("ใช้งาน" if p["is_active"] else "ปิดใช้งาน")
                for _st in p.get("warehouse_stock", []) if _report_wh else []:
                    row += [_st["on_hand_qty"], _st["reserved_qty"], _st["available_qty"]]
                out.append(row)

            sub_row: list[Any] = [
                cname,
                "รวมหมวดหมู่",
                f"{cat['sku_count']} SKU",
                "",
                "",
                "",
                "",
                cat["total_sellable_qty"],
                "",
                f"สต็อกต่ำ {cat['low_stock_count']}",
                cat["total_sale_value"],
            ]
            if show_quarantine:
                sub_row.append(cat["total_quarantine_qty"])
            if show_cost:
                sub_row += ["", cat.get("total_cost_value", 0.0)]
            sub_row.append("")
            for _wi in range(len(_report_wh)):
                for _key in ("on_hand_qty", "reserved_qty", "available_qty"):
                    sub_row.append(sum(int(p["warehouse_stock"][_wi][_key]) for p in cat["products"]))
            out.append(sub_row)

        s_rep = report["summary"]
        grand_row: list[Any] = [
            "รวมทั้งหมด",
            "รวมทั้งหมด",
            f"{s_rep['category_count']} หมวด / {s_rep['sku_count']} SKU",
            "",
            "",
            "",
            "",
            s_rep["total_sellable_qty"],
            "",
            f"สต็อกต่ำ {s_rep['low_stock_count']}",
            s_rep["total_sale_value"],
        ]
        if show_quarantine:
            grand_row.append(s_rep["total_quarantine_qty"])
        if show_cost:
            grand_row += ["", s_rep.get("total_cost_value", 0.0)]
        grand_row.append("")
        for _wi in range(len(_report_wh)):
            for _key in ("on_hand_qty", "reserved_qty", "available_qty"):
                grand_row.append(sum(int(p["warehouse_stock"][_wi][_key]) for p in _cat_products))
        out.append(grand_row)
        return _export_response(fmt, "product-category-report", "รายงานสินค้าตามหมวดหมู่", headers, out)

    @app.get("/api/admin/catalog")
    async def admin_catalog_list(request: Request, search: str | None = None, category_id: int | None = None,
                                 missing_image: bool = False, include_inactive: bool = True,
                                 limit: int = 500, branch: str | None = None,
                                 warehouse: str | None = None) -> JSONResponse:
        s: Settings = request.app.state.settings
        _cat_user = await require_product_editor(request)
        _scope = await _product_stock_scope(_cat_user, branch, warehouse)
        if _scope is not None:
            rows = await db.list_products_admin(search, category_id, missing_image, include_inactive, limit,
                                                warehouse_ids=_scope["ids"])
        else:
            _wh_ids, _ = await _sales_warehouse_scope(_cat_user)
            if _wh_ids is not None:
                rows = await db.list_products_admin(search, category_id, missing_image, include_inactive, limit,
                                                    warehouse_ids=sorted(_wh_ids))
            else:
                rows = await db.list_products_admin(search, category_id, missing_image, include_inactive, limit)
        items = [_catalog_item(p) for p in rows]
        _scope_out: dict[str, Any] = {}
        if _scope is not None:
            await stock_breakdown.attach(items, _scope)
            if _scope["filtered"]:
                # Keep every catalog product visible, including those with zero stock in this selection.
                counts = await stock_breakdown.counts(_scope)
            else:
                counts = await db.count_products_admin()
            _scope_out["stockScope"] = stock_breakdown.public(_scope)
            _scope_out["stockScope"]["summary"] = {
                "products_in_stock": sum(1 for p in items if p["is_active"] and p["total_on_hand"] > 0),
                "products_listed": len(items),
                "on_hand_qty": sum(p["total_on_hand"] for p in items if p["is_active"]),
                "reserved_qty": sum(p["total_reserved"] for p in items if p["is_active"]),
                "available_qty": sum(p["total_available"] for p in items if p["is_active"]),
                "low_stock": sum(1 for p in items if p["is_active"] and int(p.get("min_stock_level") or 0) > 0
                                 and p["total_available"] <= int(p.get("min_stock_level") or 0)),
            }
        else:
            counts = await db.count_products_admin()
        _show_cost = await db.can_view_cost(_cat_user)
        if _show_cost:
            await _attach_costs(items, "id", "sale_price")
        return JSONResponse({"ok": True, "products": items, "counts": counts, "canViewCost": _show_cost, **_scope_out,
                             "storageUploadEnabled": s.storage_upload_enabled, "maxUploadMb": s.max_upload_mb},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/catalog/{product_id}")
    async def admin_catalog_get(product_id: int, request: Request, branch: str | None = None,
                                warehouse: str | None = None) -> JSONResponse:
        _cat_user = await require_product_editor(request)
        request.state.uo22_user = _cat_user
        _scope = await _product_stock_scope(_cat_user, branch, warehouse)
        if _scope is not None:
            product = await db.get_product_admin(product_id, warehouse_ids=_scope["ids"])
        else:
            _wh_ids, _ = await _sales_warehouse_scope(_cat_user)
            if _wh_ids is not None:
                product = await db.get_product_admin(product_id, warehouse_ids=sorted(_wh_ids))
            else:
                product = await db.get_product_admin(product_id)
        if not product:
            raise _admin_error(404, "ไม่พบสินค้านี้")
        item = _catalog_item(product)
        extra: dict[str, Any] = {}
        if _scope is not None:
            await stock_breakdown.attach([item], _scope)
            extra["stockScope"] = stock_breakdown.public(_scope)
        if await db.can_view_cost(_cat_user):
            await _attach_costs([item], "id", "sale_price")
            extra["canViewCost"] = True
        return JSONResponse({"ok": True, "product": item, **extra},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/catalog")
    async def admin_catalog_create(payload: AdminProductRequest, request: Request) -> JSONResponse:
        creator = await require_product_edit(request)
        _check_admin_csrf(request)
        fields = _product_fields(payload)
        try:
            product = await db.create_product(**fields)
        except db.CatalogError as exc:
            raise _catalog_error(exc) from exc
        return await _scoped_catalog_response(product, creator, 201)

    @app.put("/api/admin/catalog/{product_id}")
    async def admin_catalog_update(product_id: int, payload: AdminProductRequest, request: Request) -> JSONResponse:
        editor = await require_product_edit(request)
        _check_admin_csrf(request)
        fields = _product_fields(payload)
        before_product = await db.get_product_admin(product_id)
        try:
            product = await db.update_product(product_id, **fields)
        except db.CatalogError as exc:
            raise _catalog_error(exc) from exc
        changes = db.product_audit_diff(before_product, product)
        if changes:
            await db.write_audit(db.AUDIT_PRODUCT_EVENT, int(editor["id"]),
                                 {"sku": product.get("sku"), "changes": changes, "source": "web"}, product_id)
        return await _scoped_catalog_response(product, editor)

    @app.post("/api/admin/catalog/{product_id}/images/upload")
    async def admin_catalog_upload_image(product_id: int, payload: AdminImageUploadRequest,
                                         request: Request) -> JSONResponse:
        s: Settings = request.app.state.settings
        photo_editor = await require_product_edit(request)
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
            with storage.capture_upload_stats() as image_stats:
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
        await db.write_audit(db.AUDIT_PHOTO_ADD_EVENT, int(photo_editor["id"]),
                             {"sku": (added["product"] or {}).get("sku"), "image_id": added["image_id"],
                              "source": "web"}, product_id)
        extra = {}
        note = storage.compression_note(image_stats)
        if note:
            extra["compression_note"] = note
        return await _scoped_catalog_response(added["product"], photo_editor, 201, image_id=added["image_id"], image_url=url, **extra)

    @app.post("/api/admin/catalog/{product_id}/images")
    async def admin_catalog_add_image_url(product_id: int, payload: AdminImageUrlRequest,
                                          request: Request) -> JSONResponse:
        photo_editor = await require_product_edit(request)
        _check_admin_csrf(request)
        url = _validate_https_url(payload.image_url)
        alt_text = _clean_text(payload.alt_text, "คำอธิบายรูป", 255)
        try:
            added = await db.add_product_image(product_id, url, alt_text, bool(payload.is_primary))
        except db.CatalogError as exc:
            raise _catalog_error(exc) from exc
        await db.write_audit(db.AUDIT_PHOTO_ADD_EVENT, int(photo_editor["id"]),
                             {"sku": (added["product"] or {}).get("sku"), "image_id": added["image_id"],
                              "source": "web"}, product_id)
        return await _scoped_catalog_response(added["product"], photo_editor, 201, image_id=added["image_id"], image_url=url)

    @app.post("/api/admin/catalog/{product_id}/images/{image_id}/primary")
    async def admin_catalog_set_primary(product_id: int, image_id: int, request: Request) -> JSONResponse:
        photo_editor = await require_product_edit(request)
        _check_admin_csrf(request)
        try:
            product = await db.set_primary_product_image(product_id, image_id)
        except db.CatalogError as exc:
            raise _catalog_error(exc) from exc
        if product is None:
            raise _admin_error(404, "ไม่พบรูปนี้ของสินค้า")
        return await _scoped_catalog_response(product, photo_editor)

    @app.delete("/api/admin/catalog/{product_id}/images/{image_id}")
    async def admin_catalog_delete_image(product_id: int, image_id: int, request: Request) -> JSONResponse:
        s: Settings = request.app.state.settings
        photo_editor = await require_product_edit(request)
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
        await db.write_audit(db.AUDIT_PHOTO_DEL_EVENT, int(photo_editor["id"]),
                             {"sku": (deleted["product"] or {}).get("sku"), "image_id": image_id, "source": "web"},
                             product_id)
        return await _scoped_catalog_response(deleted["product"], photo_editor)

    @app.delete("/api/admin/catalog/{product_id}")
    async def admin_catalog_delete_product(product_id: int, request: Request,
                                           mode: str | None = None) -> JSONResponse:
        s: Settings = request.app.state.settings
        user = await require_product_editor(request)
        _check_admin_csrf(request)
        if not user.get("can_delete_products"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ลบ/ปลดรหัสสินค้า (ผู้ดูแลระบบต้องเปิดสิทธิ์ให้ก่อน)")
        info = await db.get_product_delete_info(product_id)
        if not info:
            raise _admin_error(404, "ไม่พบสินค้านี้")
        sku = str(info["product"]["sku"])
        if (mode or "").lower() == "archive":
            if info["can_hard_delete"]:
                pass  # archive is allowed too, but hard delete is preferred; still permit explicit archive
            res = await db.archive_and_release_sku(product_id)
            if res["status"] == "not_found":
                raise _admin_error(404, "ไม่พบสินค้านี้")
            if res["status"] != "archived":
                raise _admin_error(409, "ปลดรหัสไม่สำเร็จ กรุณาลองใหม่")
            await db.log_chat(f"[web] archive-release {sku} -> {res['archived_sku']} by {user['username']}",
                              int(user["id"]), None, product_id, "prod_sku_released")
            return JSONResponse({"ok": True, "mode": "archive", "sku": sku, "archivedSku": res["archived_sku"],
                                 "message": f"ปลดรหัส {sku} และปิดใช้งานสินค้าเดิมแล้ว สร้างสินค้าใหม่ด้วยรหัส {sku} ได้ทันที"},
                                headers={"Cache-Control": "no-store"})
        res = await db.delete_product_if_safe(product_id)
        if res["status"] == "not_found":
            raise _admin_error(404, "ไม่พบสินค้านี้")
        if res["status"] == "blocked":
            info = await db.get_product_delete_info(product_id) or info
            _scope = await _product_stock_scope(user)
            if _scope is not None and _scope["restricted"]:
                _detail = (await stock_breakdown.attach([{"id": int(product_id)}], _scope))[0]
                return JSONResponse(
                    {"ok": False,
                     "detail": f"ลบสินค้า {sku} ถาวรไม่ได้ เนื่องจากสินค้ามีประวัติหรือข้อมูลสต็อกในระบบ"
                               " — ใช้ ปลดรหัส SKU และปิดใช้งาน แทนได้",
                     "code": "has_history_or_stock",
                     "total_on_hand": _detail["total_on_hand"], "can_archive_release": True},
                    status_code=409, headers={"Cache-Control": "no-store"})
            return JSONResponse(
                {"ok": False, "detail": _delete_blocked_message(sku, info), "code": "has_history_or_stock",
                 "stock_movements_count": info["movements_count"], "total_on_hand": info["total_on_hand"],
                 "reservations_count": info["reservations_count"], "can_archive_release": True},
                status_code=409, headers={"Cache-Control": "no-store"})
        for url in res.get("image_urls", []):
            await storage.delete_product_image_if_owned(s, url)
        await db.log_chat(f"[web] delete product {sku} by {user['username']}", int(user["id"]), None, None,
                          "product_deleted")
        return JSONResponse({"ok": True, "mode": "delete", "sku": sku,
                             "message": f"ลบสินค้า {sku} ถาวรแล้ว สร้างสินค้าใหม่ด้วยรหัส {sku} ได้ทันที"},
                            headers={"Cache-Control": "no-store"})


    # ---------------------------------------------------------- UO-16: warehouses / transfer / low-stock / audit
    @app.get("/admin/warehouses", response_class=HTMLResponse)
    async def admin_warehouses_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-stock.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/admin/audit", response_class=HTMLResponse)
    async def admin_audit_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-audit.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/admin/warehouses/manage")
    async def admin_warehouses_manage(request: Request) -> JSONResponse:
        await require_admin(request)
        rows = await db.list_warehouses_admin(include_inactive=True)
        await branches.ensure_loaded(force=True)
        mapping = stock_breakdown.branch_map()
        totals = await db.fetch_all(
            """
            SELECT warehouse_id, COALESCE(SUM(on_hand_qty),0) AS on_hand,
                   COALESCE(SUM(reserved_qty),0) AS reserved, COALESCE(SUM(incoming_qty),0) AS incoming
            FROM inventory GROUP BY warehouse_id
            """)
        by_id = {int(t["warehouse_id"]): t for t in totals}
        items = []
        for w in rows:
            item = _warehouse_admin_item(w)
            br = stock_breakdown.branch_of(str(w["code"]), mapping)
            t = by_id.get(int(w["id"])) or {}
            item.update({
                "branch_code": br["code"], "branch_name": br["name"],
                "total_on_hand": int(t.get("on_hand") or 0),
                "total_reserved": int(t.get("reserved") or 0),
                "total_incoming": int(t.get("incoming") or 0),
                "protected": str(w["code"]).upper() == db.QUARANTINE_WAREHOUSE_CODE,
            })
            items.append(item)
        return JSONResponse({
            "ok": True, "warehouses": items,
            "branches": [{"code": b["code"], "name": b["name"]} for b in branches.list_branches()],
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/warehouses")
    async def admin_warehouse_create(request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        body = await _uo38_body(request)
        raw_code = body.get("code")
        if not isinstance(raw_code, str):
            raise _admin_error(400, "กรุณากรอกรหัสคลัง")
        code = raw_code.strip().upper()
        if not re.fullmatch(r"[A-Z0-9-]{2,20}", code):
            raise _admin_error(400, "รหัสคลังต้องมี 2–20 ตัว ใช้ได้เฉพาะภาษาอังกฤษ A–Z ตัวเลข และเครื่องหมาย -")
        if code == db.QUARANTINE_WAREHOUSE_CODE:
            raise _admin_error(409, "รหัส WH-RTN เป็นรหัสสงวนสำหรับคลังรับคืนสินค้า")
        raw_name = body.get("name")
        if not isinstance(raw_name, str):
            raise _admin_error(400, "กรุณากรอกชื่อคลัง")
        name = " ".join(raw_name.split())
        if not name or len(name) > 150 or any(ord(ch) < 32 for ch in name):
            raise _admin_error(400, "ชื่อคลังต้องไม่ว่าง และยาวไม่เกิน 150 ตัวอักษร")
        raw_loc = body.get("location")
        if raw_loc is not None and not isinstance(raw_loc, str):
            raise _admin_error(400, "ที่ตั้งคลังไม่ถูกต้อง")
        location = (raw_loc or "").strip()
        if len(location) > 500:
            raise _admin_error(400, "ที่ตั้ง/คำอธิบายคลังยาวเกิน 500 ตัวอักษร")
        raw_branch = body.get("branch_code")
        if raw_branch is not None and not isinstance(raw_branch, str):
            raise _admin_error(400, "สาขาที่เลือกไม่ถูกต้อง")
        branch = (raw_branch or "").strip().upper() or None
        try:
            wh = await warehouse_admin.create(code, name, location or None, branch, int(me["id"]))
        except warehouse_admin.WarehouseError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "warehouse": _warehouse_admin_item(wh), "message": "เพิ่มคลังเรียบร้อย"},
                            status_code=201, headers={"Cache-Control": "no-store"})

    @app.delete("/api/admin/warehouses/{warehouse_id}")
    async def admin_warehouse_delete(warehouse_id: int, request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        try:
            wh = await warehouse_admin.delete(warehouse_id, int(me["id"]))
        except warehouse_admin.WarehouseError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "deleted": {"id": warehouse_id, "code": wh["code"]},
                             "message": f"ลบคลัง {wh['code']} เรียบร้อย"},
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/warehouses/{warehouse_id}")
    async def admin_warehouse_update(warehouse_id: int, payload: AdminWarehouseRequest,
                                     request: Request) -> JSONResponse:
        me = await require_admin(request)
        _check_admin_csrf(request)
        current = await db.get_warehouse_admin(warehouse_id)
        if not current:
            raise _admin_error(404, "ไม่พบคลังนี้")
        if payload.code is not None and str(payload.code).strip() and str(payload.code).strip().upper() != str(current["code"]).upper():
            raise _admin_error(400, "รหัสคลัง (code) ถูกล็อกไว้ ไม่สามารถเปลี่ยนได้ เปลี่ยนได้เฉพาะชื่อ ที่ตั้ง และสถานะใช้งาน")
        name = None
        if payload.name is not None:
            name = " ".join(str(payload.name).split())
            if not name or len(name) > 150:
                raise _admin_error(400, "ชื่อคลังต้องไม่ว่าง และยาวไม่เกิน 150 ตัวอักษร")
            if any(ord(ch) < 32 for ch in name):
                raise _admin_error(400, "ชื่อคลังมีอักขระที่ไม่อนุญาต")
        location = None
        set_location = payload.location is not None
        if set_location:
            location = str(payload.location).strip()
            if len(location) > 500:
                raise _admin_error(400, "ที่ตั้ง/คำอธิบายคลังยาวเกิน 500 ตัวอักษร")
        if payload.is_active is not None and not isinstance(payload.is_active, bool):
            raise _admin_error(400, "สถานะใช้งานไม่ถูกต้อง")
        if name is None and not set_location and payload.is_active is None:
            raise _admin_error(400, "ไม่มีข้อมูลที่ต้องการแก้ไข")
        res = await db.update_warehouse(warehouse_id, int(me["id"]), name=name, location=location,
                                        set_location=set_location, is_active=payload.is_active)
        if res["status"] == "not_found":
            raise _admin_error(404, "ไม่พบคลังนี้")
        msg = "บันทึกการแก้ไขคลังเรียบร้อย" if res["status"] == "updated" else "ไม่มีการเปลี่ยนแปลง"
        warning = ""
        if current["is_active"] and payload.is_active is False:
            totals = await db.fetch_one(
                "SELECT COALESCE(SUM(on_hand_qty),0) AS on_hand, COALESCE(SUM(reserved_qty),0) AS reserved, "
                "COALESCE(SUM(incoming_qty),0) AS incoming FROM inventory WHERE warehouse_id=%s",
                (warehouse_id,),
            ) or {}
            on_hand = int(totals.get("on_hand") or 0)
            reserved = int(totals.get("reserved") or 0)
            incoming = int(totals.get("incoming") or 0)
            if on_hand or reserved or incoming:
                warning = (f"ปิดการใช้งานคลัง {current['code']} แล้ว แต่ยังมีสต็อกคงเหลือ {on_hand:,} หน่วย "
                           f"(จอง {reserved:,}, กำลังเข้า {incoming:,})")
                msg = warning
        return JSONResponse({"ok": True, "warehouse": _warehouse_admin_item(res["warehouse"]),
                             "changed": res["status"] == "updated", "changes": res["changes"], "message": msg,
                             "warning": warning},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stock/transfer")
    async def admin_stock_transfer(payload: AdminTransferRequest, request: Request) -> JSONResponse:
        me = await require_feature(request, "stock.web")
        _check_admin_csrf(request)
        sku = str(payload.sku or "").strip()
        if not sku or len(sku) > 64:
            raise _admin_error(400, "กรุณาระบุรหัสสินค้า (SKU)")
        src = str(payload.from_warehouse_code or "").strip()
        dst = str(payload.to_warehouse_code or "").strip()
        if not src or not dst or len(src) > 32 or len(dst) > 32:
            raise _admin_error(400, "กรุณาระบุคลังต้นทางและคลังปลายทาง")
        qty = _validate_int(payload.qty, "จำนวนโอนย้าย", minimum=1)
        ref_no = _validate_ref_no(payload.ref_no)
        note = _validate_note(payload.note)
        key = _validate_idem_key(payload.idempotency_key) or ("web-" + new_idempotency_key())
        result = await db.transfer_stock(int(me["id"]), sku, src, dst, qty, ref_no, note, key, source="web")
        if not result.get("success"):
            msg = str(result.get("message") or "โอนย้ายไม่สำเร็จ")
            status = 403 if (result.get("forbidden") or "ไม่มีสิทธิ์" in msg) else 400
            if "กำลังถูกประมวลผล" in msg:
                status = 409
            raise _admin_error(status, msg)
        alerts = await low_stock_after_change(result.get("product_id"), sku, push=not result.get("already_done"))
        body = {"ok": True, "idempotency_key": key, "lowStockAlerts": [_alert_public(a) for a in alerts]}
        for k in ("message", "sku", "qty", "ref_no", "from_code", "from_name", "to_code", "to_name", "from_before",
                  "from_after", "to_before", "to_after", "from_available_after", "to_available_after",
                  "movement_out_id", "movement_in_id"):
            body[k] = result.get(k)
        body["already_done"] = bool(result.get("already_done"))
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/alerts/low-stock")
    async def admin_low_stock(request: Request, search: str | None = None, limit: int = 500,
                              branch: str | None = None, warehouse: str | None = None) -> JSONResponse:
        _low_user = await require_product_editor(request)
        _scope = await _product_stock_scope(_low_user, branch, warehouse)
        if _scope is not None and _scope["restricted"]:
            items = await db.list_low_stock(search, limit, warehouse_ids=_scope["ids"])
        else:
            items = await db.list_low_stock(search, limit)
        return JSONResponse({"ok": True, "count": len(items), "items": [_alert_public(a) for a in items],
                             "rule": "พร้อมขายรวมทุกคลังที่เปิดใช้งาน <= จุดแจ้งเตือนสต็อกต่ำ (min_stock_level > 0)"},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/audit")
    async def admin_audit(request: Request, actor: str | None = None, action: str | None = None,
                          sku: str | None = None, q: str | None = None, date_from: str | None = None,
                          date_to: str | None = None, page: int = 1, page_size: int = 50) -> JSONResponse:
        await require_admin(request)
        df = _parse_audit_date(date_from, end=False)
        dt = _parse_audit_date(date_to, end=True)
        page = max(1, min(int(page or 1), 100000))
        page_size = max(1, min(int(page_size or 50), 200))
        events = await build_audit_events(df, dt)
        facets_actors = sorted({(e["actor_username"] or "") for e in events if e.get("actor_username")})
        if actor and actor.strip():
            a = actor.strip().lower()
            events = [e for e in events if a in (e.get("actor_username") or "").lower()
                      or a in (e.get("actor_name") or "").lower()]
        if action and action.strip():
            wanted = {x.strip().upper() for x in action.split(",") if x.strip()}
            events = [e for e in events if e["action"].upper() in wanted
                      or (e.get("group") or "").upper() in wanted]
        term = (sku or q or "").strip().lower()
        if term:
            events = [e for e in events if term in " ".join(
                str(e.get(k) or "") for k in ("sku", "target", "details", "ref_no", "product_name")).lower()]
        total = len(events)
        start = (page - 1) * page_size
        items = events[start:start + page_size]
        return JSONResponse({"ok": True, "items": items, "total": total, "page": page, "page_size": page_size,
                             "pages": max(1, (total + page_size - 1) // page_size),
                             "actors": facets_actors, "actions": AUDIT_ACTION_LABELS,
                             "timezone": "Asia/Bangkok (UTC+7)"},
                            headers={"Cache-Control": "no-store"})


    # ---------------------------------------------------------- UO-17: mobile LIFF barcode / QR scanner
    async def _scan_identity(request: Request, authorization: str | None) -> tuple[dict[str, Any] | None, str | None]:
        """Resolve the caller: verified LIFF ID token (Bearer) first, else the web admin session cookie.
        Returns (user, auth_mode) or (None, None)."""
        s: Settings = request.app.state.settings
        if authorization:
            id_token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
            claims = None
            if id_token and len(id_token) <= 4096:
                line: LineClient = request.app.state.line
                claims = await line.verify_id_token(id_token, s.effective_liff_channel_id)
            user = await db.get_user_by_line_id(str(claims["sub"])) if claims else None
            if user is not None and user.get("is_active"):
                return dict(user), "liff"
            # LIFF token not linked to an active user: fall back to a web admin cookie if present
        token = request.cookies.get(ADMIN_COOKIE)
        if token and len(token) <= 256:
            user = await db.get_web_session_user(hash_token(token))
            if user is not None:
                return dict(user), "cookie"
        return None, None

    async def require_scan_user(request: Request, authorization: str | None) -> tuple[dict[str, Any], str]:
        user, mode = await _scan_identity(request, authorization)
        if user is None or mode is None:
            raise _admin_error(401, "กรุณาเข้าสู่ระบบก่อนใช้งานหน้าสแกน (ผ่าน LINE หรือหน้าเว็บแอดมิน)")
        return user, mode

    async def _scan_permissions(user: dict[str, Any]) -> dict[str, Any]:
        role = user.get("role")
        perms = await _product_perms(user)
        await permissions.ensure_loaded()
        p_recv = permissions.can(user, "stock.receive")
        p_ded = permissions.can(user, "stock.deduct")
        p_xfer = permissions.can(user, "stock.transfer")
        eff_wh = permissions.effective_warehouses(user)
        flags = await db.scan_user_warehouse_flags(int(user["id"])) if (role != "admin" and eff_wh is None) else {}
        warehouses = []
        for w in await (db.list_warehouses(include_quarantine=True) if (eff_wh is not None and "WH-RTN" in eff_wh) else db.list_warehouses()):
            if role == "admin":
                f = {"can_receive": True, "can_deduct": True, "can_transfer": True}
            elif eff_wh is not None:
                acts = eff_wh.get(str(w["code"]).upper())
                if not acts or not any(acts.values()):
                    continue
                f = {"can_receive": p_recv and bool(acts.get("receive")),
                     "can_deduct": p_ded and bool(acts.get("deduct")),
                     "can_transfer": p_xfer and bool(acts.get("transfer_out"))}
            elif role == "warehouse":
                wf = flags.get(w["code"], {})
                f = {"can_receive": p_recv and bool(wf.get("can_receive")),
                     "can_deduct": p_ded and bool(wf.get("can_deduct")),
                     "can_transfer": p_xfer and bool(wf.get("can_deduct") or wf.get("can_transfer"))}
            elif role == "sales":
                wf = flags.get(w["code"])
                if not wf:
                    continue
                f = {"can_receive": p_recv, "can_deduct": p_ded and bool(wf.get("can_deduct")),
                     "can_transfer": p_xfer}
            else:
                wf = flags.get(w["code"]) or {}
                f = {"can_receive": p_recv and bool(wf), "can_deduct": p_ded and bool(wf),
                     "can_transfer": p_xfer and bool(wf)}
            warehouses.append({"code": w["code"], "name": w["name"], **f})
        return {
            "canReceive": p_recv and any(w["can_receive"] for w in warehouses),
            "canDeduct": p_ded and any(w["can_deduct"] for w in warehouses),
            "canAdjust": permissions.can(user, "stock.adjust"),
            "canTransfer": p_xfer and any(w["can_transfer"] for w in warehouses),
            "canEditProducts": bool(perms["can_edit_products"]),
            "canDeleteProducts": bool(perms["can_delete_products"]),
            "warehouses": warehouses,
        }

    def _scan_html(request: Request) -> HTMLResponse:
        s: Settings = request.app.state.settings
        html = (STATIC_DIR / "liff-scan.html").read_text(encoding="utf-8")
        injected = json.dumps(s.liff_id or "").replace("</", "<\\/")
        html = html.replace('"__LIFF_ID__"', injected)
        return HTMLResponse(html, headers=LIFF_SCAN_PAGE_HEADERS)

    @app.get("/liff/scan", response_class=HTMLResponse)
    async def liff_scan_page(request: Request) -> HTMLResponse:
        return _scan_html(request)

    @app.get("/liff/login/scan", response_class=HTMLResponse)
    async def liff_scan_page_under_login(request: Request) -> HTMLResponse:
        # LIFF additional-path form: endpoint URL is /liff/login, so liff.line.me/<id>/scan lands here
        return _scan_html(request)

    # ---------------------------------------------------------- UO-39: Field-sales GPS attendance
    def _attendance_html(request: Request) -> HTMLResponse:
        s: Settings = request.app.state.settings
        html = (STATIC_DIR / "liff-attendance.html").read_text(encoding="utf-8")
        injected = json.dumps(s.liff_id or "").replace("</", "<\\/")
        html = html.replace('"__LIFF_ID__"', injected)
        return HTMLResponse(html, headers=LIFF_ATTENDANCE_PAGE_HEADERS)

    @app.get("/liff/attendance", response_class=HTMLResponse)
    async def liff_attendance_page(request: Request) -> HTMLResponse:
        return _attendance_html(request)

    @app.get("/liff/login/attendance", response_class=HTMLResponse)
    async def liff_attendance_page_under_login(request: Request) -> HTMLResponse:
        # LIFF additional-path form: endpoint URL is /liff/login, so liff.line.me/<id>/attendance lands here
        return _attendance_html(request)

    @app.get("/admin/attendance", response_class=HTMLResponse)
    async def admin_attendance_page() -> HTMLResponse:
        return HTMLResponse((STATIC_DIR / "admin-attendance.html").read_text(encoding="utf-8"), headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/api/attendance/me")
    async def attendance_me(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        await permissions.ensure_loaded()
        can_checkin = permissions.can(user, "attendance.checkin")
        s: Settings = request.app.state.settings
        token, exp = attendance.create_checkin_token(s.action_signing_secret, int(user["id"])) if can_checkin else ("", 0)
        today_iso = attendance.now_bkk().date().isoformat()
        today_recs = await attendance.list_checkins(
            user_id=int(user["id"]), date_from=today_iso, date_to=today_iso, include_voided=False, limit=50
        )
        return JSONResponse({
            "ok": True,
            "authMode": mode,
            "user": {
                "id": int(user["id"]),
                "username": user["username"],
                "fullName": user.get("full_name") or user["username"],
                "role": user["role"],
                "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]), "groupLabel": permissions.user_group_label(user),
            },
            "canCheckin": can_checkin,
            "checkinToken": token,
            "tokenExpiresAt": exp,
            "maxAccuracyM": attendance.MAX_ACCURACY_M,
            "minPhotos": attendance.MIN_PHOTOS,
            "maxPhotos": attendance.MAX_PHOTOS,
            "todayRecords": today_recs,
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/attendance/checkin")
    async def attendance_checkin_submit(
        payload: AttendanceCheckinRequest,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        user, _mode = await require_scan_user(request, authorization)
        await permissions.ensure_loaded()
        if not permissions.can(user, "attendance.checkin"):
            raise _admin_error(403, "บัญชีของคุณไม่มีสิทธิ์ลงเวลา / เช็คอิน (ผู้ดูแลระบบปิดสิทธิ์ไว้)")
        s: Settings = request.app.state.settings
        try:
            rec = await attendance.record_checkin(
                user=user,
                settings=s,
                token=payload.token,
                checkin_type=payload.checkin_type,
                lat=payload.lat,
                lng=payload.lng,
                accuracy_m=payload.accuracy_m,
                photos_b64=payload.photos,
                client_ts=payload.client_ts,
                customer_name=payload.customer_name,
                note=payload.note,
                ip=request.client.host if request.client else None,
                ua=request.headers.get("user-agent"),
            )
        except attendance.AttendanceError as exc:
            raise _admin_error(exc.status_code, exc.message) from exc
        except storage.StorageError as exc:
            raise _admin_error(502, exc.message) from exc

        # Push LINE confirmation to user + notification to admins (never fails the check-in)
        line: LineClient | None = getattr(request.app.state, "line", None) or _LINE_CLIENT.get("client")
        if line is not None and hasattr(line, "push_message"):
            user_lid = str(user.get("line_user_id") or "").strip()
            if user_lid:
                try:
                    await line.push_message(user_lid, [flex.attendance_confirmation_card(rec, is_admin_alert=False)])
                except Exception:
                    log.exception("attendance user push failed")
            try:
                admin_lids = await attendance.list_admin_line_ids(exclude_user_id=int(user["id"]))
                if admin_lids:
                    alert_msg = flex.attendance_confirmation_card(rec, is_admin_alert=True)
                    for alid in admin_lids:
                        try:
                            await line.push_message(alid, [alert_msg])
                        except Exception:
                            log.debug("attendance admin push failed for %s", alid)
            except Exception:
                log.exception("attendance admin notify failed")

        next_token, next_exp = attendance.create_checkin_token(s.action_signing_secret, int(user["id"]))
        return JSONResponse({
            "ok": True,
            "record": rec,
            "nextCheckinToken": next_token,
            "tokenExpiresAt": next_exp,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/attendance/my-history")
    async def attendance_my_history(
        request: Request,
        date_from: str | None = None,
        date_to: str | None = None,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        user, _mode = await require_scan_user(request, authorization)
        recs = await attendance.list_checkins(
            user_id=int(user["id"]),
            date_from=(date_from or "").strip() or None,
            date_to=(date_to or "").strip() or None,
            include_voided=False,
            limit=200,
        )
        return JSONResponse({
            "ok": True,
            "records": recs,
            "dailySummary": attendance.build_daily_summary(recs),
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/attendance")
    async def admin_attendance_list(
        request: Request,
        date_from: str | None = None,
        date_to: str | None = None,
        user_id: int | None = None,
        area: str | None = None,
        checkin_type: str | None = None,
        flagged_only: bool = False,
        include_voided: bool = False,
    ) -> JSONResponse:
        await require_admin(request)
        recs = await attendance.list_checkins(
            date_from=(date_from or "").strip() or None,
            date_to=(date_to or "").strip() or None,
            user_id=user_id,
            area=(area or "").strip() or None,
            checkin_type=(checkin_type or "").strip() or None,
            flagged_only=flagged_only,
            include_voided=include_voided,
            limit=1000,
        )
        daily = attendance.build_daily_summary(recs)
        active_recs = [r for r in recs if not r.get("voided")]
        users_all = await db.fetch_all("SELECT id, username, full_name, role FROM users ORDER BY id ASC")
        stats = {
            "total": len(active_recs),
            "bkkMetro": sum(1 for r in active_recs if r.get("area") == "bkk_metro"),
            "upcountry": sum(1 for r in active_recs if r.get("area") == "upcountry"),
            "flagged": sum(1 for r in active_recs if (r.get("flags") or [])),
            "uniqueUsers": len({int(r["user_id"]) for r in active_recs}),
            "voided": sum(1 for r in recs if r.get("voided")),
        }
        await permissions.ensure_loaded()
        return JSONResponse({
            "ok": True,
            "records": recs,
            "dailySummary": daily,
            "stats": stats,
            "users": [
                {"id": int(u["id"]), "username": u["username"], "fullName": u.get("full_name") or u["username"], "role": u["role"], "groupLabel": permissions.user_group_display(u)}
                for u in users_all
            ],
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/attendance/{att_id}/void")
    async def admin_attendance_void(att_id: str, payload: AttendanceVoidRequest, request: Request) -> JSONResponse:
        admin = await require_admin(request)
        try:
            updated = await attendance.void_checkin(att_id.strip(), admin, payload.reason)
        except attendance.AttendanceError as exc:
            raise _admin_error(exc.status_code, exc.message) from exc
        return JSONResponse({"ok": True, "record": updated}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/export/attendance")
    async def admin_attendance_export(
        request: Request,
        format: str = "csv",
        date_from: str | None = None,
        date_to: str | None = None,
        user_id: int | None = None,
        area: str | None = None,
        checkin_type: str | None = None,
        flagged_only: bool = False,
        include_voided: bool = False,
    ) -> Response:
        await require_admin(request)
        recs = await attendance.list_checkins(
            date_from=(date_from or "").strip() or None,
            date_to=(date_to or "").strip() or None,
            user_id=user_id,
            area=(area or "").strip() or None,
            checkin_type=(checkin_type or "").strip() or None,
            flagged_only=flagged_only,
            include_voided=include_voided,
            limit=2000,
        )
        headers, rows = attendance.export_headers_and_rows(recs)
        stamp = attendance.now_bkk().strftime("%Y%m%d")
        if (format or "").lower() == "xlsx":
            body = exports.to_xlsx("Attendance", headers, rows)
            return Response(
                content=body,
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={
                    "Content-Disposition": f'attachment; filename="attendance-{stamp}.xlsx"',
                    "Cache-Control": "no-store",
                },
            )
        body = exports.to_csv(headers, rows)
        return Response(
            content=body,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="attendance-{stamp}.csv"',
                "Cache-Control": "no-store",
            },
        )



    # ---------------------------------------------------------- UO-43: Sales Trip Plans (Calendar)
    def _liff_html(request: Request, filename: str) -> HTMLResponse:
        s: Settings = request.app.state.settings
        html = (STATIC_DIR / filename).read_text(encoding="utf-8")
        injected = json.dumps(s.liff_id or "").replace("</", "<\\/")
        html = html.replace('"__LIFF_ID__"', injected)
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/liff/trips", response_class=HTMLResponse)
    @app.get("/liff/login/trips", response_class=HTMLResponse)
    @app.get("/admin/trips", response_class=HTMLResponse)
    @app.get("/trips", response_class=HTMLResponse)
    async def trips_page(request: Request) -> HTMLResponse:
        return _liff_html(request, "liff-trip-plan.html")

    @app.get("/api/trips/me")
    async def trips_me(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        await permissions.ensure_loaded()
        can_own = permissions.can(user, "trips.own")
        can_all = permissions.can(user, "trips.view_all")
        if not (can_own or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ใช้งานแผนเดินทาง")
        staff: list[dict[str, Any]] = []
        groups: list[dict[str, str]] = []
        if can_all:
            users = await db.fetch_all("SELECT id, username, full_name, role, is_active FROM users WHERE is_active ORDER BY id")
            for u in users:
                if u.get("is_active"):
                    g = sales_suite.trip_user_group(dict(u))
                    staff.append({"id": int(u["id"]), "username": u["username"],
                                  "full_name": u.get("full_name") or u["username"], "role": u["role"], "groupLabel": permissions.user_group_display(u),
                                  "group": g["key"], "groupName": g["name"]})
            groups = sales_suite.trip_groups()
        return JSONResponse({
            "ok": True,
            "authMode": mode,
            "user": {
                "id": int(user["id"]),
                "username": user["username"],
                "fullName": user.get("full_name") or user["username"],
                "role": user["role"], "groupLabel": permissions.user_group_label(user),
            },
            "canOwn": can_own,
            "canViewAll": can_all,
            "today": sales_suite.today_bkk_str(),
            "staff": staff,
            "groups": groups,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/trips")
    async def trips_list(
        request: Request,
        date_from: str | None = None,
        date_to: str | None = None,
        user_id: int | None = None,
        group: str | None = None,
        include_cancelled: bool = True,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        user, _ = await require_scan_user(request, authorization)
        await permissions.ensure_loaded()
        can_own = permissions.can(user, "trips.own")
        can_all = permissions.can(user, "trips.view_all")
        if not (can_own or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ดูแผนเดินทาง")
        if not can_all and (group or "").strip() not in ("", "all"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์กรองแผนเดินทางตามกลุ่ม / ตำแหน่ง")
        target_uid = user_id if can_all else int(user["id"])
        data = await sales_suite.list_trip_plans(
            date_from=(date_from or "").strip()[:10] or None,
            date_to=(date_to or "").strip()[:10] or None,
            user_id=target_uid,
            include_cancelled=include_cancelled,
            enrich_attendance=True,
        )
        if can_all:
            try:
                data = await sales_suite.filter_trip_plans_by_group(data, group)
            except sales_suite.SalesSuiteError as e:
                raise _admin_error(e.status_code, e.message) from None
        return JSONResponse({"ok": True, **data}, headers={"Cache-Control": "no-store"})

    @app.post("/api/trips")
    async def trips_create(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        if mode == "web":
            _check_admin_csrf(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "trips.own"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์สร้างแผนเดินทาง")
        try:
            body = await request.json()
            rec = await sales_suite.create_trip_plan(user, body if isinstance(body, dict) else {})
        except sales_suite.SalesSuiteError as e:
            raise _admin_error(e.status_code, e.message) from None
        return JSONResponse({"ok": True, "plan": rec}, status_code=201, headers={"Cache-Control": "no-store"})

    @app.put("/api/trips/{plan_id}")
    async def trips_update(plan_id: str, request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        if mode == "web":
            _check_admin_csrf(request)
        await permissions.ensure_loaded()
        can_own = permissions.can(user, "trips.own")
        can_all = permissions.can(user, "trips.view_all")
        if not (can_own or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์แก้ไขแผนเดินทาง")
        try:
            body = await request.json()
            rec = await sales_suite.update_trip_plan(plan_id, user, body if isinstance(body, dict) else {}, is_manager=can_all)
        except sales_suite.SalesSuiteError as e:
            raise _admin_error(e.status_code, e.message) from None
        return JSONResponse({"ok": True, "plan": rec}, headers={"Cache-Control": "no-store"})

    @app.post("/api/trips/{plan_id}/cancel")
    async def trips_cancel(plan_id: str, request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        if mode == "web":
            _check_admin_csrf(request)
        await permissions.ensure_loaded()
        can_own = permissions.can(user, "trips.own")
        can_all = permissions.can(user, "trips.view_all")
        if not (can_own or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ยกเลิกแผนเดินทาง")
        try:
            rec = await sales_suite.cancel_trip_plan(plan_id, user, is_manager=can_all)
        except sales_suite.SalesSuiteError as e:
            raise _admin_error(e.status_code, e.message) from None
        return JSONResponse({"ok": True, "plan": rec}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/export/trips")
    async def admin_trips_export(
        request: Request,
        format: str = "csv",
        date_from: str | None = None,
        date_to: str | None = None,
        user_id: int | None = None,
        group: str | None = None,
    ) -> Response:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "trips.view_all"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ส่งออกแผนเดินทาง")
        data = await sales_suite.list_trip_plans(
            date_from=(date_from or "").strip()[:10] or None,
            date_to=(date_to or "").strip()[:10] or None,
            user_id=user_id,
            include_cancelled=True,
            enrich_attendance=True,
        )
        try:
            data = await sales_suite.filter_trip_plans_by_group(data, group)
        except sales_suite.SalesSuiteError as e:
            raise _admin_error(e.status_code, e.message) from None
        headers, rows = sales_suite.trip_plans_export_rows(data["plans"])
        stamp = sales_suite.now_bkk().strftime("%Y%m%d")
        if (format or "").lower() == "xlsx":
            return Response(
                content=exports.to_xlsx("TripPlans", headers, rows),
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": f'attachment; filename="trip-plans-{stamp}.xlsx"', "Cache-Control": "no-store"},
            )
        return Response(
            content=exports.to_csv(headers, rows),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="trip-plans-{stamp}.csv"', "Cache-Control": "no-store"},
        )

    # ---------------------------------------------------------- Promotions (สินค้าโปรโมชั่น)
    @app.get("/admin/promotions", response_class=HTMLResponse)
    @app.get("/liff/promotions", response_class=HTMLResponse)
    @app.get("/liff/login/promotions", response_class=HTMLResponse)
    @app.get("/promotions", response_class=HTMLResponse)
    async def promotions_page(request: Request) -> HTMLResponse:
        return _liff_html(request, "admin-promotions.html")

    @app.get("/api/promotions")
    async def promotions_list_api(
        request: Request,
        active_only: bool = False,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        user, _ = await require_scan_user(request, authorization)
        await permissions.ensure_loaded()
        can_view = permissions.can(user, "promo.view")
        can_manage = permissions.can(user, "promo.manage")
        if not (can_view or can_manage):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ดูสินค้าโปรโมชั่น")
        allowed_wh_ids, _ = await _sales_warehouse_scope(user)
        can_cost = permissions.can(user, "cost.view")
        promos = await sales_suite.list_promotions(
            active_only=active_only if can_manage else True,
            allowed_warehouse_ids=allowed_wh_ids,
            can_view_cost=can_cost,
        )
        usage = await sales_suite.get_monthly_push_usage() if can_manage else None
        promo_recipients = 0
        if can_manage:
            all_line = await db.list_active_line_users()
            promo_recipients = sum(1 for u in all_line if permissions.can(u, "promo.view"))
        return JSONResponse({
            "ok": True,
            "user": {"id": int(user["id"]), "username": user["username"], "fullName": user.get("full_name") or user["username"], "role": user["role"], "groupLabel": permissions.user_group_label(user)},
            "canManage": can_manage,
            "promotions": promos,
            "promoRecipients": promo_recipients,
            "usage": usage,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/promotions/products")
    async def promotions_products_picker(
        request: Request,
        search: str | None = None,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        user, _ = await require_scan_user(request, authorization)
        await permissions.ensure_loaded()
        if not permissions.can(user, "promo.manage"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์จัดการโปรโมชั่น")
        rows = await db.list_products_admin(search=search, category_id=None, missing_image=False, include_inactive=False, limit=150)
        items = [
            {
                "id": int(r["id"]),
                "sku": r["sku"],
                "name": r["name"],
                "category_name": r.get("category_name") or "",
                "unit": r.get("unit") or "",
                "sale_price": float(r.get("sale_price") or 0),
                "thumbnail_url": r.get("thumbnail_url") or r.get("image_url") or "",
            }
            for r in rows
        ]
        return JSONResponse({"ok": True, "products": items}, headers={"Cache-Control": "no-store"})

    @app.post("/api/promotions")
    async def promotions_create_api(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        if mode == "web":
            _check_admin_csrf(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "promo.manage"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์สร้างโปรโมชั่น")
        try:
            body = await request.json()
            rec = await sales_suite.create_promotion(user, body if isinstance(body, dict) else {})
        except sales_suite.SalesSuiteError as e:
            raise _admin_error(e.status_code, e.message) from None
        return JSONResponse({"ok": True, "promotion": rec}, status_code=201, headers={"Cache-Control": "no-store"})

    @app.put("/api/promotions/{promo_id}")
    async def promotions_update_api(promo_id: str, request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        if mode == "web":
            _check_admin_csrf(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "promo.manage"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์แก้ไขโปรโมชั่น")
        try:
            body = await request.json()
            rec = await sales_suite.update_promotion(promo_id, user, body if isinstance(body, dict) else {})
        except sales_suite.SalesSuiteError as e:
            raise _admin_error(e.status_code, e.message) from None
        return JSONResponse({"ok": True, "promotion": rec}, headers={"Cache-Control": "no-store"})

    @app.post("/api/promotions/{promo_id}/end")
    async def promotions_end_api(promo_id: str, request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        if mode == "web":
            _check_admin_csrf(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "promo.manage"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์จบโปรโมชั่น")
        try:
            rec = await sales_suite.end_promotion(promo_id, user)
        except sales_suite.SalesSuiteError as e:
            raise _admin_error(e.status_code, e.message) from None
        return JSONResponse({"ok": True, "promotion": rec}, headers={"Cache-Control": "no-store"})

    @app.post("/api/promotions/{promo_id}/push")
    async def promotions_push_now_api(promo_id: str, request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        if mode == "web":
            _check_admin_csrf(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "promo.manage"):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ส่งแจ้งเตือนโปรโมชั่น")
        s: Settings = request.app.state.settings
        base = _web_base(s) or ""
        try:
            res = await sales_suite.send_promo_blast(promo_id, user, request.app.state.line, base_url=base)
        except sales_suite.SalesSuiteError as e:
            raise _admin_error(e.status_code, e.message) from None
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    # ---------------------------------------------------------- UO-44: Daily 09:24 Sales-Motivation LINE Push
    @app.get("/admin/sales-push", response_class=HTMLResponse)
    async def admin_sales_push_page() -> HTMLResponse:
        return HTMLResponse(
            (STATIC_DIR / "admin-sales-push.html").read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/api/admin/sales-push/settings")
    async def admin_sales_push_get(request: Request) -> JSONResponse:
        user = await require_admin(request)
        await permissions.ensure_loaded()
        cfg = await sales_suite.get_push_settings()
        usage = await sales_suite.get_monthly_push_usage()
        history = await sales_suite.list_push_history(limit=40)
        groups = [
            {"id": r, "label": permissions.role_label(r), "builtin": True}
            for r in permissions.ROLES
        ]
        for gid, ginfo in (permissions.list_custom_groups() if hasattr(permissions, "list_custom_groups") else {}).items():
            groups.append({"id": gid, "label": ginfo.get("name") or gid, "builtin": False})
        s: Settings = request.app.state.settings
        base = _web_base(s) or ""
        full_user = await db.get_user_by_id(int(user["id"])) if hasattr(db, "get_user_by_id") else None
        has_line = bool((full_user or {}).get("line_user_id"))
        return JSONResponse({
            "ok": True,
            "user": {"id": int(user["id"]), "username": user["username"], "fullName": user.get("full_name") or user["username"], "role": user["role"], "groupLabel": permissions.user_group_label(user), "hasLineLinked": has_line},
            "settings": cfg,
            "usage": usage,
            "history": history,
            "groups": groups,
            "cronUrl": f"{base.rstrip('/')}/cron/daily-sales-push" if base else "/cron/daily-sales-push",
            "defaultQuotes": sales_suite.DEFAULT_QUOTES,
        }, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/sales-push/settings")
    async def admin_sales_push_put(request: Request) -> JSONResponse:
        user = await require_admin(request)
        _check_admin_csrf(request)
        try:
            body = await request.json()
            cfg = await sales_suite.save_push_settings(user, body if isinstance(body, dict) else {})
        except sales_suite.SalesSuiteError as e:
            raise _admin_error(e.status_code, e.message) from None
        usage = await sales_suite.get_monthly_push_usage()
        return JSONResponse({"ok": True, "settings": cfg, "usage": usage}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/sales-push/test")
    async def admin_sales_push_test(request: Request) -> JSONResponse:
        user = await require_admin(request)
        _check_admin_csrf(request)
        full_user = await db.fetch_one(
            "SELECT id, username, full_name, role, line_user_id, is_active FROM users WHERE id = %s",
            (int(user["id"]),),
        )
        if not full_user or not (full_user.get("line_user_id") or "").strip():
            raise _admin_error(400, "บัญชีผู้ดูแลของคุณยังไม่ได้เชื่อมต่อ LINE กรุณาเชื่อมบัญชีผ่าน LIFF ก่อนส่งทดสอบ")
        s: Settings = request.app.state.settings
        base = _web_base(s) or ""
        res = await sales_suite.run_daily_sales_push(
            request.app.state.line,
            trigger="test",
            force_test_user=full_user,
            base_url=base,
        )
        usage = await sales_suite.get_monthly_push_usage()
        return JSONResponse({**res, "usage": usage}, headers={"Cache-Control": "no-store"})

    @app.get("/cron/daily-sales-push")
    @app.post("/cron/daily-sales-push")
    async def cron_daily_sales_push(request: Request) -> JSONResponse:
        s: Settings = request.app.state.settings
        base = _web_base(s) or ""
        res = await sales_suite.run_daily_sales_push(
            request.app.state.line,
            trigger="cron",
            base_url=base,
        )
        rem_res = await secretary.run_due_reminders(request.app.state.line, trigger="cron")
        purge_res = await chat_archive.purge_expired_archives(s)
        return JSONResponse({**res, "reminders": rem_res, "archive_purge": purge_res}, headers={"Cache-Control": "no-store"})

    @app.get("/cron/reminders")
    @app.post("/cron/reminders")
    async def cron_reminders(request: Request) -> JSONResponse:
        res = await secretary.run_due_reminders(request.app.state.line, trigger="cron")
        purge_res = await chat_archive.purge_expired_archives(request.app.state.settings)
        return JSONResponse({**res, "archive_purge": purge_res}, headers={"Cache-Control": "no-store"})

    @app.get("/cron/backup")
    @app.post("/cron/backup")
    async def cron_backup(request: Request, force: bool = False) -> JSONResponse:
        res = await backup_system.run_weekly_cron_backup(request.app.state.settings, force=force)
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    # -------------------------------------------------------------- UO-67: LINE Chat Archive & Backup System
    async def _require_session_user_uo67(request: Request) -> dict[str, Any]:
        token = request.cookies.get(ADMIN_COOKIE)
        user = None
        if token and len(token) <= 256:
            try:
                user = await db.get_web_session_user(hash_token(token))
            except Exception:
                user = None
        if not user or not user.get("is_active", True):
            raise HTTPException(status_code=401, detail="กรุณาเข้าสู่ระบบก่อนใช้งาน")
        return user

    async def _require_archive_user(request: Request) -> dict[str, Any]:
        user = await _require_session_user_uo67(request)
        await permissions.ensure_loaded()
        if user.get("role") != "admin" and not permissions.can(user, "chat.archive.view"):
            raise HTTPException(status_code=403, detail="⛔ บัญชีนี้ไม่มีสิทธิ์ดูคลังแชท (chat.archive.view)")
        return user

    async def _require_strict_admin_uo67(request: Request) -> dict[str, Any]:
        user = await _require_session_user_uo67(request)
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="⛔ เฉพาะผู้ดูแลระบบ (admin) เท่านั้น")
        return user

    @app.get("/admin/chat-archive", response_class=HTMLResponse)
    async def admin_chat_archive_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-chat-archive.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/api/chat-archive/search")
    async def api_chat_archive_search(
        request: Request,
        group_id: str | None = None,
        sender: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        keyword: str | None = None,
        msg_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> JSONResponse:
        user = await _require_archive_user(request)
        try:
            res = await chat_archive.search_messages(
                user,
                group_id=group_id or None,
                sender=sender or None,
                date_from=date_from or None,
                date_to=date_to or None,
                keyword=keyword or None,
                msg_type=msg_type or None,
                limit=limit,
                offset=offset,
            )
        except chat_archive.ChatArchiveError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        usage = await chat_archive.get_storage_usage() if user.get("role") == "admin" else None
        return JSONResponse(
            {"ok": True, **res, "is_admin": user.get("role") == "admin", "usage": usage},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/chat-archive/media/{archive_id}")
    async def api_chat_archive_media(
        archive_id: str,
        request: Request,
        kind: str = "full",
        download: int = 0,
        format: str = "redirect",
    ) -> Response:
        user = await _require_archive_user(request)
        item = await chat_archive.get_archive_item(archive_id)
        if not item:
            raise HTTPException(status_code=404, detail="ไม่พบไฟล์ในคลังแชท")
        try:
            await chat_archive.check_item_access(user, item)
        except chat_archive.ChatArchiveError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None

        obj_path = item.get("thumb_path") if kind == "thumb" and item.get("thumb_path") else item.get("storage_path")
        if not obj_path:
            raise HTTPException(status_code=404, detail="ไฟล์นี้ไม่ได้จัดเก็บใน Storage")

        client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "-").split(",")[0].strip()
        action = "download_media" if download else ("view_thumb" if kind == "thumb" else "view_media")
        await chat_archive.record_audit(action, user, archive_id=archive_id, group_id=item.get("group_id"), ip=client_ip)

        dl_name = (item.get("file_name") or f"{archive_id}") if download else None
        try:
            signed_url = await storage.create_signed_url(
                request.app.state.settings,
                obj_path,
                expires_in=chat_archive.SIGNED_URL_EXPIRES_SECONDS,
                bucket=item.get("storage_bucket"),
                download=dl_name,
            )
        except storage.StorageError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from None

        if format == "json":
            return JSONResponse(
                {"ok": True, "url": signed_url, "expires_in": chat_archive.SIGNED_URL_EXPIRES_SECONDS},
                headers={"Cache-Control": "no-store"},
            )
        return Response(status_code=302, headers={"Location": signed_url, "Cache-Control": "no-store"})

    @app.get("/api/chat-archive/config")
    async def api_chat_archive_config(request: Request) -> JSONResponse:
        await _require_strict_admin_uo67(request)
        await permissions.ensure_loaded()
        groups = await chat_archive.list_group_configs()
        dms = await chat_archive.list_dm_configs()
        usage = await chat_archive.get_storage_usage()
        audit = await chat_archive.list_audit(100)
        perm_groups = permissions.list_groups() if hasattr(permissions, "list_groups") else []
        users_rows = await db.fetch_all("SELECT id, username, full_name, role, is_active FROM users ORDER BY id ASC")
        return JSONResponse(
            {
                "ok": True,
                "groups": groups,
                "dms": dms,
                "usage": usage,
                "audit": audit,
                "perm_groups": perm_groups,
                "users": [dict(u) for u in (users_rows or [])],
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.put("/api/chat-archive/groups/{group_id}")
    async def api_chat_archive_save_group(group_id: str, request: Request) -> JSONResponse:
        user = await _require_strict_admin_uo67(request)
        _check_admin_csrf(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง")
        try:
            cfg, pushed = await chat_archive.save_group_config(
                group_id, body, user, line=request.app.state.line, send_pdpa_push=True
            )
        except chat_archive.ChatArchiveError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "group": cfg, "pdpa_pushed": pushed}, headers={"Cache-Control": "no-store"})

    @app.put("/api/chat-archive/dm/{user_id}")
    async def api_chat_archive_save_dm(user_id: int, request: Request) -> JSONResponse:
        user = await _require_strict_admin_uo67(request)
        _check_admin_csrf(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง")
        try:
            cfg = await chat_archive.save_dm_config(user_id, body, user)
        except chat_archive.ChatArchiveError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "dm": cfg}, headers={"Cache-Control": "no-store"})

    @app.post("/api/chat-archive/purge")
    async def api_chat_archive_purge(request: Request) -> JSONResponse:
        await _require_strict_admin_uo67(request)
        _check_admin_csrf(request)
        res = await chat_archive.purge_expired_archives(request.app.state.settings)
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    @app.get("/api/chat-archive/audit")
    async def api_chat_archive_audit(request: Request, limit: int = 100) -> JSONResponse:
        await _require_strict_admin_uo67(request)
        return JSONResponse({"ok": True, "items": await chat_archive.list_audit(limit)}, headers={"Cache-Control": "no-store"})

    @app.get("/admin/backup", response_class=HTMLResponse)
    async def admin_backup_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-backup.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/api/admin/backup/list")
    async def api_backup_list(request: Request) -> JSONResponse:
        await _require_strict_admin_uo67(request)
        items = await backup_system.list_backups()
        return JSONResponse(
            {"ok": True, "items": items, "status": backup_system.get_job_status(), "max_keep": backup_system.MAX_KEEP_BACKUPS},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/admin/backup/status")
    async def api_backup_status(request: Request) -> JSONResponse:
        await _require_strict_admin_uo67(request)
        return JSONResponse({"ok": True, "status": backup_system.get_job_status()}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/backup/run")
    async def api_backup_run(request: Request, sync: int = 0) -> JSONResponse:
        user = await _require_strict_admin_uo67(request)
        _check_admin_csrf(request)
        if sync:
            try:
                meta = await backup_system.run_backup_now(request.app.state.settings, user, trigger="manual")
            except backup_system.BackupError as exc:
                raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
            return JSONResponse({"ok": True, "backup": meta, "status": backup_system.get_job_status()}, headers={"Cache-Control": "no-store"})
        res = backup_system.start_backup_background(request.app.state.settings, user, trigger="manual")
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/backup/{backup_id}/download")
    async def api_backup_download(backup_id: str, request: Request) -> Response:
        await _require_strict_admin_uo67(request)
        items = await backup_system.list_backups()
        target = next((x for x in items if x.get("backup_id") == backup_id), None)
        if not target:
            raise HTTPException(status_code=404, detail="ไม่พบไฟล์สำรองนี้")
        fname = str(target.get("filename") or f"{backup_id}.zip")
        if target.get("storage_path") and getattr(request.app.state.settings, "storage_upload_enabled", False):
            try:
                signed = await storage.create_signed_url(
                    request.app.state.settings,
                    target["storage_path"],
                    expires_in=300,
                    bucket=target.get("storage_bucket"),
                    download=fname,
                )
                return Response(status_code=302, headers={"Location": signed, "Cache-Control": "no-store"})
            except storage.StorageError:
                pass
        lp = backup_system.LOCAL_BACKUP_DIR / f"{backup_id}.zip"
        if not lp.is_file():
            raise HTTPException(status_code=404, detail="ไม่พบไฟล์สำรองในพื้นที่จัดเก็บ")
        return Response(
            lp.read_bytes(),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-store",
            },
        )

    @app.delete("/api/admin/backup/{backup_id}")
    async def api_backup_delete(backup_id: str, request: Request) -> JSONResponse:
        user = await _require_strict_admin_uo67(request)
        _check_admin_csrf(request)
        try:
            await backup_system.delete_backup(backup_id, request.app.state.settings, user)
        except backup_system.BackupError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "deleted": backup_id}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/backup/validate")
    async def api_backup_validate(request: Request) -> JSONResponse:
        await _require_strict_admin_uo67(request)
        _check_admin_csrf(request)
        data = await request.body()
        try:
            report = backup_system.validate_backup_zip(data)
        except backup_system.BackupError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse(report, headers={"Cache-Control": "no-store"})

    # -------------------------------------------------------------- UO-68: POS Cash Sales, Receipts & Full Tax Invoice
    async def _require_pos_user(request: Request, *feats: str) -> dict[str, Any]:
        user = await _require_session_user_uo67(request)
        await permissions.ensure_loaded()
        if user.get("role") == "admin":
            return user
        if not feats or any(permissions.can(user, f) for f in feats):
            return user
        raise HTTPException(status_code=403, detail="⛔ บัญชีนี้ไม่มีสิทธิ์ใช้งานระบบขายหน้าร้าน POS")

    # ------------------------------------------------------------------ UO-69: Multi-Company Bill Headers
    async def _require_company_admin(request: Request) -> dict[str, Any]:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if user.get("role") == "admin" or permissions.can(user, "companies.manage"):
            return user
        raise HTTPException(status_code=403, detail="⛔ บัญชีนี้ไม่มีสิทธิ์จัดการหัวบิลบริษัท")

    @app.get("/admin/companies", response_class=HTMLResponse)
    async def admin_companies_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-companies.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/api/admin/companies")
    async def api_companies_list(request: Request, include_inactive: int = 0) -> JSONResponse:
        await _logistics_session_user(request)
        await companies.ensure_loaded()
        rows = companies.list_companies(include_inactive=bool(include_inactive))
        return JSONResponse({"ok": True, "companies": rows}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/companies")
    async def api_companies_upsert(request: Request) -> JSONResponse:
        user = await _require_company_admin(request)
        body = await request.json()
        try:
            comp = await companies.upsert_company(body if isinstance(body, dict) else {}, user)
        except companies.CompanyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "company": comp}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/companies/{company_id}/default")
    async def api_companies_set_default(company_id: str, request: Request) -> JSONResponse:
        user = await _require_company_admin(request)
        try:
            comp = await companies.set_default_company(company_id, user)
        except companies.CompanyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "company": comp}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/companies/{company_id}/toggle")
    async def api_companies_toggle(company_id: str, request: Request) -> JSONResponse:
        user = await _require_company_admin(request)
        body = await request.json()
        try:
            comp = await companies.toggle_company_active(company_id, bool((body or {}).get("is_active", True)), user)
        except companies.CompanyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "company": comp}, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------ UO-69: Wholesale ERP
    async def _require_ws_user(request: Request, *feats: str) -> dict[str, Any]:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if user.get("role") == "admin":
            return user
        if not feats or any(permissions.can(user, f) for f in feats):
            return user
        raise HTTPException(status_code=403, detail="⛔ บัญชีนี้ไม่มีสิทธิ์ใช้งานระบบขายส่ง")

    @app.get("/admin/wholesale", response_class=HTMLResponse)
    async def admin_wholesale_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-wholesale.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/api/admin/wholesale/dashboard")
    async def api_ws_dashboard(request: Request, company_id: str | None = None) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        dash = await wholesale.ar_dashboard(company_id=company_id)
        return JSONResponse({"ok": True, "dashboard": dash}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/customers")
    async def api_ws_customers_list(request: Request, q: str | None = None, include_inactive: int = 0) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        rows = await wholesale.list_customers(q=q, include_inactive=bool(include_inactive))
        return JSONResponse({"ok": True, "customers": rows}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/wholesale/customers")
    async def api_ws_customers_upsert(request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.manage")
        body = await request.json()
        try:
            cust = await wholesale.upsert_customer(body if isinstance(body, dict) else {}, user)
        except wholesale.WholesaleError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "customer": cust}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/catalog")
    async def api_ws_catalog(request: Request, warehouse_code: str | None = None, customer_id: str | None = None, q: str | None = None) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        items = await wholesale.wholesale_catalog(warehouse_code=warehouse_code, customer_id=customer_id, search=q)
        return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/price-tiers")
    async def api_ws_price_tiers_list(request: Request) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve")
        tiers = await wholesale.list_price_tiers()
        return JSONResponse({"ok": True, "tiers": list(tiers.values())}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/wholesale/price-tiers")
    async def api_ws_price_tiers_save(request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.approve")
        body = await request.json()
        try:
            rec = await wholesale.save_price_tier(body if isinstance(body, dict) else {}, user)
        except wholesale.WholesaleError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "tier": rec}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/orders")
    async def api_ws_orders_list(request: Request, customer_id: str | None = None, status: str | None = None) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        rows = await wholesale.list_orders(customer_id=customer_id, status=status)
        return JSONResponse({"ok": True, "orders": rows}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/wholesale/orders")
    async def api_ws_orders_create(request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.sell", "wholesale.approve")
        body = await request.json()
        try:
            order = await wholesale.create_order(body if isinstance(body, dict) else {}, user)
        except wholesale.WholesaleError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "order": order}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/wholesale/orders/from-quote/{quote_id}")
    async def api_ws_order_from_quote(quote_id: str, request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.sell", "wholesale.approve")
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            order = await wholesale.convert_quote_to_order(quote_id, body if isinstance(body, dict) else {}, user)
        except (wholesale.WholesaleError, quotes.QuoteError) as exc:
            status = getattr(exc, "status_code", getattr(exc, "status", 400))
            raise HTTPException(status_code=status, detail=getattr(exc, "message", str(exc))) from None
        return JSONResponse({"ok": True, "order": order}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/wholesale/orders/{order_id}/deliver")
    async def api_ws_order_deliver(order_id: str, request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.sell", "wholesale.approve")
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            deliv = await wholesale.create_delivery(order_id, body if isinstance(body, dict) else {}, user)
        except wholesale.WholesaleError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "delivery": deliv}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/deliveries")
    async def api_ws_deliveries_list(request: Request, order_id: str | None = None) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        rows = await wholesale.list_deliveries(order_id=order_id)
        return JSONResponse({"ok": True, "deliveries": rows}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/invoices")
    async def api_ws_invoices_list(request: Request, customer_id: str | None = None, status: str | None = None, company_id: str | None = None) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        rows = await wholesale.list_invoices(customer_id=customer_id, status=status, company_id=company_id)
        return JSONResponse({"ok": True, "invoices": rows}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/wholesale/invoices")
    async def api_ws_invoices_create(request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.sell", "wholesale.approve")
        body = await request.json()
        try:
            inv = await wholesale.create_invoice(body if isinstance(body, dict) else {}, user)
        except wholesale.WholesaleError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "invoice": inv}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/billings")
    async def api_ws_billings_list(request: Request, customer_id: str | None = None) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        rows = await wholesale.list_billing_notes(customer_id=customer_id)
        return JSONResponse({"ok": True, "billings": rows}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/wholesale/billings")
    async def api_ws_billings_create(request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.sell", "wholesale.approve")
        body = await request.json()
        try:
            bn = await wholesale.create_billing_note(body if isinstance(body, dict) else {}, user)
        except wholesale.WholesaleError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "billing": bn}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/receipts")
    async def api_ws_receipts_list(request: Request, customer_id: str | None = None) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        rows = await wholesale.list_receipts(customer_id=customer_id)
        return JSONResponse({"ok": True, "receipts": rows}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/wholesale/receipts")
    async def api_ws_receipts_create(request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.manage")
        body = await request.json()
        try:
            rec = await wholesale.record_payment(body if isinstance(body, dict) else {}, user)
        except wholesale.WholesaleError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "receipt": rec}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/notes")
    async def api_ws_notes_list(request: Request, note_type: str | None = None) -> JSONResponse:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        rows = await wholesale.list_notes(note_type=note_type)
        return JSONResponse({"ok": True, "notes": rows}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/wholesale/notes")
    async def api_ws_notes_create(request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.approve")
        body = await request.json()
        try:
            note = await wholesale.create_credit_debit_note(body if isinstance(body, dict) else {}, user)
        except wholesale.WholesaleError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "note": note}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/wholesale/pdf/{doc_type}/{doc_id}")
    async def api_ws_pdf(doc_type: str, doc_id: str, request: Request) -> Response:
        await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        dt = doc_type.lower()
        try:
            if dt == "so":
                data = await wholesale.get_order(doc_id)
                fname = data["order_no"]
            elif dt == "do":
                data = await wholesale.get_delivery(doc_id)
                fname = data["delivery_no"]
            elif dt == "inv":
                data = await wholesale.get_invoice(doc_id)
                fname = data["invoice_no"]
            elif dt == "bn":
                data = await wholesale.get_billing_note(doc_id)
                fname = data["billing_no"]
            elif dt == "rec":
                data = await wholesale.get_receipt(doc_id)
                fname = data["receipt_no"]
            elif dt in ("note", "cn", "dn"):
                data = await wholesale.get_note(doc_id)
                fname = data["note_no"]
            else:
                raise HTTPException(status_code=400, detail="ประเภทเอกสารไม่ถูกต้อง")
        except wholesale.WholesaleError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        pdf_bytes = wholesale_pdf.render_wholesale_pdf(dt, data)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'inline; filename="{fname}.pdf"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/admin/wholesale/warehouses")
    async def api_ws_warehouses(request: Request) -> JSONResponse:
        user = await _require_ws_user(request, "wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        vis_wh = permissions.visible_warehouse_codes(user)
        rows = await db.fetch_all("SELECT id, code, name, is_active FROM warehouses WHERE is_active ORDER BY code ASC")
        out = [
            {"id": int(w["id"]), "code": w["code"], "name": w["name"], "is_active": True}
            for w in (rows or [])
            if not db.is_quarantine_warehouse(w["code"])
            and (vis_wh is None or w["code"].upper() in {x.upper() for x in vis_wh})
        ]
        return JSONResponse({"ok": True, "warehouses": out}, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------ UO-69: Per-User Menu Matrix, Preview & Change Log
    _MENU_GROUP_META = [
        ("sales", "💰 ขาย"),
        ("stock", "📦 สต็อก"),
        ("purchase", "🛒 ซื้อ/ค่าใช้จ่าย"),
        ("accounting", "📊 บัญชี/การเงิน"),
        ("ai", "🤖 เลขา AI"),
        ("settings", "⚙️ ตั้งค่า/สำรอง"),
    ]
    _MENU_DEFS = [
        ("sales", "/pos", "🧾 ขายหน้าร้าน POS", "ขายเงินสด ออกใบกำกับภาษีอย่างย่อ และตัดสต็อกทันที", ("pos.sell",)),
        ("sales", "/admin/pos", "📋 รายการใบเสร็จ POS", "ค้นหาใบเสร็จ พิมพ์ซ้ำ ยกเลิก สรุปปิดยอด", ("pos.sell", "pos.void", "pos.settings")),
        ("sales", "/admin/pos-settings", "🎨 ออกแบบใบเสร็จ POS", "ตั้งค่ากระดาษ 80/58mm, ภ.พ.06 และคูปอง", ("pos.settings",)),
        ("sales", "/admin/wholesale", "🏭 ขายส่งและลูกหนี้การค้า", "ลูกค้าขายส่ง ราคาส่ง SO → DO → INV → BN → REC → CN/DN", ("wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")),
        ("sales", "/admin/quote", "📄 ใบเสนอราคา", "สร้าง แก้ไข และพิมพ์ใบเสนอราคา", ("quote.use",)),
        ("sales", "/admin/ar", "💰 ลูกค้าโครงการและลูกหนี้", "จัดการลูกค้าโครงการและใบแจ้งหนี้", ("ar.view", "ar.manage")),
        ("sales", "/admin/promotions", "🔥 สินค้าโปรโมชั่น", "ดูและจัดการสินค้าโปรโมชั่น", ("promo.view", "promo.manage")),
        ("sales", "/admin/sales-report", "📈 ยอดขายแยกหมวด", "รายงานยอดขายแยกหมวดสินค้า", ("sales.daily_report", "kpi.view_all")),
        ("sales", "/admin/sales-push", "🔔 แจ้งเตือนกระตุ้นยอดขาย", "ตั้งค่าส่งข้อความ 09:24 น.", ("admin.sales_push",)),
        ("sales", "/admin/trips", "🗓️ แผนเดินทางเซลล์", "ปฏิทินเข้าพบลูกค้าและเช็คอิน GPS", ("trips.own", "trips.view_all")),
        ("stock", "/admin/products", "🏷️ จัดการสินค้าและรูป", "เพิ่ม แก้ไขสินค้า หมวดหมู่ และรูปภาพ", ("products.edit", "products.delete", "products.import", "products.categories", "reports.category")),
        ("stock", "/admin/stock", "📦 สต็อกและประวัติเข้า-ออก", "ดูยอดสต็อก รับเข้า โอนย้าย", ("stock.web",)),
        ("stock", "/admin/logistics", "🚚 แพ็กและจัดส่งสินค้า", "ติดตามสถานะแพ็กของและจัดส่ง", ("logistics.view", "logistics.manage")),
        ("stock", "/admin/rma", "↩️ รับคืนและของชำรุด", "จัดการเคสรับคืนและคลังพัก", ("rma.view", "rma.create", "rma.manage")),
        ("stock", "/admin/stocktake", "🧮 นับสต็อกตรวจยอด", "เปิดรอบตรวจนับสต็อก", ("stocktake.view", "stocktake.count", "stocktake.approve")),
        ("stock", "/admin/warehouses", "🏬 จัดการคลังสินค้า", "เพิ่ม/แก้ไข/ปิดคลังสินค้า", ("admin.warehouses",)),
        ("stock", "/liff/scan", "📷 สแกนบาร์โค้ดสินค้า", "สแกนบาร์โค้ดเพื่อเช็กสต็อก", ("stock.view",)),
        ("purchase", "/admin/po", "🛒 ใบสั่งซื้อและรับของเข้า", "ดูใบสั่งซื้อและรับของเข้าคลัง", ("po.view", "po.receive", "po.manage")),
        ("purchase", "/admin/expenses", "💳 เบิกค่าใช้จ่ายส่วนตัว", "ดูและจัดการรายการเบิกค่าใช้จ่าย", ("expenses.use", "expenses.approve")),
        ("accounting", "/admin/ocr", "🧾 สแกนเอกสารและบัญชี", "สแกนใบเสร็จ สลิป PO และดูสรุปบัญชี", ("ocr.manage",)),
        ("accounting", "/admin/kpi", "📊 รายงาน KPI", "แดชบอร์ด KPI การจัดส่ง ลงเวลา ยอดขาย", ("kpi.own", "kpi.view_all")),
        ("ai", "/admin/secretary", "🤵 เลขาส่วนตัว AI", "ใบเสนอราคา เซ็นเอกสาร ตั้งเตือน ความจำ", ("ai.secretary", "admin.users")),
        ("ai", "/admin/ai", "🤖 ผู้ช่วย AI", "ตั้งค่าและสถิติผู้ช่วย AI", ("admin.users", "admin.permissions")),
        ("ai", "/admin/chat-archive", "🗂️ คลังแชท", "ค้นหาข้อความ รูป และไฟล์จากกลุ่มงาน LINE", ("chat.archive.view",)),
        ("settings", "/admin/companies", "🏛️ หัวบิลบริษัท (หลายบริษัท)", "จัดการหัวบิลบริษัทและเลขรันเอกสาร", ("companies.manage", "admin.users")),
        ("settings", "/admin/branches", "🏢 สาขาบริษัท", "จัดการสาขาและสิทธิ์รายสาขา", ("admin.users", "admin.permissions")),
        ("settings", "/admin/users", "👥 ผู้ใช้และสิทธิ์ใช้งาน", "จัดการบัญชีผู้ใช้ กลุ่ม และสิทธิ์", ("admin.users", "admin.permissions")),
        ("settings", "/admin/user-menus", "🎛️ ตารางสิทธิ์เมนูรายคน", "ดูและเปิด/ปิดสิทธิ์เมนูรายบุคคล", ("admin.permissions", "admin.users")),
        ("settings", "/admin/attendance", "🕘 รายงานลงเวลาพนักงาน", "ดูสรุปเวลาเข้า-ออกงาน", ("attendance.view_all",)),
        ("settings", "/admin/backup", "💾 สำรองข้อมูล", "สำรองฐานข้อมูล Excel และซอร์สโค้ด", ("admin.audit", "admin.users")),
        ("settings", "/admin/audit", "📜 ประวัติการใช้งานระบบ", "ตรวจสอบบันทึกการใช้งาน", ("admin.audit",)),
        ("settings", "/admin/guide", "📖 คู่มือวิธีใช้งาน", "ดูคำอธิบายการใช้งานระบบ", ()),
    ]
    _MENU_BY_HREF = {href: (grp, label, desc, req) for grp, href, label, desc, req in _MENU_DEFS}

    async def _require_perm_admin(request: Request) -> dict[str, Any]:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if user.get("role") == "admin" or permissions.can(user, "admin.permissions") or permissions.can(user, "admin.users"):
            return user
        raise HTTPException(status_code=403, detail="⛔ บัญชีนี้ไม่มีสิทธิ์จัดการตารางเมนูรายคน")

    @app.get("/admin/user-menus", response_class=HTMLResponse)
    async def admin_user_menus_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-user-menus.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/api/admin/user-menus/matrix")
    async def api_user_menus_matrix(request: Request) -> JSONResponse:
        await _require_perm_admin(request)
        await permissions.ensure_loaded(force=True)
        urows = await db.fetch_all(
            "SELECT id, username, full_name, role, is_active FROM users WHERE is_active ORDER BY (role='admin') DESC, id ASC"
        )
        groups = []
        for gkey, glabel in _MENU_GROUP_META:
            items = []
            for grp, href, label, desc, req in _MENU_DEFS:
                if grp != gkey:
                    continue
                editable = [k for k in req if not (permissions.FEATURE_BY_KEY.get(k) or {}).get("locked")]
                items.append({
                    "href": href,
                    "label": label,
                    "desc": desc,
                    "features": list(req),
                    "locked": bool(req) and not editable,
                    "always_on": len(req) == 0,
                })
            groups.append({"key": gkey, "label": glabel, "items": items})

        users_out = []
        for u in urows or []:
            ud = dict(u)
            uid = int(ud["id"])
            item_map = {}
            for _grp, href, _label, _desc, req in _MENU_DEFS:
                vis = True if not req else any(permissions.can(ud, k) for k in req)
                ov = permissions.user_setting(uid, req[0]) if req else "inherit"
                item_map[href] = {"visible": bool(vis), "override": ov}
            users_out.append({
                "id": uid,
                "username": ud["username"],
                "full_name": ud.get("full_name") or ud["username"],
                "role": ud["role"],
                "group_label": permissions.user_group_label(ud),
                "is_admin": ud["role"] == "admin",
                "items": item_map,
            })
        return JSONResponse({"ok": True, "groups": groups, "users": users_out}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/user-menus/toggle")
    async def api_user_menus_toggle(request: Request) -> JSONResponse:
        actor = await _require_perm_admin(request)
        body = await request.json()
        try:
            target_id = int((body or {}).get("user_id") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="user_id ไม่ถูกต้อง")
        href = str((body or {}).get("href") or "").strip()
        if href not in _MENU_BY_HREF:
            raise HTTPException(status_code=404, detail="ไม่พบเมนูนี้ในระบบ")
        target = await db.fetch_one("SELECT id, username, full_name, role, is_active FROM users WHERE id = %s", (target_id,))
        if not target:
            raise HTTPException(status_code=404, detail="ไม่พบผู้ใช้นี้")
        if target["role"] == "admin":
            raise HTTPException(status_code=400, detail="บัญชีแอดมินมีสิทธิ์ครบทุกเมนูอยู่แล้ว ไม่สามารถปิดเมนูได้")

        _grp, mlabel, _desc, req = _MENU_BY_HREF[href]
        editable = [k for k in req if not (permissions.FEATURE_BY_KEY.get(k) or {}).get("locked")]
        if not editable:
            raise HTTPException(status_code=400, detail="เมนูนี้ล็อกไว้เฉพาะผู้ดูแลระบบ (Admin) เท่านั้น")

        raw_en = (body or {}).get("enabled")
        await permissions.ensure_loaded(force=True)
        was_visible = any(permissions.can(dict(target), k) for k in req)

        if raw_en == "inherit":
            changes = {k: "inherit" for k in editable}
            action_th = "คืนค่าตามกลุ่ม"
        elif bool(raw_en):
            # Grant the primary editable feature for this menu item
            changes = {editable[0]: "allow"}
            action_th = "เปิดสิทธิ์"
        else:
            # Deny all editable features backing this menu item so it is completely hidden
            changes = {k: "deny" for k in editable}
            action_th = "ซ่อนเมนู"

        try:
            await permissions.save_user(target_id, changes, int(actor["id"]))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        await db.write_audit(
            permissions.AUDIT_EVENT,
            int(actor["id"]),
            {
                "scope": "user_menu",
                "target_user_id": target_id,
                "target_username": target["username"],
                "menu_href": href,
                "menu_label": mlabel,
                "action": action_th,
                "was_visible": was_visible,
                "now_visible": any(permissions.can(dict(target), k) for k in req),
                "changes": changes,
            },
        )
        return JSONResponse({"ok": True, "href": href, "user_id": target_id, "changes": changes}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/user-menus/preview/{user_id}")
    async def api_user_menus_preview(user_id: int, request: Request) -> JSONResponse:
        await _require_perm_admin(request)
        await permissions.ensure_loaded(force=True)
        target = await db.fetch_one("SELECT id, username, full_name, role, line_user_id, is_active FROM users WHERE id = %s", (int(user_id),))
        if not target:
            raise HTTPException(status_code=404, detail="ไม่พบผู้ใช้นี้")
        td = dict(target)

        # 1. Web Admin Nav Groups (strictly permitted only, empty groups omitted)
        nav_groups = []
        web_count = 0
        for gkey, glabel in _MENU_GROUP_META:
            g_items = [
                {"href": href, "label": label, "desc": desc}
                for grp, href, label, desc, req in _MENU_DEFS
                if grp == gkey and (not req or any(permissions.can(td, k) for k in req))
            ]
            if g_items:
                web_count += len(g_items)
                nav_groups.append({"key": gkey, "label": glabel, "items": g_items})

        # 2. LINE Menu Sections (extract from actual menu_messages Flex card)
        line_sections: list[dict[str, Any]] = []
        line_count = 0
        try:
            msgs = await menu_messages(td)
            if msgs and msgs[0].get("type") == "flex":
                cur_sec = {"title": "เมนู LINE", "items": []}
                for node in (msgs[0].get("contents", {}).get("body", {}).get("contents") or []):
                    if node.get("type") == "text" and node.get("weight") == "bold" and node.get("size") == "sm":
                        if cur_sec["items"]:
                            line_sections.append(cur_sec)
                        cur_sec = {"title": str(node.get("text") or ""), "items": []}
                    elif node.get("type") == "button":
                        lbl = str((node.get("action") or {}).get("label") or "")
                        if lbl:
                            cur_sec["items"].append({"label": lbl})
                            line_count += 1
                    elif node.get("type") == "box":
                        for ch in node.get("contents") or []:
                            if ch.get("type") == "button":
                                lbl = str((ch.get("action") or {}).get("label") or "")
                                if lbl:
                                    cur_sec["items"].append({"label": lbl})
                                    line_count += 1
                if cur_sec["items"]:
                    line_sections.append(cur_sec)
        except Exception:
            pass

        # 3. Secretary Grid (hidden completely if user lacks ai.secretary)
        has_sec = td["role"] == "admin" or permissions.can(td, "ai.secretary")
        sec_items = secretary.build_secretary_shortcuts(td) if has_sec else []

        return JSONResponse({
            "ok": True,
            "user": {
                "id": int(td["id"]),
                "username": td["username"],
                "full_name": td.get("full_name") or td["username"],
                "role": td["role"],
                "group_label": permissions.user_group_label(td),
            },
            "web_count": web_count,
            "nav_groups": nav_groups,
            "line_count": line_count,
            "line_sections": line_sections,
            "has_secretary": has_sec,
            "secretary_items": sec_items,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/user-menus/changelog")
    async def api_user_menus_changelog(request: Request, limit: int = 80) -> JSONResponse:
        await _require_perm_admin(request)
        rows = await db.fetch_all(
            """
            SELECT l.id, l.created_at, l.user_id, l.raw_query,
                   u.username AS actor_username, u.full_name AS actor_name
            FROM chatbot_logs l
            LEFT JOIN users u ON u.id = l.user_id
            WHERE l.response_type = %s
            ORDER BY l.id DESC
            LIMIT %s
            """,
            (permissions.AUDIT_EVENT, max(1, min(limit, 200))),
        )
        urows = await db.fetch_all("SELECT id, username, full_name FROM users")
        umap = {int(r["id"]): (r.get("full_name") or r["username"]) for r in (urows or [])}
        from datetime import timedelta, timezone
        bkk = timezone(timedelta(hours=7))
        entries = []
        for r in rows or []:
            try:
                data = json.loads(r["raw_query"]) if isinstance(r["raw_query"], str) else (r["raw_query"] or {})
            except Exception:
                continue
            scope = data.get("scope") or ""
            if scope not in ("user_menu", "user"):
                continue
            tid = data.get("target_user_id")
            tname = umap.get(int(tid), data.get("target_username") or f"User #{tid}") if tid else "-"
            actor = r.get("actor_name") or r.get("actor_username") or f"User #{r.get('user_id')}"
            ca = r.get("created_at")
            if hasattr(ca, "astimezone"):
                at_str = ca.astimezone(bkk).strftime("%d/%m/%Y %H:%M:%S")
            else:
                at_str = str(ca or "")[:19]
            if scope == "user_menu":
                summary = f"{data.get('action', 'แก้ไข')} เมนู {data.get('menu_label') or data.get('menu_href')} ({', '.join(f'{k}={v}' for k, v in (data.get('changes') or {}).items())})"
            else:
                chg = data.get("changes") or {}
                summary = "แก้ไขสิทธิ์รายคน: " + (", ".join(f"{k}={v}" for k, v in chg.items()) or "รีเซ็ต")
            entries.append({"id": int(r["id"]), "at": at_str, "actor": actor, "target": tname, "summary": summary, "scope": scope})
        return JSONResponse({"ok": True, "entries": entries}, headers={"Cache-Control": "no-store"})

    @app.get("/pos", response_class=HTMLResponse)
    async def pos_page() -> HTMLResponse:
        html = (STATIC_DIR / "pos.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/admin/pos", response_class=HTMLResponse)
    async def admin_pos_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-pos.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/admin/pos-settings", response_class=HTMLResponse)
    async def admin_pos_settings_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-pos-settings.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/api/pos/bootstrap")
    async def api_pos_bootstrap(request: Request) -> JSONResponse:
        user = await _require_pos_user(request, "pos.sell", "pos.void", "pos.settings")
        await branches.ensure_loaded()
        vis_br = branches.visible_branch_codes(user)
        br_list = [
            {"code": b["code"], "name": b["name"], "tax_branch_no": b.get("tax_branch_no") or ""}
            for b in branches.list_branches()
            if vis_br is None or b["code"] in vis_br
        ]
        vis_wh = permissions.visible_warehouse_codes(user)
        wh_rows = await db.fetch_all("SELECT id, code, name FROM warehouses WHERE is_active ORDER BY code ASC")
        wh_list = [
            {"id": int(w["id"]), "code": w["code"], "name": w["name"]}
            for w in (wh_rows or [])
            if not db.is_quarantine_warehouse(w["code"])
            and (vis_wh is None or w["code"].upper() in {x.upper() for x in vis_wh})
        ]
        cfg = await pos.get_pos_settings()
        return JSONResponse({
            "ok": True,
            "branches": br_list,
            "warehouses": wh_list,
            "settings": cfg,
            "caps": {
                "canSell": user.get("role") == "admin" or permissions.can(user, "pos.sell"),
                "canVoid": user.get("role") == "admin" or permissions.can(user, "pos.void"),
                "canSettings": user.get("role") == "admin" or permissions.can(user, "pos.settings"),
            },
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/pos/catalog")
    async def api_pos_catalog(request: Request, warehouse_code: str, search: str | None = None, limit: int = 30) -> JSONResponse:
        user = await _require_pos_user(request, "pos.sell", "pos.settings")
        try:
            items = await pos.pos_catalog(user, warehouse_code, search, limit)
        except pos.PosError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})

    @app.post("/api/pos/sales")
    async def api_pos_create_sale(request: Request) -> JSONResponse:
        user = await _require_pos_user(request, "pos.sell")
        _check_admin_csrf(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง")
        try:
            sale = await pos.create_cash_sale(body, user)
        except pos.PosError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({
            "ok": True,
            "sale": sale,
            "receipt_url": f"/api/pos/sales/{sale['sale_id']}/receipt",
            "receipt_pdf_url": f"/api/pos/sales/{sale['sale_id']}/receipt.pdf",
            "receipt_png_url": f"/api/pos/sales/{sale['sale_id']}/receipt.png",
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/pos/sales")
    async def api_pos_list_sales(
        request: Request,
        date_from: str | None = None,
        date_to: str | None = None,
        branch_code: str | None = None,
        cashier: str | None = None,
        status: str | None = None,
        q: str | None = None,
    ) -> JSONResponse:
        user = await _require_pos_user(request, "pos.sell", "pos.void", "pos.settings")
        items = await pos.list_sales(
            user, date_from=date_from, date_to=date_to, branch_code=branch_code,
            cashier=cashier, status=status, q=q,
        )
        return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})

    @app.get("/api/pos/daily-close")
    async def api_pos_daily_close(request: Request, date: str | None = None, branch_code: str | None = None) -> JSONResponse:
        user = await _require_pos_user(request, "pos.sell", "pos.void", "pos.settings")
        summ = await pos.daily_close_summary(user, target_date=date, branch_code=branch_code)
        return JSONResponse({"ok": True, "summary": summ}, headers={"Cache-Control": "no-store"})

    @app.get("/api/pos/export.xlsx")
    async def api_pos_export_xlsx(
        request: Request,
        date_from: str | None = None,
        date_to: str | None = None,
        branch_code: str | None = None,
        status: str | None = None,
    ) -> Response:
        user = await _require_pos_user(request, "pos.sell", "pos.void", "pos.settings")
        items = await pos.list_sales(user, date_from=date_from, date_to=date_to, branch_code=branch_code, status=status, limit=5000)
        data = pos.export_sales_xlsx(items)
        return Response(
            data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="pos-receipts.xlsx"', "Cache-Control": "no-store"},
        )

    async def _load_sale_for_render(sale_id: str, request: Request) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, str], str]:
        await _require_pos_user(request, "pos.sell", "pos.void", "pos.settings")
        sale = await pos.get_sale(sale_id)
        if not sale:
            raise HTTPException(status_code=404, detail="ไม่พบใบเสร็จนี้")
        cfg = await pos.get_pos_settings()
        profile = await quotes.get_profile()
        await branches.ensure_loaded()
        binfo = branches.branch_print_info(sale.get("branch_code"), profile)
        base = _web_base(request.app.state.settings) or str(request.base_url).rstrip("/")
        return sale, cfg, profile, binfo, base

    @app.get("/api/pos/sales/{sale_id}/receipt", response_class=HTMLResponse)
    async def api_pos_receipt_html(sale_id: str, request: Request, copy: int = 0, auto: int = 0) -> HTMLResponse:
        sale, cfg, profile, binfo, base = await _load_sale_for_render(sale_id, request)
        html = pos_render.render_thermal_receipt_html(sale, cfg, profile, binfo, copy=bool(copy), base_url=base, auto_print=bool(auto))
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/api/pos/sales/{sale_id}/receipt.pdf")
    async def api_pos_receipt_pdf(sale_id: str, request: Request, copy: int = 0) -> Response:
        sale, cfg, profile, binfo, base = await _load_sale_for_render(sale_id, request)
        data = pos_render.render_thermal_receipt_image(sale, cfg, profile, binfo, copy=bool(copy), base_url=base, as_pdf=True)
        return Response(
            data,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{sale["receipt_no"]}.pdf"', "Cache-Control": "no-store"},
        )

    @app.get("/api/pos/sales/{sale_id}/receipt.png")
    async def api_pos_receipt_png(sale_id: str, request: Request, copy: int = 0) -> Response:
        sale, cfg, profile, binfo, base = await _load_sale_for_render(sale_id, request)
        data = pos_render.render_thermal_receipt_image(sale, cfg, profile, binfo, copy=bool(copy), base_url=base, as_pdf=False)
        return Response(
            data,
            media_type="image/png",
            headers={"Content-Disposition": f'inline; filename="{sale["receipt_no"]}.png"', "Cache-Control": "no-store"},
        )

    @app.post("/api/pos/sales/{sale_id}/void")
    async def api_pos_void_sale(sale_id: str, request: Request) -> JSONResponse:
        user = await _require_pos_user(request, "pos.void")
        _check_admin_csrf(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            updated = await pos.void_sale(sale_id, str((body or {}).get("reason") or ""), user)
        except pos.PosError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "sale": updated}, headers={"Cache-Control": "no-store"})

    @app.post("/api/pos/sales/{sale_id}/tax-invoice")
    async def api_pos_admin_issue_tax_invoice(sale_id: str, request: Request) -> JSONResponse:
        user = await _require_pos_user(request, "pos.settings")
        _check_admin_csrf(request)
        sale = await pos.get_sale(sale_id)
        if not sale:
            raise HTTPException(status_code=404, detail="ไม่พบใบเสร็จนี้")
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง") from None
        try:
            tx = await pos.issue_full_tax_invoice(sale, body or {}, issued_via="admin", actor=user)
        except pos.PosError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "tax_invoice": tx}, headers={"Cache-Control": "no-store"})

    @app.post("/api/pos/sales/{sale_id}/tax-invoice/reset")
    async def api_pos_reset_tax_invoice(sale_id: str, request: Request) -> JSONResponse:
        user = await _require_pos_user(request, "pos.settings")
        _check_admin_csrf(request)
        try:
            updated = await pos.reset_tax_invoice_lock(sale_id, user)
        except pos.PosError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "sale": updated}, headers={"Cache-Control": "no-store"})

    @app.get("/api/pos/settings")
    async def api_pos_get_settings(request: Request) -> JSONResponse:
        await _require_pos_user(request, "pos.settings")
        cfg = await pos.get_pos_settings()
        profile = await quotes.get_profile()
        await branches.ensure_loaded()
        return JSONResponse({
            "ok": True,
            "settings": cfg,
            "profile": profile,
            "branches": branches.list_branches(),
        }, headers={"Cache-Control": "no-store"})

    @app.put("/api/pos/settings")
    async def api_pos_put_settings(request: Request) -> JSONResponse:
        user = await _require_pos_user(request, "pos.settings")
        _check_admin_csrf(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง") from None
        try:
            cfg = await pos.save_pos_settings(body or {}, user)
        except pos.PosError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({"ok": True, "settings": cfg}, headers={"Cache-Control": "no-store"})

    @app.post("/api/pos/settings/preview", response_class=HTMLResponse)
    async def api_pos_settings_preview(request: Request) -> HTMLResponse:
        await _require_pos_user(request, "pos.settings")
        _check_admin_csrf(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        cfg = dict(await pos.get_pos_settings())
        if isinstance(body, dict):
            cfg.update(body)
        profile = await quotes.get_profile()
        await branches.ensure_loaded()
        binfo = branches.branch_print_info("HQ", profile)
        sample_sale = {
            "sale_id": "PREVIEW",
            "receipt_no": "RC-HQ-2701-0001",
            "public_token": "preview-token-sample",
            "branch_code": "HQ",
            "branch_label": binfo["display_title"],
            "pos_id": cfg.get("pos_id") or "POS-01",
            "rd_approval_no": cfg.get("rd_approval_no") or "",
            "cashier_name": "ตัวอย่าง แคชเชียร์",
            "customer_name": "ลูกค้าหน้าร้าน",
            "customer_phone": "081-234-5678",
            "items": [
                {"sku": "65156", "name": "ชักโครกชิ้นเดียว รุ่นไฮเฟล", "qty": 1, "unit": "ชุด", "unit_price": 3950.0, "discount_amount": 0.0, "line_total": 3950.0},
                {"sku": "RONDA", "name": "โถปัสสาวะ LASUMO รอนด้า", "qty": 2, "unit": "ชุด", "unit_price": 980.0, "discount_amount": 100.0, "line_total": 1860.0},
            ],
            "subtotal": 5910.0,
            "bill_discount_amount": 10.0,
            "grand_total": 5800.0,
            "vat_base": 5420.56,
            "vat_amount": 379.44,
            "cash_received": 6000.0,
            "change_amount": 200.0,
            "coupons": pos._generate_coupons(cfg, "RC-HQ-2701-0001"),
            "status": "active",
            "created_at": pos._now_iso(),
        }
        base = _web_base(request.app.state.settings) or str(request.base_url).rstrip("/")
        html = pos_render.render_thermal_receipt_html(sample_sale, cfg, profile, binfo, base_url=base)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    # Public customer self-service full tax invoice
    @app.get("/tax-invoice/{token}", response_class=HTMLResponse)
    async def public_tax_invoice_page(token: str) -> HTMLResponse:
        html = (STATIC_DIR / "public-tax-invoice.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/api/public/tax-invoice/{token}.pdf")
    async def public_tax_invoice_pdf(token: str) -> Response:
        sale = await pos.find_sale_by_token(token)
        if not sale or not sale.get("tax_invoice_id"):
            raise HTTPException(status_code=404, detail="ไม่พบใบกำกับภาษีเต็มรูปสำหรับลิงก์นี้")
        tx = await pos.get_tax_invoice(str(sale["tax_invoice_id"]))
        if not tx:
            raise HTTPException(status_code=404, detail="ไม่พบข้อมูลใบกำกับภาษีเต็มรูป")
        profile = await quotes.get_profile()
        await branches.ensure_loaded()
        binfo = branches.branch_print_info(tx.get("branch_code"), profile)
        data = pos_render.render_full_tax_invoice_pdf(tx, profile, binfo)
        return Response(
            data,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{tx["tax_invoice_no"]}.pdf"', "Cache-Control": "no-store"},
        )

    @app.get("/api/public/tax-invoice/{token}/print", response_class=HTMLResponse)
    async def public_tax_invoice_print(token: str) -> HTMLResponse:
        sale = await pos.find_sale_by_token(token)
        if not sale or not sale.get("tax_invoice_id"):
            raise HTTPException(status_code=404, detail="ไม่พบใบกำกับภาษีเต็มรูปสำหรับลิงก์นี้")
        tx = await pos.get_tax_invoice(str(sale["tax_invoice_id"]))
        if not tx:
            raise HTTPException(status_code=404, detail="ไม่พบข้อมูลใบกำกับภาษีเต็มรูป")
        profile = await quotes.get_profile()
        await branches.ensure_loaded()
        binfo = branches.branch_print_info(tx.get("branch_code"), profile)
        return HTMLResponse(pos_render.render_full_tax_invoice_html(tx, profile, binfo), headers={"Cache-Control": "no-store"})

    @app.get("/api/public/tax-invoice/{token}")
    async def public_tax_invoice_info(token: str) -> JSONResponse:
        sale = await pos.find_sale_by_token(token)
        if not sale:
            raise HTTPException(status_code=404, detail="ไม่พบใบเสร็จนี้ หรือลิงก์ไม่ถูกต้อง")
        cfg = await pos.get_pos_settings()
        ok, err = pos.check_tax_invoice_eligibility(sale, cfg, is_admin=False)
        tx = await pos.get_tax_invoice(str(sale["tax_invoice_id"])) if sale.get("tax_invoice_id") else None
        summary = {
            "receipt_no": sale["receipt_no"],
            "created_at": sale["created_at"],
            "branch_label": sale.get("branch_label"),
            "items": [{"sku": i.get("sku"), "name": i.get("name"), "qty": i.get("qty"), "unit": i.get("unit"), "line_total": i.get("line_total")} for i in (sale.get("items") or [])],
            "vat_base": sale.get("vat_base"),
            "vat_amount": sale.get("vat_amount"),
            "grand_total": sale.get("grand_total"),
            "status": sale.get("status"),
        }
        return JSONResponse({
            "ok": True,
            "receipt": summary,
            "eligible": ok,
            "reason": err,
            "window_days": int(cfg.get("tax_invoice_window_days") or 3),
            "tax_invoice": tx,
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/public/tax-invoice/{token}")
    async def public_tax_invoice_submit(token: str, request: Request) -> JSONResponse:
        client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "-").split(",")[0].strip()
        try:
            pos.check_public_rate_limit(f"ip:{client_ip}")
            pos.check_public_rate_limit(f"tok:{token}")
        except pos.PosError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        sale = await pos.find_sale_by_token(token)
        if not sale:
            raise HTTPException(status_code=404, detail="ไม่พบใบเสร็จนี้ หรือลิงก์ไม่ถูกต้อง")
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง") from None
        base = _web_base(request.app.state.settings) or str(request.base_url).rstrip("/")
        try:
            tx = await pos.issue_full_tax_invoice(
                sale, body or {}, issued_via="self_service", line=request.app.state.line, base_url=base
            )
        except pos.PosError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        return JSONResponse({
            "ok": True,
            "tax_invoice": tx,
            "pdf_url": f"/api/public/tax-invoice/{token}.pdf",
            "print_url": f"/api/public/tax-invoice/{token}/print",
        }, headers={"Cache-Control": "no-store"})

    # -------------------------------------------------------------- UO-57: E-Signature & Personal Secretary Web/API
    async def _require_sec_web_user(request: Request, *, allow_quote: bool = False) -> dict[str, Any]:
        token = request.cookies.get(ADMIN_COOKIE)
        user = None
        if token and len(token) <= 256:
            try:
                user = await db.get_web_session_user(hash_token(token))
            except Exception:
                user = None
        if not user or not user.get("is_active", True):
            raise HTTPException(status_code=401, detail="กรุณาเข้าสู่ระบบก่อนใช้งาน")
        await permissions.ensure_loaded()
        ok = (
            user.get("role") == "admin"
            or permissions.can(user, "ai.secretary")
            or (allow_quote and permissions.can(user, "quote.use"))
        )
        if not ok:
            raise HTTPException(status_code=403, detail="บัญชีนี้ไม่มีสิทธิ์ใช้เลขาส่วนตัว AI (ai.secretary)")
        return user

    @app.get("/sign/{token}", response_class=HTMLResponse)
    async def public_sign_page(token: str, request: Request):
        if token.endswith(".pdf"):
            return await _sign_pdf_response(token[:-4], request)
        html = esign.render_sign_page(STATIC_DIR)
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                           "X-Robots-Tag": "noindex, nofollow"})

    @app.get("/api/public/sign/{token}")
    async def public_sign_get(token: str, request: Request) -> JSONResponse:
        doc = await esign.get_by_token(token)
        if not doc:
            raise HTTPException(status_code=404, detail="ไม่พบเอกสารเซ็นชื่อนี้ หรือลิงก์ไม่ถูกต้อง")
        base = _web_base(request.app.state.settings) or str(request.base_url).rstrip("/")
        s_sign: Settings = request.app.state.settings
        payload = await esign.build_public_payload(doc, base_url=base, env_promptpay_id=s_sign.promptpay_id,
                                                   env_promptpay_name=s_sign.promptpay_name)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.post("/api/public/sign/{token}")
    async def public_sign_submit(token: str, request: Request) -> JSONResponse:
        doc = await esign.get_by_token(token)
        if not doc:
            raise HTTPException(status_code=404, detail="ไม่พบเอกสารเซ็นชื่อนี้")
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง")
        role = str(body.get("role") or "customer").strip().lower()
        if role not in ("customer", "internal"):
            raise HTTPException(status_code=400, detail="บทบาทผู้เซ็นไม่ถูกต้อง")
        signer_user = None
        if role == "internal":
            itok = str(body.get("itok") or "").strip()
            if itok and hmac.compare_digest(itok, str(doc.get("internal_token") or "")):
                pass
            else:
                signer_user = await _require_sec_web_user(request, allow_quote=True)
        try:
            sig_bytes = esign.decode_signature_data_url(str(body.get("signature_data_url") or ""))
            client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "-").split(",")[0].strip()
            ua = str(request.headers.get("user-agent") or "")
            updated = await esign.record_signature(
                doc_id=str(doc["doc_id"]),
                role=role,
                signer_name=str(body.get("signer_name") or ""),
                signature_bytes=sig_bytes,
                ip=client_ip,
                user_agent=ua,
                settings=request.app.state.settings,
                signer_user=signer_user,
            )
        except esign.ESignError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        except storage.StorageError as exc:
            raise HTTPException(status_code=502, detail=exc.message)

        base = _web_base(request.app.state.settings) or str(request.base_url).rstrip("/")
        if role == "customer":
            await esign.notify_owner_customer_signed(updated, request.app.state.line, base_url=base)
        s_sign: Settings = request.app.state.settings
        payload = await esign.build_public_payload(updated, base_url=base, env_promptpay_id=s_sign.promptpay_id,
                                                   env_promptpay_name=s_sign.promptpay_name)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.get("/admin/secretary", response_class=HTMLResponse)
    async def admin_secretary_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-secretary.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/secretary/esign")
    async def api_secretary_esign_list(request: Request, status: str | None = None, q: str | None = None) -> JSONResponse:
        user = await _require_sec_web_user(request, allow_quote=True)
        docs = await esign.list_docs(user=user, status=status or None, query=q or None)
        base = _web_base(request.app.state.settings) or str(request.base_url).rstrip("/")
        items = [
            {
                **{k: v for k, v in d.items() if k not in ("internal_token",)},
                "customer_url": esign.customer_sign_url(d, base),
                "internal_url": esign.internal_sign_url(d, base),
            }
            for d in docs
        ]
        return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})

    @app.post("/api/secretary/esign/from-quote/{quote_id}")
    async def api_secretary_esign_from_quote(quote_id: str, request: Request) -> JSONResponse:
        user = await _require_sec_web_user(request, allow_quote=True)
        try:
            q = await quotes.get_quote(quote_id)
        except quotes.QuoteError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        await branches.ensure_loaded()
        if not branches.can_branch(user, q.get("branch_code"), "view"):
            raise HTTPException(status_code=403, detail="ไม่มีสิทธิ์เข้าถึงใบเสนอราคาของสาขานี้")
        doc = await esign.get_or_create_for_quote(q, user)
        base = _web_base(request.app.state.settings) or str(request.base_url).rstrip("/")
        return JSONResponse({
            "ok": True,
            "doc": {k: v for k, v in doc.items() if k != "internal_token"},
            "customer_url": esign.customer_sign_url(doc, base),
            "internal_url": esign.internal_sign_url(doc, base),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/secretary/esign/upload")
    async def api_secretary_esign_upload(request: Request) -> JSONResponse:
        user = await _require_sec_web_user(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="รูปแบบข้อมูลไม่ถูกต้อง")
        title = str(body.get("title") or "").strip()
        customer_name = str(body.get("customer_name") or "").strip()
        filename = str(body.get("file_name") or "contract").strip() or "contract"
        raw_b64 = str(body.get("file_data_url") or "").strip()
        if "," in raw_b64 and raw_b64.lower().startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        if not raw_b64:
            raise HTTPException(status_code=400, detail="กรุณาเลือกไฟล์ PDF หรือรูปภาพ")
        try:
            data = base64.b64decode(raw_b64, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail="ข้อมูลไฟล์ไม่ถูกต้อง")
        if len(data) > esign.MAX_CONTRACT_BYTES:
            raise HTTPException(status_code=413, detail="ไฟล์ขนาดใหญ่เกิน 15 MB")
        s: Settings = request.app.state.settings
        temp_id = "ES-" + secrets.token_hex(3).upper()
        if getattr(s, "storage_upload_enabled", False):
            try:
                file_url, _path, mime = await storage.upload_esign_document(s, temp_id, data, filename=filename)
            except storage.StorageError as exc:
                raise HTTPException(status_code=400, detail=exc.message)
        else:
            if data[:5] == b"%PDF-":
                mime = "application/pdf"
            else:
                det = storage.detect_image_type(data)
                if not det:
                    raise HTTPException(status_code=400, detail="รองรับเฉพาะ PDF หรือรูปภาพ JPEG/PNG/WebP")
                mime = det[0]
            file_url = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        await branches.ensure_loaded()
        bcode = branches.default_branch_for_user(user) or branches.DEFAULT_BRANCH_CODE
        doc = await esign.create_for_document(
            title=title or filename,
            customer_name=customer_name or "ลูกค้า",
            file_url=file_url,
            file_mime=mime,
            file_name=filename,
            branch_code=bcode,
            actor=user,
        )
        base = _web_base(s) or str(request.base_url).rstrip("/")
        return JSONResponse({
            "ok": True,
            "doc": {k: v for k, v in doc.items() if k != "internal_token"},
            "customer_url": esign.customer_sign_url(doc, base),
            "internal_url": esign.internal_sign_url(doc, base),
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/secretary/reminders")
    async def api_secretary_reminders_list(request: Request) -> JSONResponse:
        user = await _require_sec_web_user(request)
        items = await secretary.list_reminders(user, status="pending")
        return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})

    @app.post("/api/secretary/reminders")
    async def api_secretary_reminders_create(request: Request) -> JSONResponse:
        user = await _require_sec_web_user(request)
        body = await request.json()
        try:
            rem = await secretary.create_reminder(str(body.get("text") or ""), user, user.get("line_user_id"), settings=request.app.state.settings)
        except secretary.SecretaryError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        return JSONResponse({"ok": True, "reminder": rem}, headers={"Cache-Control": "no-store"})

    @app.delete("/api/secretary/reminders/{rem_id}")
    async def api_secretary_reminders_delete(rem_id: str, request: Request) -> JSONResponse:
        user = await _require_sec_web_user(request)
        try:
            await secretary.cancel_reminder(rem_id, user)
        except secretary.SecretaryError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    @app.get("/api/secretary/notes")
    async def api_secretary_notes_list(request: Request) -> JSONResponse:
        user = await _require_sec_web_user(request)
        items = await secretary.list_notes(user)
        return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})

    @app.post("/api/secretary/notes")
    async def api_secretary_notes_create(request: Request) -> JSONResponse:
        user = await _require_sec_web_user(request)
        body = await request.json()
        try:
            n = await secretary.add_note(user, str(body.get("text") or ""), user.get("line_user_id"))
        except secretary.SecretaryError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        return JSONResponse({"ok": True, "note": n}, headers={"Cache-Control": "no-store"})

    @app.delete("/api/secretary/notes/{note_id}")
    async def api_secretary_notes_delete(note_id: str, request: Request) -> JSONResponse:
        user = await _require_sec_web_user(request)
        try:
            await secretary.delete_note(user, note_id)
        except secretary.SecretaryError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    @app.get("/api/secretary/groups")
    async def api_secretary_groups_list(request: Request) -> JSONResponse:
        await _require_sec_web_user(request)
        items = await secretary.list_groups()
        return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})

    @app.post("/api/secretary/groups/{group_id}/toggle")
    async def api_secretary_groups_toggle(group_id: str, request: Request) -> JSONResponse:
        user = await _require_sec_web_user(request)
        body = await request.json()
        try:
            cfg = await secretary.set_group_enabled(group_id, bool(body.get("enabled")), user, group_name=body.get("group_name"))
        except secretary.SecretaryError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        return JSONResponse({"ok": True, "group": cfg}, headers={"Cache-Control": "no-store"})

    @app.get("/api/liff/config")
    async def liff_public_config(request: Request) -> JSONResponse:
        s: Settings = request.app.state.settings
        return JSONResponse({"liffId": s.liff_id or "", "publicBaseUrl": _web_base(s) or s.public_base_url or "",
                             "loginUrl": "/liff/login", "adminLoginUrl": "/admin/products"},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/scan/me")
    async def scan_me(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        p = await _scan_permissions(user)
        await permissions.ensure_loaded()
        return JSONResponse({"ok": True, "authMode": mode,
                             "user": {"id": user["id"], "username": user["username"],
                                      "fullName": user.get("full_name"), "role": user["role"], "groupLabel": permissions.user_group_label(user),
                                      "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]),},
                             "permissions": {k: v for k, v in p.items() if k != "warehouses"},
                             "warehouses": p["warehouses"]}, headers={"Cache-Control": "no-store"})

    @app.get("/api/scan/lookup")
    async def scan_lookup(request: Request, code: str | None = None,
                          authorization: str | None = Header(default=None)) -> JSONResponse:
        user, mode = await require_scan_user(request, authorization)
        q = (code or "").strip()
        if not q:
            raise _admin_error(400, "กรุณาระบุบาร์โค้ดหรือรหัสสินค้า (SKU)")
        if len(q) > 128 or any(ord(ch) < 32 for ch in q):
            raise _admin_error(400, "รหัสที่สแกนไม่ถูกต้อง")
        p = await _scan_permissions(user)
        product, matched_by = await db.find_product_for_scan(q)
        if product is None:
            return JSONResponse({"ok": False, "found": False, "code": q,
                                 "detail": f"ไม่พบสินค้าที่ตรงกับ \"{q}\" (ค้นจากบาร์โค้ดและ SKU ของสินค้าที่ใช้งานอยู่)",
                                 "canEditProducts": p["canEditProducts"]},
                                status_code=404, headers={"Cache-Control": "no-store"})
        pid = int(product["id"])
        stock = await db.get_stock_by_warehouse(pid)
        wh_ids, _ = await _sales_warehouse_scope(user)
        if wh_ids is not None:
            stock = [r for r in stock if int(r["warehouse_id"]) in wh_ids]
            total_available = sum(int(r["available_qty"]) for r in stock)
        else:
            totals = await db.product_stock_totals(pid) or {}
            total_available = int(totals.get("total_available") or 0)
        total_on_hand = sum(int(r["on_hand_qty"]) for r in stock)
        total_reserved = sum(int(r["reserved_qty"]) for r in stock)
        min_level = int(product.get("min_stock_level") or 0)
        image = flex.product_image(product)
        price = product.get("sale_price")
        await permissions.ensure_loaded()
        body = {
            "ok": True, "found": True, "code": q, "matchedBy": matched_by, "authMode": mode,
            "product": {
                "id": pid, "sku": product["sku"], "name": product["name"], "barcode": product.get("barcode"),
                "brand": product.get("brand"), "unit": product.get("unit") or "ชิ้น",
                "price": float(price) if price is not None else None,
                "min_stock_level": min_level, "image_url": image,
                "total_on_hand": total_on_hand, "total_reserved": total_reserved,
                "total_available": total_available,
                "low_stock": bool(min_level > 0 and total_available <= min_level),
                "warehouses": [{"code": r["code"], "name": r["name"], "on_hand_qty": int(r["on_hand_qty"]),
                                "reserved_qty": int(r["reserved_qty"]), "available_qty": int(r["available_qty"])}
                               for r in stock],
            },
            "permissions": {k: v for k, v in p.items() if k != "warehouses"},
            "warehouses": p["warehouses"],
            "suggestedRef": {"receive": _scan_ref("IN"), "deduct": _scan_ref("OUT"), "transfer": _scan_ref("TR")},
            "user": {"username": user["username"], "role": user["role"], "groupLabel": permissions.user_group_label(user)},
        }
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    async def _scan_mutation_user(request: Request, authorization: str | None) -> dict[str, Any]:
        user, mode = await require_scan_user(request, authorization)
        if mode == "cookie":
            _check_admin_csrf(request)
        return user

    def _scan_fail(result: dict[str, Any], default: str) -> HTTPException:
        msg = str(result.get("message") or default)
        if result.get("forbidden") or "ไม่มีสิทธิ์" in msg or "เฉพาะผู้ดูแล" in msg:
            status = 403
        elif "ไม่พอ" in msg or "กำลังถูกประมวลผล" in msg:
            status = 409
        else:
            status = 400
        return _admin_error(status, msg)

    def _scan_sku(v: Any) -> str:
        sku = str(v or "").strip()
        if not sku or len(sku) > 64:
            raise _admin_error(400, "กรุณาระบุรหัสสินค้า (SKU)")
        return sku

    @app.post("/api/scan/stock/receive")
    async def scan_stock_receive(payload: ScanReceiveRequest, request: Request,
                                 authorization: str | None = Header(default=None)) -> JSONResponse:
        me = await _scan_mutation_user(request, authorization)
        sku, wh = _validate_sku_wh(_scan_sku(payload.sku), payload.warehouse_code)
        qty = _validate_int(payload.qty, "จำนวนรับเข้า", minimum=1)
        ref_no = _validate_ref_no(payload.ref_no)
        note = _validate_note(payload.note)
        key = _validate_idem_key(payload.idempotency_key) or ("scan-" + new_idempotency_key())
        result = await db.receive_stock(int(me["id"]), sku, wh, qty, ref_no, note, key)
        if not result.get("success"):
            raise _scan_fail(result, "รับเข้าไม่สำเร็จ")
        resp = _stock_result_response(result, key)
        resp = await _with_low_stock(resp, result, sku, push=False)
        return await _scan_attach_product(resp, sku)

    @app.post("/api/scan/stock/deduct")
    async def scan_stock_deduct(payload: ScanReceiveRequest, request: Request,
                                authorization: str | None = Header(default=None)) -> JSONResponse:
        me = await _scan_mutation_user(request, authorization)
        sku, wh = _validate_sku_wh(_scan_sku(payload.sku), payload.warehouse_code)
        qty = _validate_int(payload.qty, "จำนวนเบิกออก", minimum=1)
        ref_no = _validate_ref_no(payload.ref_no)
        note = _validate_note(payload.note)
        key = _validate_idem_key(payload.idempotency_key) or ("scan-" + new_idempotency_key())
        result = await db.deduct_stock(int(me["id"]), sku, wh, qty, ref_no, note, key)
        if not result.get("success"):
            raise _scan_fail(result, "เบิกออกไม่สำเร็จ")
        body = {"ok": True, "message": result.get("message") or "เบิกสินค้าออกเรียบร้อย", "sku": sku,
                "warehouse_code": wh, "ref_no": ref_no, "qty": qty,
                "on_hand_after": result.get("on_hand_after"), "available_after": result.get("available_after"),
                "already_done": bool(result.get("already_done")), "idempotency_key": key}
        alerts = await low_stock_after_change(None, sku, push=not result.get("already_done"))
        body["lowStockAlerts"] = [_alert_public(a) for a in alerts]
        return await _scan_attach_product(JSONResponse(body, headers={"Cache-Control": "no-store"}), sku, user=me)

    @app.post("/api/scan/stock/transfer")
    async def scan_stock_transfer(payload: ScanTransferRequest, request: Request,
                                  authorization: str | None = Header(default=None)) -> JSONResponse:
        me = await _scan_mutation_user(request, authorization)
        sku = _scan_sku(payload.sku)
        src = str(payload.from_warehouse_code or "").strip()
        dst = str(payload.to_warehouse_code or "").strip()
        if not src or not dst or len(src) > 32 or len(dst) > 32:
            raise _admin_error(400, "กรุณาระบุคลังต้นทางและคลังปลายทาง")
        qty = _validate_int(payload.qty, "จำนวนโอนย้าย", minimum=1)
        ref_no = _validate_ref_no(payload.ref_no)
        note = _validate_note(payload.note)
        key = _validate_idem_key(payload.idempotency_key) or ("scan-" + new_idempotency_key())
        result = await db.transfer_stock(int(me["id"]), sku, src, dst, qty, ref_no, note, key, source="scan")
        if not result.get("success"):
            raise _scan_fail(result, "โอนย้ายไม่สำเร็จ")
        alerts = await low_stock_after_change(result.get("product_id"), sku, push=not result.get("already_done"))
        body = {"ok": True, "idempotency_key": key, "lowStockAlerts": [_alert_public(a) for a in alerts]}
        for k in ("message", "sku", "qty", "ref_no", "from_code", "from_name", "to_code", "to_name", "from_before",
                  "from_after", "to_before", "to_after", "from_available_after", "to_available_after",
                  "movement_out_id", "movement_in_id"):
            body[k] = result.get(k)
        body["already_done"] = bool(result.get("already_done"))
        return await _scan_attach_product(JSONResponse(body, headers={"Cache-Control": "no-store"}), sku)


    # ---------------------------------------------------------- UO-18: reservations / export / summary / spec
    def _reservation_item(r: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": int(r["id"]), "sku": r["sku"], "product_id": int(r["product_id"]),
            "product_name": r["product_name"], "unit": r["unit"],
            "warehouse_code": r["warehouse_code"], "warehouse_name": r["warehouse_name"],
            "qty": int(r["qty"]), "original_qty": int(r.get("original_qty") or r["qty"]),
            "ref_no": r["ref_no"], "project_name": r.get("project_name") or "",
            "customer_name": r.get("customer_name") or "", "note": r.get("note"),
            "status": r["status"], "username": r.get("username"), "full_name": r.get("full_name"),
            "created_at": _bkk_iso(r.get("created_at")), "created_at_display": _bkk_display(r.get("created_at")),
            "on_hand_qty": int(r.get("on_hand_qty") or 0), "reserved_qty": int(r.get("reserved_qty") or 0),
        }

    def _reservation_fail(result: dict[str, Any]) -> HTTPException:
        msg = str(result.get("message") or "ทำรายการไม่สำเร็จ")
        if result.get("forbidden") or "ไม่มีสิทธิ์" in msg or "ไม่ได้รับมอบหมาย" in msg:
            status = 403
        elif result.get("conflict") or "กำลังถูกประมวลผล" in msg or "ถูกใช้กับรายการประเภทอื่น" in msg:
            status = 409
        elif msg.startswith("ไม่พบ"):
            status = 404
        else:
            status = 400
        return _admin_error(status, msg)

    def _opt_text(v: Any, label: str, max_len: int) -> str | None:
        if v is None:
            return None
        t = " ".join(str(v).split())
        if len(t) > max_len:
            raise _admin_error(400, f"{label}ยาวเกิน {max_len} ตัวอักษร")
        return t or None

    @app.get("/api/admin/stock/reservations")
    async def admin_reservations(request: Request, sku: str | None = None, warehouse_code: str | None = None,
                                 ref_no: str | None = None) -> JSONResponse:
        me = await require_feature(request, "stock.web")
        _, wh_codes = await _sales_warehouse_scope(me)
        rows = await db.list_active_reservations(sku, warehouse_code, ref_no)
        if wh_codes is not None:
            rows = [r for r in rows if str(r.get("warehouse_code") or "").upper() in wh_codes]
        return JSONResponse({"ok": True, "count": len(rows), "reservations": [_reservation_item(r) for r in rows]},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stock/reserve")
    async def admin_stock_reserve(payload: AdminReserveRequest, request: Request) -> JSONResponse:
        me = await require_feature(request, "stock.web")
        _check_admin_csrf(request)
        sku = str(payload.sku or "").strip()
        wh = str(payload.warehouse_code or "").strip()
        if not sku or len(sku) > 64:
            raise _admin_error(400, "กรุณาระบุรหัสสินค้า (SKU)")
        if not wh or len(wh) > 150:
            raise _admin_error(400, "กรุณาระบุคลัง")
        qty = _validate_int(payload.qty, "จำนวนจอง", minimum=1)
        ref_no = _validate_ref_no(payload.ref_no)
        key = _validate_idem_key(payload.idempotency_key) or ("web-" + new_idempotency_key())
        result = await db.reserve_stock(int(me["id"]), sku, wh, qty, ref_no,
                                        _opt_text(payload.project_name, "ชื่อโครงการ", 200),
                                        _opt_text(payload.customer_name, "ชื่อลูกค้า", 200),
                                        _opt_text(payload.note, "หมายเหตุ", 400), key, source="web")
        if not result.get("success"):
            raise _reservation_fail(result)
        body = {"ok": True, "idempotency_key": key}
        body.update({k: result.get(k) for k in (
            "message", "reservation_id", "movement_id", "sku", "product_name", "unit", "qty", "ref_no",
            "project_name", "customer_name", "warehouse_code", "warehouse_name", "on_hand", "on_hand_after",
            "reserved_before", "reserved_qty", "reserved_after", "available_before", "available", "available_after")})
        body["already_done"] = bool(result.get("already_done"))
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stock/release")
    async def admin_stock_release(payload: AdminReleaseRequest, request: Request) -> JSONResponse:
        me = await require_feature(request, "stock.web")
        _check_admin_csrf(request)
        rid = None
        if payload.reservation_id not in (None, ""):
            rid = _validate_int(payload.reservation_id, "รหัสรายการจอง", minimum=1)
        sku = str(payload.sku or "").strip() or None
        wh = str(payload.warehouse_code or "").strip() or None
        qty = None
        if payload.qty not in (None, ""):
            qty = _validate_int(payload.qty, "จำนวนปลดจอง", minimum=1)
        elif rid is None:
            raise _admin_error(400, "กรุณาระบุจำนวนปลดจอง")
        ref_no = None
        if payload.ref_no not in (None, "") or rid is None:
            ref_no = _validate_ref_no(payload.ref_no)
        if rid is None and (not sku or not wh):
            raise _admin_error(400, "กรุณาระบุรหัสสินค้าและคลัง หรือระบุรายการจองที่ต้องการปลด")
        key = _validate_idem_key(payload.idempotency_key) or ("web-" + new_idempotency_key())
        result = await db.release_stock(int(me["id"]), sku, wh, qty, ref_no, rid,
                                        _opt_text(payload.note, "หมายเหตุ", 400), key, source="web")
        if not result.get("success"):
            raise _reservation_fail(result)
        body = {"ok": True, "idempotency_key": key}
        body.update({k: result.get(k) for k in (
            "message", "reservation_id", "movement_id", "sku", "product_name", "unit", "qty", "ref_no", "released",
            "warehouse_code", "warehouse_name", "on_hand", "on_hand_after", "reserved_before", "reserved_qty",
            "reserved_after", "available_before", "available", "available_after")})
        body["already_done"] = bool(result.get("already_done"))
        alerts = await low_stock_after_change(result.get("product_id"), None, push=False)
        body["lowStockAlerts"] = [_alert_public(a) for a in alerts]
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    # ---------------------------- export
    @app.get("/api/admin/export/inventory")
    async def export_inventory(request: Request, format: str | None = "csv",
                               branch: str | None = None, warehouse: str | None = None) -> Response:
        _exp_user = await require_feature(request, "stock.web")
        _exp_cost = await db.can_view_cost(_exp_user)
        _exp_costs = await db.latest_costs() if _exp_cost else {}
        rows_db = await db.export_inventory_rows()
        _exp_labels: dict[str, str] = {}
        _scope = await _product_stock_scope(_exp_user, branch, warehouse, export_all=True)
        if _scope is not None:
            _allowed = {w["code"].upper(): w for w in _scope["warehouses"]}
            if _scope["filtered"]:
                _sellable = {int(x["id"]) for x in await db.list_warehouses()}
                _allowed = {c: w for c, w in _allowed.items() if int(w["id"]) in _sellable}
            rows_db = [r for r in rows_db if str(r["warehouse_code"]).upper() in _allowed]
            _order = {code: i for i, code in enumerate(_allowed)}
            rows_db.sort(key=lambda r: (r["sku"], _order.get(str(r["warehouse_code"]).upper(), 0)))
            _exp_labels = {w["code"]: w["branch_name"] for w in _scope["warehouses"]}
        whs: list[tuple[str, str]] = []
        for r in rows_db:
            if (r["warehouse_code"], r["warehouse_name"]) not in whs:
                whs.append((r["warehouse_code"], r["warehouse_name"]))
        products: dict[int, dict[str, Any]] = {}
        for r in rows_db:
            p = products.setdefault(int(r["product_id"]), {"p": r, "wh": {}})
            p["wh"][r["warehouse_code"]] = r
        headers = ["SKU", "ชื่อสินค้า", "บาร์โค้ด", "แบรนด์", "หมวดหมู่", "หน่วย", "ราคาขาย (บาท)", "จุดแจ้งเตือนสต็อกต่ำ"]
        for code, name in whs:
            _prefix = f"{_exp_labels[code]} / " if code in _exp_labels else ""
            _wh_label = flex._stock_warehouse_label(code, name)
            headers += [f"{_prefix}{_wh_label} คงเหลือจริง", f"{_prefix}{_wh_label} ติดจอง",
                        f"{_prefix}{_wh_label} ขายได้จริง"]
        headers += ["รวมคงเหลือจริง", "รวมติดจอง", "รวมขายได้จริง", "สถานะสต็อก"]
        out = []
        for p in products.values():
            r = p["p"]
            line: list[Any] = [r["sku"], r["name"], r["barcode"] or "", r["brand"] or "", r["category_name"] or "",
                               r["unit"], float(r["sale_price"] or 0), int(r["min_stock_level"] or 0)]
            ton = tres = tav = 0
            active_av = 0
            for code, _n in whs:
                w = p["wh"].get(code)
                on, res, av = (int(w["on_hand_qty"]), int(w["reserved_qty"]), int(w["available_qty"])) if w else (0, 0, 0)
                line += [on, res, av]
                ton += on
                tres += res
                tav += av
                if w and w["warehouse_active"]:
                    active_av += av
            minl = int(r["min_stock_level"] or 0)
            status = "สินค้าใกล้หมด" if (minl > 0 and active_av <= minl) else ("หมด/ติดจองทั้งหมด" if active_av <= 0 else "ปกติ")
            line += [ton, tres, tav, status]
            if _exp_cost:
                cp = db._uo22_num((_exp_costs.get(int(r["product_id"])) or {}).get("cost_price"))
                m, pct = db.cost_margin(r["sale_price"], cp)
                line += ["" if cp is None else cp, "" if m is None else m, "" if pct is None else pct,
                         "" if cp is None else round(cp * ton, 2)]
            out.append(line)
        if _exp_cost:
            headers += ["ต้นทุน/หน่วย (บาท)", "กำไรขั้นต้น/หน่วย (บาท)", "กำไรขั้นต้น (%)", "มูลค่าต้นทุนสต็อก (บาท)"]
        return _export_response(format, "inventory", "สต็อกคงเหลือ", headers, out)

    @app.get("/api/admin/export/movements")
    async def export_movements(request: Request, format: str | None = "csv", date_from: str | None = None,
                               date_to: str | None = None, sku: str | None = None,
                               movement_type: str | None = None) -> Response:
        await require_feature(request, "stock.web")
        # accept both from/to and date_from/date_to
        qp = request.query_params
        df = _parse_audit_date(date_from or qp.get("from"), end=False)
        dt = _parse_audit_date(date_to or qp.get("to"), end=True)
        if movement_type and movement_type.strip() and movement_type.strip().upper() not in db.MOVEMENT_TYPES:
            raise _admin_error(400, "ประเภทความเคลื่อนไหวไม่ถูกต้อง")
        rows_db = await db.export_movement_rows(df, dt, sku, movement_type)
        headers = ["วันเวลา (เวลาไทย UTC+7)", "ประเภท", "รหัสประเภท", "SKU", "ชื่อสินค้า", "คลัง", "จำนวน (+/-)",
                   "หน่วย", "เลขที่เอกสาร", "หมายเหตุ", "ผู้ทำรายการ"]
        out = [[_bkk_stamp(m["created_at"]), _MOVE_TH.get(m["movement_type"], m["movement_type"]), m["movement_type"],
                m["sku"], m["product_name"], f"{m['warehouse_name']} ({m['warehouse_code']})", int(m["qty_change"]),
                m["unit"], m["ref_no"] or "", m["note"] or "", m["full_name"] or m["username"]] for m in rows_db]
        return _export_response(format, "movements", "ความเคลื่อนไหวสต็อก", headers, out)

    @app.get("/api/admin/export/audit")
    async def export_audit(request: Request, format: str | None = "csv", date_from: str | None = None,
                           date_to: str | None = None, action: str | None = None, sku: str | None = None,
                           actor: str | None = None) -> Response:
        await require_admin(request)
        qp = request.query_params
        df = _parse_audit_date(date_from or qp.get("from"), end=False)
        dt = _parse_audit_date(date_to or qp.get("to"), end=True)
        events = await build_audit_events(df, dt)
        if actor and actor.strip():
            a = actor.strip().lower()
            events = [e for e in events if a in (e.get("actor_username") or "").lower()
                      or a in (e.get("actor_name") or "").lower()]
        if action and action.strip():
            wanted = {x.strip().upper() for x in action.split(",") if x.strip()}
            events = [e for e in events if e["action"].upper() in wanted or (e.get("group") or "").upper() in wanted]
        term = (sku or qp.get("q") or "").strip().lower()
        if term:
            events = [e for e in events if term in " ".join(
                str(e.get(k) or "") for k in ("sku", "target", "details", "ref_no", "product_name")).lower()]
        headers = ["วันเวลา (เวลาไทย UTC+7)", "การกระทำ", "กลุ่ม", "SKU", "ชื่อสินค้า", "เป้าหมาย", "รายละเอียด",
                   "เลขที่เอกสาร", "ผู้ทำรายการ (ชื่อ)", "ผู้ทำรายการ (username)"]
        out = [[e.get("created_at_display") or "", e.get("action") or "", e.get("group") or "", e.get("sku") or "",
                e.get("product_name") or "", e.get("target") or "", e.get("details") or "", e.get("ref_no") or "",
                e.get("actor_name") or "", e.get("actor_username") or ""] for e in events]
        return _export_response(format, "audit-log", "บันทึกการใช้งาน", headers, out)

    @app.get("/api/admin/export/reservations")
    async def export_reservations(request: Request, format: str | None = "csv") -> Response:
        await require_feature(request, "stock.web")
        rows_db = await db.list_active_reservations(limit=5000)
        headers = ["รหัสรายการจอง", "วันที่จอง (เวลาไทย UTC+7)", "SKU", "ชื่อสินค้า", "คลัง", "จำนวนที่ยังจอง", "หน่วย",
                   "เลขที่เอกสาร (PO/QT)", "โครงการ", "ลูกค้า", "หมายเหตุ", "ผู้จอง"]
        out = [[int(r["id"]), _bkk_stamp(r["created_at"]), r["sku"], r["product_name"],
                f"{r['warehouse_name']} ({r['warehouse_code']})", int(r["qty"]), r["unit"], r["ref_no"] or "",
                r.get("project_name") or "", r.get("customer_name") or "", r.get("note") or "",
                r.get("full_name") or r.get("username") or ""] for r in rows_db]
        return _export_response(format, "reservations", "รายการจอง", headers, out)

    # ---------------------------- daily summary
    @app.get("/api/admin/reports/summary")
    async def admin_report_summary(request: Request, date: str | None = None) -> JSONResponse:
        expected = (getattr(request.app.state.settings, "report_api_token", "") or "").strip()
        supplied = request.headers.get("x-report-token")
        if supplied is not None:
            if not expected or not hmac.compare_digest(supplied.strip().encode("utf-8"), expected.encode("utf-8")):
                raise _admin_error(401, "โทเคนรายงานไม่ถูกต้อง")
            return JSONResponse(dict({"ok": True}, **(await build_daily_summary(date))),
                                headers={"Cache-Control": "no-store"})
        _rep_user = await require_feature(request, "stock.web")
        _rep_wh_ids, _ = await _sales_warehouse_scope(_rep_user)
        data = await build_daily_summary(date, warehouse_ids=(sorted(_rep_wh_ids) if _rep_wh_ids is not None else None))
        if await db.can_view_cost(_rep_user):
            ov = await db.cost_overview()
            data = dict(data, cost_summary={
                "inventory_cost_value": ov["inventory_cost_value"], "skus_with_cost": ov["skus_with_cost"],
                "skus_total": ov["skus_total"], "avg_margin_pct": ov["avg_margin_pct"]})
        return JSONResponse(dict({"ok": True}, **data), headers={"Cache-Control": "no-store"})

    # ---------------------------- spec text (web copy button)
    @app.get("/api/admin/catalog/{product_id}/spec")
    async def admin_catalog_spec(product_id: int, request: Request) -> JSONResponse:
        spec_user = await require_product_editor(request)
        row = await db.fetch_one("SELECT sku FROM products WHERE id = %s AND is_active", (int(product_id),))
        if not row:
            raise _admin_error(404, "ไม่พบสินค้านี้ หรือสินค้าถูกปิดใช้งาน")
        product = await _spec_product(row["sku"])
        _scope = await _product_stock_scope(spec_user)
        if _scope is not None:
            detail = await stock_breakdown.attach([{"id": int(product_id)}], _scope)
            avail = int(detail[0]["total_available"])
        else:
            totals = await db.product_stock_totals(int(product["id"])) or {}
            avail = int(totals.get("total_available") or 0)
        return JSONResponse({"ok": True, "sku": product["sku"], "text": flex.spec_quote_text(product, avail),
                             "total_available": avail}, headers={"Cache-Control": "no-store"})




    # ---------------------------------------------------------- UO-19: logistics (packing / delivery tracking)
    @app.get("/admin/logistics", response_class=HTMLResponse)
    async def admin_logistics_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-logistics.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=LOGISTICS_PAGE_HEADERS)

    @app.get("/api/admin/logistics/me")
    async def admin_logistics_me(request: Request) -> JSONResponse:
        user, is_admin = await _logistics_me(request)
        product_perms = await db.get_product_permissions(int(user["id"]), user["role"])
        await permissions.ensure_loaded()
        return JSONResponse({"ok": True, "user": {"id": user["id"], "username": user["username"],
                                                  "full_name": user["full_name"], "role": user["role"], "groupLabel": permissions.user_group_label(user)},
                             "isAdmin": is_admin, "canManageLogistics": user["canManageLogistics"],
                             "canManageProducts": bool(product_perms["can_edit_products"] or product_perms["can_delete_products"]),
                             "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]), "groupLabel": permissions.user_group_label(user),
                             "storageUploadEnabled": request.app.state.settings.storage_upload_enabled,
                             "publicBaseUrl": _web_base(request.app.state.settings) or request.app.state.settings.public_base_url or ""},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/logistics/shipments")
    async def logistics_list(request: Request, status: str | None = None, q: str | None = None, branch: str | None = None) -> JSONResponse:
        user = await require_logistics(request)
        await branches.ensure_loaded()
        s: Settings = request.app.state.settings
        if status and status != "all" and status not in db.SHIPMENT_STATUSES:
            raise _admin_error(400, "สถานะไม่ถูกต้อง")
        rows, _counts = await db.list_shipments(status, (q or "")[:100])
        rows = branches.filter_records_by_branch(rows, user, branch)
        all_rows, _ = await db.list_shipments()
        all_vis = branches.filter_records_by_branch(all_rows, user, branch)
        counts: dict[str, int] = {k: 0 for k in db.SHIPMENT_STATUS_TH}
        for r in all_vis:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        return JSONResponse({"ok": True, "items": [_shipment_admin_item(r, s) for r in rows[:500]],
                             "counts": counts, "statuses": db.SHIPMENT_STATUS_TH,
                             "total": len(rows)}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/logistics/lookup-ref")
    async def logistics_lookup_ref(request: Request, ref_no: str = "") -> JSONResponse:
        await require_logistics(request)
        ref = (ref_no or "").strip()
        if not ref:
            raise _admin_error(400, "กรุณาระบุเลขที่เอกสาร")
        if len(ref) > 64:
            raise _admin_error(400, "เลขที่เอกสารยาวเกิน 64 ตัวอักษร")
        data = await db.lookup_ref_for_shipment(ref)
        return JSONResponse(dict({"ok": True}, **data), headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/logistics/shipments")
    async def logistics_create(payload: LogisticsCreateRequest, request: Request) -> JSONResponse:
        user = await require_logistics(request)
        _check_admin_csrf(request)
        s: Settings = request.app.state.settings
        fields = _logistics_fields(payload.model_dump(), creating=True)
        bill_items = payload.bill_photos or []
        if len(bill_items) > db.MAX_BILL_PHOTOS:
            raise _admin_error(400, f"แนบรูปบิลจัดของได้ไม่เกิน {db.MAX_BILL_PHOTOS} รูป")
        cfg = await db.get_logistics_settings()
        if cfg["bill_photo_required"] and not bill_items:
            raise _admin_error(400, "กรุณาแนบรูปบิลจัดของ 1–3 รูปก่อนสร้างเอกสารจัดส่ง "
                                    "(ผู้ดูแลระบบตั้งค่าให้ไม่บังคับได้ที่หน้าแพ็กและจัดส่ง)")
        for item in bill_items:
            await _prepare_logistics_photo(s, item)  # validate before creating anything
        fields["branch_code"] = await _resolve_create_branch(user, getattr(payload, "branch_code", None))
        state, created = await db.create_shipment(fields, user, source="web")
        if created:
            for item in bill_items:
                url, path = await _upload_prepared_bill(s, state["shipment_id"], item)
                try:
                    state = await db.add_shipment_photo(state["shipment_id"], "bill", {"url": url, "path": path},
                                                        user, source="web")
                except db.ShipmentError as exc:
                    if path:
                        await storage.delete_logistics_image(s, path)
                    raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "created": created, "shipment": _shipment_admin_item(state, s, detail=True)},
                            status_code=201 if created else 200, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/logistics/shipments/{shipment_id}")
    async def logistics_get(shipment_id: str, request: Request) -> JSONResponse:
        user = await require_logistics(request)
        s: Settings = request.app.state.settings
        state = await db.get_shipment(shipment_id)
        if not state:
            raise _admin_error(404, "ไม่พบรายการจัดส่งนี้")
        await _require_branch(user, state.get("branch_code"), "view")
        return JSONResponse({"ok": True, "shipment": _shipment_admin_item(state, s, detail=True)},
                            headers={"Cache-Control": "no-store"})

    @app.patch("/api/admin/logistics/shipments/{shipment_id}")
    async def logistics_update(shipment_id: str, payload: LogisticsUpdateRequest, request: Request) -> JSONResponse:
        user = await require_logistics(request)
        _check_admin_csrf(request)
        s: Settings = request.app.state.settings
        existing_sh = await db.get_shipment(shipment_id)
        if not existing_sh:
            raise _admin_error(404, "ไม่พบรายการจัดส่งนี้")
        raw_ch = payload.model_dump(exclude_unset=True)
        changes = _logistics_fields(raw_ch, creating=False)
        new_bc = await _require_branch_move(user, existing_sh.get("branch_code"), raw_ch.get("branch_code"))
        if "branch_code" in raw_ch:
            changes["branch_code"] = new_bc
        try:
            state = await db.update_shipment(shipment_id, changes, user, source="web")
        except db.ShipmentError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "shipment": _shipment_admin_item(state, s, detail=True)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/logistics/shipments/{shipment_id}/photos")
    async def logistics_add_photo(shipment_id: str, payload: LogisticsPhotoRequest, request: Request) -> JSONResponse:
        user = await require_logistics(request)
        _check_admin_csrf(request)
        s: Settings = request.app.state.settings
        kind = (payload.kind or "").strip().lower()
        if kind not in db.SHIPMENT_PHOTO_KINDS:
            raise _admin_error(400, "ประเภทรูปไม่ถูกต้อง (packing = รูปแพ็ก, pod = รูปส่งของ, bill = รูปบิลจัดของ)")
        state = await db.get_shipment(shipment_id)
        if not state:
            raise _admin_error(404, "ไม่พบรายการจัดส่งนี้")
        sid = state["shipment_id"]
        if payload.data_base64:
            if not s.storage_upload_enabled:
                raise _admin_error(503, "ยังไม่ได้ตั้งค่า Supabase Storage (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY) "
                                        "จึงอัปโหลดรูปไม่ได้ — ใช้วิธีวางลิงก์รูป https:// แทนได้")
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
            try:
                url, path = await storage.upload_logistics_image(s, sid, kind, data)
            except storage.StorageError as exc:
                raise _admin_error(502, exc.message) from exc
        elif payload.image_url:
            url, path = _validate_https_url(payload.image_url), None
        else:
            raise _admin_error(400, "กรุณาเลือกรูปหรือระบุลิงก์รูป")
        try:
            photo: dict[str, Any] = {"url": url, "path": path}
            if kind == "packing" and payload.box_no not in (None, ""):
                photo["box_no"] = payload.box_no
            state = await db.add_shipment_photo(sid, kind, photo, user, source="web")
        except db.ShipmentError as exc:
            if path:
                await storage.delete_logistics_image(s, path)
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "shipment": _shipment_admin_item(state, s, detail=True), "url": url},
                            status_code=201, headers={"Cache-Control": "no-store"})

    @app.delete("/api/admin/logistics/shipments/{shipment_id}/photos")
    async def logistics_delete_photo(shipment_id: str, request: Request, kind: str = "",
                                     index: int | None = None, path: str | None = None) -> JSONResponse:
        user = await require_logistics(request)
        _check_admin_csrf(request)
        s: Settings = request.app.state.settings
        kind = (kind or "").strip().lower()
        if kind not in db.SHIPMENT_PHOTO_KINDS:
            raise _admin_error(400, "ประเภทรูปไม่ถูกต้อง (packing, pod หรือ bill)")
        if index is None and not path:
            raise _admin_error(400, "กรุณาระบุรูปที่ต้องการลบ")
        try:
            state, removed = await db.delete_shipment_photo(shipment_id, kind, index, path, user, source="web")
        except db.ShipmentError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        if removed.get("path"):
            await storage.delete_logistics_image(s, removed.get("path"))
        return JSONResponse({"ok": True, "shipment": _shipment_admin_item(state, s, detail=True)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/logistics/shipments/{shipment_id}/rotate-token")
    async def logistics_rotate(shipment_id: str, request: Request) -> JSONResponse:
        user = await require_logistics(request)
        _check_admin_csrf(request)
        s: Settings = request.app.state.settings
        try:
            state = await db.rotate_shipment_token(shipment_id, user, source="web")
        except db.ShipmentError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "shipment": _shipment_admin_item(state, s, detail=True)},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/export/shipments")
    async def export_shipments(request: Request, format: str | None = "csv", status: str | None = None,
                               q: str | None = None) -> Any:
        await require_logistics(request)
        rows, _counts = await db.list_shipments(status, (q or "")[:100])
        headers = ["รหัสจัดส่ง", "เลขที่เอกสาร", "โครงการ", "ลูกค้า", "ผู้รับ", "สถานะ", "ผู้ขนส่ง/คนขับ",
                   "ทะเบียน/เลขพัสดุ", "รายการสินค้า", "ยอดเงินรวมบิล (บาท)", "คลัง", "จำนวนกล่อง", "กล่องที่ได้รับ", "รูปบิลจัดของ", "รูปแพ็ก", "รูปส่งของ", "แสดงรูปส่งของให้ลูกค้า",
                   "หมายเหตุ", "สร้างเมื่อ (UTC+7)", "อัปเดตล่าสุด (UTC+7)"]
        out = []
        for r in rows:
            out.append([r.get("shipment_id"), r.get("ref_no"), r.get("project_name"), r.get("customer_name"),
                        r.get("recipient_name"), db.SHIPMENT_STATUS_TH.get(r.get("status"), r.get("status")),
                        r.get("carrier_or_driver"), r.get("tracking_no"), r.get("items_summary"),
                        r.get("bill_amount"), r.get("warehouse_code"), db.shipment_box_count(r), r.get("boxes_received") if r.get("boxes_received") is not None else "",
                        len(r.get("bill_photos") or []),
                        len(r.get("packing_photos") or []), len(r.get("pod_photos") or []),
                        "แสดง" if r.get("show_pod_public") else "ไม่แสดง", r.get("note"),
                        _shp_time_display(r.get("created_at")), _shp_time_display(r.get("updated_at"))])
        return _export_response(format, "shipments", "การจัดส่ง", headers, out)

    @app.get("/api/admin/logistics/settings")
    async def logistics_settings_get(request: Request) -> JSONResponse:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if not (permissions.can(user, "logistics.view") or permissions.can(user, "logistics.manage")):
            raise _admin_error(403, LOGISTICS_FORBIDDEN_MSG)
        cfg = await db.get_logistics_settings()
        return JSONResponse({"ok": True, **cfg, "canEdit": user.get("role") == "admin",
                             "storageUploadEnabled": request.app.state.settings.storage_upload_enabled},
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/logistics/settings")
    async def logistics_settings_put(request: Request) -> JSONResponse:
        user = await require_admin(request)
        _check_admin_csrf(request)
        body = await request.json()
        if not isinstance(body, dict) or "bill_photo_required" not in body:
            raise _admin_error(400, "กรุณาระบุว่าบังคับแนบรูปบิลจัดของหรือไม่")
        cfg = await db.save_logistics_settings(bool(body.get("bill_photo_required")), user)
        return JSONResponse({"ok": True, **cfg}, headers={"Cache-Control": "no-store"})
    @app.get("/api/admin/logistics/kpi")
    async def logistics_kpi_get(
        request: Request,
        period: str = "month",
        date_from: str | None = None,
        date_to: str | None = None,
        warehouse: str | None = None,
    ) -> JSONResponse:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if not (permissions.can(user, "logistics.view") or permissions.can(user, "logistics.manage") or permissions.can(user, "kpi.view_all")):
            raise _admin_error(403, LOGISTICS_FORBIDDEN_MSG)
        await branches.ensure_loaded()
        vis_wh = permissions.visible_warehouse_codes(user)
        vis_br = branches.visible_branch_codes(user)
        br_q = request.query_params.get("branch")
        try:
            data = await kpi.compute_shipping_kpi(
                period=period, date_from=date_from, date_to=date_to,
                warehouse_code=warehouse, visible_warehouses=vis_wh,
                branch_code=br_q, visible_branches=vis_br,
            )
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, **data}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/logistics/kpi/export")
    async def logistics_kpi_export(
        request: Request,
        format: str = "csv",
        period: str = "month",
        date_from: str | None = None,
        date_to: str | None = None,
        warehouse: str | None = None,
    ) -> Any:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if not (permissions.can(user, "logistics.view") or permissions.can(user, "logistics.manage") or permissions.can(user, "kpi.view_all")):
            raise _admin_error(403, LOGISTICS_FORBIDDEN_MSG)
        vis_wh = permissions.visible_warehouse_codes(user)
        data = await kpi.compute_shipping_kpi(
            period=period, date_from=date_from, date_to=date_to,
            warehouse_code=warehouse, visible_warehouses=vis_wh,
        )
        headers, rows = kpi.shipping_kpi_export_rows(data)
        return _export_response(format, f"shipping-kpi-{data['period']}", "ShippingKPI", headers, rows)

    # ---------------------------------------------------------- UO-47: All-Menu KPI Dashboard
    @app.get("/admin/kpi", response_class=HTMLResponse)
    async def admin_kpi_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-kpi.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/admin/kpi/me")
    async def admin_kpi_me(request: Request) -> JSONResponse:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        can_own = permissions.can(user, "kpi.own")
        can_all = permissions.can(user, "kpi.view_all")
        if not (can_own or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ดูรายงาน KPI")
        staff: list[dict[str, Any]] = []
        groups: list[dict[str, str]] = []
        if can_all:
            users = await db.fetch_all("SELECT id, username, full_name, role, is_active FROM users WHERE is_active ORDER BY id")
            for u in users:
                g = sales_suite.trip_user_group(dict(u))
                staff.append({"id": int(u["id"]), "username": u["username"],
                              "full_name": u.get("full_name") or u["username"], "role": u["role"], "groupLabel": permissions.user_group_display(u),
                              "group": g["key"], "groupName": g["name"]})
            groups = sales_suite.trip_groups()
        vis_wh = permissions.visible_warehouse_codes(user)
        wh_rows = await db.fetch_all("SELECT code, name FROM warehouses WHERE is_active ORDER BY id")
        warehouses = [
            {"code": w["code"], "name": w["name"]}
            for w in wh_rows if vis_wh is None or str(w["code"]).upper() in vis_wh
        ]
        cfg = await kpi.get_kpi_settings()
        return JSONResponse({
            "ok": True,
            "user": {"id": int(user["id"]), "username": user["username"],
                     "fullName": user.get("full_name") or user["username"], "role": user["role"], "groupLabel": permissions.user_group_label(user)},
            "canOwn": can_own,
            "canViewAll": can_all,
            "canEditTargets": user.get("role") == "admin",
            "staff": staff,
            "groups": groups,
            "warehouses": warehouses,
            "settings": cfg,
            "today": kpi.today_bkk().isoformat(),
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/kpi")
    async def admin_kpi_get(
        request: Request,
        period: str = "month",
        date_from: str | None = None,
        date_to: str | None = None,
        user_id: int | None = None,
        group: str | None = None,
        warehouse: str | None = None,
    ) -> JSONResponse:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        can_own = permissions.can(user, "kpi.own")
        can_all = permissions.can(user, "kpi.view_all")
        if not (can_own or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ดูรายงาน KPI")
        if not can_all and ((group or "").strip() not in ("", "all") or (user_id is not None and int(user_id) != int(user["id"]))):
            raise _admin_error(403, "บัญชีนี้ดูได้เฉพาะ KPI ของตนเอง")
        await branches.ensure_loaded()
        vis_wh = permissions.visible_warehouse_codes(user)
        vis_br = branches.visible_branch_codes(user)
        br_q = request.query_params.get("branch")
        try:
            data = await kpi.compute_all_kpi(
                period=period, date_from=date_from, date_to=date_to,
                user=user, can_view_all=can_all,
                filter_user_id=user_id if can_all else int(user["id"]),
                group=group if can_all else None,
                warehouse_code=warehouse, visible_warehouses=vis_wh,
                branch_code=br_q, visible_branches=vis_br,
            )
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, **data}, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/kpi/settings")
    async def admin_kpi_settings_put(request: Request) -> JSONResponse:
        user = await require_admin(request)
        _check_admin_csrf(request)
        body = await request.json()
        if not isinstance(body, dict):
            raise _admin_error(400, "ข้อมูลไม่ถูกต้อง")
        try:
            cfg = await kpi.save_kpi_settings(user, body)
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, "settings": cfg}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/kpi/export")
    async def admin_kpi_export(
        request: Request,
        format: str = "csv",
        period: str = "month",
        date_from: str | None = None,
        date_to: str | None = None,
        user_id: int | None = None,
        group: str | None = None,
        warehouse: str | None = None,
    ) -> Any:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        can_own = permissions.can(user, "kpi.own")
        can_all = permissions.can(user, "kpi.view_all")
        if not (can_own or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ส่งออกรายงาน KPI")
        vis_wh = permissions.visible_warehouse_codes(user)
        data = await kpi.compute_all_kpi(
            period=period, date_from=date_from, date_to=date_to,
            user=user, can_view_all=can_all,
            filter_user_id=user_id if can_all else int(user["id"]),
            group=group if can_all else None,
            warehouse_code=warehouse, visible_warehouses=vis_wh,
        )
        headers, rows = kpi.all_kpi_export_rows(data)
        return _export_response(format, f"kpi-{data['period']}", "KPI", headers, rows)

    # ---------------------------------------------------------- UO-48: Daily Sales Report by Category
    @app.get("/admin/sales-report", response_class=HTMLResponse)
    async def admin_sales_report_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-sales-report.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/admin/sales-report/me")
    async def admin_sales_report_me(request: Request) -> JSONResponse:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        can_rep = permissions.can(user, "sales.daily_report")
        can_all = permissions.can(user, "kpi.view_all")
        if not (can_rep or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ดูรายงานยอดขายรายวัน")
        can_cost = permissions.can(user, "cost.view")
        staff: list[dict[str, Any]] = []
        groups: list[dict[str, str]] = []
        if can_all:
            users = await db.fetch_all("SELECT id, username, full_name, role, is_active FROM users WHERE is_active ORDER BY id")
            for u in users:
                g = sales_suite.trip_user_group(dict(u))
                staff.append({"id": int(u["id"]), "username": u["username"],
                              "full_name": u.get("full_name") or u["username"], "role": u["role"], "groupLabel": permissions.user_group_display(u),
                              "group": g["key"], "groupName": g["name"]})
            groups = sales_suite.trip_groups()
        vis_wh = permissions.visible_warehouse_codes(user)
        wh_rows = await db.fetch_all("SELECT code, name FROM warehouses WHERE is_active ORDER BY id")
        warehouses = [
            {"code": w["code"], "name": w["name"]}
            for w in wh_rows if vis_wh is None or str(w["code"]).upper() in vis_wh
        ]
        today = kpi.today_bkk()
        await branches.ensure_loaded()
        return JSONResponse({
            "ok": True,
            "branches": [{"code": b["code"], "name": b["name"]} for b in branches.user_visible_branches(user)],
            "user": {"id": int(user["id"]), "username": user["username"],
                     "fullName": user.get("full_name") or user["username"], "role": user["role"], "groupLabel": permissions.user_group_label(user)},
            "canViewAll": can_all,
            "canViewCost": can_cost,
            "staff": staff,
            "groups": groups,
            "warehouses": warehouses,
            "today": today.isoformat(),
            "yesterday": (today - kpi.timedelta(days=1)).isoformat(),
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/sales-report")
    async def admin_sales_report_get(
        request: Request,
        date: str | None = None,
        group: str | None = None,
        user_id: int | None = None,
        warehouse: str | None = None,
        period: str | None = "day",
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> JSONResponse:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        can_rep = permissions.can(user, "sales.daily_report")
        can_all = permissions.can(user, "kpi.view_all")
        if not (can_rep or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ดูรายงานยอดขายรายวัน")
        if not can_all and ((group or "").strip() not in ("", "all") or (user_id is not None and int(user_id) != int(user["id"]))):
            raise _admin_error(403, "พนักงานขายดูได้เฉพาะยอดขายของตนเอง")
        await branches.ensure_loaded()
        can_cost = permissions.can(user, "cost.view")
        vis_wh = permissions.visible_warehouse_codes(user)
        vis_br = branches.visible_branch_codes(user)
        br_q = request.query_params.get("branch")
        requested_br = (br_q or "").strip()
        if requested_br and requested_br.lower() != "all":
            visible_br = branches.visible_branch_codes(user)
            if visible_br is not None and branches._clean_code(requested_br) not in visible_br:
                raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์เข้าถึงสาขานี้")
        try:
            rep = await kpi.compute_daily_sales_report(
                report_date=date, user=user, can_view_all=can_all,
                group=group if can_all else None,
                filter_user_id=user_id if can_all else int(user["id"]),
                warehouse_code=warehouse, visible_warehouses=vis_wh,
                branch_code=br_q, visible_branches=vis_br,
                can_view_cost=can_cost,
                period=period, date_from=date_from, date_to=date_to,
            )
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        return JSONResponse({"ok": True, **rep}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/sales-report/export")
    async def admin_sales_report_export(
        request: Request,
        format: str = "csv",
        date: str | None = None,
        group: str | None = None,
        user_id: int | None = None,
        warehouse: str | None = None,
        period: str | None = "day",
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> Any:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        can_rep = permissions.can(user, "sales.daily_report")
        can_all = permissions.can(user, "kpi.view_all")
        if not (can_rep or can_all):
            raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์ส่งออกรายงานยอดขายรายวัน")
        can_all = permissions.can(user, "kpi.view_all")
        if not can_all and ((group or "").strip() not in ("", "all") or (user_id is not None and int(user_id) != int(user["id"]))):
            raise _admin_error(403, "พนักงานขายดูได้เฉพาะยอดขายของตนเอง")
        await branches.ensure_loaded()
        can_cost = permissions.can(user, "cost.view")
        vis_wh = permissions.visible_warehouse_codes(user)
        requested_br = (request.query_params.get("branch") or "").strip()
        if requested_br and requested_br.lower() != "all":
            visible_br = branches.visible_branch_codes(user)
            if visible_br is not None and branches._clean_code(requested_br) not in visible_br:
                raise _admin_error(403, "บัญชีนี้ไม่มีสิทธิ์เข้าถึงสาขานี้")
        try:
            rep = await kpi.compute_daily_sales_report(
                report_date=date, user=user, can_view_all=can_all,
                group=group if can_all else None,
                filter_user_id=user_id if can_all else int(user["id"]),
                warehouse_code=warehouse, visible_warehouses=vis_wh,
                branch_code=request.query_params.get("branch"),
                visible_branches=branches.visible_branch_codes(user),
                can_view_cost=can_cost,
                period=period, date_from=date_from, date_to=date_to,
            )
        except ValueError as exc:
            raise _admin_error(400, str(exc)) from None
        headers, rows = kpi.daily_sales_export_rows(rep, can_view_cost=can_cost)
        return _export_response(format, kpi.sales_export_basename(rep), "Sales", headers, rows)


    # ---------------------------------------------------------- UO-19: public customer tracking (read-only)
    @app.get("/track/{token}", response_class=HTMLResponse)
    async def public_track_page(token: str) -> HTMLResponse:
        html = (STATIC_DIR / "public-track.html").read_text(encoding="utf-8")
        state = await db.find_shipment_by_track_token(token)
        return HTMLResponse(html, status_code=200 if state else 404, headers=PUBLIC_TRACK_HEADERS)

    @app.get("/api/public/track/{token}")
    async def public_track_api(token: str) -> JSONResponse:
        state = await db.find_shipment_by_track_token(token)
        if not state:
            return JSONResponse({"ok": False, "detail": PUBLIC_TRACK_NOT_FOUND}, status_code=404,
                                headers=PUBLIC_TRACK_HEADERS)
        return JSONResponse({"ok": True, "shipment": _shipment_public_item(state)}, headers=PUBLIC_TRACK_HEADERS)

    # ---------------------------------------------------------- UO-20: OCR / accounting web admin
    @app.get("/admin/ocr", response_class=HTMLResponse)
    async def admin_ocr_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-ocr.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=LOGISTICS_PAGE_HEADERS)

    @app.get("/admin/guide", response_class=HTMLResponse)
    async def admin_guide_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-guide.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/admin/ocr/me")
    async def admin_ocr_me(request: Request) -> JSONResponse:
        user = await _logistics_session_user(request)
        product_perms = await db.get_product_permissions(int(user["id"]), user["role"])
        s: Settings = request.app.state.settings
        provider = s.effective_ocr_provider
        await permissions.ensure_loaded()
        return JSONResponse({
            "ok": True, "user": {"id": user["id"], "username": user["username"], "full_name": user["full_name"],
                                 "role": user["role"], "groupLabel": permissions.user_group_label(user)},
            "isAdmin": user["role"] == "admin",
            "canManageOcr": await db.can_manage_ocr(user),
            "canManageLogistics": await db.can_manage_logistics(user),
            "canManageProducts": bool(product_perms["can_edit_products"] or product_perms["can_delete_products"]),
            "canStock": permissions.can(user, "stock.web") or user["role"] in ("admin", "warehouse"),
            "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]), "groupLabel": permissions.user_group_label(user),
            "aiConfigured": bool(provider), "aiProvider": provider or None,
            "aiNotice": None if provider else ocr.UNCONFIGURED_MSG,
            "storageUploadEnabled": s.storage_upload_enabled,
            "docTypes": ocr.DOC_TYPE_TH,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ocr/warehouses")
    async def ocr_warehouses(request: Request) -> JSONResponse:
        await require_ocr(request)
        rows = await db.list_warehouses()
        return JSONResponse({"ok": True, "warehouses": [{"code": w["code"], "name": w["name"]} for w in rows]},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/ocr/scan")
    async def ocr_scan_upload(payload: OcrScanRequest, request: Request) -> JSONResponse:
        user = await require_ocr(request)
        _check_admin_csrf(request)
        s: Settings = request.app.state.settings
        hint = (payload.doc_type_hint or "").strip() or None
        if hint and hint not in ocr.DOC_TYPES:
            raise _admin_error(400, "ประเภทเอกสารไม่ถูกต้อง")
        if not payload.data_base64:
            raise _admin_error(400, "กรุณาเลือกรูปเอกสาร")
        max_bytes = s.max_upload_bytes
        if len(payload.data_base64) > (max_bytes * 4) // 3 + 1024:
            raise _admin_error(413, f"ไฟล์รูปใหญ่เกิน {s.max_upload_mb} MB")
        data = _decode_base64_image(payload.data_base64)
        if not data:
            raise _admin_error(400, "ไม่พบข้อมูลรูป")
        if len(data) > max_bytes:
            raise _admin_error(413, f"ไฟล์รูปใหญ่เกิน {s.max_upload_mb} MB")
        state = await process_ocr_image(s, data, user, "web", hint)
        return JSONResponse({"ok": True, "scan": _ocr_scan_item(state), "aiConfigured": state.get("ai_configured"),
                             "notice": state.get("ai_error") if not state.get("ai_configured") else None},
                            status_code=201, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/ocr/manual")
    async def ocr_manual_entry(payload: OcrManualRequest, request: Request) -> JSONResponse:
        user = await require_ocr(request)
        _check_admin_csrf(request)
        fields = payload.model_dump(exclude_unset=True) if hasattr(payload, "model_dump") else payload.dict(exclude_unset=True)
        wh = fields.pop("warehouse_code", None)
        bc = await _resolve_create_branch(user, fields.pop("branch_code", None))
        ex = ocr.normalize_extracted({**ocr.empty_extracted(), **fields, "confidence": "high"})
        ex["branch_code"] = bc
        ex["warnings"] = [w for w in ex["warnings"] if "ความมั่นใจ" not in w]
        ex["warnings"] = ["กรอกข้อมูลเอง (ไม่ได้ใช้ AI อ่านเอกสาร)"] + ex["warnings"]
        await _ocr_match_products(ex)
        state = await db.create_ocr_scan(ex, user, "web", None, ai_configured=True)
        if wh:
            state = await db.update_ocr_scan(state["scan_id"], {"warehouse_code": _ocr_wh(wh)}, user)
        return JSONResponse({"ok": True, "scan": _ocr_scan_item(state)}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ocr/scans")
    async def ocr_list_scans(request: Request, status: str | None = None, doc_type: str | None = None,
                             direction: str | None = None, date_from: str | None = None,
                             date_to: str | None = None, q: str | None = None, branch: str | None = None) -> JSONResponse:
        user = await require_ocr(request)
        await branches.ensure_loaded()
        if status and status != "all" and status not in db.OCR_STATUSES:
            raise _admin_error(400, "สถานะไม่ถูกต้อง")
        rows = await db.list_ocr_scans(status, doc_type, direction, _ocr_day(date_from), _ocr_day(date_to),
                                       (q or "")[:100])
        rows = branches.filter_records_by_branch(rows, user, branch)
        counts = {st: 0 for st in db.OCR_STATUSES}
        for d in await db.list_ocr_scans():
            if d.get("status") in counts:
                counts[d["status"]] += 1
        return JSONResponse({"ok": True, "items": [_ocr_scan_item(d) for d in rows[:500]], "counts": counts},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ocr/scans/{scan_id}")
    async def ocr_get_scan(scan_id: str, request: Request) -> JSONResponse:
        user = await require_ocr(request)
        state = await db.get_ocr_scan(scan_id)
        if not state:
            raise _admin_error(404, "ไม่พบรายการสแกนนี้")
        await _require_branch(user, state.get("branch_code"), "view")
        return JSONResponse({"ok": True, "scan": _ocr_scan_item(state)}, headers={"Cache-Control": "no-store"})

    @app.patch("/api/admin/ocr/scans/{scan_id}")
    async def ocr_edit_scan(scan_id: str, payload: OcrEditRequest, request: Request) -> JSONResponse:
        user = await require_ocr(request)
        _check_admin_csrf(request)
        state = await db.get_ocr_scan(scan_id)
        if not state:
            raise _admin_error(404, "ไม่พบรายการสแกนนี้")
        await _require_branch(user, state.get("branch_code"), "edit")
        fields = payload.model_dump(exclude_unset=True) if hasattr(payload, "model_dump") else payload.dict(exclude_unset=True)
        changes = await _ocr_edit_changes(state, fields)
        try:
            new = await db.update_ocr_scan(state["scan_id"], changes, user, source="web")
        except db.OcrScanError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "scan": _ocr_scan_item(new)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/ocr/scans/{scan_id}/confirm")
    async def ocr_confirm_scan(scan_id: str, payload: OcrConfirmRequest, request: Request) -> JSONResponse:
        user = await require_ocr(request)
        _check_admin_csrf(request)
        action = (payload.action or "").strip()
        if action not in ("accounting", "stock_in", "stock_out", "shipment", "cancel"):
            raise _admin_error(400, "การกระทำไม่ถูกต้อง")
        state = await db.get_ocr_scan(scan_id)
        if not state:
            raise _admin_error(404, "ไม่พบรายการสแกนนี้")
        fields = payload.model_dump(exclude_unset=True) if hasattr(payload, "model_dump") else payload.dict(exclude_unset=True)
        fields.pop("action", None)
        if fields and action != "cancel" and state.get("status") != "cancelled":
            changes = await _ocr_edit_changes(state, fields)
            try:
                state = await db.update_ocr_scan(state["scan_id"], changes, user, source="web")
            except db.OcrScanError as exc:
                raise _admin_error(exc.status, exc.message) from exc
        res = await confirm_ocr_action(state["scan_id"], action, user, "web", None,
                                       warehouse_code=payload.warehouse_code)
        code = 200 if res.get("ok") else int(res.get("status") or 400)
        return JSONResponse({**res, "scan": _ocr_scan_item(res["scan"]) if res.get("scan") else None},
                            status_code=code, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ocr/summary")
    async def ocr_summary(request: Request, date: str | None = None, month: str | None = None) -> JSONResponse:
        await require_ocr(request)
        today = await db.accounting_summary("today")
        mon = await db.accounting_summary("month")
        out: dict[str, Any] = {"ok": True, "today": today, "month": mon, "timezone": "Asia/Bangkok (UTC+7)"}
        if date:
            d = _ocr_day(date)
            if not d:
                raise _admin_error(400, "รูปแบบวันที่ไม่ถูกต้อง (YYYY-MM-DD)")
            out["day"] = await db.accounting_summary("day", d)
        if month:
            if not re.fullmatch(r"\d{4}-\d{2}", month or ""):
                raise _admin_error(400, "รูปแบบเดือนไม่ถูกต้อง (YYYY-MM)")
            out["month_of"] = await db.accounting_summary("month_of", month)
        entries = await db.list_accounting_entries()
        entries.sort(key=lambda e: e.get("_log_id", 0), reverse=True)
        out["recent"] = [_accounting_item(e) for e in entries[:20]]
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ocr/accounting")
    async def ocr_accounting_list(request: Request, direction: str | None = None, doc_type: str | None = None,
                                  date_from: str | None = None, date_to: str | None = None) -> JSONResponse:
        await require_ocr(request)
        entries = _filter_entries(await db.list_accounting_entries(), direction, doc_type, _ocr_day(date_from),
                                  _ocr_day(date_to))
        return JSONResponse({"ok": True, "items": [_accounting_item(e) for e in entries[:1000]],
                             "summary": db.summarize_entries(entries)}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/export/ocr")
    async def export_ocr(request: Request, format: str | None = "csv", status: str | None = None,
                         doc_type: str | None = None, direction: str | None = None,
                         date_from: str | None = None, date_to: str | None = None) -> Any:
        await require_ocr(request)
        rows = await db.list_ocr_scans(status, doc_type, direction, _ocr_day(date_from), _ocr_day(date_to))
        headers, out = exports.export_ocr_scans(rows, db.OCR_STATUS_TH, ocr.DOC_TYPE_TH, ocr.DIRECTION_TH)
        return _export_response(format, "ocr-scans", "รายการสแกน", headers, out)

    @app.get("/api/admin/export/accounting")
    async def export_accounting(request: Request, format: str | None = "csv", direction: str | None = None,
                                doc_type: str | None = None, date_from: str | None = None,
                                date_to: str | None = None) -> Any:
        await require_ocr(request)
        entries = _filter_entries(await db.list_accounting_entries(), direction, doc_type, _ocr_day(date_from),
                                  _ocr_day(date_to))
        headers, out = exports.export_accounting_entries(entries, ocr.DOC_TYPE_TH, ocr.DIRECTION_TH)
        return _export_response(format, "accounting", "รายรับ-รายจ่าย", headers, out)


    # ---------------------------------------------------------- UO-21: RMA / damaged returns
    async def _uo21_user(request: Request) -> dict[str, Any]:
        return await _logistics_session_user(request)

    async def require_rma_create(request: Request) -> dict[str, Any]:
        user = await _uo21_user(request)
        if not rma_caps(user)["canCreate"]:
            raise _admin_error(403, RMA_CREATE_FORBIDDEN_MSG)
        return user

    async def require_rma_manage(request: Request) -> dict[str, Any]:
        user = await _uo21_user(request)
        if not rma_caps(user)["canManage"]:
            raise _admin_error(403, RMA_MANAGE_FORBIDDEN_MSG)
        return user

    async def require_st_count(request: Request) -> dict[str, Any]:
        user = await _uo21_user(request)
        if not st_caps(user)["canCount"]:
            raise _admin_error(403, ST_COUNT_FORBIDDEN_MSG)
        return user

    @app.get("/admin/rma", response_class=HTMLResponse)
    async def admin_rma_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-rma.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=LOGISTICS_PAGE_HEADERS)

    @app.get("/admin/stocktake", response_class=HTMLResponse)
    async def admin_stocktake_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-stocktake.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/admin/uo21/me")
    async def uo21_me(request: Request) -> JSONResponse:
        user = await _uo21_user(request)
        product_perms = await db.get_product_permissions(int(user["id"]), user["role"])
        whs = await db.list_warehouses()
        await permissions.ensure_loaded()
        return JSONResponse({
            "ok": True, "user": {"id": user["id"], "username": user["username"], "full_name": user["full_name"],
                                 "role": user["role"], "groupLabel": permissions.user_group_label(user)},
            "isAdmin": user["role"] == "admin",
            "canManageProducts": bool(product_perms["can_edit_products"] or product_perms["can_delete_products"]),
            "canManageLogistics": await db.can_manage_logistics(user),
            "canManageOcr": await db.can_manage_ocr(user),
            "rma": rma_caps(user), "stocktake": st_caps(user),
            "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]), "groupLabel": permissions.user_group_label(user),
            "storageUploadEnabled": request.app.state.settings.storage_upload_enabled,
            "warehouses": [{"code": w["code"], "name": w["name"]} for w in whs],
            "reasons": db.RMA_REASON_TH, "resolutions": db.RMA_RESOLUTION_TH,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/uo21/lookup")
    async def uo21_lookup(request: Request, code: str = "", warehouse: str = "") -> JSONResponse:
        user = await _uo21_user(request)
        q = (code or "").strip()
        if not q:
            raise _admin_error(400, "กรุณาระบุบาร์โค้ดหรือรหัสสินค้า (SKU)")
        if len(q) > 128:
            raise _admin_error(400, "รหัสไม่ถูกต้อง")
        product, matched_by = await db.find_product_for_scan(q)
        if product is None:
            cands = await db.search_products(q, limit=8)
            return JSONResponse({"ok": False, "found": False, "candidates": [
                {"sku": c["sku"], "name": c["name"]} for c in cands]}, status_code=404,
                headers={"Cache-Control": "no-store"})
        stock = await db.get_stock_by_warehouse(int(product["id"]))
        wh_ids, _ = await _sales_warehouse_scope(user)
        if wh_ids is not None:
            stock = [r for r in stock if int(r["warehouse_id"]) in wh_ids]
        wh = (warehouse or "").strip().upper()
        here = next((r for r in stock if str(r["code"]).upper() == wh), None) if wh else None
        return JSONResponse({"ok": True, "found": True, "matchedBy": matched_by, "product": {
            "id": int(product["id"]), "sku": product["sku"], "name": product["name"],
            "barcode": product.get("barcode"), "unit": product.get("unit") or "ชิ้น",
            "warehouses": [{"code": r["code"], "name": r["name"], "on_hand_qty": int(r["on_hand_qty"]),
                            "reserved_qty": int(r["reserved_qty"]), "available_qty": int(r["available_qty"])}
                           for r in stock]},
            "warehouse": ({"code": here["code"], "on_hand_qty": int(here["on_hand_qty"]),
                           "reserved_qty": int(here["reserved_qty"])} if here else None)},
            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/rma")
    async def rma_list_api(request: Request, status: str | None = None, q: str | None = None) -> JSONResponse:
        user = await _uo21_user(request)
        if status and status != "all" and status not in db.RMA_STATUSES:
            raise _admin_error(400, "สถานะไม่ถูกต้อง")
        rows, meta = await db.list_rmas(status, (q or "")[:100])
        return JSONResponse({"ok": True, "items": [_rma_item(r) for r in rows[:500]], "counts": meta["counts"],
                             "summary": meta["summary"], "caps": rma_caps(user),
                             "statuses": db.RMA_STATUS_TH, "resolutions": db.RMA_RESOLUTION_TH},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/rma")
    async def rma_create_api(payload: RmaCreateRequest, request: Request) -> JSONResponse:
        user = await require_rma_create(request)
        _check_admin_csrf(request)
        s: Settings = request.app.state.settings
        try:
            state = await db.create_rma(payload.model_dump(), user, source="web")
        except db.RmaError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        warn = None
        if payload.data_base64 or payload.image_url:
            try:
                url, path = await _uo21_photo_from_payload(s, state["rma_id"], payload.data_base64, payload.image_url)
                state = await db.add_rma_photo(state["rma_id"], {"url": url, "path": path}, user, source="web")
            except HTTPException as exc:
                warn = "เปิดเคสแล้ว แต่แนบรูปไม่สำเร็จ: " + str(exc.detail)
            except db.RmaError as exc:
                warn = "เปิดเคสแล้ว แต่แนบรูปไม่สำเร็จ: " + exc.message
        return JSONResponse({"ok": True, "rma": _rma_item(state), "warning": warn}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/rma/quarantine")
    async def rma_quarantine_api(request: Request, q: str | None = None) -> JSONResponse:
        await _uo21_user(request)
        data = await db.list_quarantine_stock(sku=(q or "").strip()[:100] or None)
        return JSONResponse({
            "ok": True,
            "warehouse": data["warehouse"],
            "items": data["items"],
            "total_skus": data["total_skus"],
            "total_qty": data["total_qty"],
            "pending_count": data["pending_count"],
            "claim_count": data["claim_count"],
            "pending_cases": [_rma_item(r) for r in data["pending_cases"]],
            "claim_cases": [_rma_item(r) for r in data["claim_cases"]],
            "summary": data["summary"],
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/rma/{rma_id}")
    async def rma_get_api(rma_id: str, request: Request) -> JSONResponse:
        user = await _uo21_user(request)
        state = await db.get_rma(rma_id)
        if not state:
            raise _admin_error(404, "ไม่พบเคสรับคืนนี้")
        return JSONResponse({"ok": True, "rma": _rma_item(state), "caps": rma_caps(user)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/rma/{rma_id}/photos")
    async def rma_photo_api(rma_id: str, payload: RmaPhotoRequest, request: Request) -> JSONResponse:
        user = await require_rma_create(request)
        _check_admin_csrf(request)
        s: Settings = request.app.state.settings
        state = await db.get_rma(rma_id)
        if not state:
            raise _admin_error(404, "ไม่พบเคสรับคืนนี้")
        url, path = await _uo21_photo_from_payload(s, state["rma_id"], payload.data_base64, payload.image_url)
        try:
            state = await db.add_rma_photo(state["rma_id"], {"url": url, "path": path}, user, source="web")
        except db.RmaError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "rma": _rma_item(state)}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/rma/{rma_id}/action")
    async def rma_action_api(rma_id: str, payload: RmaActionRequest, request: Request) -> JSONResponse:
        user = await require_rma_manage(request)
        _check_admin_csrf(request)
        action = (payload.action or "").strip().lower()
        note = (payload.note or "").strip() or None
        try:
            if action == "inspecting":
                state = await db.set_rma_status(rma_id, "inspecting", user, source="web", note=note)
            elif action in ("cancel", "cancelled"):
                state = await db.set_rma_status(rma_id, "cancelled", user, source="web", note=note)
            elif action in db.RMA_RESOLUTIONS:
                if action == "restock" and not rma_caps(user)["canRestock"]:
                    raise _admin_error(403, RMA_RESTOCK_FORBIDDEN_MSG)
                state = await db.resolve_rma(
                    rma_id, action, user, source="web", note=note,
                    target_warehouse_code=(payload.target_warehouse_code or "").strip() or None,
                    dispose_qty=payload.qty,
                )
            else:
                raise _admin_error(400, "คำสั่งไม่ถูกต้อง")
        except db.RmaError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "rma": _rma_item(state)}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/export/rma")
    async def export_rma(request: Request, format: str | None = "csv", status: str | None = None,
                         q: str | None = None) -> Any:
        await _uo21_user(request)
        rows, _meta = await db.list_rmas(status, (q or "")[:100])
        headers = ["รหัสเคส", "เลขที่เอกสาร", "SKU", "สินค้า", "คลัง", "จำนวน", "เหตุผล", "ลูกค้า/โครงการ",
                   "หมายเหตุ", "สถานะ", "ผลการปิดเคส", "บันทึกเข้าสต็อกแล้ว", "จำนวนรูป", "ผู้เปิดเคส",
                   "สร้างเมื่อ (UTC+7)", "อัปเดตล่าสุด (UTC+7)"]
        out = [[r.get("rma_id"), r.get("ref_no"), r.get("sku"), r.get("product_name"), r.get("warehouse_code"),
                int(r.get("qty") or 0), db.RMA_REASON_TH.get(r.get("reason"), r.get("reason")), r.get("party_name"),
                r.get("note"), db.RMA_STATUS_TH.get(r.get("status"), r.get("status")),
                db.RMA_RESOLUTION_TH.get(r.get("resolution"), "") if r.get("resolution") else "",
                "ใช่" if r.get("stock_posted") else "ไม่", len(r.get("photos") or []), r.get("created_by"),
                _uo21_time(r.get("created_at")), _uo21_time(r.get("updated_at"))] for r in rows]
        return _export_response(format, "rma", "รับคืน-ชำรุด", headers, out)

    # ---------------------------------------------------------- UO-21: stock take / cycle count
    @app.get("/api/admin/stocktake")
    async def st_list_api(request: Request, status: str | None = None,
                          warehouse: str | None = None) -> JSONResponse:
        user = await _uo21_user(request)
        if status and status != "all" and status not in db.STOCKTAKE_STATUSES:
            raise _admin_error(400, "สถานะไม่ถูกต้อง")
        rows, counts = await db.list_stocktakes(status, warehouse)
        return JSONResponse({"ok": True, "items": [_st_out(r, detail=False) for r in rows[:300]], "counts": counts,
                             "caps": st_caps(user), "statuses": db.STOCKTAKE_STATUS_TH},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stocktake")
    async def st_create_api(payload: StockTakeCreateRequest, request: Request) -> JSONResponse:
        user = await require_st_count(request)
        _check_admin_csrf(request)
        wh = (payload.warehouse_code or "").strip()
        if not wh:
            raise _admin_error(400, "กรุณาเลือกคลัง")
        try:
            st = await db.create_stocktake(wh, user, title=payload.title, ref_no=payload.ref_no,
                                           preload=bool(payload.preload), source="web")
        except db.StockTakeError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "session": _st_out(await db.refresh_stocktake_view(st))}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/stocktake/{count_id}")
    async def st_get_api(count_id: str, request: Request) -> JSONResponse:
        user = await _uo21_user(request)
        st = await db.get_stocktake(count_id)
        if not st:
            raise _admin_error(404, "ไม่พบรอบนับสต็อกนี้")
        return JSONResponse({"ok": True, "session": _st_out(await db.refresh_stocktake_view(st)),
                             "caps": st_caps(user)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stocktake/{count_id}/count")
    async def st_count_api(count_id: str, payload: StockTakeCountRequest, request: Request) -> JSONResponse:
        user = await require_st_count(request)
        _check_admin_csrf(request)
        code = (payload.code or "").strip()
        if not code:
            raise _admin_error(400, "กรุณาระบุบาร์โค้ดหรือรหัสสินค้า (SKU)")
        product, _m = await db.find_product_for_scan(code)
        if product is None:
            raise _admin_error(404, f"ไม่พบสินค้าที่ตรงกับ \"{code}\"")
        cq = payload.counted_qty
        if cq is not None and cq != "":
            if isinstance(cq, bool):
                raise _admin_error(400, "จำนวนที่นับต้องเป็นจำนวนเต็ม")
            try:
                if isinstance(cq, float) and not cq.is_integer():
                    raise ValueError
                cq = int(str(cq).strip()) if isinstance(cq, str) else int(cq)
            except (TypeError, ValueError):
                raise _admin_error(400, "จำนวนที่นับต้องเป็นจำนวนเต็ม") from None
        else:
            cq = None
        try:
            st, item = await db.count_stocktake_item(count_id, product, cq, user, note=payload.note, source="web")
        except db.StockTakeError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "session": _st_out(await db.refresh_stocktake_view(st)),
                             "item": _st_item_out(item)}, headers={"Cache-Control": "no-store"})

    @app.delete("/api/admin/stocktake/{count_id}/items/{product_id}")
    async def st_remove_api(count_id: str, product_id: int, request: Request) -> JSONResponse:
        user = await require_st_count(request)
        _check_admin_csrf(request)
        try:
            st = await db.remove_stocktake_item(count_id, product_id, user, source="web")
        except db.StockTakeError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "session": _st_out(await db.refresh_stocktake_view(st))},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stocktake/{count_id}/submit")
    async def st_submit_api(count_id: str, request: Request) -> JSONResponse:
        user = await require_st_count(request)
        _check_admin_csrf(request)
        try:
            st = await db.submit_stocktake(count_id, user, source="web")
        except db.StockTakeError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "session": _st_out(await db.refresh_stocktake_view(st))},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stocktake/{count_id}/approve")
    async def st_approve_api(count_id: str, request: Request) -> JSONResponse:
        user = await _uo21_user(request)
        _check_admin_csrf(request)
        if not st_caps(user)["canApprove"]:
            raise _admin_error(403, ST_APPROVE_FORBIDDEN_MSG)
        try:
            st = await db.approve_stocktake(count_id, user, source="web")
        except db.StockTakeError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "session": _st_out(await db.refresh_stocktake_view(st))},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/stocktake/{count_id}/cancel")
    async def st_cancel_api(count_id: str, request: Request) -> JSONResponse:
        user = await require_st_count(request)
        _check_admin_csrf(request)
        try:
            st = await db.cancel_stocktake(count_id, user, source="web")
        except db.StockTakeError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "session": _st_out(await db.refresh_stocktake_view(st))},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/export/stocktake")
    async def export_stocktake(request: Request, format: str | None = "csv", status: str | None = None,
                               count_id: str | None = None) -> Any:
        await _uo21_user(request)
        if count_id:
            one = await db.get_stocktake(count_id)
            rows = [one] if one else []
        else:
            rows, _c = await db.list_stocktakes(status)
        headers = ["รหัสรอบนับ", "คลัง", "ชื่อรอบ/เอกสาร", "สถานะรอบ", "SKU", "สินค้า", "ยอดระบบ (ตอนนับ)",
                   "ยอดจอง", "ยอดนับได้", "ผลต่าง", "ยอดระบบก่อนอนุมัติ", "ปรับไป", "หมายเหตุ", "ผู้นับ",
                   "สร้างเมื่อ (UTC+7)", "อัปเดตล่าสุด (UTC+7)"]
        out: list[list[Any]] = []
        for r in rows:
            items = r.get("items") or [None]
            for i in items:
                i = i or {}
                out.append([r.get("count_id"), r.get("warehouse_code"), r.get("title") or r.get("ref_no"),
                            db.STOCKTAKE_STATUS_TH.get(r.get("status"), r.get("status")), i.get("sku"), i.get("name"),
                            i.get("system_on_hand"), i.get("reserved_qty"), i.get("counted_qty"),
                            variance_label(i.get("variance")) if i else "", i.get("approved_system_on_hand"),
                            i.get("posted_change"), i.get("note"), i.get("counted_by"),
                            _uo21_time(r.get("created_at")), _uo21_time(r.get("updated_at"))])
        return _export_response(format, "stocktake", "นับสต็อก", headers, out)



    # ---------------------------------------------------------- existing image maintenance
    @app.get("/api/admin/image-maintenance")
    async def admin_image_maintenance_status(request: Request) -> JSONResponse:
        await require_admin(request)
        return JSONResponse(storage.maintenance_status(), headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/image-maintenance")
    async def admin_image_maintenance_start(request: Request) -> JSONResponse:
        await require_admin(request)
        _check_admin_csrf(request)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            raise _admin_error(400, "ข้อมูลคำขอไม่ถูกต้อง")
        action = payload.get("action", "preview")
        if action not in ("preview", "apply"):
            raise _admin_error(400, "คำสั่งไม่ถูกต้อง")
        apply = action == "apply"
        if apply:
            status = storage.maintenance_status()
            if status.get("state") == "running":
                raise _admin_error(409, "กำลังตรวจสอบหรือย่อรูปอยู่ กรุณารอให้เสร็จก่อน")
            if not status.get("can_apply") or payload.get("job_id") != status.get("id"):
                raise _admin_error(409, "กรุณาตรวจสอบรูปเดิมก่อน แล้วจึงยืนยันการย่อรูป")
        try:
            started = storage.start_image_maintenance(request.app.state.settings, apply=apply)
        except storage.StorageError as exc:
            raise _admin_error(409, exc.message) from exc
        if not started:
            raise _admin_error(409, "กำลังตรวจสอบหรือย่อรูปอยู่ กรุณารอให้เสร็จก่อน")
        return JSONResponse(storage.maintenance_status(), status_code=202, headers={"Cache-Control": "no-store"})

    _register_uo22(app)
    _register_uo23(app)
    _register_uo24(app)
    _register_uo26(app)
    _register_uo34(app)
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
            configured = _normalize_web_base(s.public_base_url)
            if configured:
                allowed.add(urlparse(configured).netloc.lower())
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
        "role": u["role"], "groupLabel": permissions.user_group_display(u),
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


async def _product_stock_scope(user: dict[str, Any], branch: str | None = None,
                               warehouse: str | None = None, *, export_all: bool = False) -> dict[str, Any] | None:
    # Unit tests with an in-memory database have no PostgreSQL pool.
    if getattr(db, "_pool", None) is None:
        return None
    return await stock_breakdown.resolve(user, branch, warehouse, export_all=export_all)


async def _scoped_catalog_response(product: dict[str, Any] | None, user: dict[str, Any],
                                   status: int = 200, **extra: Any) -> JSONResponse:
    if not product:
        return _catalog_response(product, status, **extra)
    scope = await _product_stock_scope(user)
    if scope is None:
        return _catalog_response(product, status, **extra)
    item = _catalog_item(product)
    await stock_breakdown.attach([item], scope)
    return JSONResponse({"ok": True, "product": item, "stockScope": stock_breakdown.public(scope), **extra},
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


async def _product_perms(user: dict[str, Any] | None) -> dict[str, bool]:
    """Live effective per-user product permissions (admin always full)."""
    if not user:
        return {"can_edit_products": False, "can_delete_products": False}
    return await db.get_product_permissions(int(user["id"]), user.get("role"))


async def _can_edit_products(user: dict[str, Any] | None) -> bool:
    return (await _product_perms(user))["can_edit_products"]


async def _can_delete_products(user: dict[str, Any] | None) -> bool:
    return (await _product_perms(user))["can_delete_products"]


async def handle_create_product_request(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                        s: Settings) -> list[dict[str, Any]]:
    if not await _can_edit_products(user):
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
    if not await _can_edit_products(user):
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
    if not await _can_edit_products(user):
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
    if line_user_id and await _ql_load(user["id"], line_user_id):
        return await handle_quote_logo_image(message, user, line_user_id, s, line)
    if line_user_id:
        try:
            _es_pend = await esign.get_pending_upload(int(user["id"]), line_user_id)
        except Exception:
            _es_pend = None
        if _es_pend:
            if line is None:
                return [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่")]
            try:
                data, _ct = await line.get_message_content(str(message.get("id") or ""), max_bytes=esign.MAX_CONTRACT_BYTES)
            except Exception:
                return [flex.text_message("⚠️ ดาวน์โหลดรูปเอกสารจาก LINE ไม่สำเร็จ กรุณาส่งใหม่")]
            return await secretary.handle_line_contract_upload(data, "contract.jpg", user, line_user_id, s, base_url=_web_base(s) or "")
        try:
            _rc_pend = await secretary.get_pending_receipt(int(user["id"]), line_user_id)
        except Exception:
            _rc_pend = None
        if _rc_pend:
            if line is None:
                return [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่")]
            try:
                data, _ct = await line.get_message_content(str(message.get("id") or ""), max_bytes=s.max_upload_bytes)
                rec = await secretary.process_receipt_image(data, user, line_user_id, s)
                claim = rec["claim"]
                web_path = "/admin/expenses" if user.get("role") == "admin" else "/my/expenses"
                edit_url = _web_url(s, web_path)
                submit_data = expense_postback(s.action_signing_secret, "exs", user["id"], claim["claim_id"])
                return [flex.receipt_draft_claim_card(claim, submit_data=submit_data, edit_url=edit_url)]
            except Exception as exc:
                return [flex.text_message("⚠️ เก็บบิลไม่สำเร็จ: " + str(exc))]
    if line_user_id:
        try:
            logi_pending = await db.get_pending_logistics_photo(line_user_id, user["id"])
        except Exception:
            log.exception("pending logistics photo lookup failed")
            logi_pending = None
        if logi_pending:
            return await handle_logistics_image(logi_pending, message, user, line_user_id, s, line)
        try:
            rma_pending = await db.get_pending_rma_photo(line_user_id, user["id"])
        except Exception:
            log.exception("pending rma photo lookup failed")
            rma_pending = None
        if rma_pending:
            return await handle_rma_image(rma_pending, message, user, line_user_id, s, line)
        try:
            ocr_pending = await db.get_pending_ocr(line_user_id, user["id"])
        except Exception:
            log.exception("pending ocr lookup failed")
            ocr_pending = None
        if ocr_pending:
            return await handle_ocr_image(ocr_pending, message, user, line_user_id, s, line)
    if not await _can_edit_products(user):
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
        with storage.capture_upload_stats() as image_stats:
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
    delete_data = (photo_delete_postback(s.action_signing_secret, "dia", user["id"], int(product_id), int(added["image_id"]))
                   if await _can_delete_photos(user) else None)
    note = storage.compression_note(image_stats)
    extra = {"compression_note": note} if note else {}
    return [flex.photo_uploaded_card({**product, "sku": product.get("sku", sku)}, url, is_primary,
                                     delete_data=delete_data, **extra)]


# ------------------------------------------------------------------ LINE: stock action menu (รับเข้า / ตัดสต็อก / ปรับยอด)
STOCK_MENU_TTL_SECONDS = 600
STOCK_MENU_ACTIONS = ("in", "out", "adjust")
STOCK_MENU_EXPIRED_MSG = "⌛ ปุ่มเมนูนี้หมดอายุแล้ว (เกิน 10 นาที) กรุณาเช็กสินค้าใหม่อีกครั้ง"
STOCK_MENU_INVALID_MSG = "ปุ่มเมนูไม่ถูกต้อง กรุณาเช็กสินค้าใหม่อีกครั้ง"


def _menu_sig(secret: str, *parts: Any) -> str:
    msg = "stock-menu:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def stock_menu_postback(secret: str, act: str, user_id: int, product_id: int = 0, action: str = "",
                        warehouse_id: int = 0, now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + STOCK_MENU_TTL_SECONDS
    if act == "sm":
        fields = {"act": "sm", "k": action, "p": int(product_id), "u": int(user_id), "e": exp}
        sig = _menu_sig(secret, "sm", action, product_id, user_id, exp)
    elif act == "sw":
        fields = {"act": "sw", "k": action, "p": int(product_id), "w": int(warehouse_id), "u": int(user_id), "e": exp}
        sig = _menu_sig(secret, "sw", action, product_id, warehouse_id, user_id, exp)
    else:
        fields = {"act": "sx", "u": int(user_id), "e": exp}
        sig = _menu_sig(secret, "sx", user_id, exp)
    fields["s"] = sig
    return urlencode(fields)


async def _stock_menu_allowed(action: str, user: dict[str, Any], stock: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Active warehouses (from stock rows) where this user may perform the action, using live DB permissions."""
    await permissions.ensure_loaded()
    role = user["role"]
    feat = {"adjust": "stock.adjust", "in": "stock.receive"}.get(action, "stock.deduct")
    if not permissions.can(user, feat):
        return []
    if role == "admin":
        return list(stock)
    if permissions.has_custom_warehouse_scope(user):
        act_key = {"adjust": "adjust", "in": "receive"}.get(action, "deduct")
        return [r for r in stock if permissions.can_warehouse(user, r["code"], act_key)]
    perms = {p["code"]: p for p in await db.get_user_warehouse_permissions(user["id"])}
    if action == "adjust":
        return [r for r in stock if perms.get(r["code"])]
    flag = "can_receive" if action == "in" else "can_deduct"
    # UO-37: a role that is not allowed by default but was granted the feature may use its assigned warehouses.
    granted_extra = action == "in" and role not in RECEIVE_ROLES
    return [r for r in stock if perms.get(r["code"]) and (granted_extra or perms[r["code"]].get(flag))]


async def _stock_menu_buttons(product: dict[str, Any], stock: list[dict[str, Any]], user: dict[str, Any],
                              line_user_id: str, s: Settings) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    labels = {"in": "📥 รับเข้า", "out": "✂️ ตัดสต็อก", "adjust": "🧮 ปรับยอด"}
    for action in STOCK_MENU_ACTIONS:
        if await _stock_menu_allowed(action, user, stock):
            out.append((labels[action], stock_menu_postback(s.action_signing_secret, "sm", user["id"],
                                                            int(product["id"]), action)))
    try:
        can_transfer_here = bool(line_user_id and await _transfer_sources(user, stock))
    except Exception:
        can_transfer_here = False
    if can_transfer_here:
        out.append(("🔄 โอนคลัง", transfer_postback(s.action_signing_secret, "xfb", user["id"], int(product["id"]))))
    return out


def _menu_int(params: dict[str, list[str]], key: str) -> int | None:
    v = (params.get(key) or [""])[0]
    if not v.isdigit() or len(v) > 18:
        return None
    return int(v)


async def handle_stock_menu_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                     line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    secret = s.action_signing_secret
    sig = (params.get("s") or [""])[0]
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    if uid is None or exp is None or not line_user_id:
        return [flex.text_message(STOCK_MENU_INVALID_MSG)]

    if act == "sx":
        if not hmac.compare_digest(sig, _menu_sig(secret, "sx", uid, exp)):
            return [flex.text_message(STOCK_MENU_INVALID_MSG)]
        if uid != user["id"]:
            return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
        if await db.get_pending_stock(line_user_id, user["id"]):
            await db.clear_pending_stock(user["id"], line_user_id)
        return [flex.text_message("❌ ยกเลิกแล้ว ไม่มีการเปลี่ยนแปลงสต็อก")]

    action = (params.get("k") or [""])[0]
    pid = _menu_int(params, "p")
    if action not in STOCK_MENU_ACTIONS or pid is None:
        return [flex.text_message(STOCK_MENU_INVALID_MSG)]
    wid = None
    if act == "sm":
        expected = _menu_sig(secret, "sm", action, pid, uid, exp)
    else:
        wid = _menu_int(params, "w")
        if wid is None:
            return [flex.text_message(STOCK_MENU_INVALID_MSG)]
        expected = _menu_sig(secret, "sw", action, pid, wid, uid, exp)
    if not hmac.compare_digest(sig, expected):
        await _log("[postback] stock menu bad sig", user, line_user_id, None, "stock_menu_bad_sig")
        return [flex.text_message(STOCK_MENU_INVALID_MSG)]
    if uid != user["id"]:
        await _log("[postback] stock menu wrong user", user, line_user_id, None, "stock_menu_wrong_user")
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message(STOCK_MENU_EXPIRED_MSG)]

    product = await db.get_product_by_id_active(pid)
    if not product:
        return [flex.text_message("ไม่พบสินค้านี้ หรือสินค้าถูกปิดใช้งาน")]
    stock = await db.get_stock_by_warehouse(pid)
    allowed = await _stock_menu_allowed(action, user, stock)
    label = flex.STOCK_ACTION_LABELS[action]
    if not allowed:
        await _log("[postback] stock menu forbidden", user, line_user_id, pid, "stock_menu_forbidden")
        if action == "adjust":
            return [flex.text_message("การปรับยอดคงเหลือทำได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น")]
        if action == "in" and not permissions.can(user, "stock.receive"):
            return [flex.text_message(f"บัญชีของคุณไม่มีสิทธิ์{label} (สำหรับผู้ดูแลระบบและพนักงานคลังเท่านั้น)")]
        if action == "out" and not permissions.can(user, "stock.deduct"):
            return [flex.text_message(f"บัญชีของคุณไม่มีสิทธิ์{label} (สำหรับผู้ดูแลระบบ พนักงานคลัง และฝ่ายขายเท่านั้น)")]
        return [flex.text_message(f"คุณไม่มีสิทธิ์{label}ในคลังใดเลย")]

    if act == "sm":
        buttons = []
        for w in allowed:
            name = str(w.get("name") or w["code"])
            buttons.append((f"{name} (มีจริง {_fmt_menu_qty(w.get('on_hand_qty'))})"[:20] if len(name) > 12 else name,
                            stock_menu_postback(secret, "sw", user["id"], pid, action, int(w["warehouse_id"]))))
        await _log("[postback] stock menu picker", user, line_user_id, pid, f"stock_menu_{action}")
        return [flex.warehouse_picker_card(action, product, allowed, buttons,
                                           stock_menu_postback(secret, "sx", user["id"]))]

    wh = next((w for w in allowed if int(w["warehouse_id"]) == wid), None)
    if wh is None:
        await _log("[postback] stock menu wh forbidden", user, line_user_id, pid, "stock_menu_wh_forbidden")
        return [flex.text_message(f"ไม่พบคลังนี้ หรือคุณไม่มีสิทธิ์{label}ในคลังนี้")]
    # a new warehouse choice replaces any earlier pending prompt
    if await db.get_pending_stock(line_user_id, user["id"]):
        await db.clear_pending_stock(user["id"], line_user_id)
    await db.start_pending_stock(user["id"], line_user_id, pid, action, wh["code"])
    await _log("[postback] stock menu prompt", user, line_user_id, pid, f"stock_prompt_{action}")
    return [flex.text_message(_stock_prompt_text(action, product, wh))]


def _fmt_menu_qty(v: Any) -> str:
    try:
        return f"{int(v):,}"
    except Exception:
        return str(v)


def _stock_prompt_text(action: str, product: dict[str, Any], wh: dict[str, Any]) -> str:
    unit = product.get("unit") or "ชิ้น"
    head = (f"{flex.STOCK_ACTION_ICONS[action]} {flex.STOCK_ACTION_LABELS[action]}: {product['sku']} ({product['name']})\n"
            f"คลัง: {wh.get('name') or wh['code']} ({wh['code']})\n"
            f"คงเหลือปัจจุบัน (มีจริง): {_fmt_menu_qty(wh.get('on_hand_qty'))} {unit}"
            f" · พร้อมขาย {_fmt_menu_qty(wh.get('available_qty'))} {unit}\n\n")
    if action == "in":
        body = ("พิมพ์ จำนวนรับเข้า และ เลขที่เอกสาร (จำเป็น) คั่นด้วยเว้นวรรค\n"
                "เช่น  10 PO-001\n"
                "ใส่หมายเหตุต่อท้ายได้ เช่น  10 PO-001 ของเข้าจากโรงงาน")
    elif action == "out":
        body = ("พิมพ์ จำนวนที่ตัด และ เลขที่เอกสาร (จำเป็น) คั่นด้วยเว้นวรรค\n"
                "เช่น  2 SO-001\n"
                "ใส่หมายเหตุต่อท้ายได้ เช่น  2 SO-001 ส่งลูกค้า")
    else:
        body = ("พิมพ์ ยอดคงเหลือใหม่ที่นับได้จริง (ไม่ใช่ส่วนต่าง) และ เลขที่เอกสาร (จำเป็น) คั่นด้วยเว้นวรรค\n"
                "เช่น  15 ADJ-001\n"
                "ใส่หมายเหตุต่อท้ายได้ เช่น  15 ADJ-001 นับสต็อกประจำเดือน")
    return head + body + "\n\nพิมพ์ภายใน 10 นาที · พิมพ์ ยกเลิก เพื่อยกเลิก"


_MENU_QTY_RE = re.compile(r"^\d{1,7}$")


def _parse_stock_prompt_reply(action: str, text: str) -> tuple[int | None, str | None, str | None, str | None]:
    """Returns (qty, ref_no, note, error)."""
    cleaned = " ".join(text.translate(THAI_DIGITS).split())
    tokens = cleaned.split(" ") if cleaned else []
    label = "ยอดคงเหลือใหม่" if action == "adjust" else ("จำนวนรับเข้า" if action == "in" else "จำนวนที่ตัด")
    example = {"in": "10 PO-001", "out": "2 SO-001", "adjust": "15 ADJ-001"}[action]
    if not tokens:
        return None, None, None, f"กรุณาพิมพ์{label}และเลขที่เอกสาร เช่น  {example}"
    qty_tok = tokens[0].replace(",", "")
    if not _MENU_QTY_RE.match(qty_tok):
        return None, None, None, f"{label}ต้องเป็นจำนวนเต็ม เช่น  {example}"
    qty = int(qty_tok)
    if action in ("in", "out") and qty <= 0:
        return None, None, None, f"{label}ต้องมากกว่า 0"
    if qty > 1_000_000:
        return None, None, None, "จำนวนมากเกินไป"
    if len(tokens) < 2:
        return None, None, None, f"กรุณาระบุเลขที่เอกสาร (จำเป็น) ต่อท้าย{label} เช่น  {example}"
    ref_no, err = validate_ref_no(tokens[1])
    if err or not ref_no:
        return None, None, None, err or "กรุณาระบุเลขที่เอกสาร"
    note = " ".join(tokens[2:]).strip() or None
    if note and len(note) > 500:
        return None, None, None, "หมายเหตุยาวเกิน 500 ตัวอักษร"
    return qty, ref_no, note, None


async def handle_stock_prompt_reply(text: str, pending: dict[str, Any], user: dict[str, Any],
                                    line_user_id: str, s: Settings) -> list[dict[str, Any]] | None:
    """Handle '<qty> <ref_no> [note]'. Returns None when the text should be treated as a product search."""
    action = pending["action"]
    first = text.strip().split(" ")[0] if text.strip() else ""
    looks_numeric = bool(re.match(r"^[0-9๐-๙]", first))
    qty, ref_no, note, err = _parse_stock_prompt_reply(action, text)
    if err:
        if not looks_numeric:
            return None  # not a reply: let it fall through to search
        return [flex.text_message("⚠️ " + err + "\n(รายการยังค้างอยู่ พิมพ์ใหม่ได้เลย หรือพิมพ์ ยกเลิก)")]

    product = await db.get_product_by_id_active(pending["product_id"])
    if not product:
        await db.clear_pending_stock(user["id"], line_user_id)
        return [flex.text_message("ไม่พบสินค้านี้ หรือสินค้าถูกปิดใช้งาน")]
    kind = {"in": "receive", "out": "deduct", "adjust": "adjust"}[action]
    cmd = Command(kind, sku=product["sku"], warehouse_code=pending["warehouse_code"], qty=int(qty),
                  ref_no=ref_no, note=note)
    raw = f"[stock menu] {text}"
    if kind == "deduct":
        msgs = await handle_deduct_request(cmd, raw, user, line_user_id, s)
    else:
        msgs = await handle_stock_request(cmd, raw, user, line_user_id, s)
    # clear the prompt once the confirmation card was produced; keep it on validation/permission errors
    blob = json.dumps(msgs, ensure_ascii=False)
    if "a=confirm&" in blob or "a=cs&" in blob:
        await db.clear_pending_stock(user["id"], line_user_id)
    return msgs


async def handle_file(event: dict[str, Any], line_user_id: str | None, s: Settings, line: Any) -> list[dict[str, Any]]:
    message = event.get("message") or {}
    user = await db.get_user_by_line_id(line_user_id) if line_user_id else None
    if user is None:
        return [flex.login_prompt_card(s.liff_url)]
    if line_user_id and await esign.get_pending_upload(int(user["id"]), line_user_id):
        if line is None:
            return [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่")]
        fname = str(message.get("fileName") or "contract.pdf")
        try:
            data, _ct = await line.get_message_content(str(message.get("id") or ""), max_bytes=esign.MAX_CONTRACT_BYTES)
        except Exception:
            return [flex.text_message("⚠️ ดาวน์โหลดไฟล์จาก LINE ไม่สำเร็จ กรุณาส่งใหม่อีกครั้ง")]
        return await secretary.handle_line_contract_upload(data, fname, user, line_user_id, s, base_url=_web_base(s) or "")
    return [flex.text_message("📄 หากต้องการส่งไฟล์สัญญาเพื่อเซ็นชื่อ 2 ฝ่าย ให้พิมพ์ 'เซ็นเอกสาร' ก่อนแล้วค่อยส่งไฟล์ PDF ครับ")]


# ------------------------------------------------------------------ bot logic
async def _record_group_text(event: dict[str, Any], s: Settings, line: Any = None) -> None:
    source = event.get("source") or {}
    line_user_id = source.get("userId")

    if source.get("type") == "group" and source.get("groupId"):
        _gtxt = str((event.get("message") or {}).get("text") or "").strip()
        if _gtxt and not _gtxt.startswith(("เปิดกลุ่มงาน", "ปิดกลุ่มงาน", "สรุปกลุ่ม", "หาลิงก์")):
            try:
                _gu = await db.get_user_by_line_id(line_user_id) if line_user_id else None
                _sname = (_gu.get("full_name") or _gu.get("username")) if _gu else (str(line_user_id or "สมาชิก")[:10])
                await secretary.record_group_message(
                    str(source["groupId"]), line_user_id, str(_sname), _gtxt,
                    line=line, settings=s if line is not None else None,
                    username=str(_gu["username"]) if _gu and _gu.get("username") else None,
                )
            except Exception:
                log.debug("group message log skipped", exc_info=True)


async def _handle_line_event(event: dict[str, Any], s: Settings, line: Any = None) -> list[dict[str, Any]]:
    etype = event.get("type")
    source = event.get("source") or {}
    line_user_id = source.get("userId")

    if etype == "follow":
        return [flex.login_prompt_card(s.liff_url, "ยินดีต้อนรับ! กรุณาเข้าสู่ระบบเพื่อเริ่มเช็กสต็อกสินค้า")]

    if etype == "message" and (event.get("message") or {}).get("type") == "text":
        return await handle_text(event, line_user_id, s)

    if etype == "message" and (event.get("message") or {}).get("type") == "image":
        return await handle_image(event, line_user_id, s, line)

    if etype == "message" and (event.get("message") or {}).get("type") == "file":
        return await handle_file(event, line_user_id, s, line)

    if etype == "message" and (event.get("message") or {}).get("type") == "location":
        return await handle_location(event, line_user_id, s)

    if etype == "postback":
        return await handle_postback(event, line_user_id, s)

    return []



# ------------------------------------------------------------------ UO-65: prefix-only replies in LINE groups/rooms
_GROUP_CONTEXT_EVENT = "group_flow_uo65"
_GROUP_CONTEXT_TTL_MINUTES = 60
_GROUP_SEP = r"\s:,\-：，－︰﹣﹐－─–—"
_GROUP_SEP_RE = re.compile("[" + _GROUP_SEP + "]+")
_GROUP_AI_TOGGLES = {
    "ai เปิด": "ai เปิด", "ai ปิด": "ai ปิด", "ai on": "ai on", "ai off": "ai off",
}

_GROUP_TEXT_FLOWS = {
    "quote": ("quote_wiz_state",),
    "doc": ("uo30_doc_wizard_state",),
    "promptpay": ("promptpay_amount_wait",),
    "stock": ("pending_stock_in", "pending_stock_out", "pending_stock_adj"),
    "transfer": ("pending_xfer_sku", "pending_xfer_src", "pending_xfer_dst", "pending_xfer_qty", "pending_xfer_ref"),
    "edit": ("pending_prod_edit",),
}
_GROUP_MEDIA_FLOWS = {
    "logo": ("quote_logo_wait",),
    "contract": ("esign_pending_upload",),
    "receipt": ("sec_pending_receipt",),
    "logistics": ("pending_logi_photo",),
    "rma": ("rma_photo_pending",),
    "ocr": ("ocr_pending",),
    "photo": ("pending_photo",),
}
_GROUP_FLOWS = {**_GROUP_TEXT_FLOWS, **_GROUP_MEDIA_FLOWS}
_GROUP_FLOW_BY_TYPE = {t: name for name, types in _GROUP_FLOWS.items() for t in types}


def _group_strip_separators(text: str) -> str:
    m = _GROUP_SEP_RE.match(text)
    return (text[m.end():] if m else text).strip()


def parse_group_prefix(message: dict[str, Any], bot_user_id: str | None = None) -> str | None:
    """Return the command remainder if a group message addresses the bot, otherwise None."""
    text = str(message.get("text") or "")
    mention = message.get("mention")
    mentionees = mention.get("mentionees") if isinstance(mention, dict) else None
    if isinstance(mentionees, list):
        for m in mentionees:
            if not isinstance(m, dict) or m.get("type") == "all":
                continue
            is_bot = m.get("isSelf") is True or bool(
                bot_user_id and m.get("userId") and str(m.get("userId")) == str(bot_user_id)
            )
            if not is_bot:
                continue
            idx, length = m.get("index"), m.get("length")
            if not isinstance(idx, int) or not isinstance(length, int) or idx < 0 or length <= 0:
                continue
            # LINE message offsets are measured in UTF-16 code units.
            candidates = []
            try:
                utf16 = text.encode("utf-16-le")
                before = utf16[:idx * 2].decode("utf-16-le")
                tagged = utf16[idx * 2:(idx + length) * 2].decode("utf-16-le")
                after = utf16[(idx + length) * 2:].decode("utf-16-le")
                if idx + length <= len(utf16) // 2:
                    candidates.append((before, tagged, after))
            except UnicodeError:
                pass
            if idx + length <= len(text):
                candidates.append((text[:idx], text[idx:idx + length], text[idx + length:]))
            for before, tagged, after in candidates:
                if not before.strip() and tagged.startswith("@"):
                    # Ambiguous surrogate-pair lengths: prefer a slice that ends at a boundary.
                    if after and len(candidates) > 1 and not after[0].isspace() and not _GROUP_SEP_RE.match(after):
                        continue
                    return _group_strip_separators(after)
            for before, tagged, after in candidates:
                if not before.strip() and tagged.startswith("@"):
                    return _group_strip_separators(after)

    stripped = text.lstrip()
    if stripped.startswith("บอท"):
        return _group_strip_separators(stripped[len("บอท"):])
    m = re.match(r"(?:bot|ai)", stripped, flags=re.IGNORECASE | re.ASCII)
    if m:
        rest = stripped[m.end():]
        if rest:
            import unicodedata
            if rest[0].isalpha() or unicodedata.category(rest[0]).startswith("M"):
                return None
        return _group_strip_separators(rest)
    return None


def _group_exempt_command(text: str) -> bool:
    text = text.strip()
    return text in ("เปิดกลุ่มงาน", "ปิดกลุ่มงาน", "เปิดคลังแชท", "ปิดคลังแชท", "สรุปกลุ่ม") or text.startswith("หาลิงก์")


def group_usage_card() -> dict[str, Any]:
    return flex.secretary_info_card(
        "🤖 วิธีใช้บอทในกลุ่ม",
        "เริ่มข้อความด้วย บอท, bot, AI หรือแท็ก @บอท",
        [
            "บอทจะไม่ตอบข้อความสนทนาทั่วไปในกลุ่มครับ",
            "• ค้นหาสินค้า: bot รอนด้า",
            "• สั่งงาน: AI ยอดขายวันนี้",
            "• ถาม AI: บอท ถาม วันนี้สินค้าอะไรใกล้หมด",
            "• เมนู: บอท เมนู",
            "ไม่ต้องใส่คำนำหน้า: เปิดกลุ่มงาน, ปิดกลุ่มงาน, สรุปกลุ่ม, หาลิงก์",
            "ปุ่มบนการ์ดกดใช้งานได้ตามปกติ",
        ],
        msg_buttons=[("เมนูบอท", "bot เมนู"), ("ยอดขายวันนี้", "bot ยอดขายวันนี้")],
    )


def _group_reply_actions(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make message buttons in group replies send an explicit bot command."""
    if not messages:
        return messages
    import copy
    result = copy.deepcopy(messages)

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for key, value in node.items():
                if (key in ("action",) or (key == "actions" and isinstance(value, list))):
                    actions = value if isinstance(value, list) else [value]
                    for action in actions:
                        if isinstance(action, dict) and action.get("type") == "message" and isinstance(action.get("text"), str):
                            original = action["text"]
                            if original.strip() and not _group_exempt_command(original):
                                # Use a neutral prefix so an existing AI command keeps its meaning.
                                prefixed = original if re.match(r"^bot\s+\S", original, flags=re.I | re.A) else "bot " + original.strip()
                                if len(prefixed.encode("utf-16-le")) // 2 <= 300:
                                    action["text"] = prefixed
                walk(value)

    walk(result)
    for i, msg in enumerate(result):
        if msg.get("type") == "flex":
            if len(json.dumps(msg.get("contents"), ensure_ascii=False).encode("utf-8")) >= 30000:
                old = messages[i]
                # Keep the original card if adding prefixes would exceed the application limit.
                result[i] = old
    return result


def _group_chat_key(source: dict[str, Any]) -> str:
    kind = str(source.get("type") or "")
    return kind + ":" + str(source.get("groupId") or source.get("roomId") or "")


async def _group_context_load(user_id: int, line_user_id: str) -> dict[str, Any]:
    row = await db.fetch_one(
        """
        SELECT raw_query, user_id,
               created_at >= NOW() - make_interval(mins => %s) AS fresh
        FROM chatbot_logs
        WHERE line_user_id = %s AND response_type = %s
        ORDER BY id DESC LIMIT 1
        """,
        (_GROUP_CONTEXT_TTL_MINUTES, line_user_id, _GROUP_CONTEXT_EVENT),
    )
    if not row or not row.get("fresh") or row.get("user_id") != user_id:
        return {}
    try:
        data = json.loads(row.get("raw_query") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


async def _group_context_save(user_id: int, line_user_id: str, data: dict[str, Any]) -> None:
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (user_id, line_user_id, json.dumps(data, ensure_ascii=False, separators=(",", ":")), _GROUP_CONTEXT_EVENT),
    )


async def _group_flow_active(name: str, user: dict[str, Any], line_user_id: str) -> bool:
    uid = int(user["id"])
    if name == "quote":
        value = await _qw_load(uid, line_user_id)
    elif name == "doc":
        value = await _dw_load(uid, line_user_id)
    elif name == "promptpay":
        value = await _pp_wait_load(uid, line_user_id)
    elif name == "stock":
        value = await db.get_pending_stock(line_user_id, uid)
    elif name == "transfer":
        value = await db.get_pending_transfer(line_user_id, uid)
    elif name == "edit":
        value = await db.get_pending_edit(line_user_id, uid)
    elif name == "logo":
        value = await _ql_load(uid, line_user_id)
    elif name == "contract":
        value = await esign.get_pending_upload(uid, line_user_id)
    elif name == "receipt":
        value = await secretary.get_pending_receipt(uid, line_user_id)
    elif name == "logistics":
        value = await db.get_pending_logistics_photo(line_user_id, uid)
    elif name == "rma":
        value = await db.get_pending_rma_photo(line_user_id, uid)
    elif name == "ocr":
        value = await db.get_pending_ocr(line_user_id, uid)
    elif name == "photo":
        value = await db.get_pending_photo(line_user_id, uid) if await _can_edit_products(user) else None
    else:
        value = None
    return bool(value)


async def _group_owned_flows(event: dict[str, Any]) -> set[str]:
    source = event.get("source") or {}
    lid = source.get("userId")
    if not lid:
        return set()
    user = await db.get_user_by_line_id(lid)
    if not user:
        return set()
    context = await _group_context_load(int(user["id"]), lid)
    chat = _group_chat_key(source)
    candidates = {k: v for k, v in context.items()
                  if k in _GROUP_FLOWS and isinstance(v, dict) and v.get("chat") == chat}
    if not candidates:
        return set()
    rows = await db.fetch_all(
        """
        SELECT DISTINCT ON (response_type) id, response_type
        FROM chatbot_logs
        WHERE line_user_id = %s AND response_type = ANY(%s)
        ORDER BY response_type, id DESC
        """,
        (lid, list(_GROUP_FLOW_BY_TYPE)),
    )
    latest: dict[str, int] = {}
    for row in rows:
        name = _GROUP_FLOW_BY_TYPE[row["response_type"]]
        latest[name] = max(latest.get(name, 0), int(row["id"]))
    owned = set()
    for name, value in candidates.items():
        if latest.get(name) == value.get("id") and await _group_flow_active(name, user, lid):
            owned.add(name)
    return owned


async def _group_can_continue(event: dict[str, Any]) -> bool:
    owned = await _group_owned_flows(event)
    if not owned:
        return False
    message = event.get("message") or {}
    kind = message.get("type")
    if kind == "file":
        return "contract" in owned
    if kind == "image":
        lid = (event.get("source") or {}).get("userId")
        user = await db.get_user_by_line_id(lid)
        if not user:
            return False
        # The image handler chooses the first active upload flow; it must belong to this group.
        for name in _GROUP_MEDIA_FLOWS:
            if await _group_flow_active(name, user, lid):
                return name in owned
        return False
    if kind != "text":
        return False
    text = str(message.get("text") or "").strip()
    if not text:
        return False
    cmd = parse_message(text)
    cancel = cmd.kind == "photo_done" or text.lower() in ("ยกเลิก", "❌ ยกเลิก", "cancel")
    if cancel:
        return True
    if owned & {"quote", "doc", "transfer", "edit"}:
        # Wizards consume free-form answers, but a separate command still needs a prefix.
        return cmd.kind == "search"
    cleaned = " ".join(text.translate(THAI_DIGITS).split())
    if "promptpay" in owned and _PP_AMOUNT_RE.match(cleaned.lstrip("฿").strip()):
        return True
    if "stock" in owned and re.match(r"^[0-9๐-๙]", text):
        return True
    return False


async def _handle_group_tracked(event: dict[str, Any], s: Settings, line: Any) -> list[dict[str, Any]]:
    source = event.get("source") or {}
    lid = source.get("userId")
    user = await db.get_user_by_line_id(lid) if lid else None
    if not user or not lid:
        return _group_reply_actions(await _handle_line_event(event, s, line))

    uid = int(user["id"])
    start_id = None
    try:
        row = await db.fetch_one(
            "SELECT COALESCE(MAX(id), 0) AS id FROM chatbot_logs WHERE line_user_id = %s AND response_type = ANY(%s)",
            (lid, list(_GROUP_FLOW_BY_TYPE)),
        )
        start_id = int(row["id"]) if row else 0
    except Exception:
        log.exception("group flow tracking failed before event")

    result = await _handle_line_event(event, s, line)

    if start_id is not None:
        try:
            rows = await db.fetch_all(
                """
                SELECT id, response_type FROM chatbot_logs
                WHERE line_user_id = %s AND id > %s AND response_type = ANY(%s)
                ORDER BY id
                """,
                (lid, start_id, list(_GROUP_FLOW_BY_TYPE)),
            )
            context = await _group_context_load(uid, lid)
            updated = dict(context)
            for row in rows:
                name = _GROUP_FLOW_BY_TYPE[row["response_type"]]
                active = await _group_flow_active(name, user, lid)
                if active:
                    updated[name] = {"id": int(row["id"]), "chat": _group_chat_key(source)}
                else:
                    updated.pop(name, None)
            for name in list(updated):
                if name not in _GROUP_FLOWS or not await _group_flow_active(name, user, lid):
                    updated.pop(name, None)
            continuation = bool(context) and (event.get("message") or {}).get("type") in ("image", "file")
            if updated != context or (continuation and updated):
                await _group_context_save(uid, lid, updated)
        except Exception:
            log.exception("group flow tracking failed after event")
    return _group_reply_actions(result)


async def handle_event(event: dict[str, Any], s: Settings, line: Any = None) -> list[dict[str, Any]]:
    source = event.get("source") or {}
    if source.get("type") not in ("group", "room"):
        if event.get("type") == "message" and source.get("type") == "user":
            try:
                await chat_archive.archive_line_event(event, s, line)
            except Exception:
                log.debug("dm chat archive skipped", exc_info=True)
        return await _handle_line_event(event, s, line)

    etype = event.get("type")
    lid = source.get("userId")
    if etype == "postback":
        return await _handle_group_tracked(event, s, line)
    if etype != "message":
        return await _handle_line_event(event, s, line)

    message = event.get("message") or {}
    kind = message.get("type")
    if kind == "text":
        await _record_group_text(event, s, line)
        try:
            await chat_archive.archive_line_event(event, s, line)
        except Exception:
            log.debug("group text archive skipped", exc_info=True)
        text = str(message.get("text") or "").strip()
        remainder = parse_group_prefix(message, event.get("_bot_user_id"))
        if remainder is not None:
            if not remainder:
                return [group_usage_card()]
            normalized = " ".join(text.split()).lower()
            ai_toggle = re.match(r"^ai\s+", text, flags=re.I | re.A)
            if ai_toggle and normalized in _GROUP_AI_TOGGLES:
                remainder = _GROUP_AI_TOGGLES[normalized]
            forwarded = {**event, "message": {**message, "text": remainder}}
            return await _handle_group_tracked(forwarded, s, line)

        if _group_exempt_command(text):
            # Unlinked members must address the bot before receiving a login prompt.
            if not lid or not await db.get_user_by_line_id(lid):
                return []
            return await _handle_group_tracked(event, s, line)

        if await _group_can_continue(event):
            return await _handle_group_tracked(event, s, line)
        return []

    if kind in ("image", "video", "audio", "file"):
        try:
            await chat_archive.archive_line_event(event, s, line)
        except Exception:
            log.debug("group media archive skipped", exc_info=True)
        if kind in ("image", "file") and await _group_can_continue(event):
            return await _handle_group_tracked(event, s, line)
        return []

    # Other passive group content, such as stickers or shared locations, does not address the bot.
    return []


async def _log(text: str, user: dict[str, Any] | None, line_user_id: str | None,
               product_id: int | None, response_type: str) -> None:
    await db.log_chat(text, user["id"] if user else None, line_user_id, product_id, response_type)


async def handle_text(event: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    text = str((event.get("message") or {}).get("text") or "")
    cmd = parse_message(text)
    user = await db.get_user_by_line_id(line_user_id) if line_user_id else None

    logo_waiting = False
    if user is not None and line_user_id and cmd.kind != "quote_logo":
        logo_waiting = await _ql_load(user["id"], line_user_id)
        if logo_waiting:
            # Any other text ends logo-upload mode; ยกเลิก / cancel gets a dedicated reply below.
            await _ql_clear(user["id"], line_user_id)

    if (user is not None and line_user_id and cmd.kind not in ("search", "empty", "photo_done", "quote_create", "login")
            and await _qw_load(user["id"], line_user_id)):
        # Any other recognised command ends an open quotation draft and runs normally.
        await _qw_clear(user["id"], line_user_id)

    if (user is not None and line_user_id
            and cmd.kind not in ("search", "empty", "photo_done", "login",
                                 "po_create", "supplier_create", "ar_customer_create",
                                 "ar_invoice_create", "ar_payment_create", "acct_create")
            and await _dw_load(user["id"], line_user_id)):
        await _dw_clear(user["id"], line_user_id)

    if cmd.kind == "login":
        if user:
            await _log(text, user, line_user_id, None, "login_already")
            await permissions.ensure_loaded()
            return [flex.text_message(f"คุณเข้าสู่ระบบอยู่แล้วในชื่อ {user['full_name']} ({permissions.user_group_label(user)})")]
        await _log(text, None, line_user_id, None, "login_prompt")
        return [flex.login_prompt_card(s.liff_url)]

    if user is not None and line_user_id and await _pp_wait_load(user["id"], line_user_id):
        pp_text = " ".join(text.translate(THAI_DIGITS).split())
        if (cmd.kind in ("search", "empty")
                or pp_text.lower() in ("ยกเลิก", "❌ ยกเลิก", "cancel")
                or _PP_AMOUNT_RE.match(pp_text.lstrip("฿").strip())):
            # End any competing logo mode already cleared above; the amount reply is consumed here.
            if _can_use_promptpay(user):
                return await _pp_wait_reply(text, user, line_user_id, s)
        await _pp_wait_clear(user["id"], line_user_id)
        if not _can_use_promptpay(user) and cmd.kind == "search":
            return [flex.text_message("⛔ " + PP_FORBIDDEN_MSG)]

    if user is None:
        await _log(text, None, line_user_id, None, "not_logged_in")
        return [flex.login_prompt_card(s.liff_url)]

    await permissions.ensure_loaded()
    _image_cmd = " ".join(text.split())
    if _image_cmd in ("ย่อรูปเดิม", "ย่อรูปเดิม ยืนยัน", "ย่อรูปเดิม สถานะ", "🗜️ ย่อรูปเดิมทั้งหมด", "ย่อรูปเดิมทั้งหมด"):
        if user.get("role") != "admin" or not user.get("is_active", True):
            return [flex.text_message("⛔ คำสั่งนี้สำหรับผู้ดูแลระบบ (admin) เท่านั้น")]
        if _image_cmd == "ย่อรูปเดิม สถานะ":
            status = storage.maintenance_status()
            msg = status.get("message") or "ยังไม่ได้เริ่มตรวจสอบรูปเดิม"
            if status.get("can_apply"):
                msg += "\n\nหากต้องการย่อรูปสินค้าเดิมจริง ให้พิมพ์  ย่อรูปเดิม ยืนยัน"
            return [flex.text_message(msg)]
        if storage.maintenance_status().get("state") == "running":
            return [flex.text_message(storage.maintenance_summary() + "\nดูสถานะได้โดยพิมพ์  ย่อรูปเดิม สถานะ")]

        apply_images = _image_cmd == "ย่อรูปเดิม ยืนยัน"
        line_for_images = _LINE_CLIENT.get("client")

        async def notify_images(summary: str) -> None:
            if not apply_images and storage.maintenance_status().get("can_apply"):
                summary += "\n\nหากต้องการย่อรูปสินค้าเดิมจริง ให้พิมพ์  ย่อรูปเดิม ยืนยัน"
            await line_for_images.push_message(line_user_id, [flex.text_message(summary)])

        try:
            storage.start_image_maintenance(
                s, apply=apply_images,
                on_done=notify_images if line_for_images is not None and line_user_id else None)
        except storage.StorageError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        if apply_images:
            msg = "🗜️ เริ่มย่อรูปสินค้าเดิมแล้ว ระบบทำงานเบื้องหลังทีละชุด ลิงก์รูปยังใช้ได้เหมือนเดิม"
        else:
            msg = ("🗜️ เริ่มตรวจสอบรูปเดิมทั้งหมดแล้ว ระบบทำงานเบื้องหลังทีละชุด\n"
                   "ขั้นนี้เป็นเพียงการประเมินพื้นที่ที่จะประหยัดได้ ยังไม่ได้แก้ไขรูปใด ๆ\n"
                   "การตรวจสอบต้องดาวน์โหลดรูปมาอ่าน จึงใช้ปริมาณการเปิดดูรูปของ Supabase")
        msg += "\nเมื่อเสร็จ ระบบจะส่งผลสรุปมาที่แชตส่วนตัวของคุณ 1 ข้อความ (นับโควตา LINE)\nหรือพิมพ์  ย่อรูปเดิม สถานะ  เพื่อดูสถานะโดยไม่ใช้โควตา"
        web = _web_url(s, "/admin/products")
        if web:
            msg += "\n" + web
        return [flex.text_message(msg)]

    _perm_reply = await _uo37_permission_command(text, user, line_user_id, s)
    if _perm_reply is not None:
        return _perm_reply
    _sec_source = event.get("source") or {}
    _sec_gid = str(_sec_source.get("groupId") or "") or None
    _sec_reply = await secretary.try_handle_line_text(
        text, user, line_user_id, s, base_url=_web_base(s) or "", group_id=_sec_gid
    )
    if _sec_reply is not None:
        return _sec_reply
    _gate = _uo37_command_feature(text, cmd)
    if _gate and permissions.explain(user, _gate)["source"] in ("role", "user") \
            and not permissions.can(user, _gate):
        await _log(text, user, line_user_id, None, "perm_denied")
        return [flex.text_message("⛔ " + permissions.DENIED_MSG)]

    stock_pending = await db.get_pending_stock(line_user_id, user["id"]) if line_user_id else None

    xfer_pending = None
    if line_user_id:
        try:
            xfer_pending = await db.get_pending_transfer(line_user_id, user["id"])
        except Exception:
            log.exception("pending transfer lookup failed")

    if cmd.kind == "help":
        if line_user_id and await _qw_load(user["id"], line_user_id):
            await _qw_clear(user["id"], line_user_id)
        if line_user_id and await _dw_load(user["id"], line_user_id):
            await _dw_clear(user["id"], line_user_id)
        if stock_pending:
            await db.clear_pending_stock(user["id"], line_user_id)
        if xfer_pending:
            await db.clear_pending_transfer(user["id"], line_user_id)
        await _log(text, user, line_user_id, None, "help")
        return await menu_messages(user)

    if cmd.kind == "logout":
        if stock_pending:
            await db.clear_pending_stock(user["id"], line_user_id)
        await db.revoke_user_sessions(user["id"])
        await db.unlink_line_user(user["id"])
        await _log(text, user, line_user_id, None, "logout")
        return [flex.text_message("ออกจากระบบเรียบร้อยแล้ว ✅\nพิมพ์ \"ล็อกอิน\" เพื่อเข้าสู่ระบบอีกครั้ง")]

    if cmd.kind == "empty":
        return await menu_messages(user)

    if xfer_pending and cmd.kind in ("search", "empty", "photo_done"):
        return await handle_transfer_pending_text(text, xfer_pending, user, line_user_id, s)
    if xfer_pending:
        await db.clear_pending_transfer(user["id"], line_user_id)

    if cmd.kind in ("transfer", "transfer_start"):
        return await transfer_command_messages(cmd, text, user, line_user_id, s)

    if cmd.kind == "ws_ar":
        await permissions.ensure_loaded()
        if user.get("role") != "admin" and not any(
            permissions.can(user, f) for f in ("wholesale.sell", "wholesale.approve", "ar.view", "ar.manage")
        ):
            return [flex.text_message("⛔ บัญชีนี้ไม่มีสิทธิ์ดูข้อมูลขายส่ง/ยอดค้างลูกค้า")]
        res = await wholesale.lookup_customer_ar_line(cmd.query or "")
        await _log(text, user, line_user_id, None, "ws_ar_lookup")
        web_link = _web_url(s, "/admin/wholesale")
        if not cmd.query:
            sm = res["summary"]
            lines = [
                "🏭 สรุปขายส่ง & ลูกหนี้การค้า",
                f"• ยอดค้างชำระรวม: {sm['total_outstanding']:,.2f} บาท ({sm['open_invoice_count']} ใบ)",
                f"• เกินกำหนดชำระ: {sm['total_overdue']:,.2f} บาท ({sm['overdue_count']} ใบ)",
                f"• ใบสั่งขายรอส่งของ: {sm['pending_order_count']} ใบ",
            ]
            if sm["over_limit_count"] > 0:
                lines.append(f"⚠️ ลูกค้าเกินวงเงินเครดิต: {sm['over_limit_count']} ราย")
            lines.append("\nพิมพ์: ยอดค้างลูกค้า <ชื่อลูกค้า> เพื่อเช็กยอดรายราย")
            if web_link:
                lines.append(f"🌐 เปิดระบบขายส่ง: {web_link}")
            return [flex.text_message("\n".join(lines))]
        matches = res["matches"]
        if not matches:
            return [flex.text_message(f"ไม่พบลูกค้าขายส่งที่ตรงกับ \"{cmd.query}\"")]
        out_lines = [f"💰 ยอดค้างชำระลูกค้า (ค้นหา: {cmd.query})"]
        for m in matches[:4]:
            warn = " ⚠️เกินวงเงิน" if m["over_limit"] else ""
            out_lines.append(
                f"\n🏢 {m['name']} ({m['customer_id']}){warn}\n"
                f"• ค้างชำระ: {m['outstanding']:,.2f} บาท ({m['open_count']} ใบ)\n"
                f"• เกินกำหนด: {m['overdue']:,.2f} บาท · วงเงิน: {m['credit_limit']:,.2f} บาท"
            )
            for inv in m["invoices"][:3]:
                od = f" (เกิน {inv['days_overdue']} วัน)" if inv["days_overdue"] > 0 else ""
                out_lines.append(f"  - {inv['invoice_no']}: {inv['remaining_amount']:,.2f} บ. ครบ {inv['due_date']}{od}")
        if web_link:
            out_lines.append(f"\n🌐 จัดการขายส่ง: {web_link}")
        return [flex.text_message("\n".join(out_lines))]

    if cmd.kind == "low_stock":
        await _log(text, user, line_user_id, None, "low_stock_view")
        return await low_stock_messages(user)

    if cmd.kind in ("reserve", "release"):
        return await reservation_command_messages(cmd, text, user, line_user_id, s)

    if cmd.kind == "reservations":
        return await reservations_list_messages(cmd, text, user, line_user_id, s)

    if cmd.kind == "summary":
        return await summary_messages(text, user, line_user_id, s)

    if cmd.kind == "guide":
        return await guide_messages(text, user, line_user_id, s)
    if cmd.kind == "expense_menu":
        return await expense_menu_messages(text, user, line_user_id, s)
    if cmd.kind == "expense_start":
        return await expense_start_messages(text, user, line_user_id, s)
    if cmd.kind == "expense_list":
        return await expense_list_messages(text, user, line_user_id, s)
    if cmd.kind == "expense_summary":
        return await expense_summary_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "expense_admin_summary":
        return await expense_admin_summary_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "ocr_start":
        return await ocr_start_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "accounting_summary":
        return await accounting_summary_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "ocr_list":
        return await ocr_list_messages(text, user, line_user_id, s)

    if cmd.kind == "approval_queue":
        return await approval_queue_messages(cmd.query or "all", text, user, line_user_id, s)
    if cmd.kind == "po_create":
        return await po_wizard_start(cmd.query, text, user, line_user_id, s)
    if cmd.kind == "supplier_create":
        return await supplier_create_messages(cmd.query, text, user, line_user_id, s)
    if cmd.kind == "ar_customer_create":
        return await ar_customer_create_messages(cmd.query, text, user, line_user_id, s)
    if cmd.kind == "ar_invoice_create":
        return await ar_invoice_wizard_start(cmd.query, text, user, line_user_id, s)
    if cmd.kind == "ar_payment_create":
        return await ar_payment_wizard_start(cmd.query, text, user, line_user_id, s)
    if cmd.kind == "acct_create":
        return await acct_create_messages(cmd.query, text, user, line_user_id, s)

    dw_state = await _dw_load(user["id"], line_user_id)
    if dw_state is not None and cmd.kind in ("search", "photo_done"):
        dw_reply = await doc_wizard_text(text, dw_state, user, line_user_id, s)
        if dw_reply is not None:
            return dw_reply

    if cmd.kind == "ar_aging":
        return await ar_line_messages(text, user, line_user_id, s)

    if cmd.kind == "ar_outstanding_report":
        return await ar_outstanding_line_messages(cmd, text, user, line_user_id, s)

    if cmd.kind == "product_category_report":
        return await product_category_line_messages(cmd, text, user, line_user_id, s)

    if cmd.kind == "promptpay_setup":
        return await promptpay_setup_line_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "promptpay_qr":
        return await promptpay_qr_line_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "attendance_menu":
        return await attendance_menu_line_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "attendance_history":
        return await attendance_history_line_messages(text, user, line_user_id, s)
    if cmd.kind == "attendance_report":
        return await attendance_report_line_messages(cmd, text, user, line_user_id, s)
    if cmd.kind in ("trip_plan_menu", "trip_plan_day"):
        return await trip_plan_line_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "promotions_list":
        return await promotions_line_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "sales_push_settings":
        return await sales_push_settings_line_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "category_add":
        return await category_add_messages(user, cmd.query or "")
    if cmd.kind == "branch_switch":
        return await branch_switch_messages(user, cmd.query or "")
    if cmd.kind in ("branch_permission_view", "branch_permission_set"):
        return await branch_permission_messages(user, cmd)
    if cmd.kind == "ai_toggle":
        return await ai_toggle_messages(user, cmd.query == "on")
    if cmd.kind == "ai_ask":
        return await ai_line_messages(cmd.query or "", user, line_user_id, s)
    if cmd.kind in ("category_list", "category_rename", "category_delete"):
        return await category_manage_line_messages(cmd, text, user, line_user_id, s)

    if cmd.kind == "quote_logo":
        return await quote_logo_start(text, user, line_user_id, s)

    if logo_waiting and cmd.kind == "photo_done" and text.strip().lower() in ("ยกเลิก", "cancel"):
        await _log(text, user, line_user_id, None, "quote_logo_cancelled")
        return [flex.text_message("❌ ยกเลิกการเปลี่ยนโลโก้แล้ว โลโก้ใบเสนอราคายังเป็นแบบเดิมครับ")]

    if cmd.kind == "quote_create":
        return await quote_wizard_start(cmd.query, text, user, line_user_id, s)

    qw_state = await _qw_load(user["id"], line_user_id)
    if qw_state is not None:
        qw_reply = await quote_wizard_text(text, qw_state, user, line_user_id, s)
        if qw_reply is not None:
            return qw_reply

    if cmd.kind == "quote_list":
        return await quote_line_messages(text, user, line_user_id, s)

    if cmd.kind == "po_list":
        return await po_list_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "po_receive":
        return await po_receive_messages(cmd, text, user, line_user_id, s)

    if cmd.kind == "rma_quarantine":
        return await rma_quarantine_messages(text, user, line_user_id, s)
    if cmd.kind == "rma_list":
        return await rma_list_messages(text, user, line_user_id, s)
    if cmd.kind == "rma_create":
        return await rma_create_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "rma_photo":
        return await rma_photo_request_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "st_list":
        return await stocktake_list_messages(text, user, line_user_id, s)
    if cmd.kind == "st_open":
        return await stocktake_open_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "st_count":
        return await stocktake_count_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "st_submit":
        return await stocktake_submit_messages(cmd, text, user, line_user_id, s)

    if cmd.kind == "logi_list":
        return await logistics_list_messages(text, user, line_user_id, s)
    if cmd.kind == "logi_create":
        return await logistics_create_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "logi_status":
        return await logistics_status_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "logi_boxes":
        return await logistics_boxes_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "logi_settings":
        return await logistics_settings_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "logi_amount":
        return await logistics_amount_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "logi_kpi":
        return await logistics_kpi_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "kpi_summary":
        return await kpi_summary_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "sales_daily_report":
        return await sales_daily_report_messages(cmd, text, user, line_user_id, s)
    if cmd.kind == "logi_photo":
        return await logistics_photo_request_messages(cmd, text, user, line_user_id, s)

    if cmd.kind == "spec":
        if cmd.error:
            return [flex.text_message("⚠️ " + cmd.error)]
        return await spec_messages(cmd.sku, text, user, line_user_id)

    if stock_pending and cmd.kind == "search":
        # While a stock-menu prompt is open, plain text is the "<qty> <ref_no> [note]" reply,
        # unless it looks like a product lookup (then handle it as a normal search).
        reply = await handle_stock_prompt_reply(text, stock_pending, user, line_user_id, s)
        if reply is not None:
            return reply
        await db.clear_pending_stock(user["id"], line_user_id)

    if stock_pending and cmd.kind != "search":
        # Any other recognisable command cancels the pending prompt and runs normally.
        await db.clear_pending_stock(user["id"], line_user_id)

    if cmd.kind == "create_product":
        return await handle_create_product_request(cmd, text, user, line_user_id, s)

    if cmd.kind == "bind_photo":
        return await handle_bind_photo_request(cmd, text, user, line_user_id, s)

    if cmd.kind == "delete_photo":
        return await handle_delete_photo_command(cmd, text, user, line_user_id, s)

    edit_pending = await db.get_pending_edit(line_user_id, user["id"]) if line_user_id else None
    if edit_pending:
        if cmd.kind == "search" or text.strip().lower() in EDIT_CANCEL_WORDS:
            return await handle_edit_session_text(text, edit_pending, user, line_user_id, s)
        # Any other recognised command ends the edit session and runs normally.
        await db.clear_pending_edit(user["id"], line_user_id)

    if cmd.kind == "edit_product":
        return await handle_edit_product_command(cmd, text, user, line_user_id, s)

    if cmd.kind == "delete_product":
        return await handle_delete_product_command(cmd, text, user, line_user_id, s)

    if cmd.kind == "photo_done":
        if stock_pending:
            await db.clear_pending_stock(user["id"], line_user_id)
            await _log(text, user, line_user_id, stock_pending["product_id"], "stock_prompt_cancelled")
            return [flex.text_message("❌ ยกเลิกรายการแล้ว ไม่มีการเปลี่ยนแปลงสต็อก")]
        logi_pending = None
        if line_user_id:
            try:
                logi_pending = await db.get_pending_logistics_photo(line_user_id, user["id"])
            except Exception:
                log.exception("pending logistics photo lookup failed")
        if logi_pending:
            await db.clear_pending_logistics_photo(user["id"], line_user_id)
            await _log(text, user, line_user_id, None, "logi_photo_cleared_cmd")
            return [flex.text_message(f"✅ จบการแนบรูปสำหรับ {logi_pending['shipment_id']} แล้วครับ")]
        ocr_pending = None
        if line_user_id:
            try:
                ocr_pending = await db.get_pending_ocr(line_user_id, user["id"])
            except Exception:
                log.exception("pending ocr lookup failed")
        rma_pending = None
        if line_user_id:
            try:
                rma_pending = await db.get_pending_rma_photo(line_user_id, user["id"])
            except Exception:
                log.exception("pending rma photo lookup failed")
        if rma_pending:
            await db.clear_pending_rma_photo(user["id"], line_user_id)
            await _log(text, user, line_user_id, None, "rma_photo_cleared_cmd")
            return [flex.text_message(f"✅ จบการแนบรูปสำหรับ {rma_pending['rma_id']} แล้วครับ")]
        if ocr_pending:
            await db.clear_pending_ocr(user["id"], line_user_id)
            await _log(text, user, line_user_id, None, "ocr_pending_cleared_cmd")
            return [flex.text_message("✅ ออกจากโหมดสแกนเอกสารแล้วครับ")]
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

    if cmd.kind == "report":
        return await report_messages(user, line_user_id, cmd.query, text)

    return await handle_search(cmd.query, text, user, line_user_id, s)


async def handle_search(query: str, raw: str, user: dict[str, Any], line_user_id: str | None,
                        s: Settings) -> list[dict[str, Any]]:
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
        await permissions.ensure_loaded()
        if permissions.can(user, "ai.assistant"):
            ai_cfg = await ai_agent.get_ai_config(s)
            if ai_cfg["active"] and await ai_agent.is_user_ai_enabled(int(user["id"])):
                return await ai_line_messages(query, user, line_user_id, s)
        await _log(raw, user, line_user_id, None, "not_found")
        return [flex.text_message(f"ไม่พบสินค้า \"{query}\" 🔍\nลองพิมพ์รหัส SKU, บาร์โค้ด หรือชื่อสินค้าบางส่วน")]

    if product is None:
        await _log(raw, user, line_user_id, None, "suggestions")
        return [
            flex.text_message(f"พบสินค้าที่ใกล้เคียงกับ \"{query}\" {len(matches)} รายการ เลือกดูสต็อกได้เลย"),
            flex.suggestions_card(query, matches),
        ]

    await _log(raw, user, line_user_id, product["id"], "stock")
    return await product_check_messages(product, user, line_user_id, s)


async def handle_deduct_request(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                s: Settings) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "stock.deduct"):
        await _log(raw, user, line_user_id, None, "deduct_forbidden")
        return [flex.text_message("บัญชีของคุณไม่มีสิทธิ์ตัดสต็อก (สำหรับผู้ดูแลระบบ พนักงานคลัง และฝ่ายขายเท่านั้น)")]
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
        cw = permissions.can_warehouse(user, warehouse["code"], "deduct")
        if cw is not None:
            allowed_wh = cw
        else:
            perms = await db.get_user_warehouse_permissions(user["id"])
            allowed_wh = any(p["code"] == warehouse["code"] and p["can_deduct"] for p in perms)
        if not allowed_wh:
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
    await permissions.ensure_loaded()
    if line_user_id and await _pp_wait_load(user["id"], line_user_id):
        # Switching to another card action ends the pending amount prompt.
        await _pp_wait_clear(user["id"], line_user_id)
    if pact in ("cp_ok", "cp_no"):
        return await handle_product_draft_postback(pact, params, user, line_user_id, s)

    if pact in ("sm", "sw", "sx"):
        return await handle_stock_menu_postback(pact, params, user, line_user_id, s)

    if pact in TRANSFER_ACTS:
        return await handle_transfer_postback(pact, params, user, line_user_id, s)
    if pact in RESERVE_ACTS:
        return await handle_reserve_postback(pact, params, user, line_user_id, s)
    if pact in LOGI_ACTS:
        return await handle_logistics_postback(pact, params, user, line_user_id, s)
    if pact in EXPENSE_ACTS:
        return await handle_expense_postback(pact, params, user, line_user_id, s)
    if pact in QW_ACTS:
        return await handle_quote_wiz_postback(pact, params, user, line_user_id, s)
    if pact in OCR_ACTS:
        return await handle_ocr_postback(pact, params, user, line_user_id, s)
    if pact in RMA_ACTS:
        return await handle_rma_postback(pact, params, user, line_user_id, s)
    if pact in ST_ACTS:
        return await handle_stocktake_postback(pact, params, user, line_user_id, s)
    if pact in PO_ACTS:
        return await handle_po_postback(pact, params, user, line_user_id, s)
    if pact in APV_ACTS:
        return await handle_approval_postback(pact, params, user, line_user_id, s)
    if pact in DW_ACTS:
        return await handle_doc_wiz_postback(pact, params, user, line_user_id, s)
    if pact in PP_ACTS:
        return await handle_promptpay_postback(pact, params, user, line_user_id, s)

    if pact == "rp":
        return await handle_report_postback(params, user, line_user_id, s)

    if pact in PHOTO_DELETE_ACTS:
        return await handle_photo_delete_postback(pact, params, user, line_user_id, s)

    if pact in ("pda", "pdo", "pdr", "pdc"):
        return await handle_product_delete_postback(pact, params, user, line_user_id, s)

    if pact in ("pe", "ef", "ex"):
        return await handle_edit_postback(pact, params, user, line_user_id, s)

    if action == "cancel":
        await _log("[postback] cancel", user, line_user_id, None, "deduct_cancelled")
        if line_user_id and await db.get_pending_stock(line_user_id, user["id"]):
            await db.clear_pending_stock(user["id"], line_user_id)
        return [flex.text_message("ยกเลิกการตัดสต็อกแล้ว ไม่มีการเปลี่ยนแปลงสต็อก")]

    if action == "xs":
        kind = (params.get("k") or [""])[0]
        label = "การรับเข้าสต็อก" if kind == "r" else ("การปรับยอด" if kind == "j" else "รายการ")
        await _log("[postback] stock cancel", user, line_user_id, None, "stock_cancelled")
        if line_user_id and await db.get_pending_stock(line_user_id, user["id"]):
            await db.clear_pending_stock(user["id"], line_user_id)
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
    msgs = [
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
    if success:
        msgs = _append_low_stock(msgs, await low_stock_after_change(
            int(product["id"]) if product else None, act.sku, push=not result.get("already_done")))
    return msgs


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
    permission_group: str | None = Field(default=None, max_length=128)
    warehouse_override: dict[str, Any] | None = None  # UO-42: per-user warehouse override for custom-group members
    branch_override: dict[str, Any] | None = None  # UO-53: per-user branch override


class AdminUpdateUserRequest(BaseModel):
    full_name: str = Field(default="", max_length=300)
    email: str | None = Field(default=None, max_length=300)
    role: str = Field(default="viewer", max_length=32)
    warehouse_codes: list[str] | None = Field(default=None)
    permission_group: str | None = Field(default=None, max_length=128)
    warehouse_override: dict[str, Any] | None = None  # UO-42: per-user warehouse override for custom-group members
    branch_override: dict[str, Any] | None = None  # UO-53: per-user branch override


class AdminProductPermRequest(BaseModel):
    can_edit_products: bool | None = None
    can_delete_products: bool | None = None
    can_manage_logistics: bool | None = None
    can_manage_ocr: bool | None = None
    can_view_cost: bool | None = None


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
    await permissions.ensure_loaded()
    if kind == "adjust":
        if not permissions.can(user, "stock.adjust"):
            return "การปรับยอดคงเหลือทำได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น"
        if user["role"] != "admin":
            cw = permissions.can_warehouse(user, warehouse["code"], "adjust")
            if cw is not None:
                if not cw:
                    return f"คุณไม่มีสิทธิ์ปรับยอดใน{warehouse['name']} ({warehouse['code']})"
            else:
                perms = await db.get_user_warehouse_permissions(user["id"])
                if not any(p["code"] == warehouse["code"] for p in perms):
                    return f"คุณไม่มีสิทธิ์ปรับยอดใน{warehouse['name']} ({warehouse['code']})"
        return None
    if not permissions.can(user, "stock.receive"):
        return "บัญชีของคุณไม่มีสิทธิ์รับเข้าสต็อก (สำหรับผู้ดูแลระบบและพนักงานคลังเท่านั้น)"
    if user["role"] != "admin":
        cw = permissions.can_warehouse(user, warehouse["code"], "receive")
        if cw is not None:
            if not cw:
                return f"คุณไม่มีสิทธิ์รับเข้าสต็อกใน{warehouse['name']} ({warehouse['code']})"
        else:
            perms = await db.get_user_warehouse_permissions(user["id"])
            extra = user["role"] not in RECEIVE_ROLES
            if not any(p["code"] == warehouse["code"] and (extra or p["can_receive"]) for p in perms):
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
    msgs = [card(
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
    if success:
        pid = int(product["id"]) if product else None
        if kind == "adjust":
            msgs = _append_low_stock(msgs, await low_stock_after_change(pid, act.sku,
                                                                        push=not result.get("already_done")))
        else:
            await low_stock_after_change(pid, act.sku, push=False)  # IN may restock: reset the dedup state
    return msgs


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
    reject_duplicate: bool = False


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



# ------------------------------------------------------------------ LINE UX: photos carousel / movement report / menu card
REPORT_DENIED_MSG = "รายงานเข้า-ออกดูได้เฉพาะผู้ดูแลระบบ (admin) และพนักงานคลังเท่านั้นครับ"
REPORT_NO_WAREHOUSE_MSG = "บัญชีของคุณยังไม่ได้รับมอบหมายคลัง จึงยังดูรายงานเข้า-ออกไม่ได้ กรุณาติดต่อผู้ดูแลระบบครับ"
REPORT_TTL_SECONDS = 600


def _report_sig(secret: str, product_id: int, user_id: int, exp: int) -> str:
    return _menu_sig(secret, "rp", product_id, user_id, exp)


def report_postback(secret: str, user_id: int, product_id: int, now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + REPORT_TTL_SECONDS
    return urlencode({"act": "rp", "p": int(product_id), "u": int(user_id), "e": exp,
                      "s": _report_sig(secret, product_id, user_id, exp)})


async def _report_scope(user: dict[str, Any]) -> tuple[list[int] | None, str, str | None]:
    """Returns (warehouse_ids or None for all, scope label, denial message)."""
    role = user["role"]
    await permissions.ensure_loaded()
    if not permissions.can(user, "reports.movement"):
        return [], "", REPORT_DENIED_MSG
    if role == "admin":
        return None, "ทุกคลัง", None
    if permissions.has_custom_warehouse_scope(user):
        wh_ids, wh_codes = await _sales_warehouse_scope(user)
        if not wh_ids:
            return [], "", SALES_NO_WAREHOUSE_MSG
        return sorted(wh_ids), ", ".join(sorted(wh_codes or set())), None
    if role == "viewer":
        return None, "ทุกคลัง", None
    if role in ("warehouse", "sales"):
        whs = await db.list_user_assigned_warehouses(user["id"])
        if not whs:
            return [], "", (SALES_NO_WAREHOUSE_MSG if role == "sales" else REPORT_NO_WAREHOUSE_MSG)
        return ([int(w["id"]) for w in whs],
                ", ".join(str(w.get("name") or w.get("code")) for w in whs), None)
    return [], "", REPORT_DENIED_MSG


async def product_check_messages(product: dict[str, Any], user: dict[str, Any], line_user_id: str | None,
                                 s: Settings) -> list[dict[str, Any]]:
    """Stock-check card (with menu + history/menu buttons) followed by a photo carousel when >1 photo."""
    await permissions.ensure_loaded()
    wh_ids, wh_codes = await _sales_warehouse_scope(user)
    if wh_ids is not None and not wh_ids:
        return [flex.text_message(SALES_NO_WAREHOUSE_MSG)]
    stock = await db.get_stock_by_warehouse(product["id"])
    if wh_ids is not None:
        stock = [r for r in stock
                 if (r.get("warehouse_id") is not None and int(r["warehouse_id"]) in wh_ids)
                 or (wh_codes is not None and str(r.get("code") or "").upper() in wh_codes)]
    _scope = await _product_stock_scope(user)
    if _scope is not None:
        _visible = {int(w["id"]): w for w in _scope["warehouses"]}
        annotated = []
        for _r in stock:
            _w = _visible.get(int(_r.get("warehouse_id") or 0))
            if _w is not None:
                annotated.append(dict(_r, branch_code=_w["branch_code"], branch_name=_w["branch_name"]))
        _order = {wid: i for i, wid in enumerate(_visible)}
        stock = sorted(annotated, key=lambda r: _order[int(r["warehouse_id"])])
        if _scope["restricted"]:
            wh_ids = set(_scope["ids"])
    menu = await _stock_menu_buttons(product, stock, user, line_user_id, s) if line_user_id else []
    extra: list[tuple[str, Any]] = []
    if line_user_id and permissions.can(user, "reports.movement"):
        extra.append(("📋 ประวัติเข้า-ออก",
                      report_postback(s.action_signing_secret, user["id"], int(product["id"]))))
    extra.append(("☰ เมนู", {"type": "message", "text": "เมนู"}))
    images = await db.list_product_images(product["id"])
    if line_user_id and await _can_delete_photos(user) and len(images) == 1 and images[0].get("id") is not None:
        extra.append(("🗑️ ลบรูป", photo_delete_postback(s.action_signing_secret, "dia", user["id"],
                                                     int(product["id"]), int(images[0]["id"]))))
    manage: list[tuple[str, Any]] = []
    if line_user_id and await _can_reserve_any(user):
        manage.append(("📌 จองสต็อก", reserve_postback(s.action_signing_secret, "rvb", user["id"], int(product["id"]))))
        manage.append(("🔓 ปลดจอง", reserve_postback(s.action_signing_secret, "rlb", user["id"], int(product["id"]))))
    if line_user_id and permissions.can(user, "products.spec"):
        manage.append(("📤 แชร์สเปก", reserve_postback(s.action_signing_secret, "spc", user["id"], int(product["id"]))))
    if line_user_id:
        perms = await _product_perms(user)
        if perms["can_edit_products"]:
            manage.append(("✏️ แก้ไข", product_action_postback(s.action_signing_secret, "pe", user["id"], int(product["id"]))))
        if perms["can_delete_products"]:
            manage.append(("🗑️ ลบสินค้า", product_action_postback(s.action_signing_secret, "pda", user["id"], int(product["id"]))))
    inc_note = (await _incoming_note(int(product["id"]), stock, allowed_wh_ids=wh_ids)
                if permissions.can(user, "po.view") else None)
    messages = [flex.product_stock_card(product, stock, user["role"], stock_menu_buttons=menu, extra_buttons=extra,
                                        manage_buttons=manage,
                                        incoming_note=inc_note,
                                        restricted_warehouses=(wh_ids is not None))]
    carousel = flex.product_image_carousel(
        product, images, delete_actions=await _delete_actions(product, images, user, line_user_id, s))
    if carousel:
        messages.append(carousel)
    return messages


async def _resolve_report_product(sku: str) -> dict[str, Any] | None:
    product = await db.find_product_exact(sku)
    if product:
        return product
    product = await db.get_product_by_sku_any(sku)
    if product:
        return product
    matches = await db.search_products(sku, limit=2)
    if len(matches) == 1:
        return matches[0]
    return None


async def report_messages(user: dict[str, Any], line_user_id: str | None, sku: str | None,
                          raw: str = "") -> list[dict[str, Any]]:
    wh_ids, scope, denied = await _report_scope(user)
    if denied:
        await _log(raw or "[report]", user, line_user_id, None, "report_forbidden")
        return [flex.text_message(denied)]
    product = None
    sku = (sku or "").strip()
    if sku:
        product = await _resolve_report_product(sku)
        if not product:
            await _log(raw or "[report] " + sku, user, line_user_id, None, "report_not_found")
            return [flex.text_message(f"ไม่พบสินค้า \"{sku}\" 🔍\nลองพิมพ์เช่น  รายงาน 63695  หรือพิมพ์  รายงาน  เพื่อดูทุกสินค้า")]
    if product is None:
        return await grouped_report_messages(user, line_user_id, wh_ids, scope, raw)
    rows = await db.list_stock_movements_line(product_id=int(product["id"]), warehouse_ids=wh_ids, limit=10)
    await _log(raw or "[report]", user, line_user_id, int(product["id"]), "report")
    return [flex.movement_report_card(rows, product=product, warehouse_scope=scope)]


REPORT_GROUP_MAX_BYTES = 28_000  # LINE Flex carousel JSON limit is 50 KB; keep a safe margin


async def grouped_report_messages(user: dict[str, Any], line_user_id: str | None, wh_ids: list[int] | None,
                                  scope: str, raw: str = "") -> list[dict[str, Any]]:
    """Overall report (no SKU): one carousel bubble per SKU, most recently active SKU first."""
    import json as _json

    rows, total_skus = await db.list_stock_movements_grouped_by_sku(warehouse_ids=wh_ids, per_sku=5, max_skus=12)
    await _log(raw or "[report]", user, line_user_id, None, "report")
    if not rows:
        return [flex.movement_report_card([], product=None, warehouse_scope=scope)]
    groups: list[dict[str, Any]] = []
    by_pid: dict[int, dict[str, Any]] = {}
    for r in rows:
        pid = int(r["product_id"])
        g = by_pid.get(pid)
        if g is None:
            g = {"sku": r.get("sku"), "name": r.get("product_name"), "rows": [], "total": int(r.get("sku_total") or 0)}
            by_pid[pid] = g
            groups.append(g)
        g["rows"].append(r)
    def build(gs: list[dict[str, Any]], compact: int) -> dict[str, Any]:
        return flex.grouped_movement_report_carousel(gs, warehouse_scope=scope, compact=compact)

    def size(m: dict[str, Any]) -> int:
        return len(_json.dumps(m, ensure_ascii=False).encode("utf-8"))

    # Keep the payload safely below LINE's Flex size limit: first drop note lines, then use
    # single-line rows, and only then drop the least recently active SKU bubbles.
    compact = 0
    msg = build(groups, compact)
    while size(msg) > REPORT_GROUP_MAX_BYTES and compact < 1:
        compact += 1
        msg = build(groups, compact)
    while size(msg) > REPORT_GROUP_MAX_BYTES and len(groups) > 1:
        groups = groups[:-1]
        msg = build(groups, compact)
    messages = [msg]
    shown = len(groups)
    if total_skus > shown:
        messages.append(flex.text_message(
            f"แสดง {shown} SKU ที่มีการเคลื่อนไหวล่าสุด (จากทั้งหมด {total_skus} SKU) "
            f'พิมพ์ "รายงาน <SKU>" เพื่อดูเฉพาะตัวครับ'))
    return messages


async def handle_report_postback(params: dict[str, list[str]], user: dict[str, Any], line_user_id: str | None,
                                 s: Settings) -> list[dict[str, Any]]:
    pid = _menu_int(params, "p")
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    sig = (params.get("s") or [""])[0]
    if pid is None or uid is None or exp is None or not hmac.compare_digest(
            sig, _report_sig(s.action_signing_secret, pid, uid, exp)):
        return [flex.text_message("ปุ่มไม่ถูกต้อง กรุณาเช็กสินค้าใหม่อีกครั้ง")]
    if uid != user["id"]:
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message("⌛ ปุ่มนี้หมดอายุแล้ว (เกิน 10 นาที) กรุณาเช็กสินค้าใหม่อีกครั้ง")]
    product = await db.get_product_admin(pid)
    if not product:
        return [flex.text_message("ไม่พบสินค้านี้")]
    return await report_messages(user, line_user_id, str(product["sku"]), "[postback] report")


async def menu_messages(user: dict[str, Any]) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    role = user.get("role") or "viewer"
    can_feat = lambda k: permissions.can(user, k)

    # Compute warehouse scope text strictly from what this user can actually access
    assigned = await db.list_user_assigned_warehouses(user["id"]) if role in ("warehouse", "sales") else []
    has_custom_wh = permissions.has_custom_warehouse_scope(user)
    has_any_wh = True
    if role == "admin":
        scope = "ทุกคลัง (ผู้ดูแลระบบ)"
    elif has_custom_wh:
        eff = permissions.effective_warehouses(user) or {}
        vis_codes = sorted(c for c, acts in eff.items() if acts.get("view"))
        if vis_codes:
            parts = []
            for c in vis_codes:
                acts = eff.get(c) or {}
                tags = [permissions.WH_ACTION_LABELS[a] for a in permissions.WH_ACTIONS if a != "view" and acts.get(a)]
                parts.append(f"{c} ({'/'.join(tags)})" if tags else f"{c} (ดูสต็อก)")
            scope = ", ".join(parts)
        else:
            scope = "ยังไม่ได้กำหนดคลังสินค้า"
            has_any_wh = False
    elif role == "viewer":
        scope = "ทุกคลัง (ดูสต็อก)"
    else:
        if assigned:
            parts = []
            for w in assigned:
                wname = str(w.get("name") or w.get("code"))
                tags = []
                if w.get("can_receive"):
                    tags.append("รับเข้า")
                if w.get("can_deduct"):
                    tags.append("ตัดสต็อก")
                parts.append(f"{wname} ({'/'.join(tags)})" if tags else f"{wname} (ดูสต็อก)")
            scope = ", ".join(parts)
        else:
            scope = "ยังไม่ได้รับมอบหมายคลัง"
            has_any_wh = False

    tips: list[str] = []
    if can_feat("stock.view") and has_any_wh:
        tips.append("💡 พิมพ์ชื่อสินค้าหรือรหัส SKU ในแชตนี้เพื่อเช็กสต็อกได้เลย")

    sections: list[dict[str, Any]] = []

    # 1. Stock & Products
    stock_items: list[dict[str, Any]] = []
    scan_url = _scan_page_url()
    if can_feat("stock.view") and scan_url:
        stock_items.append({
            "label": "📷 สแกนบาร์โค้ดสินค้า",
            "desc": "เปิดกล้องมือถือสแกนบาร์โค้ด/QR เพื่อเช็กสต็อกทันที",
            "uri": scan_url,
            "style": "primary",
        })
    if can_feat("stock.low") and has_any_wh:
        stock_items.append({
            "label": "⚠️ ดูสินค้าใกล้หมด",
            "desc": "ดูรายการสินค้าที่สต็อกต่ำกว่าจุดแจ้งเตือน",
            "text": "ของใกล้หมด",
        })
    if can_feat("stock.summary") and has_any_wh:
        stock_items.append({
            "label": "📊 สรุปสต็อกวันนี้",
            "desc": "ดูยอดรับเข้า ตัดออก และสินค้าเคลื่อนไหววันนี้",
            "text": "สรุปวันนี้",
        })
    if can_feat("stock.reservations") and has_any_wh:
        stock_items.append({
            "label": "📌 ดูรายการจองสต็อก",
            "desc": "ดูสินค้าที่จองไว้ให้ลูกค้าหรือโครงการ",
            "text": "รายการจอง",
        })
    if can_feat("reports.movement") and has_any_wh:
        stock_items.append({
            "label": "📋 ดูประวัติเข้า-ออก",
            "desc": "ดูรายการรับเข้า ตัดออก และโอนย้ายสต็อกย้อนหลัง",
            "text": "รายงาน",
        })
    if can_feat("reports.category") and has_any_wh:
        stock_items.append({
            "label": "🗂️ สินค้าตามหมวดหมู่",
            "desc": "สรุปจำนวนสินค้าและสต็อกแยกตามหมวดหมู่",
            "text": "รายงานสินค้าตามหมวด",
        })
    if can_feat("sales.daily_report") or can_feat("kpi.view_all"):
        stock_items.append({
            "label": "📈 ยอดขายแยกหมวด",
            "desc": "ดูยอดขายแยกหมวดและกลุ่มพนักงานขาย รายวัน สัปดาห์ เดือน ปี หรือกำหนดช่วงเอง",
            "text": "ยอดขายวันนี้",
        })
    if can_feat("kpi.own") or can_feat("kpi.view_all"):
        stock_items.append({
            "label": "📊 รายงาน KPI",
            "desc": "สรุปผลงาน KPI การจัดส่ง ลงเวลา แผนเดินทาง และยอดขาย",
            "text": "KPI",
        })
    if stock_items:
        sections.append({"title": "📦 สต็อกและสินค้า", "items": stock_items})

    # 2. Sales, Attendance & Customers
    sales_items: list[dict[str, Any]] = []
    if can_feat("attendance.checkin"):
        sales_items.append({
            "label": "🕘 ลงเวลา / เช็คอิน",
            "desc": "เช็คอินเข้า-ออกงานและหน้างานพร้อม GPS และรูปถ่าย",
            "text": "ลงเวลา",
            "style": "primary",
            "color": "#0284C7",
        })
    if can_feat("trips.own"):
        sales_items.append({
            "label": "🗓️ แผนเดินทาง",
            "desc": "เปิดปฏิทินวางแผนเข้าพบลูกค้าและเทียบผลเช็คอินจริง",
            "text": "แผนเดินทาง",
        })
    if can_feat("promo.view"):
        sales_items.append({
            "label": "🔥 สินค้าโปรโมชั่น",
            "desc": "ดูสินค้าโปรโมชั่น ราคาพิเศษ ส่วนลด และวันหมดเขต",
            "text": "โปรโมชั่น",
        })
    if can_feat("promptpay.use"):
        sales_items.append({
            "label": "📱 สร้าง QR พร้อมเพย์",
            "desc": "สร้างคิวอาร์โค้ดพร้อมเพย์ล็อกยอดให้ลูกค้าสแกนจ่าย",
            "text": "พร้อมเพย์",
        })
    if can_feat("quote.use"):
        sales_items.append({
            "label": "📄 ดู/สร้างใบเสนอราคา",
            "desc": "เปิดดูรายการหรือสร้างใบเสนอราคาส่งให้ลูกค้า",
            "text": "ใบเสนอราคา",
        })
    if can_feat("ar.view") or can_feat("ar.manage"):
        sales_items.append({
            "label": "💰 ดูรายงานลูกหนี้",
            "desc": "ดูยอดค้างชำระและใบแจ้งหนี้ของลูกค้าโครงการ",
            "text": "รายงานลูกหนี้คงเหลือ",
        })
    if can_feat("wholesale.sell") or can_feat("wholesale.approve") or can_feat("ar.view"):
        sales_items.append({
            "label": "🏭 ขายส่ง / ยอดค้าง",
            "desc": "ดูสรุปขายส่ง ใบสั่งขาย และยอดค้างชำระลูกหนี้",
            "text": "ขายส่ง",
        })
    if sales_items:
        sections.append({"title": "💼 งานขายและลูกค้า", "items": sales_items})

    # 3. Logistics, Returns, Stocktake & PO
    ops_items: list[dict[str, Any]] = []
    if can_feat("logistics.view") or can_feat("logistics.manage"):
        ops_items.append({
            "label": "🚚 ดูรายการจัดส่ง",
            "desc": "ติดตามสถานะแพ็กของและจัดส่งพัสดุให้ลูกค้า",
            "text": "แพ็ก",
        })
    if can_feat("rma.view") or can_feat("rma.create") or can_feat("rma.manage"):
        ops_items.append({
            "label": "↩️ ดูเคสรับคืนสินค้า",
            "desc": "ดูหรือแจ้งรับคืนสินค้าและสินค้าชำรุด",
            "text": "รับคืน",
        })
    if can_feat("stocktake.view") or can_feat("stocktake.count"):
        ops_items.append({
            "label": "🧮 ดู/นับสต็อกตรวจยอด",
            "desc": "ดูรอบตรวจนับสต็อกหรือบันทึกยอดนับจริง",
            "text": "นับสต็อก",
        })
    if can_feat("po.view") or can_feat("po.receive") or can_feat("po.manage"):
        ops_items.append({
            "label": "🛒 ดูใบสั่งซื้อ (PO)",
            "desc": "ดูรายการสั่งซื้อจากซัพพลายเออร์และของรอรับเข้า",
            "text": "ของกำลังเข้า",
        })
    if ops_items:
        sections.append({"title": "🚚 จัดส่ง รับคืน และคลัง", "items": ops_items})

    # 4. Documents & Personal Expenses
    doc_items: list[dict[str, Any]] = []
    if can_feat("ocr.manage"):
        doc_items.append({
            "label": "🧾 สแกนใบเสร็จ/บัญชี",
            "desc": "ถ่ายรูปใบเสร็จ สลิป หรือ PO เพื่ออ่านและบันทึกบัญชี",
            "text": "สแกนเอกสาร",
        })
    if can_feat("expenses.use"):
        doc_items.append({
            "label": "💳 เบิกค่าใช้จ่าย",
            "desc": "ส่งรูปใบเสร็จขอเบิกค่าใช้จ่ายและดูยอดเบิกของฉัน",
            "text": "เมนูพิเศษ",
        })
    if doc_items:
        sections.append({"title": "🧾 เอกสารและค่าใช้จ่าย", "items": doc_items})

    if can_feat("ai.secretary"):
        sections.append({
            "title": "🤵 เลขาส่วนตัว AI",
            "items": [{
                "label": "🤵 เลขาส่วนตัว AI",
                "desc": "สั่งทำใบเสนอราคา, เซ็นเอกสาร 2 ฝ่าย, เก็บบิล, ตั้งเตือน, ความจำ, งานค้าง",
                "text": "เลขา",
                "style": "primary",
            }],
        })

    # 5. Admin-only
    admin_items: list[dict[str, Any]] = []
    if can_feat("admin.approvals"):
        admin_items.append({
            "label": "✅ อนุมัติรายการรอ",
            "desc": "ตรวจและอนุมัติเบิกค่าใช้จ่าย ใบเสนอราคา PO นับสต็อก",
            "text": "รออนุมัติ",
        })
    if can_feat("attendance.view_all"):
        admin_items.append({
            "label": "📍 รายงานลงเวลาทีม",
            "desc": "สรุปเวลาเข้า-ออกงานและเช็คอินของพนักงานทั้งหมด",
            "text": "รายงานลงเวลา",
        })
    if can_feat("admin.permissions"):
        admin_items.append({
            "label": "🔐 ตั้งกลุ่มและสิทธิ์",
            "desc": "กำหนดว่าแต่ละกลุ่มหรือผู้ใช้เห็นและทำอะไรได้บ้าง",
            "text": "ตั้งสิทธิ์",
        })
    if admin_items:
        sections.append({"title": "🛡️ ผู้ดูแลระบบ", "items": admin_items})

    # 6. Help & Account (always available)
    sections.append({
        "title": "ℹ️ ช่วยเหลือและบัญชี",
        "items": [
            {
                "label": "📖 คู่มือวิธีใช้งาน",
                "desc": "ดูตัวอย่างคำสั่งที่ใช้ได้ตามสิทธิ์ของคุณ",
                "text": "คู่มือ",
            },
            {
                "label": "🔑 ดูสิทธิ์ของฉัน",
                "desc": "ตรวจดูเมนูและคลังสินค้าที่บัญชีนี้ได้รับอนุญาต",
                "text": "สิทธิ์ของฉัน",
            },
        ],
    })

    return [flex.menu_card(
        user,
        warehouse_scope=scope,
        sections=sections,
        group_label=permissions.user_group_label(user),
        tips=tips,
    )]


# ------------------------------------------------------------------ LINE: delete photo button + confirmation
PHOTO_DELETE_ROLES = ("admin", "warehouse", "sales")
PHOTO_DELETE_TTL_SECONDS = 600
PHOTO_DELETE_FORBIDDEN_MSG = "บัญชีของคุณไม่มีสิทธิ์ลบรูปสินค้า (สำหรับ admin, พนักงานคลัง และฝ่ายขายเท่านั้น)"
PHOTO_DELETE_ALREADY_MSG = "รูปนี้ถูกลบไปแล้วครับ"
PHOTO_DELETE_ACTS = {"dia": "ask", "dio": "ok", "dic": "cancel"}


def _photo_delete_sig(secret: str, act: str, product_id: int, image_id: int, user_id: int, exp: int) -> str:
    return _menu_sig(secret, act, product_id, image_id, user_id, exp)


def photo_delete_postback(secret: str, act: str, user_id: int, product_id: int, image_id: int,
                          now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + PHOTO_DELETE_TTL_SECONDS
    return urlencode({"act": act, "p": int(product_id), "i": int(image_id), "u": int(user_id), "e": exp,
                      "s": _photo_delete_sig(secret, act, product_id, image_id, user_id, exp)})


async def _can_delete_photos(user: dict[str, Any]) -> bool:
    # Photo management follows the per-user "edit products/photos" permission.
    return await _can_edit_products(user)


async def _delete_actions(product: dict[str, Any], images: list[dict[str, Any]], user: dict[str, Any],
                    line_user_id: str | None, s: Settings) -> dict[int, str] | None:
    if not line_user_id or not await _can_delete_photos(user):
        return None
    return {int(i["id"]): photo_delete_postback(s.action_signing_secret, "dia", user["id"], int(product["id"]), int(i["id"]))
            for i in images if i.get("id") is not None}


async def handle_delete_photo_command(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                      s: Settings) -> list[dict[str, Any]]:
    if not await _can_delete_photos(user):
        await _log(raw, user, line_user_id, None, "photo_delete_forbidden")
        return [flex.text_message(PHOTO_DELETE_FORBIDDEN_MSG)]
    if getattr(cmd, "error", None):
        return [flex.text_message("⚠️ " + cmd.error)]
    sku = (cmd.sku or "").strip()
    product = await _resolve_report_product(sku)
    if not product:
        await _log(raw, user, line_user_id, None, "photo_delete_not_found")
        return [flex.text_message(f'ไม่พบสินค้า "{sku}" 🔍\nลองพิมพ์เช่น  ลบรูป 63695')]
    images = await db.list_product_images(int(product["id"]))
    carousel = flex.product_image_carousel(product, images,
                                           delete_actions=await _delete_actions(product, images, user, line_user_id, s),
                                           allow_single=True)
    if not carousel:
        await _log(raw, user, line_user_id, int(product["id"]), "photo_delete_no_images")
        return [flex.text_message(f"สินค้า {product.get('sku', sku)} ยังไม่มีรูปครับ")]
    await _log(raw, user, line_user_id, int(product["id"]), "photo_delete_list")
    return [flex.text_message(f"เลือกรูปของ {product.get('sku', sku)} ที่ต้องการลบ แล้วกด 🗑️ ลบรูปนี้ (ระบบจะถามยืนยันก่อนลบ)"),
            carousel]


async def handle_photo_delete_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                       line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    pid = _menu_int(params, "p")
    iid = _menu_int(params, "i")
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    sig = (params.get("s") or [""])[0]
    if pid is None or iid is None or uid is None or exp is None or not hmac.compare_digest(
            sig, _photo_delete_sig(s.action_signing_secret, act, pid, iid, uid, exp)):
        await _log("[postback] photo delete invalid", user, line_user_id, pid, "photo_delete_bad_sig")
        return [flex.text_message("ปุ่มไม่ถูกต้อง กรุณาเปิดรูปใหม่อีกครั้ง")]
    if uid != user["id"]:
        await _log("[postback] photo delete wrong user", user, line_user_id, pid, "photo_delete_wrong_user")
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        await _log("[postback] photo delete expired", user, line_user_id, pid, "photo_delete_expired")
        return [flex.text_message("⌛ ปุ่มนี้หมดอายุแล้ว (เกิน 10 นาที) กรุณาเปิดรูปใหม่อีกครั้ง")]
    # live role from DB (the user record is reloaded on every event)
    if not await _can_delete_photos(user):
        await _log("[postback] photo delete forbidden", user, line_user_id, pid, "photo_delete_forbidden")
        return [flex.text_message(PHOTO_DELETE_FORBIDDEN_MSG)]

    if act == "dic":
        await _log("[postback] photo delete cancelled", user, line_user_id, pid, "photo_delete_cancelled")
        return [flex.text_message("ยกเลิกการลบรูปแล้ว ไม่มีการลบรูป")]

    product = await db.get_product_admin(pid)
    images = (product or {}).get("images") or []
    image = next((i for i in images if int(i["id"]) == iid), None)
    if not product or image is None:
        await _log("[postback] photo delete missing", user, line_user_id, pid, "photo_delete_missing")
        return [flex.text_message(PHOTO_DELETE_ALREADY_MSG)]

    if act == "dia":
        await _log("[postback] photo delete prompt", user, line_user_id, pid, "photo_delete_prompt")
        secret = s.action_signing_secret
        return [flex.delete_photo_confirm_card(
            product, image,
            photo_delete_postback(secret, "dio", user["id"], pid, iid),
            photo_delete_postback(secret, "dic", user["id"], pid, iid))]

    was_primary = bool(image.get("is_primary"))
    deleted = await db.delete_product_image(pid, iid)
    if deleted is None:
        await _log("[postback] photo delete missing", user, line_user_id, pid, "photo_delete_missing")
        return [flex.text_message(PHOTO_DELETE_ALREADY_MSG)]
    await storage.delete_product_image_if_owned(s, deleted["image_url"])
    if deleted.get("thumbnail_url") and deleted["thumbnail_url"] != deleted["image_url"]:
        await storage.delete_product_image_if_owned(s, deleted["thumbnail_url"])
    after = deleted.get("product") or {}
    remaining = after.get("images") or []
    sku = after.get("sku") or product.get("sku") or "-"
    lines = [f"✅ ลบรูปสินค้า {sku} แล้ว", f"รูปที่เหลือ: {len(remaining)} รูป"]
    if was_primary and remaining:
        new_primary = next((i for i in remaining if i.get("is_primary")), None)
        if new_primary:
            lines.append("⭐ รูปถัดไปขึ้นเป็นรูปหลักแทนแล้ว")
    if remaining and len(remaining) > 0:
        lines.append(f"ลบรูปอื่นต่อได้ด้วย  ลบรูป {sku}")
    await _log("[postback] photo deleted", user, line_user_id, pid, "photo_deleted")
    return [flex.text_message("\n".join(lines))]


# ------------------------------------------------------------------ UO-15: product delete / edit in LINE
PRODUCT_ACTION_TTL = 600
PRODUCT_DELETE_FORBIDDEN = "บัญชีของคุณไม่มีสิทธิ์ลบ/ปลดรหัสสินค้า (ผู้ดูแลระบบต้องเปิดสิทธิ์ให้ที่หน้า /admin/users)"
PRODUCT_EDIT_FORBIDDEN = "บัญชีของคุณไม่มีสิทธิ์แก้ไขสินค้า (ติดต่อผู้ดูแลระบบ)"
PRODUCT_GONE_MSG = "สินค้านี้ถูกลบหรือปลดรหัสไปแล้วครับ"


def _delete_blocked_message(sku: str, info: dict[str, Any]) -> str:
    reasons = []
    if int(info.get("movements_count") or 0):
        reasons.append(f"มีประวัติเข้า-ออก {int(info['movements_count'])} รายการ")
    if int(info.get("total_on_hand") or 0) or int(info.get("total_reserved") or 0) or int(info.get("total_incoming") or 0):
        reasons.append(f"ยังมียอดสต็อกคงเหลือ {int(info.get('total_on_hand') or 0)}")
    if int(info.get("reservations_count") or 0):
        reasons.append(f"มีรายการจอง {int(info['reservations_count'])} รายการ")
    return (f"ลบสินค้า {sku} ถาวรไม่ได้ เพราะ" + " และ".join(reasons or ["มีข้อมูลสต็อก"]) +
            " — ใช้ ปลดรหัส SKU และปิดใช้งาน แทนได้ (ประวัติยังอยู่ครบ และรหัสเดิมว่างให้สร้างใหม่ได้ทันที)")


def _prod_sig(secret: str, *parts: Any) -> str:
    return _menu_sig(secret, *parts)


def product_action_postback(secret: str, act: str, user_id: int, product_id: int, extra: str = "",
                            now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + PRODUCT_ACTION_TTL
    params = {"act": act, "p": int(product_id), "u": int(user_id), "e": exp}
    if extra:
        params["f"] = extra
    params["s"] = _prod_sig(secret, act, product_id, extra, user_id, exp)
    return urlencode(params)


def _verify_product_action(params: dict[str, list[str]], act: str, user: dict[str, Any], secret: str) -> tuple[int | None, str]:
    pid = _menu_int(params, "p")
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    extra = (params.get("f") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if pid is None or uid is None or exp is None or not hmac.compare_digest(
            sig, _prod_sig(secret, act, pid, extra, uid, exp)):
        return None, "ปุ่มไม่ถูกต้อง กรุณาเริ่มใหม่อีกครั้ง"
    if uid != user["id"]:
        return None, "ปุ่มนี้ไม่ใช่ของคุณ"
    if exp < int(time.time()):
        return None, "⌛ ปุ่มนี้หมดอายุแล้ว (เกิน 10 นาที) กรุณาเริ่มใหม่อีกครั้ง"
    return pid, extra


async def _resolve_any_product(sku: str) -> dict[str, Any] | None:
    p = await db.get_product_by_sku_any((sku or "").strip())
    if p:
        return await db.get_product_admin(int(p["id"]))
    return None


# ---------------- delete ----------------
async def product_delete_prompt(product_id: int, user: dict[str, Any], line_user_id: str | None,
                                s: Settings, raw: str = "") -> list[dict[str, Any]]:
    if not await _can_delete_products(user):
        await _log(raw or "[delete product]", user, line_user_id, product_id, "prod_delete_forbidden")
        return [flex.text_message(PRODUCT_DELETE_FORBIDDEN)]
    info = await db.get_product_delete_info(product_id)
    if not info:
        return [flex.text_message(PRODUCT_GONE_MSG)]
    secret = s.action_signing_secret
    cancel = product_action_postback(secret, "pdc", user["id"], product_id)
    if info["can_hard_delete"]:
        mode, confirm = "hard", product_action_postback(secret, "pdo", user["id"], product_id)
    else:
        mode, confirm = "archive", product_action_postback(secret, "pdr", user["id"], product_id)
    await _log(raw or "[delete product]", user, line_user_id, product_id, "prod_delete_prompt")
    return [flex.product_delete_confirm_card(info["product"], info, mode=mode, confirm_data=confirm, cancel_data=cancel)]


async def handle_delete_product_command(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                        s: Settings) -> list[dict[str, Any]]:
    if not await _can_delete_products(user):
        await _log(raw, user, line_user_id, None, "prod_delete_forbidden")
        return [flex.text_message(PRODUCT_DELETE_FORBIDDEN)]
    if getattr(cmd, "error", None):
        return [flex.text_message("⚠️ " + cmd.error)]
    product = await _resolve_any_product(cmd.sku)
    if not product:
        return [flex.text_message(f'ไม่พบสินค้า "{cmd.sku}" 🔍')]
    return await product_delete_prompt(int(product["id"]), user, line_user_id, s, raw)


async def handle_product_delete_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                         line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    pid, err = _verify_product_action(params, act, user, s.action_signing_secret)
    if pid is None:
        return [flex.text_message(err)]
    if act == "pdc":
        await _log("[postback] product delete cancelled", user, line_user_id, pid, "prod_delete_cancelled")
        return [flex.text_message("ยกเลิกการลบสินค้าแล้ว ไม่มีการเปลี่ยนแปลง")]
    if act == "pda":
        return await product_delete_prompt(pid, user, line_user_id, s, "[postback] delete product")
    if not await _can_delete_products(user):
        await _log("[postback] product delete forbidden", user, line_user_id, pid, "prod_delete_forbidden")
        return [flex.text_message(PRODUCT_DELETE_FORBIDDEN)]
    info = await db.get_product_delete_info(pid)
    if not info:
        return [flex.text_message(PRODUCT_GONE_MSG)]
    sku = str(info["product"]["sku"])
    if act == "pdo":
        res = await db.delete_product_if_safe(pid)
        if res["status"] == "not_found":
            return [flex.text_message(PRODUCT_GONE_MSG)]
        if res["status"] == "blocked":
            # stock changed since the prompt: show the updated prompt instead of deleting
            return await product_delete_prompt(pid, user, line_user_id, s, "[postback] delete blocked")
        for url in res.get("image_urls", []):
            await storage.delete_product_image_if_owned(s, url)
        await _log(f"[postback] deleted product {sku} by {user['username']}", user, line_user_id, None, "product_deleted")
        return [flex.product_deleted_message(sku)]
    if act == "pdr":
        if "__DEL_" in sku:
            return [flex.text_message(PRODUCT_GONE_MSG)]
        res = await db.archive_and_release_sku(pid)
        if res["status"] != "archived":
            return [flex.text_message(PRODUCT_GONE_MSG)]
        await _log(f"[postback] archive-release {sku} -> {res['archived_sku']} by {user['username']}", user,
                   line_user_id, pid, "prod_sku_released")
        return [flex.product_deleted_message(sku, res["archived_sku"])]
    return [flex.text_message("ปุ่มไม่ถูกต้อง")]


# ---------------- edit ----------------
EDIT_FIELDS: dict[str, str] = {
    "sku": "รหัส SKU", "name": "ชื่อ", "price": "ราคา", "unit": "หน่วย", "brand": "แบรนด์",
    "barcode": "บาร์โค้ด", "category": "หมวดหมู่", "keywords": "คำค้นหา", "min": "สต็อกต่ำ", "active": "เปิด/ปิดใช้งาน",
}
EDIT_FIELD_WORDS: dict[str, str] = {
    "sku": "sku", "รหัส": "sku", "รหัสสินค้า": "sku", "ชื่อ": "name", "ชื่อสินค้า": "name", "name": "name",
    "ราคา": "price", "ราคาขาย": "price", "price": "price", "หน่วย": "unit", "unit": "unit",
    "แบรนด์": "brand", "ยี่ห้อ": "brand", "brand": "brand", "บาร์โค้ด": "barcode", "barcode": "barcode",
    "หมวดหมู่": "category", "หมวด": "category", "category": "category", "คำค้นหา": "keywords", "คำค้น": "keywords",
    "สต็อกต่ำ": "min", "จุดแจ้งเตือน": "min", "สถานะ": "active", "เปิด/ปิดใช้งาน": "active",
}
EDIT_CANCEL_WORDS = {"ยกเลิก", "cancel", "เสร็จ", "เสร็จแล้ว", "done"}


def _edit_buttons(secret: str, user_id: int, product_id: int) -> tuple[list[tuple[str, str]], str]:
    btns = [(label, product_action_postback(secret, "ef", user_id, product_id, code)) for code, label in EDIT_FIELDS.items()]
    return btns, product_action_postback(secret, "ex", user_id, product_id)


def _parse_price(v: str) -> Any:
    from decimal import Decimal, InvalidOperation
    t = v.replace(",", "").replace("บาท", "").strip()
    try:
        d = Decimal(t)
    except InvalidOperation:
        return None
    if d < 0 or d > Decimal("9999999999"):
        return None
    return d


async def _apply_edit_field(product: dict[str, Any], field: str, value: str) -> tuple[dict[str, Any] | None, str | None]:
    """Returns (updated product, error message)."""
    fields = {
        "sku": product["sku"], "name": product["name"], "barcode": product.get("barcode"),
        "brand": product.get("brand"), "category_id": product.get("category_id"),
        "unit": product.get("unit"), "sale_price": product.get("sale_price"),
        "min_stock_level": product.get("min_stock_level"), "search_keywords": product.get("search_keywords"),
        "is_active": product.get("is_active", True),
    }
    v = value.strip()
    clear = v in ("-", "ลบ", "ไม่มี", "ว่าง")
    if field == "sku":
        if not v or " " in v or len(v) > 64:
            return None, "รหัส SKU ต้องไม่ว่าง ไม่มีช่องว่าง และยาวไม่เกิน 64 ตัวอักษร"
        fields["sku"] = v
    elif field == "name":
        if not v or len(v) > 255:
            return None, "ชื่อสินค้าต้องไม่ว่าง และยาวไม่เกิน 255 ตัวอักษร"
        fields["name"] = v
    elif field == "price":
        d = _parse_price(v)
        if d is None:
            return None, "ราคาต้องเป็นตัวเลขไม่ติดลบ เช่น 120 หรือ 99.50"
        fields["sale_price"] = d
    elif field == "unit":
        if not v or len(v) > 32:
            return None, "หน่วยต้องไม่ว่าง และยาวไม่เกิน 32 ตัวอักษร"
        fields["unit"] = v
    elif field == "brand":
        if len(v) > 120:
            return None, "แบรนด์ยาวเกิน 120 ตัวอักษร"
        fields["brand"] = None if clear else v
    elif field == "barcode":
        if len(v) > 64 or " " in v:
            return None, "บาร์โค้ดต้องไม่มีช่องว่าง และยาวไม่เกิน 64 ตัวอักษร"
        fields["barcode"] = None if clear else v
    elif field == "keywords":
        fields["search_keywords"] = "" if clear else v[:2000]
    elif field == "min":
        if not v.isdigit() or int(v) > 1_000_000:
            return None, "จุดแจ้งเตือนสต็อกต่ำต้องเป็นจำนวนเต็มไม่ติดลบ"
        fields["min_stock_level"] = int(v)
    elif field == "category":
        if clear:
            fields["category_id"] = None
        else:
            cats = await db.list_categories()
            match = next((c for c in cats if str(c["name"]).strip().lower() == v.lower()), None)
            if not match:
                names = ", ".join(str(c["name"]) for c in cats[:20]) or "-"
                return None, f'ไม่พบหมวดหมู่ "{v}" หมวดหมู่ที่มี: {names} (หรือพิมพ์ - เพื่อไม่ระบุหมวดหมู่)'
            fields["category_id"] = match["id"]
    elif field == "active":
        low = v.lower()
        if low in ("เปิด", "เปิดใช้งาน", "on", "active", "ใช้งาน"):
            fields["is_active"] = True
        elif low in ("ปิด", "ปิดใช้งาน", "off", "inactive"):
            fields["is_active"] = False
        else:
            return None, "พิมพ์ เปิด หรือ ปิด"
    else:
        return None, "ไม่รู้จักข้อมูลนี้"
    try:
        updated = await db.update_product(int(product["id"]), **fields)
    except db.CatalogError as exc:
        return None, exc.message
    return updated, None


def _split_assignment(text: str) -> tuple[str | None, str | None]:
    for sep in ("=", "＝", ":"):
        if sep in text:
            k, v = text.split(sep, 1)
            code = EDIT_FIELD_WORDS.get(k.strip().lower())
            if code:
                return code, v.strip()
    return None, None


async def start_edit_session(product_id: int, user: dict[str, Any], line_user_id: str, field: str | None = None) -> list[dict[str, Any]]:
    product = await db.get_product_admin(product_id)
    if not product:
        return [flex.text_message(PRODUCT_GONE_MSG)]
    await db.start_pending_edit(user["id"], line_user_id, product_id, field)
    btns, cancel = _edit_buttons(_EDIT_SECRET[0], user["id"], product_id)
    return [flex.product_edit_card(product, btns, cancel)]


_EDIT_SECRET: list[str] = [""]


async def handle_edit_product_command(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                      s: Settings) -> list[dict[str, Any]]:
    if not await _can_edit_products(user):
        await _log(raw, user, line_user_id, None, "prod_edit_forbidden")
        return [flex.text_message(PRODUCT_EDIT_FORBIDDEN)]
    if getattr(cmd, "error", None):
        return [flex.text_message("⚠️ " + cmd.error)]
    if not line_user_id:
        return [flex.text_message("ใช้คำสั่งนี้ได้เฉพาะในแชทส่วนตัวกับบอทครับ")]
    product = await _resolve_any_product(cmd.sku)
    if not product:
        return [flex.text_message(f'ไม่พบสินค้า "{cmd.sku}" 🔍')]
    _EDIT_SECRET[0] = s.action_signing_secret
    extra = (cmd.query or "").strip()
    await _log(raw, user, line_user_id, int(product["id"]), "prod_edit_start")
    if extra:
        field, value = _split_assignment(extra)
        if not field:
            return [flex.text_message("รูปแบบไม่ถูกต้อง พิมพ์เช่น  แก้สินค้า SKU-001 ชื่อ=ชื่อใหม่  หรือ  แก้ราคา SKU-001 1200")]
        updated, err = await _apply_edit_field(product, field, value or "")
        if err:
            return [flex.text_message("⚠️ " + err)]
        await db.start_pending_edit(user["id"], line_user_id, int(product["id"]), None)
        await _audit_line_edit(product, updated, user, line_user_id)
        return [flex.product_updated_card(updated, EDIT_FIELDS[field])]
    return await start_edit_session(int(product["id"]), user, line_user_id)


async def handle_edit_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                               line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    pid, extra = _verify_product_action(params, act, user, s.action_signing_secret)
    if pid is None:
        return [flex.text_message(extra)]
    if not await _can_edit_products(user):
        return [flex.text_message(PRODUCT_EDIT_FORBIDDEN)]
    if not line_user_id:
        return []
    _EDIT_SECRET[0] = s.action_signing_secret
    if act == "ex":
        await db.clear_pending_edit(user["id"], line_user_id)
        await _log("[postback] product edit cancelled", user, line_user_id, pid, "prod_edit_cancelled")
        return [flex.text_message("จบการแก้ไขสินค้าแล้ว")]
    if act == "pe":
        await _log("[postback] product edit start", user, line_user_id, pid, "prod_edit_start")
        return await start_edit_session(pid, user, line_user_id)
    if act == "ef":
        if extra not in EDIT_FIELDS:
            return [flex.text_message("ปุ่มไม่ถูกต้อง")]
        product = await db.get_product_admin(pid)
        if not product:
            return [flex.text_message(PRODUCT_GONE_MSG)]
        await db.start_pending_edit(user["id"], line_user_id, pid, extra)
        hint = {"active": "พิมพ์ เปิด หรือ ปิด", "category": "พิมพ์ชื่อหมวดหมู่ (หรือ - เพื่อไม่ระบุ)",
                "brand": "พิมพ์ชื่อแบรนด์ (หรือ - เพื่อล้าง)", "barcode": "พิมพ์บาร์โค้ด (หรือ - เพื่อล้าง)"}.get(
                    extra, "พิมพ์ค่าใหม่")
        current = {
            "sku": product.get("sku"), "name": product.get("name"), "price": product.get("sale_price"),
            "unit": product.get("unit"), "brand": product.get("brand"), "barcode": product.get("barcode"),
            "category": product.get("category_name"), "keywords": product.get("search_keywords"),
            "min": product.get("min_stock_level"),
            "active": "เปิดใช้งาน" if product.get("is_active", True) else "ปิดใช้งาน",
        }.get(extra)
        return [flex.text_message(f"✏️ แก้ไข{EDIT_FIELDS[extra]} ของ {product['sku']}" + chr(10) +
                                  f"ค่าปัจจุบัน: {current if current not in (None, '') else '-'}" + chr(10) +
                                  f"{hint} (พิมพ์ ยกเลิก เพื่อยกเลิก)")]
    return []


async def handle_edit_session_text(text: str, pending: dict[str, Any], user: dict[str, Any], line_user_id: str,
                                   s: Settings) -> list[dict[str, Any]]:
    if not await _can_edit_products(user):
        await db.clear_pending_edit(user["id"], line_user_id)
        return [flex.text_message(PRODUCT_EDIT_FORBIDDEN)]
    _EDIT_SECRET[0] = s.action_signing_secret
    cleaned = " ".join(text.split())
    pid = int(pending["matched_product_id"])
    if cleaned.lower() in EDIT_CANCEL_WORDS:
        await db.clear_pending_edit(user["id"], line_user_id)
        await _log(text, user, line_user_id, pid, "prod_edit_cancelled")
        return [flex.text_message("จบการแก้ไขสินค้าแล้ว")]
    product = await db.get_product_admin(pid)
    if not product:
        await db.clear_pending_edit(user["id"], line_user_id)
        return [flex.text_message(PRODUCT_GONE_MSG)]
    field, value = _split_assignment(cleaned)
    if not field:
        field = pending.get("field")
        value = cleaned
        if not field:
            code = EDIT_FIELD_WORDS.get(cleaned.lower())
            if code:
                await db.start_pending_edit(user["id"], line_user_id, pid, code)
                return [flex.text_message(f"พิมพ์ค่าใหม่ของ{EDIT_FIELDS[code]} (ค่าปัจจุบันแสดงในการ์ดแก้ไข) หรือพิมพ์ ยกเลิก")]
            btns, cancel = _edit_buttons(s.action_signing_secret, user["id"], pid)
            return [flex.product_edit_card(product, btns, cancel,
                                           note="กรุณากดเลือกข้อมูลที่ต้องการแก้ หรือพิมพ์เช่น  ราคา=120")]
    updated, err = await _apply_edit_field(product, field, value or "")
    if err:
        await db.start_pending_edit(user["id"], line_user_id, pid, field)
        return [flex.text_message("⚠️ " + err + chr(10) + "ลองพิมพ์ใหม่ หรือพิมพ์ ยกเลิก")]
    await db.start_pending_edit(user["id"], line_user_id, pid, None)
    await _audit_line_edit(product, updated, user, line_user_id)
    return [flex.product_updated_card(updated, EDIT_FIELDS[field])]


# ================================================================== UO-16: low-stock alerts, transfer, warehouse edit, audit viewer
LOW_STOCK_COOLDOWN_HOURS = 24
_LINE_CLIENT: dict[str, Any] = {"client": None}
TRANSFER_TTL_SECONDS = 600
TRANSFER_FORBIDDEN_MSG = "บัญชีของคุณไม่มีสิทธิ์โอนย้ายสินค้าระหว่างคลัง (สำหรับผู้ดูแลระบบและพนักงานคลังเท่านั้น)"
TRANSFER_EXPIRED_MSG = "⌛ รายการโอนย้ายนี้หมดอายุแล้ว (เกิน 10 นาที) กรุณาเริ่มใหม่อีกครั้ง"
TRANSFER_INVALID_MSG = "ปุ่มโอนย้ายไม่ถูกต้อง กรุณาเริ่มใหม่อีกครั้ง"
TRANSFER_ACTS = ("xfb", "xfs", "xfd", "xfo", "xfc", "xfx")


async def low_stock_status(product_id: int | None, sku: str | None = None) -> dict[str, Any] | None:
    """Return the low-stock alert dict when the product is at/below min_stock_level (min > 0), else None."""
    if product_id is None and sku:
        p = await db.get_product_by_sku(sku)
        product_id = int(p["id"]) if p else None
    if product_id is None:
        return None
    t = await db.product_stock_totals(int(product_id))
    if not t:
        return None
    min_level = int(t.get("min_stock_level") or 0)
    total = int(t.get("total_available") or 0)
    if min_level <= 0:
        return None
    if total > min_level:
        try:
            await db.clear_low_stock_alert(int(product_id))
        except Exception:
            log.exception("low-stock clear failed")
        return None
    stock = await db.get_stock_by_warehouse(int(product_id))
    return {"product_id": int(product_id), "sku": t["sku"], "name": t["name"], "unit": t.get("unit") or "ชิ้น",
            "min_stock_level": min_level, "total_available": total, "total_on_hand": int(t.get("total_on_hand") or 0),
            "warehouses": [{"code": r["code"], "name": r["name"], "available_qty": int(r["available_qty"]),
                            "on_hand_qty": int(r["on_hand_qty"])} for r in stock]}


async def push_low_stock_alert(alert: dict[str, Any]) -> int:
    """Push to active admin/warehouse users with a linked LINE account, once per product per cooldown.
    Never raises."""
    sent = 0
    claimed = False
    try:
        line = _LINE_CLIENT.get("client")
        if line is None or not hasattr(line, "push_message"):
            return 0
        claimed = await db.claim_low_stock_alert(int(alert["product_id"]), LOW_STOCK_COOLDOWN_HOURS,
                                                 int(alert["total_available"]), int(alert["min_stock_level"]))
        if not claimed:
            return 0
        msg = flex.low_stock_carousel([alert])
        for r in await db.low_stock_alert_recipients():
            try:
                if await line.push_message(str(r["line_user_id"]), [msg]):
                    sent += 1
            except Exception:
                log.exception("low-stock push failed")
        if sent == 0:
            await db.release_low_stock_alert(int(alert["product_id"]))
    except Exception:
        log.exception("low-stock alert failed")
    return sent


async def low_stock_after_change(product_id: int | None, sku: str | None, push: bool = True) -> list[dict[str, Any]]:
    """Evaluate low stock after a committed movement. Never raises (must not break the stock transaction)."""
    try:
        alert = await low_stock_status(product_id, sku)
        if not alert:
            return []
        if push:
            await push_low_stock_alert(alert)
        return [alert]
    except Exception:
        log.exception("low-stock evaluation failed")
        return []


def _alert_public(a: dict[str, Any]) -> dict[str, Any]:
    return {k: a.get(k) for k in ("product_id", "sku", "name", "unit", "min_stock_level", "total_available",
                                  "total_on_hand", "warehouses")}


def _append_low_stock(messages: list[dict[str, Any]], alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if alerts:
        messages = list(messages)[:4] + [flex.text_message(flex.low_stock_warning_text(alerts))]
    return messages


# ------------------------------------------------------------------ transfer helpers
async def _transfer_sources(user: dict[str, Any], stock: list[dict[str, Any]]) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if user["role"] == "admin":
        return list(stock)
    if not permissions.can(user, "stock.transfer"):
        return []
    if permissions.has_custom_warehouse_scope(user):
        return [r for r in stock if permissions.can_warehouse(user, r["code"], "transfer_out")]
    perms = {p["code"]: p for p in await db.get_user_warehouse_permissions(user["id"])}
    return [r for r in stock if perms.get(r["code"]) and (perms[r["code"]].get("can_deduct")
                                                          or perms[r["code"]].get("can_transfer"))]


def _xfer_sig(secret: str, *parts: Any) -> str:
    msg = "uo16-transfer:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def transfer_postback(secret: str, act: str, user_id: int, product_id: int = 0, warehouse_id: int = 0,
                      log_id: int = 0, now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + TRANSFER_TTL_SECONDS
    fields: dict[str, Any] = {"act": act, "u": int(user_id), "e": exp}
    if act in ("xfb", "xfs", "xfd"):
        fields["p"] = int(product_id)
    if act in ("xfs", "xfd"):
        fields["w"] = int(warehouse_id)
    if act in ("xfo", "xfc"):
        fields["l"] = int(log_id)
    fields["s"] = _xfer_sig(secret, act, user_id, exp, fields.get("p", 0), fields.get("w", 0), fields.get("l", 0))
    return urlencode(fields)


async def _xfer_resolve_wh(token: str) -> dict[str, Any] | None:
    t = " ".join(str(token or "").translate(THAI_DIGITS).split())
    code = parser_normalize_warehouse(t) or parser_normalize_warehouse(t.replace(" ", ""))
    return await db.resolve_warehouse_any(code or t)


def parser_normalize_warehouse(t: str) -> str | None:
    from app.parser import normalize_warehouse
    return normalize_warehouse(t)


async def _xfer_product(pid: int | None) -> dict[str, Any] | None:
    return await db.get_product_by_id_active(int(pid)) if pid else None


async def _xfer_src_picker(product: dict[str, Any], user: dict[str, Any], line_user_id: str,
                           s: Settings) -> list[dict[str, Any]]:
    stock = await db.get_stock_by_warehouse(int(product["id"]))
    sources = await _transfer_sources(user, stock)
    if not sources:
        await db.clear_pending_transfer(user["id"], line_user_id)
        if not permissions.can(user, "stock.transfer"):
            return [flex.text_message(TRANSFER_FORBIDDEN_MSG)]
        return [flex.text_message("คุณไม่มีสิทธิ์โอนสินค้าออกจากคลังใดเลย")]
    secret = s.action_signing_secret
    buttons = [(str(w.get("name") or w["code"]),
                transfer_postback(secret, "xfs", user["id"], int(product["id"]), int(w["warehouse_id"])))
               for w in sources]
    await db.start_pending_transfer(user["id"], line_user_id, "src", int(product["id"]), {})
    return [flex.transfer_wh_picker_card("src", product, sources, buttons,
                                         transfer_postback(secret, "xfx", user["id"]))]


async def _xfer_dst_picker(product: dict[str, Any], src: dict[str, Any], user: dict[str, Any], line_user_id: str,
                           s: Settings) -> list[dict[str, Any]]:
    stock = await db.get_stock_by_warehouse(int(product["id"]))
    dests = [w for w in stock if w["code"] != src["code"]]
    if not dests:
        return [flex.text_message("ไม่มีคลังปลายทางอื่นที่เปิดใช้งาน")]
    secret = s.action_signing_secret
    buttons = [(str(w.get("name") or w["code"]),
                transfer_postback(secret, "xfd", user["id"], int(product["id"]), int(w["warehouse_id"])))
               for w in dests]
    await db.start_pending_transfer(user["id"], line_user_id, "dst", int(product["id"]), {"src": src["code"]})
    src_row = next((w for w in stock if w["code"] == src["code"]), src)
    return [flex.transfer_wh_picker_card("dst", product, dests, buttons,
                                         transfer_postback(secret, "xfx", user["id"]), source=src_row)]


async def _xfer_confirm_card(product: dict[str, Any], data: dict[str, Any], user: dict[str, Any],
                             line_user_id: str, s: Settings) -> list[dict[str, Any]]:
    src = await db.resolve_warehouse_any(data["src"])
    dst = await db.resolve_warehouse_any(data["dst"])
    if not src or not dst:
        await db.clear_pending_transfer(user["id"], line_user_id)
        return [flex.text_message("ไม่พบคลัง หรือคลังถูกปิดใช้งาน กรุณาเริ่มโอนย้ายใหม่")]
    denied = await db.transfer_permission_error(int(user["id"]), src["code"], dst["code"])
    if denied:
        await db.clear_pending_transfer(user["id"], line_user_id)
        return [flex.text_message(denied)]
    stock = await db.get_stock_by_warehouse(int(product["id"]))
    srow = next((r for r in stock if r["code"] == src["code"]), None)
    drow = next((r for r in stock if r["code"] == dst["code"]), None)
    src_avail = int(srow["available_qty"]) if srow else 0
    dst_on_hand = int(drow["on_hand_qty"]) if drow else 0
    qty = int(data["qty"])
    if src_avail < qty:
        await db.start_pending_transfer(user["id"], line_user_id, "qty", int(product["id"]),
                                        {"src": src["code"], "dst": dst["code"]})
        return [flex.text_message(
            f"❌ สต็อกพร้อมขายใน{src['name']} ({src['code']}) ไม่พอโอน: ต้องการ {qty} แต่พร้อมขาย {src_avail}\n"
            "พิมพ์จำนวนใหม่ได้เลย หรือพิมพ์ ยกเลิก")]
    payload = {"sku": product["sku"], "src": src["code"], "dst": dst["code"], "qty": qty,
               "ref_no": data["ref_no"], "note": data.get("note"), "key": "lx-" + new_idempotency_key()}
    log_id = await db.create_transfer_confirm(int(user["id"]), line_user_id, int(product["id"]), payload)
    await db.clear_pending_transfer(user["id"], line_user_id)
    secret = s.action_signing_secret
    return [flex.transfer_confirm_card(
        product, src, dst, qty, data["ref_no"], data.get("note"), src_avail, dst_on_hand,
        transfer_postback(secret, "xfo", user["id"], log_id=log_id),
        transfer_postback(secret, "xfc", user["id"], log_id=log_id))]


async def transfer_command_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                    s: Settings, push_client: Any = None) -> list[dict[str, Any]]:
    if not permissions.can(user, "stock.transfer"):
        await _log(raw, user, line_user_id, None, "transfer_forbidden")
        return [flex.text_message(TRANSFER_FORBIDDEN_MSG)]
    if not line_user_id:
        return [flex.text_message("ใช้คำสั่งนี้ได้เฉพาะในแชทส่วนตัวกับบอทครับ")]
    if cmd.kind == "transfer_start" or (cmd.kind == "transfer" and not cmd.sku):
        if cmd.sku:
            product = await db.find_product_exact(cmd.sku) or await db.get_product_by_sku(cmd.sku)
            if not product:
                return [flex.text_message(f'ไม่พบรหัสสินค้า "{cmd.sku}"')]
            return await _xfer_src_picker(product, user, line_user_id, s)
        await db.start_pending_transfer(user["id"], line_user_id, "sku", None, {})
        return [flex.text_message("🔄 โอนย้ายระหว่างคลัง\nพิมพ์รหัสสินค้า (SKU) ที่ต้องการโอน\n\n"
                                  "หรือพิมพ์ครั้งเดียว: โอน <SKU> จาก <คลังต้นทาง> ไป <คลังปลายทาง> <จำนวน> <เลขที่เอกสาร>\n"
                                  "พิมพ์ภายใน 10 นาที · พิมพ์ ยกเลิก เพื่อยกเลิก")]
    if cmd.error:
        await _log(raw, user, line_user_id, None, "transfer_bad_format")
        return [flex.text_message("⚠️ " + cmd.error)]
    product = await db.find_product_exact(cmd.sku) or await db.get_product_by_sku(cmd.sku)
    if not product:
        return [flex.text_message(f'ไม่พบรหัสสินค้า "{cmd.sku}"')]
    src = await _xfer_resolve_wh(cmd.warehouse_code)
    dst = await _xfer_resolve_wh(cmd.dest_warehouse_code)
    if not src:
        return [flex.text_message(f"ไม่พบคลังต้นทาง {cmd.warehouse_code}")]
    if not dst:
        return [flex.text_message(f"ไม่พบคลังปลายทาง {cmd.dest_warehouse_code}")]
    if src["code"] == dst["code"]:
        return [flex.text_message("คลังต้นทางและคลังปลายทางต้องไม่ใช่คลังเดียวกัน")]
    ref_no, err = validate_ref_no(cmd.ref_no)
    if err or not ref_no:
        return [flex.text_message("⚠️ " + (err or "กรุณาระบุเลขที่เอกสาร"))]
    await _log(raw, user, line_user_id, int(product["id"]), "transfer_confirm_prompt")
    return await _xfer_confirm_card(product, {"src": src["code"], "dst": dst["code"], "qty": cmd.qty,
                                              "ref_no": ref_no, "note": cmd.note}, user, line_user_id, s)


_XFER_QTY_RE = re.compile(r"^\d{1,7}$")


async def handle_transfer_pending_text(text: str, pending: dict[str, Any], user: dict[str, Any],
                                       line_user_id: str, s: Settings) -> list[dict[str, Any]]:
    cleaned = " ".join(text.translate(THAI_DIGITS).split())
    if cleaned.lower() in ("ยกเลิก", "cancel", "เสร็จ", "เลิก"):
        await db.clear_pending_transfer(user["id"], line_user_id)
        return [flex.text_message("❌ ยกเลิกการโอนย้ายแล้ว ไม่มีการเปลี่ยนแปลงสต็อก")]
    if not permissions.can(user, "stock.transfer"):
        await db.clear_pending_transfer(user["id"], line_user_id)
        return [flex.text_message(TRANSFER_FORBIDDEN_MSG)]
    step = pending["step"]
    data = dict(pending["data"])
    if step == "sku":
        product = await db.find_product_exact(cleaned) or await db.get_product_by_sku(cleaned)
        if not product:
            matches = await db.search_products(cleaned, limit=2)
            product = matches[0] if len(matches) == 1 else None
        if not product:
            return [flex.text_message(f'ไม่พบสินค้า "{cleaned}" กรุณาพิมพ์รหัส SKU ใหม่ หรือพิมพ์ ยกเลิก')]
        return await _xfer_src_picker(product, user, line_user_id, s)
    product = await _xfer_product(pending.get("product_id"))
    if not product:
        await db.clear_pending_transfer(user["id"], line_user_id)
        return [flex.text_message("ไม่พบสินค้านี้ หรือสินค้าถูกปิดใช้งาน")]
    if step in ("src", "dst"):
        wh = await _xfer_resolve_wh(cleaned)
        if not wh:
            return [flex.text_message(f'ไม่พบคลัง "{cleaned}" กรุณากดปุ่มเลือกคลัง หรือพิมพ์ เช่น คลัง1 / WH-01 '
                                      "หรือพิมพ์ ยกเลิก")]
        if step == "src":
            stock = await db.get_stock_by_warehouse(int(product["id"]))
            if not any(w["code"] == wh["code"] for w in await _transfer_sources(user, stock)):
                return [flex.text_message(f"คุณไม่มีสิทธิ์โอนสินค้าออกจาก{wh['name']} ({wh['code']})")]
            return await _xfer_dst_picker(product, wh, user, line_user_id, s)
        if wh["code"] == data.get("src"):
            return [flex.text_message("คลังปลายทางต้องไม่ใช่คลังเดียวกับคลังต้นทาง กรุณาเลือกคลังอื่น")]
        src = await db.resolve_warehouse_any(data.get("src") or "")
        if not src:
            return await _xfer_src_picker(product, user, line_user_id, s)
        await db.start_pending_transfer(user["id"], line_user_id, "qty", int(product["id"]),
                                        {"src": src["code"], "dst": wh["code"]})
        stock = await db.get_stock_by_warehouse(int(product["id"]))
        srow = next((r for r in stock if r["code"] == src["code"]), None)
        return [flex.text_message(
            f"🔄 โอนย้าย {product['sku']} จาก {src['name']} ไป {wh['name']}\n"
            f"ต้นทางพร้อมขาย: {_fmt_menu_qty(srow['available_qty'] if srow else 0)} {product.get('unit') or 'ชิ้น'}\n\n"
            "พิมพ์ จำนวนที่ต้องการโอน เช่น  5\n(พิมพ์จำนวนและเลขที่เอกสารพร้อมกันได้ เช่น  5 TF-001)\n\n"
            "พิมพ์ ยกเลิก เพื่อยกเลิก")]
    if step == "qty":
        toks = cleaned.replace(",", "").split(" ")
        if not toks or not _XFER_QTY_RE.match(toks[0]):
            return [flex.text_message("จำนวนโอนย้ายต้องเป็นจำนวนเต็ม เช่น  5 (หรือ  5 TF-001) หรือพิมพ์ ยกเลิก")]
        qty = int(toks[0])
        if qty <= 0 or qty > 1_000_000:
            return [flex.text_message("จำนวนโอนย้ายต้องมากกว่า 0 และไม่เกิน 1,000,000")]
        data["qty"] = qty
        if len(toks) >= 2:
            ref_no, err = validate_ref_no(toks[1])
            if err or not ref_no:
                return [flex.text_message("⚠️ " + (err or "กรุณาระบุเลขที่เอกสาร"))]
            data["ref_no"] = ref_no
            data["note"] = " ".join(toks[2:]).strip()[:500] or None
            return await _xfer_confirm_card(product, data, user, line_user_id, s)
        await db.start_pending_transfer(user["id"], line_user_id, "ref", int(product["id"]), data)
        return [flex.text_message(f"จำนวนโอน {qty}\nพิมพ์ เลขที่เอกสาร (จำเป็น) เช่น  TF-001\nใส่หมายเหตุต่อท้ายได้\n\n"
                                  "พิมพ์ ยกเลิก เพื่อยกเลิก")]
    if step == "ref":
        toks = cleaned.split(" ")
        ref_no, err = validate_ref_no(toks[0] if toks else "")
        if err or not ref_no:
            return [flex.text_message("⚠️ " + (err or "กรุณาระบุเลขที่เอกสาร") + " หรือพิมพ์ ยกเลิก")]
        data["ref_no"] = ref_no
        data["note"] = " ".join(toks[1:]).strip()[:500] or None
        return await _xfer_confirm_card(product, data, user, line_user_id, s)
    await db.clear_pending_transfer(user["id"], line_user_id)
    return [flex.text_message(TRANSFER_INVALID_MSG)]


async def handle_transfer_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                   line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    secret = s.action_signing_secret
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    sig = (params.get("s") or [""])[0]
    if uid is None or exp is None or not line_user_id:
        return [flex.text_message(TRANSFER_INVALID_MSG)]
    pid = _menu_int(params, "p") or 0
    wid = _menu_int(params, "w") or 0
    lid = _menu_int(params, "l") or 0
    if not hmac.compare_digest(sig, _xfer_sig(secret, act, uid, exp, pid if act in ("xfb", "xfs", "xfd") else 0,
                                             wid if act in ("xfs", "xfd") else 0,
                                             lid if act in ("xfo", "xfc") else 0)):
        return [flex.text_message(TRANSFER_INVALID_MSG)]
    if uid != user["id"]:
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message(TRANSFER_EXPIRED_MSG)]

    if act == "xfx":
        await db.clear_pending_transfer(user["id"], line_user_id)
        return [flex.text_message("❌ ยกเลิกการโอนย้ายแล้ว ไม่มีการเปลี่ยนแปลงสต็อก")]

    if act in ("xfc", "xfo"):
        row = await db.get_transfer_confirm(lid)
        if not row or row["user_id"] != user["id"]:
            return [flex.text_message("รายการยืนยันนี้ไม่ใช่ของคุณ" if row else TRANSFER_INVALID_MSG)]
        if act == "xfc":
            if row["response_type"] == "xfer_confirm":
                await db.mark_transfer_confirm(lid, "xfer_cancelled")
            return [flex.text_message("❌ ยกเลิกการโอนย้ายแล้ว ไม่มีการเปลี่ยนแปลงสต็อก")]
        if not row["fresh"]:
            return [flex.text_message(TRANSFER_EXPIRED_MSG)]
        if row["response_type"] == "xfer_cancelled":
            return [flex.text_message("รายการโอนย้ายนี้ถูกยกเลิกแล้ว")]
        data = row["data"]
        # live permission re-check at confirmation time
        if not permissions.can(user, "stock.transfer"):
            return [flex.text_message(TRANSFER_FORBIDDEN_MSG)]
        result = await db.transfer_stock(int(user["id"]), data.get("sku", ""), data.get("src", ""),
                                         data.get("dst", ""), int(data.get("qty") or 0), data.get("ref_no", ""),
                                         data.get("note"), data.get("key"), source="line")
        if result.get("success"):
            await db.mark_transfer_confirm(lid, "xfer_done")
        await _log(f"[postback] transfer confirm {data.get('sku')} {data.get('src')}->{data.get('dst')}", user,
                   line_user_id, result.get("product_id"), "transfer_success" if result.get("success") else "transfer_failed")
        msgs = [flex.transfer_result_card(result)]
        if result.get("success") and not result.get("already_done"):
            msgs = _append_low_stock(msgs, await low_stock_after_change(result.get("product_id"), None))
        elif result.get("success"):
            msgs = _append_low_stock(msgs, await low_stock_after_change(result.get("product_id"), None, push=False))
        return msgs

    if not permissions.can(user, "stock.transfer"):
        return [flex.text_message(TRANSFER_FORBIDDEN_MSG)]
    product = await _xfer_product(pid)
    if not product:
        return [flex.text_message("ไม่พบสินค้านี้ หรือสินค้าถูกปิดใช้งาน")]
    if act == "xfb":
        return await _xfer_src_picker(product, user, line_user_id, s)
    whs = await db.list_warehouses_admin(include_inactive=False)
    wh = next((w for w in whs if int(w["id"]) == wid), None)
    if not wh:
        return [flex.text_message("ไม่พบคลังนี้ หรือคลังถูกปิดใช้งาน")]
    if act == "xfs":
        stock = await db.get_stock_by_warehouse(pid)
        if not any(w["code"] == wh["code"] for w in await _transfer_sources(user, stock)):
            return [flex.text_message(f"คุณไม่มีสิทธิ์โอนสินค้าออกจาก{wh['name']} ({wh['code']})")]
        return await _xfer_dst_picker(product, wh, user, line_user_id, s)
    if act == "xfd":
        pending = await db.get_pending_transfer(line_user_id, user["id"])
        if not pending or pending["step"] != "dst" or int(pending.get("product_id") or 0) != pid:
            return [flex.text_message("รายการโอนย้ายนี้หมดอายุหรือถูกยกเลิกแล้ว กรุณาเริ่มใหม่อีกครั้ง")]
        src_code = pending["data"].get("src")
        if wh["code"] == src_code:
            return [flex.text_message("คลังปลายทางต้องไม่ใช่คลังเดียวกับคลังต้นทาง")]
        await db.start_pending_transfer(user["id"], line_user_id, "qty", pid, {"src": src_code, "dst": wh["code"]})
        src = await db.resolve_warehouse_any(src_code or "")
        stock = await db.get_stock_by_warehouse(pid)
        srow = next((r for r in stock if r["code"] == src_code), None)
        return [flex.text_message(
            f"🔄 โอนย้าย {product['sku']} จาก {(src or {}).get('name') or src_code} ไป {wh['name']}\n"
            f"ต้นทางพร้อมขาย: {_fmt_menu_qty(srow['available_qty'] if srow else 0)} {product.get('unit') or 'ชิ้น'}\n\n"
            "พิมพ์ จำนวนที่ต้องการโอน เช่น  5\n(พิมพ์จำนวนและเลขที่เอกสารพร้อมกันได้ เช่น  5 TF-001)\n\n"
            "พิมพ์ ยกเลิก เพื่อยกเลิก")]
    return [flex.text_message(TRANSFER_INVALID_MSG)]


async def low_stock_messages(user: dict[str, Any]) -> list[dict[str, Any]]:
    wh_ids, _ = await _sales_warehouse_scope(user)
    if wh_ids is not None and not wh_ids:
        return [flex.text_message(SALES_NO_WAREHOUSE_MSG)]
    items = await db.list_low_stock(limit=100, warehouse_ids=(sorted(wh_ids) if wh_ids is not None else None))
    if not items:
        return [flex.low_stock_carousel([])]
    scope_txt = "พร้อมขายในคลังที่ได้รับมอบหมาย" if wh_ids is not None else "พร้อมขายรวมทุกคลัง"
    msgs = [flex.text_message(f"⚠️ พบสินค้าใกล้หมด {len(items)} รายการ ({scope_txt} ≤ จุดแจ้งเตือนสต็อกต่ำ)"
                              + (" · แสดง 12 รายการแรก" if len(items) > 12 else ""))]
    msgs.append(flex.low_stock_carousel(items, total=len(items)))
    return msgs


# ------------------------------------------------------------------ UO-16 request models
class AdminWarehouseRequest(BaseModel):
    name: str | None = Field(default=None, max_length=300)
    location: str | None = Field(default=None, max_length=1000)
    is_active: Any = None
    code: str | None = Field(default=None, max_length=64)


class AdminTransferRequest(BaseModel):
    sku: str = Field(default="", max_length=128)
    from_warehouse_code: str = Field(default="", max_length=64)
    to_warehouse_code: str = Field(default="", max_length=64)
    qty: Any = None
    ref_no: str | None = Field(default=None, max_length=128)
    note: str | None = Field(default=None, max_length=1000)
    idempotency_key: str | None = Field(default=None, max_length=200)


def _warehouse_admin_item(w: dict[str, Any] | None) -> dict[str, Any]:
    w = w or {}
    return {"id": w.get("id"), "code": w.get("code"), "name": w.get("name"), "location": w.get("location"),
            "is_active": bool(w.get("is_active"))}


_BKK = None


def _parse_audit_date(v: str | None, end: bool) -> Any:
    """YYYY-MM-DD is interpreted as a Bangkok (UTC+7) calendar day; ISO datetimes are accepted too.
    end=True returns the exclusive upper bound (start of next day for date-only input)."""
    from datetime import datetime, timedelta, timezone

    bkk = timezone(timedelta(hours=7))
    t = (v or "").strip()
    if not t:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
            d = datetime.strptime(t, "%Y-%m-%d").replace(tzinfo=bkk)
            return d + timedelta(days=1) if end else d
        d = datetime.fromisoformat(t.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=bkk)
        return d
    except ValueError:
        raise _admin_error(400, "รูปแบบวันที่ไม่ถูกต้อง (ใช้ YYYY-MM-DD)") from None


AUDIT_ACTION_LABELS = {
    "IN": "📥 รับเข้า",
    "OUT": "✂️ ตัดสต็อก",
    "ADJUST": "🧮 ปรับยอด",
    "TRANSFER": "🔄 โอนย้ายระหว่างคลัง",
    "RESERVE": "📌 จอง",
    "RELEASE": "↩️ คืนการจอง",
    "PRODUCT_EDIT": "✏️ แก้ไขสินค้า",
    "PRODUCT_CREATE": "🆕 สร้างสินค้า",
    "PRODUCT_DELETE": "🗑️ ลบสินค้าถาวร",
    "SKU_RELEASE": "🔓 ปลดรหัส SKU",
    "PHOTO_ADD": "🖼️ เพิ่มรูปสินค้า",
    "PHOTO_DELETE": "🗑️ ลบรูปสินค้า",
    "WAREHOUSE_EDIT": "🏬 แก้ไขคลัง",
    "WAREHOUSE_CREATE": "🏬 เพิ่มคลัง",
    "WAREHOUSE_DELETE": "🏬 ลบคลัง",
    "PERMISSION_CHANGE": "🔐 เปลี่ยนสิทธิ์ผู้ใช้",
    "LOW_STOCK_ALERT": "⚠️ แจ้งเตือนสินค้าใกล้หมด",
    "SHIPMENT_CREATE": "🚚 สร้างรายการจัดส่ง",
    "SHIPMENT_STATUS": "🚚 อัปเดตสถานะจัดส่ง",
    "SHIPMENT_PHOTO": "📸 รูปแพ็ก/ส่งของ",
    "OCR_SCAN": "🧾 สแกน/กรอกเอกสาร",
    "OCR_EDIT": "✏️ แก้ไขข้อมูลเอกสารสแกน",
    "OCR_CONFIRM_ACCOUNTING": "💰 ยืนยันบันทึกรายรับ-รายจ่าย",
    "OCR_CONFIRM_STOCK": "📦 ยืนยันรับเข้า/ตัดสต็อกจากเอกสาร",
    "OCR_CONFIRM_SHIPMENT": "🚚 สร้างงานจัดส่งจากเอกสาร",
    "OCR_CANCEL": "❌ ยกเลิกรายการสแกน",
    "RMA_CREATE": "↩️ เปิดเคสรับคืน/ของชำรุด",
    "RMA_STATUS": "↩️ อัปเดตสถานะเคสรับคืน",
    "RMA_PHOTO": "📸 รูปหลักฐานเคสรับคืน",
    "RMA_RESOLVE": "✅ ปิดเคสรับคืน",
    "STOCKTAKE_CREATE": "📋 เปิดรอบนับสต็อก",
    "STOCKTAKE_SUBMIT": "📨 ส่งรอบนับขออนุมัติ",
    "STOCKTAKE_APPROVE": "✅ อนุมัติและปรับยอดจากการนับ",
    "STOCKTAKE_CANCEL": "❌ ยกเลิกรอบนับสต็อก",
    "SUPPLIER_SAVE": "🏢 บันทึกซัพพลายเออร์",
    "PO_CREATE": "🛒 สร้าง/แก้ไขใบสั่งซื้อ",
    "PO_ORDER": "🛒 สั่งซื้อ (อัปเดตยอดกำลังเข้า)",
    "PO_RECEIVE": "📥 รับสินค้าจากใบสั่งซื้อ",
    "PO_CANCEL": "❌ ยกเลิกใบสั่งซื้อ",
    "COST_UPDATE": "💰 อัปเดตต้นทุนสินค้า",
    "CUSTOMER_SAVE": "💼 บันทึกลูกค้าโครงการ",
    "AR_INVOICE_CREATE": "🧾 สร้างบิลลูกหนี้",
    "AR_PAYMENT": "💵 รับชำระบิลลูกหนี้",
    "AR_INVOICE_CANCEL": "❌ ยกเลิกบิลลูกหนี้",
    "BULK_IMPORT": "📥 นำเข้าสินค้า CSV/Excel",
    "BACKUP_EXPORT": "💾 สำรองข้อมูลทั้งหมด",
    "QUOTE_CREATE": "📄 สร้างใบเสนอราคา",
    "QUOTE_UPDATE": "📄 แก้ไขใบเสนอราคา",
    "QUOTE_STATUS": "📄 เปลี่ยนสถานะใบเสนอราคา",
    "QUOTE_SHARE": "🔗 ลิงก์ลูกค้าใบเสนอราคา",
    "QUOTE_DELETE": "🗑️ ลบใบเสนอราคา",
    "QUOTE_PROFILE": "⚙️ ข้อมูลบริษัทบนใบเสนอราคา",
}

_FIELD_TH = {"sku": "รหัส SKU", "name": "ชื่อ", "barcode": "บาร์โค้ด", "brand": "แบรนด์", "unit": "หน่วย",
             "sale_price": "ราคา", "min_stock_level": "สต็อกต่ำ", "is_active": "สถานะใช้งาน",
             "search_keywords": "คำค้นหา", "category": "หมวดหมู่", "location": "ที่ตั้ง/คำอธิบาย"}
_SECRET_RE = re.compile(r"(password|passwd|token|secret|authorization|cookie|hash)", re.IGNORECASE)


def _audit_val(v: Any) -> str:
    if v is None or v == "":
        return "-"
    if isinstance(v, bool):
        return "เปิดใช้งาน" if v else "ปิดใช้งาน"
    t = " ".join(str(v).split())
    return t if len(t) <= 80 else t[:79] + "…"


def _diff_text(changes: dict[str, Any]) -> str:
    parts = []
    for k, pair in list(changes.items())[:12]:
        if _SECRET_RE.search(str(k)):
            continue
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            parts.append(f"{_FIELD_TH.get(k, k)}: {_audit_val(pair[0])} → {_audit_val(pair[1])}")
    return " · ".join(parts)


def _bkk_iso(dt: Any) -> str | None:
    from datetime import timedelta, timezone

    if dt is None or not hasattr(dt, "astimezone"):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone(timedelta(hours=7))).isoformat()


def _bkk_display(dt: Any) -> str:
    from datetime import timedelta, timezone

    if dt is None or not hasattr(dt, "astimezone"):
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone(timedelta(hours=7))).strftime("%d/%m/%Y %H:%M:%S")


def _safe_json(text: Any) -> dict[str, Any] | None:
    try:
        d = json.loads(text or "")
        return d if isinstance(d, dict) else None
    except Exception:
        return None


async def build_audit_events(df: Any, dt: Any) -> list[dict[str, Any]]:
    movements = await db.audit_movements(df, dt)
    logs = await db.audit_logs(df, dt)
    users = await db.users_brief()
    out: list[dict[str, Any]] = []

    # ---- stock movements (pair TRANSFER out/in rows sharing product + ref_no)
    used: set[int] = set()
    transfers_in: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
    for m in movements:
        if m["movement_type"] == "TRANSFER" and int(m["qty_change"]) > 0:
            transfers_in.setdefault((m["product_id"], m["ref_no"]), []).append(m)
    for m in movements:
        mid = int(m["id"])
        if mid in used:
            continue
        base = {
            "source": "stock_movements", "id": f"m{mid}", "_sort": (m["created_at"], 0, mid),
            "created_at": _bkk_iso(m["created_at"]), "created_at_display": _bkk_display(m["created_at"]),
            "actor_username": m["username"], "actor_name": m["full_name"],
            "sku": m["sku"], "product_name": m["product_name"], "ref_no": m["ref_no"],
        }
        mt = m["movement_type"]
        change = int(m["qty_change"])
        wh = f"{m['warehouse_name']} ({m['warehouse_code']})"
        if mt == "TRANSFER" and change < 0:
            cands = [x for x in transfers_in.get((m["product_id"], m["ref_no"]), [])
                     if int(x["created_by"]) == int(m["created_by"])
                     and int(x["qty_change"]) == -change]
            pair = min(cands, key=lambda x: abs(int(x["id"]) - mid)) if cands else None
            used.add(mid)
            qty = -change
            if pair:
                used.add(int(pair["id"]))
                dest = f"{pair['warehouse_name']} ({pair['warehouse_code']})"
            else:
                dest = "?"
            details = f"{wh} → {dest} · จำนวน {qty} {m['unit'] or ''}".strip()
            if m["ref_no"]:
                details += f" · เอกสาร {m['ref_no']}"
            note = str(m["note"] or "")
            note = re.sub(r"^\[โอนย้ายออก [^\]]*\]\s*", "", note)
            if note:
                details += f" · 📝 {note[:120]}"
            out.append(dict(base, action="TRANSFER", group="STOCK", target=m["sku"], details=details,
                            qty_change=-qty))
            continue
        if mt == "TRANSFER":
            if mid in used:
                continue
            # the matching OUT side (processed later in this loop) will emit the paired row
            if any(int(x["qty_change"]) == -change and x["product_id"] == m["product_id"]
                   and int(x["created_by"]) == int(m["created_by"]) and int(x["id"]) not in used
                   for x in movements if x["movement_type"] == "TRANSFER"):
                continue
            used.add(mid)
            details = f"? → {wh} · จำนวน {change} {m['unit'] or ''}".strip()
            out.append(dict(base, action="TRANSFER", group="STOCK", target=m["sku"], details=details,
                            qty_change=change))
            continue
        used.add(mid)
        sign = f"+{change}" if change > 0 else str(change)
        details = f"{wh} · {sign} {m['unit'] or ''}".strip()
        if m["ref_no"]:
            details += f" · เอกสาร {m['ref_no']}"
        if m["note"]:
            details += f" · 📝 {str(m['note'])[:120]}"
        out.append(dict(base, action=mt, group="STOCK", target=m["sku"], details=details, qty_change=change))

    # ---- chatbot_logs audit rows
    for l in logs:
        rt = l["response_type"]
        raw = str(l["raw_query"] or "")
        data = _safe_json(raw) if raw.startswith("{") else None
        sku = l["sku"]
        action = None
        target = sku or "-"
        details = ""
        actor_username, actor_name = l["username"], l["full_name"]
        if rt in ("prod_edited", db.AUDIT_PRODUCT_EVENT):
            action = "PRODUCT_EDIT"
            if data:
                sku = data.get("sku") or sku
                target = sku or target
                details = _diff_text(data.get("changes") or {}) or "บันทึกการแก้ไข"
                if data.get("source"):
                    details += " · ผ่าน " + ("เว็บ" if data["source"] == "web" else "LINE")
            else:
                m = re.match(r"^\[edit\] (\S+) by (\S+)", raw)
                field = m.group(1) if m else ""
                label = {"price": "ราคา", "keywords": "คำค้นหา", "min": "สต็อกต่ำ", "active": "สถานะใช้งาน"}.get(
                    field, _FIELD_TH.get(field, field))
                details = f"แก้ไข{label}" if label else "แก้ไขสินค้า"
                details += " · ผ่าน LINE"
        elif rt == "prod_created":
            action = "PRODUCT_CREATE"
            details = "สร้างสินค้าใหม่"
        elif rt == "product_deleted":
            action = "PRODUCT_DELETE"
            m = re.search(r"delete product (\S+)", raw)
            sku = m.group(1) if m else sku
            target = sku or "-"
            details = f"ลบสินค้า {sku or ''} ถาวร (ไม่มีสต็อกและไม่มีประวัติ)".strip()
        elif rt == "prod_sku_released":
            action = "SKU_RELEASE"
            m = re.search(r"archive-release (\S+) -> (\S+)", raw)
            if m:
                sku = m.group(1)
                details = f"รหัส SKU: {m.group(1)} → {m.group(2)} · ปิดใช้งานสินค้าเดิมและเก็บประวัติไว้"
            else:
                details = "ปลดรหัส SKU และปิดใช้งาน"
            target = sku or "-"
        elif rt in ("photo_uploaded", db.AUDIT_PHOTO_ADD_EVENT):
            action = "PHOTO_ADD"
            details = "เพิ่มรูปสินค้า" + (" · ผ่าน LINE" if rt == "photo_uploaded" else " · ผ่านเว็บ")
        elif rt in ("photo_deleted", db.AUDIT_PHOTO_DEL_EVENT):
            action = "PHOTO_DELETE"
            details = "ลบรูปสินค้า"
        elif rt == db.AUDIT_WAREHOUSE_EVENT:
            action = "WAREHOUSE_EDIT"
            d = data or {}
            target = str(d.get("code") or "-")
            sku = None
            details = _diff_text(d.get("changes") or {}) or "แก้ไขคลัง"
            if d.get("action") == "create":
                action = "WAREHOUSE_CREATE"
                details = "เพิ่มคลัง " + target
            elif d.get("action") == "delete":
                action = "WAREHOUSE_DELETE"
                details = "ลบคลัง " + target
        elif rt == db.PRODUCT_PERM_EVENT:
            action = "PERMISSION_CHANGE"
            d = data or {}
            tgt = users.get(int(d.get("target_user_id") or 0)) if str(d.get("target_user_id") or "").isdigit() else None
            target = (tgt["username"] if tgt else f"user#{d.get('target_user_id')}")
            sku = None
            yn = lambda b: "ได้" if b else "ไม่ได้"  # noqa: E731
            details = (f"แก้ไขสินค้า/รูป: {yn(d.get('can_edit_products'))} · "
                       f"ลบ/ปลดรหัสสินค้า: {yn(d.get('can_delete_products'))}")
            if tgt:
                details = f"ผู้ใช้ {tgt['username']} ({tgt['full_name']}) · " + details
        elif rt == db.LOGISTICS_PERM_EVENT:
            action = "PERMISSION_CHANGE"
            d = data or {}
            tgt = users.get(int(d.get("target_user_id") or 0)) if str(d.get("target_user_id") or "").isdigit() else None
            target = (tgt["username"] if tgt else f"user#{d.get('target_user_id')}")
            sku = None
            details = "จัดการแพ็ก/จัดส่ง: " + ("ได้" if d.get("can_manage_logistics") else "ไม่ได้")
            if tgt:
                details = f"ผู้ใช้ {tgt['username']} ({tgt['full_name']}) · " + details
        elif rt == db.OCR_PERM_EVENT:
            action = "PERMISSION_CHANGE"
            d = data or {}
            tgt = users.get(int(d.get("target_user_id") or 0)) if str(d.get("target_user_id") or "").isdigit() else None
            target = (tgt["username"] if tgt else f"user#{d.get('target_user_id')}")
            sku = None
            details = "จัดการสแกนเอกสาร/บัญชี: " + ("ได้" if d.get("can_manage_ocr") else "ไม่ได้")
            if tgt:
                details = f"ผู้ใช้ {tgt['username']} ({tgt['full_name']}) · " + details
        elif rt == db.OCR_SCAN_EVENT:
            d = data or {}
            ev = d.get("last_event") or "scan"
            sid = str(d.get("scan_id") or "-")
            ex = d.get("extracted") or {}
            target = sid
            sku = None
            ref_txt = f" · เอกสาร {ex.get('ref_no')}" if ex.get("ref_no") else ""
            via = " · ผ่าน LINE" if d.get("source") == "line" else ""
            if ev == "scan":
                action = "OCR_SCAN"
                details = (f"สแกนเอกสาร {sid} · {ocr.DOC_TYPE_TH.get(ex.get('doc_type'), ex.get('doc_type'))}{ref_txt}"
                           f" · รอตรวจสอบ" + via + ("" if d.get("provider") else " · ไม่ได้ใช้ AI"))
            elif ev == "edit":
                action = "OCR_EDIT"
                details = f"แก้ไขข้อมูลเอกสาร {sid}{ref_txt}"
            elif ev == "cancel":
                action = "OCR_CANCEL"
                details = f"ยกเลิกรายการสแกน {sid}{ref_txt}"
            elif ev == "confirm_accounting":
                action = "OCR_CONFIRM_ACCOUNTING"
                c = (d.get("confirmations") or {}).get("accounting") or {}
                details = (f"ยืนยันบันทึก{ocr.DIRECTION_TH.get(ex.get('direction'), '')} {c.get('entry_id') or ''} "
                           f"จาก {sid}{ref_txt} · ยอด {ex.get('total')}")
            elif ev in ("confirm_stock_in", "confirm_stock_out"):
                action = "OCR_CONFIRM_STOCK"
                c = (d.get("confirmations") or {}).get(ev.replace("confirm_", "")) or {}
                items = ", ".join(f"{i.get('sku')} x{i.get('qty')}" for i in (c.get("items") or []))
                details = (f"ยืนยัน{'รับเข้า' if ev.endswith('in') else 'ตัด'}สต็อกจาก {sid}{ref_txt} · คลัง "
                           f"{c.get('warehouse_code') or '-'} · {items}")
            elif ev == "confirm_shipment":
                action = "OCR_CONFIRM_SHIPMENT"
                c = (d.get("confirmations") or {}).get("shipment") or {}
                details = f"สร้างงานจัดส่ง {c.get('shipment_id') or ''} จาก {sid}{ref_txt}"
            else:
                action = "OCR_SCAN"
                details = f"เอกสาร {sid}"
        elif rt == db.SHIPMENT_EVENT:
            d = data or {}
            ev = d.get("last_event") or "update"
            hist = (d.get("history") or [{}])[-1] or {}
            sid = str(d.get("shipment_id") or "-")
            target = sid
            sku = None
            st_th = db.SHIPMENT_STATUS_TH.get(d.get("status"), d.get("status"))
            ref_txt = f" · เอกสาร {d.get('ref_no')}" if d.get("ref_no") else ""
            if ev == "create":
                action = "SHIPMENT_CREATE"
                details = f"สร้างรายการจัดส่ง {sid}{ref_txt} · สถานะ {st_th}"
            elif ev in ("photo_add", "photo_del"):
                action = "SHIPMENT_PHOTO"
                kind_th = "รูปแพ็ก" if (d.get("last_photo_kind") or hist.get("kind")) == "packing" else "รูปส่งของ (POD)"
                details = ("เพิ่ม" if ev == "photo_add" else "ลบ") + f"{kind_th} ของ {sid}{ref_txt}"
            else:
                action = "SHIPMENT_STATUS"
                if ev == "status":
                    details = (f"{sid}{ref_txt} · สถานะ {db.SHIPMENT_STATUS_TH.get(hist.get('from_status'), hist.get('from_status'))}"
                               f" → {st_th}")
                elif ev == "token_rotate":
                    details = f"{sid}{ref_txt} · สร้างลิงก์ติดตามลูกค้าใหม่ (ลิงก์เดิมใช้ไม่ได้แล้ว)"
                else:
                    changed = ", ".join(LOGI_FIELD_TH.get(c, "แสดงรูปส่งของให้ลูกค้า" if c == "show_pod_public" else c)
                                        for c in (hist.get("changed") or []))
                    details = f"{sid}{ref_txt} · แก้ไขข้อมูล" + (f": {changed}" if changed else "")
            if (hist.get("source") or d.get("source")) == "line":
                details += " · ผ่าน LINE"
        elif rt == db.RMA_EVENT:
            d = data or {}
            ev = d.get("last_event") or "status"
            rid = str(d.get("rma_id") or "-")
            target = rid
            sku = d.get("sku")
            ref_txt = f" · เอกสาร {d.get('ref_no')}" if d.get("ref_no") else ""
            base_txt = f"{rid}{ref_txt} · {sku} x{d.get('qty')} · {d.get('warehouse_code') or ''}"
            if ev == "create":
                action = "RMA_CREATE"
                details = (f"เปิดเคสรับคืน {base_txt} · เหตุผล "
                           f"{db.RMA_REASON_TH.get(d.get('reason'), d.get('reason'))} · แยกจากสต็อกขายได้")
            elif ev == "photo":
                action = "RMA_PHOTO"
                details = f"แนบรูปหลักฐาน {rid} (รวม {len(d.get('photos') or [])} รูป)"
            elif ev == "resolve":
                action = "RMA_RESOLVE"
                res = d.get("resolution")
                details = f"ปิดเคส {base_txt} · ผล: {db.RMA_RESOLUTION_TH.get(res, res)}"
                details += " · บวกเข้าสต็อกขายได้แล้ว" if d.get("stock_posted") else " · สต็อกขายได้ไม่เปลี่ยน"
            else:
                action = "RMA_STATUS"
                hist = (d.get("history") or [{}])[-1] or {}
                details = (f"{base_txt} · สถานะ {db.RMA_STATUS_TH.get(hist.get('from_status'), hist.get('from_status'))}"
                           f" → {db.RMA_STATUS_TH.get(d.get('status'), d.get('status'))}")
            if d.get("source") == "line" or ((d.get("history") or [{}])[-1] or {}).get("source") == "line":
                details += " · ผ่าน LINE"
        elif rt == db.STOCKTAKE_EVENT:
            d = data or {}
            ev = d.get("last_event") or ""
            cid = str(d.get("count_id") or "-")
            target = cid
            sku = None
            items = d.get("items") or []
            base_txt = f"{cid} · คลัง {d.get('warehouse_code')} · {len(items)} รายการ"
            if ev == "create":
                action = "STOCKTAKE_CREATE"
                details = f"เปิดรอบนับสต็อก {base_txt}"
            elif ev == "submit":
                action = "STOCKTAKE_SUBMIT"
                nv = sum(1 for i in items if i.get("counted_qty") is not None and int(i.get("variance") or 0) != 0)
                details = f"ส่งรอบนับขออนุมัติ {base_txt} · มีผลต่าง {nv} รายการ"
            elif ev == "approve":
                action = "STOCKTAKE_APPROVE"
                adj = d.get("adjustments") or []
                changed = [a for a in adj if a.get("change")]
                lst = ", ".join(f"{a.get('sku')} {a.get('before')}→{a.get('after')}" for a in changed[:8])
                details = f"อนุมัติและปรับยอด {base_txt} · ปรับ {len(changed)} รายการ" + (f": {lst}" if lst else "")
            elif ev == "cancel":
                action = "STOCKTAKE_CANCEL"
                details = f"ยกเลิกรอบนับ {base_txt} (ไม่ปรับสต็อก)"
            if action and (d.get("source") == "line" or ((d.get("history") or [{}])[-1] or {}).get("source") == "line"):
                details += " · ผ่าน LINE"
        elif rt == db.COST_PERM_EVENT:
            action = "PERMISSION_CHANGE"
            d = data or {}
            tgt = users.get(int(d.get("target_user_id") or 0)) if str(d.get("target_user_id") or "").isdigit() else None
            target = (tgt["username"] if tgt else f"user#{d.get('target_user_id')}")
            sku = None
            details = "ดูต้นทุน/กำไร: " + ("ได้" if d.get("can_view_cost") else "ไม่ได้")
            if tgt:
                details = f"ผู้ใช้ {tgt['username']} ({tgt['full_name']}) · " + details
        elif rt == db.SUPPLIER_EVENT:
            d = data or {}
            ev = d.get("last_event") or "update"
            sid = str(d.get("supplier_id") or "-")
            target = sid
            sku = None
            action = "SUPPLIER_SAVE"
            verb = {"create": "เพิ่มซัพพลายเออร์", "deactivate": "ปิดใช้งานซัพพลายเออร์"}.get(ev, "แก้ไขซัพพลายเออร์")
            details = f"{verb} {sid} · {d.get('name') or ''}" + ("" if d.get("is_active", True) else " · ปิดใช้งาน")
        elif rt == db.PO_EVENT:
            d = data or {}
            ev = d.get("last_event") or ""
            pid_ = str(d.get("po_id") or "-")
            target = pid_
            sku = None
            items_ = d.get("items") or []
            base_txt = (f"{pid_} · คลัง {d.get('warehouse_code') or ''} · {len(items_)} รายการ"
                        + (f" · ETA {d.get('eta_date')}" if d.get("eta_date") else ""))
            if ev == "create":
                action = "PO_CREATE"
                details = f"สร้างใบสั่งซื้อ (ร่าง) {base_txt}"
            elif ev == "edit":
                action = "PO_CREATE"
                details = f"แก้ไขใบสั่งซื้อ (ร่าง) {base_txt}"
            elif ev == "order":
                action = "PO_ORDER"
                details = f"สั่งซื้อ {base_txt} · เพิ่มยอดกำลังเข้าแล้ว"
            elif ev == "receive":
                action = "PO_RECEIVE"
                hist = (d.get("history") or [{}])[-1] or {}
                lst = ", ".join(f"{x.get('sku')} x{x.get('qty')}" for x in (hist.get("lines") or [])[:10])
                details = (f"รับสินค้าเข้าคลังจาก {base_txt}" + (f": {lst}" if lst else "")
                           + f" · สถานะ {db.PO_STATUS_TH.get(d.get('status'), d.get('status'))}")
                if hist.get("source") == "line":
                    details += " · ผ่าน LINE"
            elif ev == "cancel":
                action = "PO_CANCEL"
                details = f"ยกเลิกใบสั่งซื้อ {base_txt} · ลดยอดกำลังเข้าที่เหลือแล้ว"
            else:
                action = "PO_CREATE"
                details = base_txt
        elif rt == db.COST_EVENT:
            d = data or {}
            action = "COST_UPDATE"
            sku = d.get("sku")
            target = str(d.get("sku") or "-")
            method = "ต้นทุนเฉลี่ยจากการรับ PO" if d.get("method") == "po_moving_avg" else "กำหนดเอง"
            details = f"อัปเดตต้นทุนสินค้า {d.get('sku') or ''} ({method}" + (
                f" · {d.get('source_ref')}" if d.get("source_ref") else "") + ") · ตัวเลขต้นทุนถูกซ่อน"
        elif rt == db.CUSTOMER_EVENT:
            d = data or {}
            ev = d.get("last_event") or "update"
            cid = str(d.get("customer_id") or "-")
            target = cid
            sku = None
            action = "CUSTOMER_SAVE"
            verb = {"create": "เพิ่มลูกค้าโครงการ", "deactivate": "ปิดใช้งานลูกค้าโครงการ"}.get(ev, "แก้ไขลูกค้าโครงการ")
            details = (f"{verb} {cid} · {d.get('company_name') or ''}"
                       + (f" · โครงการ {d.get('project_name')}" if d.get("project_name") else "")
                       + f" · วงเงินเครดิต {float(d.get('credit_limit') or 0):,.2f} บาท")
        elif rt == db.AR_INVOICE_EVENT:
            d = data or {}
            ev = d.get("last_event") or ""
            if ev != "payment":  # the payment itself is logged as ar_payment_event
                iid_ = str(d.get("invoice_id") or "-")
                target = iid_
                sku = None
                base_txt = (f"{iid_} · ลูกค้า {d.get('customer_id')}"
                            + (f" · เอกสาร {d.get('ref_no')}" if d.get("ref_no") else "")
                            + (f" · {d.get('installment_label')}" if d.get("installment_label") else "")
                            + f" · ยอด {float(d.get('amount') or 0):,.2f} บาท · ครบกำหนด {d.get('due_date') or '-'}")
                if ev == "cancel":
                    action = "AR_INVOICE_CANCEL"
                    details = f"ยกเลิกบิลลูกหนี้ {base_txt}"
                else:
                    action = "AR_INVOICE_CREATE"
                    details = f"สร้างบิลลูกหนี้ {base_txt}"
        elif rt == db.AR_PAYMENT_EVENT:
            d = data or {}
            action = "AR_PAYMENT"
            target = str(d.get("invoice_id") or "-")
            sku = None
            details = (f"รับชำระ {d.get('payment_id')} ของบิล {d.get('invoice_id')} · "
                       f"{float(d.get('amount') or 0):,.2f} บาท · {db.AR_METHOD_TH.get(d.get('method'), d.get('method'))}"
                       + (f" · อ้างอิง {d.get('bank_ref')}" if d.get("bank_ref") else "")
                       + (f" · จากสลิป {d.get('ocr_scan_id')}" if d.get("ocr_scan_id") else ""))
        elif rt == db.IMPORT_EVENT:
            d = data or {}
            action = "BULK_IMPORT"
            target = str(d.get("filename") or "-")
            sku = None
            details = (f"นำเข้าสินค้าจากไฟล์ {d.get('filename') or '-'} · สร้างใหม่ {d.get('created', 0)} · "
                       f"อัปเดต {d.get('updated', 0)} · ไม่เปลี่ยน {d.get('unchanged', 0)} · "
                       f"ข้ามข้อผิดพลาด {d.get('errors', 0)} · อัปเดตต้นทุน {d.get('cost_updates', 0)} รายการ")
        elif rt == db.BACKUP_EVENT:
            d = data or {}
            action = "BACKUP_EXPORT"
            target = "backup"
            sku = None
            details = f"ดาวน์โหลดไฟล์สำรองข้อมูลทั้งหมด (.zip) · {d.get('files', '-')} ไฟล์ · ไม่รวมรหัสผ่าน/โทเคน/คีย์ลับ"
        elif rt == quotes.QUOTE_EVENT:
            d = data or {}
            ev = d.get("last_event") or "update"
            qn = str(d.get("quote_no") or "-")
            target = qn
            sku = None
            t = d.get("totals") or {}
            cust = (d.get("customer") or {}).get("company_name") or "-"
            base_q = f"{qn} · ลูกค้า {cust} · ยอดสุทธิ {float(t.get('grand_total') or 0):,.2f} บาท"
            if ev in ("create", "duplicate"):
                action = "QUOTE_CREATE"
                details = ("ทำสำเนาใบเสนอราคา " if ev == "duplicate" else "สร้างใบเสนอราคา ") + base_q
            elif ev == "status":
                action = "QUOTE_STATUS"
                details = (f"เปลี่ยนสถานะใบเสนอราคา {base_q} · "
                           f"{quotes.QUOTE_STATUS_TH.get(d.get('status_from'), d.get('status_from') or '-')} → "
                           f"{quotes.QUOTE_STATUS_TH.get(d.get('status'), d.get('status') or '-')}")
            elif ev == "delete":
                action = "QUOTE_DELETE"
                details = f"ลบใบเสนอราคา {base_q}"
            elif ev.startswith("share_"):
                action = "QUOTE_SHARE"
                verb = {"share_create": "สร้างลิงก์ลูกค้า", "share_rotate": "เปลี่ยนลิงก์ลูกค้า",
                        "share_revoke": "ยกเลิกลิงก์ลูกค้า"}.get(ev, "ลิงก์ลูกค้า")
                details = f"{verb}ของใบเสนอราคา {base_q}"
            else:
                action = "QUOTE_UPDATE"
                details = f"แก้ไขใบเสนอราคา {base_q}"
        elif rt == quotes.QUOTE_PROFILE_EVENT:
            d = data or {}
            action = "QUOTE_PROFILE"
            target = "quote_profile"
            sku = None
            details = f"บันทึกข้อมูลบริษัทผู้ขายบนใบเสนอราคา · {d.get('company_name') or '(ยังไม่ระบุชื่อ)'}"
        elif rt == db.LOW_STOCK_ALERT_EVENT:
            action = "LOW_STOCK_ALERT"
            d = data or {}
            details = (f"ส่งแจ้งเตือน LINE: พร้อมขายรวม {d.get('total_available', '-')} "
                       f"≤ จุดแจ้งเตือน {d.get('min_stock_level', '-')}")
            actor_username, actor_name = "ระบบ", "ระบบ"
        if not action:
            continue
        details = _SECRET_RE.sub("[ซ่อน]", details) if _SECRET_RE.search(details) else details
        lid = int(l["id"])
        out.append({
            "source": "chatbot_logs", "id": f"l{lid}", "_sort": (l["created_at"], 1, lid),
            "created_at": _bkk_iso(l["created_at"]), "created_at_display": _bkk_display(l["created_at"]),
            "actor_username": actor_username, "actor_name": actor_name,
            "sku": sku, "product_name": l["product_name"] if sku else None, "ref_no": None,
            "action": action, "group": "AUDIT", "target": target, "details": details,
        })

    out.sort(key=lambda e: e["_sort"], reverse=True)
    for e in out:
        e.pop("_sort", None)
        e["action_label"] = AUDIT_ACTION_LABELS.get(e["action"], e["action"])
    return out


async def _audit_line_edit(before: dict[str, Any], after: dict[str, Any] | None, user: dict[str, Any],
                           line_user_id: str | None) -> None:
    changes = db.product_audit_diff(before, after or before)
    await db.write_audit(db.AUDIT_PRODUCT_EVENT, int(user["id"]),
                         {"sku": (after or before).get("sku"), "old_sku": before.get("sku"),
                          "changes": changes, "source": "line"},
                         int(before["id"]), line_user_id)


async def _with_low_stock(resp: JSONResponse, result: dict[str, Any], sku: str, push: bool = True,
                          include: bool = True) -> JSONResponse:
    """Attach lowStockAlerts to a successful web stock response (never fails the request)."""
    if not result.get("success"):
        return resp
    alerts = await low_stock_after_change(None, result.get("sku") or sku, push=push)
    if not include:
        return resp
    try:
        body = json.loads(resp.body)
        body["lowStockAlerts"] = [_alert_public(a) for a in alerts]
        return JSONResponse(body, status_code=resp.status_code, headers={"Cache-Control": "no-store"})
    except Exception:
        log.exception("attach low stock alerts failed")
        return resp


# ------------------------------------------------------------------ UO-17: scanner helpers
LIFF_SCAN_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(self)",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://static.line-scdn.net https://unpkg.com; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' https: data: blob:; media-src 'self' blob: mediastream:; "
        "connect-src 'self' https://api.line.me https://*.line.me https://*.line-scdn.net https://unpkg.com; "
        "worker-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
}


def _scan_ref(prefix: str) -> str:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone(timedelta(hours=7)))
    return f"SCAN-{prefix}-" + now.strftime("%y%m%d-%H%M%S") + "-" + new_idempotency_key()[:4].upper()


async def _scan_attach_product(resp: JSONResponse, sku: str, user: dict[str, Any] | None = None) -> JSONResponse:
    """Add fresh per-warehouse balances to a successful scan mutation response (never fails the request)."""
    try:
        body = json.loads(resp.body)
        product = await db.get_product_by_sku(sku)
        if product:
            stock = await db.get_stock_by_warehouse(int(product["id"]))
            wh_ids, _ = await _sales_warehouse_scope(user) if user else (None, None)
            if wh_ids is not None:
                stock = [r for r in stock if int(r["warehouse_id"]) in wh_ids]
                total_available = sum(int(r["available_qty"]) for r in stock)
            else:
                totals = await db.product_stock_totals(int(product["id"])) or {}
                total_available = int(totals.get("total_available") or 0)
            min_level = int(product.get("min_stock_level") or 0)
            body["stock"] = {
                "total_on_hand": sum(int(r["on_hand_qty"]) for r in stock),
                "total_reserved": sum(int(r["reserved_qty"]) for r in stock),
                "total_available": total_available,
                "min_stock_level": min_level,
                "low_stock": bool(min_level > 0 and total_available <= min_level),
                "warehouses": [{"code": r["code"], "name": r["name"], "on_hand_qty": int(r["on_hand_qty"]),
                                "reserved_qty": int(r["reserved_qty"]), "available_qty": int(r["available_qty"])}
                               for r in stock],
            }
        return JSONResponse(body, status_code=resp.status_code, headers={"Cache-Control": "no-store"})
    except Exception:
        log.exception("attach scan stock failed")
        return resp


class ScanReceiveRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    warehouse_code: str = Field(min_length=1, max_length=32)
    qty: Any = None
    ref_no: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=2000)
    idempotency_key: str | None = Field(default=None, max_length=128)


class ScanTransferRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    from_warehouse_code: str = Field(min_length=1, max_length=32)
    to_warehouse_code: str = Field(min_length=1, max_length=32)
    qty: Any = None
    ref_no: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=2000)
    idempotency_key: str | None = Field(default=None, max_length=128)


LIFF_ATTENDANCE_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(self), geolocation=(self)",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://static.line-scdn.net; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' https: data: blob:; "
        "frame-src https://maps.google.com https://www.google.com; "
        "connect-src 'self' https://api.line.me https://*.line.me https://*.line-scdn.net; "
        "base-uri 'self'; frame-ancestors 'self' https://liff.line.me https://*.line.me"
    ),
}


class AttendanceCheckinRequest(BaseModel):
    token: str = Field(min_length=10, max_length=512)
    checkin_type: str = Field(min_length=1, max_length=32)
    lat: float
    lng: float
    accuracy_m: float
    photos: list[str] = Field(min_length=1, max_length=3)
    client_ts: str | None = Field(default=None, max_length=64)
    customer_name: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=300)


class AttendanceVoidRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=300)


def _attendance_page_url(s: Settings | None = None) -> str | None:
    """LIFF URL for attendance check-in. Uses additional path /attendance under /liff/login."""
    cfg = s or _LINE_CLIENT.get("settings")
    if cfg is None:
        try:
            cfg = get_settings()
        except Exception:
            return None
    if getattr(cfg, "liff_id", ""):
        return f"https://liff.line.me/{cfg.liff_id}/attendance"
    base = _web_base(cfg)
    return f"{base}/liff/attendance" if base else None


async def handle_location(event: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    """Reject LINE location share for attendance because pins can be freely chosen."""
    if not line_user_id:
        return []
    user = await db.get_user_by_line_id(line_user_id)
    if user is None:
        return [flex.login_prompt_card(s.liff_url, "กรุณาเข้าสู่ระบบก่อนใช้งาน")]
    await _log("[location_share]", user, line_user_id, None, "att_location_rejected")
    return [flex.attendance_location_rejected_card(_attendance_page_url(s))]


async def attendance_menu_line_messages(
    cmd: Any, text: str, user: dict[str, Any], line_user_id: str | None, s: Settings
) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "attendance.checkin"):
        await _log(text, user, line_user_id, None, "att_forbidden")
        return [flex.text_message("⛔ " + permissions.DENIED_MSG)]
    today_iso = attendance.now_bkk().date().isoformat()
    today_recs = await attendance.list_checkins(
        user_id=int(user["id"]), date_from=today_iso, date_to=today_iso, include_voided=False, limit=20
    )
    await _log(text, user, line_user_id, None, "att_menu_view")
    return [flex.attendance_menu_card(user, _attendance_page_url(s), today_recs, default_type=str(cmd.query or ""))]


async def attendance_history_line_messages(
    text: str, user: dict[str, Any], line_user_id: str | None, s: Settings
) -> list[dict[str, Any]]:
    recs = await attendance.list_checkins(user_id=int(user["id"]), include_voided=False, limit=50)
    daily = attendance.build_daily_summary(recs)
    await _log(text, user, line_user_id, None, "att_history_view")
    return [flex.attendance_history_card(user, recs, daily, _attendance_page_url(s))]


async def attendance_report_line_messages(
    cmd: Any, text: str, user: dict[str, Any], line_user_id: str | None, s: Settings
) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "attendance.view_all"):
        await _log(text, user, line_user_id, None, "att_report_forbidden")
        return [flex.text_message("⛔ รายงานลงเวลาพนักงานทั้งหมดสำหรับผู้ดูแลระบบเท่านั้น (พิมพ์  ประวัติลงเวลา  เพื่อดูของตัวเอง)")]
    q = str(cmd.query or "").strip()
    tokens = q.split() if q else []
    now = attendance.now_bkk()
    today_iso = now.date().isoformat()
    month_start = now.date().replace(day=1).isoformat()

    is_month = False
    target_username: str | None = None
    for tok in tokens:
        low_tok = tok.lower()
        if low_tok in ("เดือนนี้", "month", "monthly"):
            is_month = True
        elif low_tok in ("วันนี้", "today"):
            is_month = False
        elif target_username is None:
            target_username = tok

    date_from = month_start if is_month else today_iso
    date_to = today_iso
    period_label = "เดือนนี้" if is_month else f"วันนี้ ({today_iso})"
    title = f"รายงานลงเวลา · {period_label}" + (f" · {target_username}" if target_username else "")

    recs = await attendance.list_checkins(
        date_from=date_from,
        date_to=date_to,
        username=target_username,
        include_voided=False,
        limit=500,
    )
    daily = attendance.build_daily_summary(recs)
    await _log(text, user, line_user_id, None, "att_report_view")
    return [flex.attendance_report_card(title, daily, recs, _web_url(s, "/admin/attendance"))]


def _scan_page_url() -> str | None:
    """LIFF URL of the scanner page. The LIFF endpoint URL is <base>/liff/login, so the additional
    path '/scan' resolves to /liff/login/scan (also served). Falls back to the public base URL."""
    s = _LINE_CLIENT.get("settings")
    if s is None:
        try:
            s = get_settings()
        except Exception:
            return None
    if getattr(s, "liff_id", ""):
        return f"https://liff.line.me/{s.liff_id}/scan"
    return _web_url(s, "/liff/scan")




# ------------------------------------------------------------------ UO-18: B2B reservations, export, daily summary, spec share
RESERVE_TTL_SECONDS = 600
RESERVE_ACTS = ("rvb", "rlb", "rvo", "rvc", "rlr", "spc")
RESERVE_INVALID_MSG = "ปุ่มนี้ไม่ถูกต้อง กรุณาทำรายการใหม่อีกครั้ง"
RESERVE_EXPIRED_MSG = "ปุ่มยืนยันหมดอายุแล้ว (เกิน 10 นาที) กรุณาทำรายการใหม่อีกครั้ง"
RESERVE_VIEWER_MSG = db.RESERVE_FORBIDDEN_MSG
BKK = None


def _bkk_tz():
    from datetime import timedelta, timezone
    return timezone(timedelta(hours=7))


def _rsv_sig(secret: str, *parts: Any) -> str:
    msg = "uo18-reserve:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def reserve_postback(secret: str, act: str, user_id: int, product_id: int = 0, log_id: int = 0,
                     reservation_id: int = 0, now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + RESERVE_TTL_SECONDS
    fields: dict[str, Any] = {"act": act, "u": int(user_id), "e": exp}
    if act in ("rvb", "rlb", "spc"):
        fields["p"] = int(product_id)
    if act in ("rvo", "rvc"):
        fields["l"] = int(log_id)
    if act == "rlr":
        fields["r"] = int(reservation_id)
    fields["s"] = _rsv_sig(secret, act, user_id, exp, fields.get("p", 0), fields.get("l", 0), fields.get("r", 0))
    return urlencode(fields)


async def _can_reserve_any(user: dict[str, Any]) -> bool:
    try:
        return (await db.reserve_permission_error(int(user["id"]))) is None
    except Exception:
        log.exception("reserve permission check failed")
        return False


async def create_reserve_confirm(user_id: int, line_user_id: str, product_id: int, payload: dict[str, Any]) -> int:
    row = await db.fetch_one(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, matched_product_id, response_type) "
        "VALUES (%s, %s, %s, %s, 'rsv_confirm') RETURNING id",
        (user_id, line_user_id, json.dumps(payload, ensure_ascii=False), product_id))
    return int(row["id"])


async def get_reserve_confirm(log_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT id, user_id, raw_query, response_type, matched_product_id, "
        "created_at >= NOW() - make_interval(mins => 10) AS fresh FROM chatbot_logs "
        "WHERE id = %s AND response_type IN ('rsv_confirm', 'rsv_done', 'rsv_cancelled')", (int(log_id),))
    if not row:
        return None
    try:
        row["data"] = json.loads(row["raw_query"] or "{}")
    except Exception:
        row["data"] = {}
    row["user_id"] = int(row["user_id"]) if row["user_id"] is not None else None
    return row


async def _reserve_confirm_card(kind: str, product: dict[str, Any], wh: dict[str, Any], qty: int, ref_no: str,
                                project: str | None, user: dict[str, Any], line_user_id: str, s: Settings,
                                reservation_id: int | None = None) -> list[dict[str, Any]]:
    denied = await db.reserve_permission_error(int(user["id"]), wh["code"])
    if denied:
        return [flex.text_message(denied)]
    stock = await db.get_stock_by_warehouse(int(product["id"]))
    row = next((r for r in stock if r["code"] == wh["code"]), None)
    on_hand = int(row["on_hand_qty"]) if row else 0
    reserved = int(row["reserved_qty"]) if row else 0
    unit = product.get("unit") or "ชิ้น"
    if kind == "reserve" and on_hand - reserved < qty:
        return [flex.text_message(
            f"❌ จองไม่ได้: สต็อกที่ขายได้จริงใน{wh['name']} ({wh['code']}) ไม่พอ ต้องการจอง {qty} {unit} "
            f"แต่ขายได้จริง {on_hand - reserved} {unit} (คงเหลือจริง {on_hand}, ติดจอง {reserved})")]
    if kind == "release":
        if reservation_id:
            items = await db.list_active_reservations()
            it = next((x for x in items if int(x["id"]) == int(reservation_id)), None)
            if not it:
                return [flex.text_message(f"รายการจอง #{reservation_id} ถูกปลดจอง/ปิดไปแล้ว")]
            if qty > int(it["qty"]):
                return [flex.text_message(f"❌ ปลดจองไม่ได้: รายการจอง #{reservation_id} คงเหลือจองอยู่ {int(it['qty'])} {unit}")]
        elif reserved < qty:
            return [flex.text_message(
                f"❌ ปลดจองไม่ได้: {product['sku']} ใน{wh['name']} ({wh['code']}) ติดจองอยู่ {reserved} {unit} "
                f"แต่ระบุปลด {qty} {unit}")]
    payload = {"kind": kind, "sku": product["sku"], "wh": wh["code"], "qty": int(qty), "ref_no": ref_no,
               "project": project, "reservation_id": reservation_id, "key": "lr-" + new_idempotency_key()}
    log_id = await create_reserve_confirm(int(user["id"]), line_user_id, int(product["id"]), payload)
    secret = s.action_signing_secret
    return [flex.reservation_confirm_card(
        kind, product, wh, qty, ref_no, project, on_hand, reserved,
        reserve_postback(secret, "rvo", user["id"], log_id=log_id),
        reserve_postback(secret, "rvc", user["id"], log_id=log_id), reservation_id)]


async def reservation_command_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                       s: Settings) -> list[dict[str, Any]]:
    kind = cmd.kind
    if not await _can_reserve_any(user):
        await _log(raw, user, line_user_id, None, "reserve_forbidden")
        return [flex.text_message(RESERVE_VIEWER_MSG)]
    if not line_user_id:
        return [flex.text_message("ใช้คำสั่งนี้ได้เฉพาะในแชทส่วนตัวกับบอทครับ")]
    if cmd.error:
        await _log(raw, user, line_user_id, None, "reserve_bad_format")
        return [flex.text_message("⚠️ " + cmd.error)]
    product = await db.find_product_exact(cmd.sku) or await db.get_product_by_sku(cmd.sku)
    if not product:
        return [flex.text_message(f'ไม่พบรหัสสินค้า "{cmd.sku}"')]
    wh = await db.resolve_warehouse_any(cmd.warehouse_code)
    if not wh:
        return [flex.text_message(f"ไม่พบคลัง {cmd.warehouse_code} หรือคลังถูกปิดใช้งาน")]
    ref_no, err = validate_ref_no(cmd.ref_no)
    if err or not ref_no:
        return [flex.text_message("⚠️ " + (err or "กรุณาระบุเลขที่เอกสาร"))]
    await _log(raw, user, line_user_id, int(product["id"]), f"{kind}_confirm_prompt")
    return await _reserve_confirm_card(kind, product, wh, int(cmd.qty), ref_no, cmd.note, user, line_user_id, s)


async def reservations_list_messages(cmd: Any, raw: str, user: dict[str, Any],
                                     line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "stock.reservations"):
        await _log(raw, user, line_user_id, None, "reservations_forbidden")
        return [flex.text_message("บัญชีผู้ดูข้อมูลไม่มีสิทธิ์ดูรายการจองสต็อก")]
    sku = (cmd.query or "").strip().split()[0] if (cmd.query or "").strip() else None
    items = await db.list_active_reservations(sku=sku, limit=200)
    codes = await db.reservable_warehouse_codes(int(user["id"]), user["role"])
    if codes is not None:
        items = [i for i in items if i["warehouse_code"] in codes]
    can = await _can_reserve_any(user)
    buttons: dict[int, str] = {}
    if can and line_user_id:
        for it in items[:10]:
            if codes is None or it["warehouse_code"] in codes:
                buttons[int(it["id"])] = reserve_postback(s.action_signing_secret, "rlr", user["id"],
                                                          reservation_id=int(it["id"]))
    await _log(raw, user, line_user_id, None, "reservations_view")
    return [flex.reservations_list_card(items, f" · {sku}" if sku else "", buttons)]


async def handle_reserve_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                  line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    secret = s.action_signing_secret
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    sig = (params.get("s") or [""])[0]
    if uid is None or exp is None:
        return [flex.text_message(RESERVE_INVALID_MSG)]
    pid = _menu_int(params, "p") or 0
    lid = _menu_int(params, "l") or 0
    rid = _menu_int(params, "r") or 0
    if not hmac.compare_digest(sig, _rsv_sig(secret, act, uid, exp, pid if act in ("rvb", "rlb", "spc") else 0,
                                             lid if act in ("rvo", "rvc") else 0, rid if act == "rlr" else 0)):
        return [flex.text_message(RESERVE_INVALID_MSG)]
    if uid != user["id"]:
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message(RESERVE_EXPIRED_MSG)]

    if act == "spc":
        product = await db.get_product_by_id_active(pid) if pid else None
        if not product:
            return [flex.text_message("ไม่พบสินค้านี้ หรือสินค้าถูกปิดใช้งาน")]
        return await spec_messages(product["sku"], "[postback] spec", user, line_user_id)

    if act in ("rvb", "rlb"):
        if not await _can_reserve_any(user):
            return [flex.text_message(RESERVE_VIEWER_MSG)]
        product = await db.get_product_by_id_active(pid) if pid else None
        if not product:
            return [flex.text_message("ไม่พบสินค้านี้ หรือสินค้าถูกปิดใช้งาน")]
        sku = product["sku"]
        stock = await db.get_stock_by_warehouse(pid)
        codes = await db.reservable_warehouse_codes(int(user["id"]), user["role"])
        lines = [f"• {r['name']} ({r['code']}): คงเหลือจริง {_fmt_menu_qty(r['on_hand_qty'])} · "
                 f"ติดจอง {_fmt_menu_qty(r['reserved_qty'])} · ขายได้จริง {_fmt_menu_qty(r['available_qty'])}"
                 for r in stock if codes is None or r["code"] in codes]
        if act == "rvb":
            head = (f"📌 จองสต็อก {sku}\nพิมพ์:  จอง {sku} <จำนวน> <คลัง> <PO/QT> [ชื่อโครงการ]\n"
                    f"เช่น  จอง {sku} 5 คลัง1 PO-001 โครงการบ้านคุณเอ")
        else:
            head = (f"🔓 ปลดจองสต็อก {sku}\nพิมพ์:  ปลดจอง {sku} <จำนวน> <คลัง> <PO/QT>\n"
                    f"เช่น  ปลดจอง {sku} 5 คลัง1 PO-001\nหรือพิมพ์  ดูจอง {sku}  แล้วกดปุ่ม 🔓 ปลดจอง ของรายการที่ต้องการ")
        return [flex.text_message(head + ("\n\n" + "\n".join(lines) if lines else "")
                                  + "\n\nระบบจะแสดงการ์ดให้กดยืนยันก่อนบันทึก")]

    if act == "rlr":
        if not line_user_id:
            return [flex.text_message(RESERVE_INVALID_MSG)]
        if not await _can_reserve_any(user):
            return [flex.text_message(RESERVE_VIEWER_MSG)]
        items = await db.list_active_reservations()
        it = next((x for x in items if int(x["id"]) == rid), None)
        if not it:
            return [flex.text_message(f"รายการจอง #{rid} ถูกปลดจอง/ปิดไปแล้ว")]
        codes = await db.reservable_warehouse_codes(int(user["id"]), user["role"])
        if codes is not None and it["warehouse_code"] not in codes:
            return [flex.text_message(f"คุณไม่ได้รับมอบหมายให้ดูแล{it['warehouse_name']} ({it['warehouse_code']}) จึงจอง/ปลดจองสต็อกในคลังนี้ไม่ได้")]
        product = await db.get_product_by_id_active(int(it["product_id"])) or {
            "id": it["product_id"], "sku": it["sku"], "name": it["product_name"], "unit": it["unit"]}
        wh = {"code": it["warehouse_code"], "name": it["warehouse_name"]}
        proj = " / ".join(x for x in (it.get("project_name"), it.get("customer_name")) if x) or None
        return await _reserve_confirm_card("release", product, wh, int(it["qty"]), it.get("ref_no") or f"RSV-{rid}",
                                           proj, user, line_user_id, s, reservation_id=rid)

    row = await get_reserve_confirm(lid)
    if not row or row["user_id"] != user["id"]:
        return [flex.text_message("รายการยืนยันนี้ไม่ใช่ของคุณ" if row else RESERVE_INVALID_MSG)]
    data = row["data"]
    kind = data.get("kind") or "reserve"
    if act == "rvc":
        if row["response_type"] == "rsv_confirm":
            await db.execute("UPDATE chatbot_logs SET response_type = 'rsv_cancelled' WHERE id = %s "
                             "AND response_type = 'rsv_confirm'", (lid,))
        return [flex.text_message("❌ ยกเลิกแล้ว ไม่มีการเปลี่ยนแปลงการจองสต็อก")]
    if not row["fresh"]:
        return [flex.text_message(RESERVE_EXPIRED_MSG)]
    if row["response_type"] == "rsv_cancelled":
        return [flex.text_message("รายการนี้ถูกยกเลิกแล้ว")]
    # live permission re-check at confirmation time
    denied = await db.reserve_permission_error(int(user["id"]), data.get("wh"))
    if denied:
        await _log(f"[postback] {kind} confirm denied", user, line_user_id, None, "reserve_forbidden")
        return [flex.text_message(denied)]
    if kind == "reserve":
        result = await db.reserve_stock(int(user["id"]), data.get("sku", ""), data.get("wh", ""),
                                        data.get("qty"), data.get("ref_no", ""), data.get("project"), None, None,
                                        data.get("key"), source="line")
    else:
        result = await db.release_stock(int(user["id"]), data.get("sku"), data.get("wh"), data.get("qty"),
                                        data.get("ref_no"), data.get("reservation_id"), None, data.get("key"),
                                        source="line")
    if result.get("success"):
        await db.execute("UPDATE chatbot_logs SET response_type = 'rsv_done' WHERE id = %s "
                         "AND response_type = 'rsv_confirm'", (lid,))
    await _log(f"[postback] {kind} confirm {data.get('sku')} {data.get('wh')}", user, line_user_id,
               result.get("product_id"), f"{kind}_success" if result.get("success") else f"{kind}_failed")
    msgs = [flex.reservation_result_card(kind, result)]
    if result.get("success") and kind == "release":
        pass
    if result.get("success"):
        msgs = _append_low_stock(msgs, await low_stock_after_change(
            result.get("product_id"), None, push=not result.get("already_done")))
    return msgs


# ---------------------------- spec / quote share
async def _spec_product(sku: str) -> dict[str, Any] | None:
    return await db.fetch_one(
        "SELECT p.id, p.sku, p.barcode, p.name, p.brand, p.unit, p.sale_price, p.min_stock_level, "
        "c.name AS category_name, COALESCE(img.thumbnail_url, img.image_url) AS thumbnail_url, "
        "img.image_url AS image_url FROM products p LEFT JOIN categories c ON c.id = p.category_id "
        "LEFT JOIN LATERAL (SELECT pi.image_url, pi.thumbnail_url FROM product_images pi WHERE pi.product_id = p.id "
        "ORDER BY pi.is_primary DESC, pi.sort_order ASC, pi.id ASC LIMIT 1) img ON TRUE "
        "WHERE p.is_active AND upper(p.sku) = upper(%s) LIMIT 1", ((sku or "").strip(),))


async def spec_messages(sku: str, raw: str, user: dict[str, Any], line_user_id: str | None) -> list[dict[str, Any]]:
    product = await _spec_product(sku)
    if not product:
        product2 = await db.find_product_for_scan(sku)
        product = await _spec_product(product2[0]["sku"]) if product2[0] else None
    if not product:
        await _log(raw, user, line_user_id, None, "spec_not_found")
        return [flex.text_message(f'ไม่พบรหัสสินค้า "{sku}"')]
    wh_ids, _ = await _sales_warehouse_scope(user)
    totals = await db.product_stock_totals(
        int(product["id"]), warehouse_ids=(sorted(wh_ids) if wh_ids is not None else None)
    ) or {}
    avail = int(totals.get("total_available") or 0)
    await _log(raw, user, line_user_id, int(product["id"]), "spec_share")
    return [flex.spec_share_card(product, avail), flex.text_message(flex.spec_quote_text(product, avail))]


# ---------------------------- daily summary
def _bkk_day_bounds(date_str: str | None) -> tuple[Any, Any, str]:
    from datetime import date, datetime, timedelta

    tz = _bkk_tz()
    if date_str and date_str.strip():
        try:
            d = date.fromisoformat(date_str.strip())
        except ValueError:
            raise _admin_error(400, "รูปแบบวันที่ไม่ถูกต้อง (ใช้ YYYY-MM-DD)")
    else:
        d = datetime.now(tz).date()
    start = datetime(d.year, d.month, d.day, tzinfo=tz)
    return start, start + timedelta(days=1), d.isoformat()


async def build_daily_summary(date_str: str | None = None,
                              warehouse_ids: list[int] | None = None) -> dict[str, Any]:
    from datetime import date

    start, end, iso = _bkk_day_bounds(date_str)
    raw = await db.daily_summary_data(start, end, warehouse_ids=warehouse_ids)
    t = raw["totals"]
    movements = {k: {"count": 0, "qty": 0} for k in ("IN", "OUT", "ADJUST", "TRANSFER", "RESERVE", "RELEASE")}
    for m in raw["moves"]:
        movements[m["movement_type"]] = {"count": int(m["n"]), "qty": int(m["qty"])}
    low = raw["low"]
    d = date.fromisoformat(iso)
    return {
        "date": iso, "date_display": d.strftime("%d/%m/%Y"), "timezone": "Asia/Bangkok (UTC+7)",
        "total_skus": int(t.get("total_skus") or 0),
        "total_on_hand": int(t.get("on_hand") or 0), "total_reserved": int(t.get("reserved") or 0),
        "total_available": int(t.get("available") or 0),
        "low_stock": {"count": len(low), "items": [
            {"sku": x["sku"], "name": x["name"], "unit": x.get("unit"),
             "min_stock_level": int(x["min_stock_level"]), "total_available": int(x["total_available"])}
            for x in low[:10]]},
        "movements": movements,
        "movements_total_count": sum(v["count"] for v in movements.values()),
        "active_reservations": int(raw["active_reservations"].get("n") or 0),
        "active_reserved_qty": int(raw["active_reservations"].get("qty") or 0),
        "top_moved": [{"sku": x["sku"], "name": x["name"], "unit": x.get("unit"), "count": int(x["n"]),
                       "qty": int(x["qty"])} for x in raw["top"]],
    }


async def summary_messages(raw: str, user: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "stock.summary"):
        await _log(raw, user, line_user_id, None, "summary_forbidden")
        return [flex.text_message("บัญชีผู้ดูข้อมูลไม่มีสิทธิ์ดูสรุปสต็อกประจำวัน")]
    wh_ids, _ = await _sales_warehouse_scope(user)
    if wh_ids is not None and not wh_ids:
        return [flex.text_message(SALES_NO_WAREHOUSE_MSG)]
    data = await build_daily_summary(None, warehouse_ids=(sorted(wh_ids) if wh_ids is not None else None))
    url = _web_url(s, "/admin/stock")
    await _log(raw, user, line_user_id, None, "summary_view")
    return [flex.daily_summary_card(data, url if permissions.can(user, "stock.web") else None)]


# ---------------------------- export helpers
def _bkk_stamp(dt: Any) -> str:
    from datetime import timezone

    if dt is None or not hasattr(dt, "astimezone"):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_bkk_tz()).strftime("%d/%m/%Y %H:%M:%S")


def _export_response(fmt: str | None, basename: str, sheet: str, headers: list[str], rows: list[list[Any]]) -> Any:
    from datetime import datetime
    from fastapi.responses import Response

    f = (fmt or "csv").strip().lower()
    if f not in ("csv", "xlsx"):
        raise _admin_error(400, "รูปแบบไฟล์ไม่ถูกต้อง (ใช้ csv หรือ xlsx)")
    stamp = datetime.now(_bkk_tz()).strftime("%Y%m%d-%H%M")
    if f == "csv":
        content, media = exports.to_csv(headers, rows), "text/csv; charset=utf-8"
    else:
        content = exports.to_xlsx(sheet, headers, rows)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    filename = f"{basename}-{stamp}.{f}"
    return Response(content=content, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


_MOVE_TH = {"IN": "รับเข้า", "OUT": "ตัดสต็อก", "ADJUST": "ปรับยอด", "TRANSFER": "โอนย้าย", "RESERVE": "จอง",
            "RELEASE": "ปลดจอง"}




class AdminReserveRequest(BaseModel):
    sku: str = Field(default="", max_length=128)
    warehouse_code: str = Field(default="", max_length=150)
    qty: Any = None
    ref_no: str | None = Field(default=None, max_length=128)
    project_name: str | None = Field(default=None, max_length=400)
    customer_name: str | None = Field(default=None, max_length=400)
    note: str | None = Field(default=None, max_length=1000)
    idempotency_key: str | None = Field(default=None, max_length=200)


class AdminReleaseRequest(BaseModel):
    sku: str | None = Field(default=None, max_length=128)
    warehouse_code: str | None = Field(default=None, max_length=150)
    qty: Any = None
    ref_no: str | None = Field(default=None, max_length=128)
    reservation_id: Any = None
    note: str | None = Field(default=None, max_length=1000)
    idempotency_key: str | None = Field(default=None, max_length=200)


# ------------------------------------------------------------------ UO-19: logistics helpers
LOGISTICS_PAGE_HEADERS = {
    **ADMIN_PAGE_HEADERS,
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' https: data: blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'self'"
    ),
}
PUBLIC_TRACK_HEADERS = {
    **LOGISTICS_PAGE_HEADERS,
    "X-Robots-Tag": "noindex, nofollow",
    "Referrer-Policy": "no-referrer",
}
PUBLIC_TRACK_NOT_FOUND = "ไม่พบลิงก์ติดตามพัสดุ หรือลิงก์หมดอายุแล้ว"
LOGISTICS_FORBIDDEN_MSG = "บัญชีของคุณไม่มีสิทธิ์จัดการแพ็ก/จัดส่ง (ติดต่อผู้ดูแลระบบเพื่อเปิดสิทธิ์)"
LOGI_TEXT_LIMITS = {"ref_no": 64, "project_name": 200, "customer_name": 200, "recipient_name": 200,
                    "recipient_phone": 50, "delivery_address": 500, "items_summary": 2000,
                    "carrier_or_driver": 200, "tracking_no": 100, "note": 1000}
LOGI_FIELD_TH = {"ref_no": "เลขที่เอกสาร", "project_name": "โครงการ", "customer_name": "ลูกค้า",
                 "recipient_name": "ผู้รับ", "recipient_phone": "เบอร์ผู้รับ", "delivery_address": "ที่อยู่จัดส่ง",
                 "items_summary": "รายการสินค้า", "carrier_or_driver": "ผู้ขนส่ง/คนขับ",
                 "tracking_no": "ทะเบียน/เลขพัสดุ", "note": "หมายเหตุ"}
LOGI_TTL_SECONDS = 600
LOGI_ACTS = ("lgn", "lgp", "lgd", "lgv")


def _shp_time_iso(v: Any) -> str | None:
    from datetime import datetime

    if v is None:
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            return v
    return _bkk_iso(v)


def _shp_time_display(v: Any) -> str:
    from datetime import datetime

    if v is None:
        return "-"
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            return v
    return _bkk_display(v)


def _track_url(s: Settings, state: dict[str, Any]) -> str | None:
    token = state.get("track_token")
    if not token:
        return None
    base = _web_base(s) or (s.public_base_url or "").rstrip("/")
    return f"{base}/track/{token}" if base else f"/track/{token}"


def _shipment_admin_item(state: dict[str, Any], s: Settings, detail: bool = False) -> dict[str, Any]:
    """Authenticated logistics view (includes internal fields + tracking link; never the token hash)."""
    status = state.get("status") or "pending_pack"
    out: dict[str, Any] = {"shipment_id": state.get("shipment_id"), "status": status,
                           "status_label": db.SHIPMENT_STATUS_TH.get(status, status),
                           "next_status": db.SHIPMENT_NEXT_STATUS.get(status)}
    if out["next_status"]:
        out["next_status_label"] = db.SHIPMENT_STATUS_TH.get(out["next_status"])
    for k in db.SHIPMENT_TEXT_FIELDS:
        out[k] = state.get(k)
    for k in ("bill_photos", "packing_photos", "pod_photos"):
        out[k] = [{"url": p.get("url"), "path": p.get("path"), "index": i, "box_no": p.get("box_no"),
                   "uploaded_at": _shp_time_iso(p.get("uploaded_at")),
                   "uploaded_at_display": _shp_time_display(p.get("uploaded_at")),
                   "uploaded_by": p.get("uploaded_by")} for i, p in enumerate(state.get(k) or [])]
    out["show_pod_public"] = bool(state.get("show_pod_public"))
    out["box_count"] = db.shipment_box_count(state)
    out["boxes_received"] = state.get("boxes_received")
    out["bill_amount"] = state.get("bill_amount")
    out["branch_code"] = branches.normalize_branch_code(state.get("branch_code"))
    out["branch_name"] = branches.branch_label(state.get("branch_code"))
    out["warehouse_code"] = state.get("warehouse_code")
    out["expected_date"] = state.get("expected_date")
    out["box_mismatch"] = db.shipment_box_mismatch(state)
    out["box_labels"] = [f"กล่อง {i}/{out['box_count']}" for i in range(1, out["box_count"] + 1)]
    out["track_token"] = state.get("track_token")
    out["trackUrl"] = _track_url(s, state)
    out["created_at"] = _shp_time_iso(state.get("created_at"))
    out["updated_at"] = _shp_time_iso(state.get("updated_at"))
    out["created_at_display"] = _shp_time_display(state.get("created_at"))
    out["updated_at_display"] = _shp_time_display(state.get("updated_at"))
    out["created_by"] = state.get("created_by")
    if detail:
        hist = []
        for h in state.get("history") or []:
            hist.append({"at": _shp_time_iso(h.get("at")), "at_display": _shp_time_display(h.get("at")),
                         "event": h.get("event"), "status": h.get("status"),
                         "status_label": db.SHIPMENT_STATUS_TH.get(h.get("status"), h.get("status")),
                         "from_status": h.get("from_status"), "kind": h.get("kind"), "note": h.get("note"),
                         "changed": h.get("changed") or [], "by": h.get("by"), "by_name": h.get("by_name"),
                         "source": h.get("source")})
        out["history"] = list(reversed(hist))
    return out


_PUBLIC_EVENT_TH = {"create": "สร้างรายการจัดส่ง", "photo_add": "แนบรูป", "photo_del": "ลบรูป",
                    "token_rotate": "เปลี่ยนลิงก์ติดตาม"}


def _shipment_public_item(state: dict[str, Any]) -> dict[str, Any]:
    """Customer view: ONLY shipment id, ref, status, carrier/tracking, sanitized timeline, public POD photos."""
    status = state.get("status") or "pending_pack"
    steps = ["pending_pack", "packing", "ready_to_ship", "in_transit", "delivered"]
    timeline = []
    for h in state.get("history") or []:
        ev = h.get("event")
        if ev == "update" or ev == "token_rotate":
            continue
        if ev in ("photo_add", "photo_del"):
            if h.get("kind") == "pod" and not state.get("show_pod_public"):
                continue
            label = ("แนบรูปแพ็กสินค้า" if h.get("kind") == "packing" else "แนบรูปหลักฐานการส่งของ") \
                if ev == "photo_add" else "ปรับปรุงรูปประกอบ"
        elif ev == "create":
            label = "รับรายการจัดส่งแล้ว"
        else:
            label = db.SHIPMENT_STATUS_TH.get(h.get("status"), str(h.get("status")))
        timeline.append({"at": _shp_time_iso(h.get("at")), "at_display": _shp_time_display(h.get("at")),
                         "status": h.get("status"), "label": label})
    timeline.reverse()
    show_pod = bool(state.get("show_pod_public"))
    return {
        "shipment_id": state.get("shipment_id"),
        "ref_no": state.get("ref_no"),
        "status": status,
        "status_label": db.SHIPMENT_STATUS_TH.get(status, status),
        "steps": [{"status": x, "label": db.SHIPMENT_STATUS_TH[x]} for x in steps],
        "step_index": steps.index(status) if status in steps else None,
        "issue": status == "issue",
        "carrier_or_driver": state.get("carrier_or_driver"),
        "tracking_no": state.get("tracking_no"),
        "timeline": timeline,
        "show_pod_public": show_pod,
        "pod_photos": [p.get("url") for p in (state.get("pod_photos") or []) if p.get("url")] if show_pod else [],
        "bill_photos": [p.get("url") for p in (state.get("bill_photos") or []) if p.get("url")],
        "packing_photos": [{"url": p.get("url"), "box_no": p.get("box_no")}
                           for p in (state.get("packing_photos") or []) if p.get("url")],
        "box_count": db.shipment_box_count(state),
        "boxes_received": state.get("boxes_received"),
        "box_mismatch": db.shipment_box_mismatch(state),
        "updated_at_display": _shp_time_display(state.get("updated_at")),
    }


async def _prepare_logistics_photo(s: Settings, item: dict[str, Any]) -> tuple[str, str | None]:
    """Decode/validate one logistics photo payload ({data_base64} or {image_url}); upload if bytes. Returns (url, path)."""
    if not isinstance(item, dict):
        raise _admin_error(400, "ข้อมูลรูปไม่ถูกต้อง")
    if item.get("data_base64"):
        if not s.storage_upload_enabled:
            raise _admin_error(503, "ยังไม่ได้ตั้งค่า Supabase Storage (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY) "
                                    "จึงอัปโหลดรูปไม่ได้ — ใช้วิธีวางลิงก์รูป https:// แทนได้")
        raw = str(item.get("data_base64") or "")
        if len(raw) > (s.max_upload_bytes * 4) // 3 + 1024:
            raise _admin_error(413, f"ไฟล์รูปใหญ่เกิน {s.max_upload_mb} MB")
        data = _decode_base64_image(raw)
        if not data:
            raise _admin_error(400, "ไม่พบข้อมูลรูป")
        if len(data) > s.max_upload_bytes:
            raise _admin_error(413, f"ไฟล์รูปใหญ่เกิน {s.max_upload_mb} MB")
        if storage.detect_image_type(data) is None:
            raise _admin_error(400, "ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
        return "", None  # uploaded after the shipment id exists
    if item.get("image_url"):
        return _validate_https_url(str(item["image_url"])), None
    raise _admin_error(400, "กรุณาเลือกรูปบิลจัดของหรือระบุลิงก์รูป")


async def _upload_prepared_bill(s: Settings, sid: str, item: dict[str, Any]) -> tuple[str, str | None]:
    if item.get("data_base64"):
        data = _decode_base64_image(str(item["data_base64"]))
        try:
            return await storage.upload_logistics_image(s, sid, "bill", data)
        except storage.StorageError as exc:
            raise _admin_error(502, exc.message) from exc
    return _validate_https_url(str(item.get("image_url") or "")), None


def _logistics_fields(data: dict[str, Any], creating: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, limit in LOGI_TEXT_LIMITS.items():
        if k in data and (creating or data.get(k) is not None or k in data and not creating):
            v = data.get(k)
            if v is None:
                if not creating:
                    out[k] = None
                continue
            v = " ".join(str(v).split()) if k not in ("delivery_address", "items_summary", "note") else str(v).strip()
            if len(v) > limit:
                raise _admin_error(400, f"{LOGI_FIELD_TH[k]}ยาวเกิน {limit} ตัวอักษร")
            out[k] = v or None
    if "status" in data and data.get("status") is not None:
        st = str(data["status"]).strip()
        st = {v: k for k, v in db.SHIPMENT_STATUS_TH.items()}.get(st, st)
        if st not in db.SHIPMENT_STATUSES:
            raise _admin_error(400, "สถานะไม่ถูกต้อง")
        out["status"] = st
    if "show_pod_public" in data and data.get("show_pod_public") is not None:
        out["show_pod_public"] = bool(data["show_pod_public"])
    if "box_count" in data and data.get("box_count") not in (None, ""):
        try:
            out["box_count"] = db._shp_box_count(data.get("box_count"), default=1)
        except db.ShipmentError as exc:
            raise _admin_error(400, exc.message) from exc
    if "boxes_received" in data:
        raw = data.get("boxes_received")
        try:
            out["boxes_received"] = None if raw in (None, "") else db._shp_box_count(raw)
        except db.ShipmentError as exc:
            raise _admin_error(exc.status, exc.message) from exc
    if "bill_amount" in data:
        try:
            out["bill_amount"] = db._shp_bill_amount(data.get("bill_amount"))
        except db.ShipmentError as exc:
            raise _admin_error(exc.status, exc.message) from exc
    if "warehouse_code" in data:
        raw_wh = data.get("warehouse_code")
        out["warehouse_code"] = (str(raw_wh).strip().upper()[:32] or None) if raw_wh not in (None, "") else None
    if "expected_date" in data:
        try:
            out["expected_date"] = db._shp_expected_date(data.get("expected_date"))
        except db.ShipmentError as exc:
            raise _admin_error(exc.status, exc.message) from exc
    if "status_note" in data and data.get("status_note"):
        out["status_note"] = str(data["status_note"]).strip()[:500]
    return out


def _logi_sig(secret: str, *parts: Any) -> str:
    msg = "uo19-logistics:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def logistics_postback(secret: str, act: str, user_id: int, shipment_id: str, from_status: str = "",
                       to_status: str = "", now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + LOGI_TTL_SECONDS
    fields: dict[str, Any] = {"act": act, "u": int(user_id), "e": exp, "i": shipment_id}
    if act == "lgn":
        fields["f"] = from_status
        fields["t"] = to_status
    fields["s"] = _logi_sig(secret, act, int(user_id), exp, shipment_id, fields.get("f", ""), fields.get("t", ""))
    return urlencode(fields)


class LogisticsCreateRequest(BaseModel):
    ref_no: str | None = Field(default=None, max_length=200)
    project_name: str | None = Field(default=None, max_length=400)
    customer_name: str | None = Field(default=None, max_length=400)
    recipient_name: str | None = Field(default=None, max_length=400)
    recipient_phone: str | None = Field(default=None, max_length=100)
    delivery_address: str | None = Field(default=None, max_length=1000)
    items_summary: str | None = Field(default=None, max_length=4000)
    carrier_or_driver: str | None = Field(default=None, max_length=400)
    tracking_no: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=2000)
    box_count: Any = None
    bill_amount: Any = None
    warehouse_code: str | None = Field(default=None, max_length=32)
    expected_date: str | None = Field(default=None, max_length=20)
    bill_photos: list[dict[str, Any]] | None = None


class LogisticsUpdateRequest(LogisticsCreateRequest):
    status: str | None = Field(default=None, max_length=40)
    show_pod_public: bool | None = None
    status_note: str | None = Field(default=None, max_length=1000)
    boxes_received: Any = None


class LogisticsPhotoRequest(BaseModel):
    kind: str | None = Field(default=None, max_length=20)
    data_base64: str | None = None
    image_url: str | None = Field(default=None, max_length=2000)
    box_no: Any = None


# ---------------------------- UO-19 LINE handlers
async def _logi_allowed(user: dict[str, Any] | None) -> bool:
    return await db.can_manage_logistics(user)


async def _logi_buttons(sh: dict[str, Any], user: dict[str, Any], line_user_id: str | None,
                        s: Settings) -> list[dict[str, Any]]:
    if not line_user_id or not await _logi_allowed(user):
        return []
    sid = str(sh.get("shipment_id"))
    status = sh.get("status") or "pending_pack"
    secret = s.action_signing_secret
    btns: list[dict[str, Any]] = []
    nxt = db.SHIPMENT_NEXT_STATUS.get(status)
    if nxt and status != "delivered":
        label = "▶️ กลับมาจัดส่งต่อ" if status == "issue" else flex.LOGI_NEXT_TH.get(nxt, "▶️ ขั้นถัดไป")
        btns.append({"type": "button", "style": "primary", "color": "#06C755", "height": "sm",
                     "action": {"type": "postback", "label": label[:20],
                                "data": logistics_postback(secret, "lgn", user["id"], sid, status, nxt),
                                "displayText": f"{label} {sid}"}})
    if status not in ("delivered", "issue"):
        btns.append({"type": "button", "style": "secondary", "height": "sm",
                     "action": {"type": "postback", "label": "⚠️ ติดปัญหา/เลื่อนส่ง",
                                "data": logistics_postback(secret, "lgn", user["id"], sid, status, "issue"),
                                "displayText": f"ติดปัญหา {sid}"}})
    if not (sh.get("bill_photos") or []):
        btns.append({"type": "button", "style": "secondary", "height": "sm",
                     "action": {"type": "message", "label": "📄 แนบบิลจัดของ", "text": f"แนบบิลจัดของ {sid}"}})
    btns.append({"type": "button", "style": "secondary", "height": "sm",
                 "action": {"type": "message", "label": "📸 แนบรูปแพ็ก", "text": f"แนบรูปแพ็ก {sid}"}})
    btns.append({"type": "button", "style": "secondary", "height": "sm",
                 "action": {"type": "message", "label": "📷 แนบรูปส่งของ", "text": f"แนบรูปส่ง {sid}"}})
    return btns


def _logi_track_for_line(s: Settings, sh: dict[str, Any], allowed: bool) -> str | None:
    if not allowed:
        return None
    url = _track_url(s, sh)
    return url if url and url.startswith("https://") else None


async def _logi_resolve(key: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    rows = await db.find_shipments_by_ref(key)
    if not rows:
        return None, []
    exact = [r for r in rows if str(r.get("shipment_id", "")).upper() == key.strip().upper()]
    if exact:
        return exact[0], exact
    return rows[0], rows


async def logistics_list_messages(raw: str, user: dict[str, Any], line_user_id: str | None,
                                  s: Settings) -> list[dict[str, Any]]:
    rows, counts = await db.list_shipments()
    active = [r for r in rows if r.get("status") != "delivered"][:9]
    allowed = await _logi_allowed(user)
    extras = []
    for sh in active:
        extras.append((await _logi_buttons(sh, user, line_user_id, s), _logi_track_for_line(s, sh, allowed)))
    await _log(raw, user, line_user_id, None, "logi_list_view")
    msg = flex.logistics_list_carousel(active, counts, extras, allowed)
    head = (f"🚚 รายการแพ็ก/จัดส่งที่กำลังดำเนินการ {len(active)} รายการ"
            + ("" if allowed else "\n(บัญชีนี้ดูได้อย่างเดียว ไม่มีสิทธิ์จัดการแพ็ก/จัดส่ง)"))
    return [flex.text_message(head), msg]


async def logistics_create_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                    s: Settings) -> list[dict[str, Any]]:
    if not await _logi_allowed(user):
        await _log(raw, user, line_user_id, None, "logi_forbidden")
        return [flex.text_message("⛔ " + LOGISTICS_FORBIDDEN_MSG)]
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    ref = str(cmd.ref_no or "").strip()
    if len(ref) > 64 or not re.fullmatch(r"[^\s]{1,64}", ref):
        return [flex.text_message("⚠️ เลขที่เอกสารไม่ถูกต้อง")]
    fields: dict[str, Any] = {"ref_no": ref}
    label = (cmd.note or "").strip()
    m_amt = re.search(r"(?:ยอดเงิน|ยอดบิล|ยอด)\s*([\d,]+(?:\.\d{1,2})?)", label)
    if m_amt:
        try:
            fields["bill_amount"] = db._shp_bill_amount(m_amt.group(1))
        except db.ShipmentError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        label = (label[:m_amt.start()] + " " + label[m_amt.end():]).strip()
    m_box = re.search(r"(\d+)\s*กล่อง", label)
    if m_box:
        try:
            fields["box_count"] = db._shp_box_count(m_box.group(1), default=1)
        except db.ShipmentError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        label = (label[:m_box.start()] + " " + label[m_box.end():]).strip()
    if label:
        fields["project_name"] = label[:200]
    try:
        info = await db.lookup_ref_for_shipment(ref)
    except Exception:
        info = {}
    if info.get("found"):
        fields["project_name"] = fields.get("project_name") or info.get("project_name")
        fields["customer_name"] = info.get("customer_name")
        fields["items_summary"] = info.get("items_summary")
        if fields.get("bill_amount") is None and info.get("bill_amount") is not None:
            fields["bill_amount"] = info.get("bill_amount")
        if not fields.get("warehouse_code") and info.get("warehouse_code"):
            fields["warehouse_code"] = info.get("warehouse_code")
    state, created = await db.create_shipment(fields, user, source="line", line_user_id=line_user_id, dedupe_ref=True)
    await _log(raw, user, line_user_id, None, "logi_created" if created else "logi_create_duplicate")
    head = (f"✅ สร้างรายการจัดส่ง {state['shipment_id']} (รอแพ็ก) แล้ว" if created
            else f"ℹ️ เอกสาร {ref} มีรายการจัดส่ง {state['shipment_id']} อยู่แล้ว จึงไม่สร้างซ้ำ")
    btns = await _logi_buttons(state, user, line_user_id, s)
    msgs = [flex.logistics_shipment_card(state, btns, _logi_track_for_line(s, state, True), headline=head)]
    if created and line_user_id and not (state.get("bill_photos") or []):
        cfg = await db.get_logistics_settings()
        if s.storage_upload_enabled:
            await db.start_pending_logistics_photo(int(user["id"]), line_user_id, str(state["shipment_id"]), "bill")
            req = "จำเป็นต้องแนบ" if cfg["bill_photo_required"] else "แนะนำให้แนบ"
            msgs.append(flex.text_message(
                f"📄 {req}รูปบิลจัดของ 1–3 รูปสำหรับ {state['shipment_id']} — ส่งรูปบิลจัดของมาได้เลยภายใน 10 นาที "
                f"(ส่งได้สูงสุด 3 รูป พิมพ์ เสร็จ เพื่อจบ)\n"
                f"ถ้ายังไม่ได้แนบตอนนี้ แนบภายหลังได้ด้วย: แนบบิลจัดของ {state['shipment_id']}"))
        else:
            msgs.append(flex.text_message(
                f"📄 กรุณาแนบรูปบิลจัดของสำหรับ {state['shipment_id']} ที่หน้าเว็บ /admin/logistics "
                "(ยังไม่ได้ตั้งค่า Supabase Storage จึงส่งรูปผ่าน LINE ไม่ได้)"))
    return msgs


async def logistics_status_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                    s: Settings) -> list[dict[str, Any]]:
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    key = str(cmd.query or "").strip()
    sh, rows = await _logi_resolve(key)
    if not sh:
        await _log(raw, user, line_user_id, None, "logi_not_found")
        hint = ""
        if await _logi_allowed(user):
            hint = f"\nสร้างรายการใหม่ได้ด้วย:  สร้างส่ง {key}"
        return [flex.text_message(f"ไม่พบรายการจัดส่งของ \"{key}\" 🔍" + hint)]
    allowed = await _logi_allowed(user)
    await _log(raw, user, line_user_id, None, "logi_status_view")
    msgs = [flex.logistics_shipment_card(sh, await _logi_buttons(sh, user, line_user_id, s),
                                         _logi_track_for_line(s, sh, allowed))]
    if len(rows) > 1:
        msgs.insert(0, flex.text_message(f"พบ {len(rows)} รายการของเอกสาร {key} แสดงรายการล่าสุด "
                                         + ", ".join(str(r.get("shipment_id")) for r in rows[:5])))
    return msgs


async def logistics_photo_request_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                           s: Settings) -> list[dict[str, Any]]:
    if not await _logi_allowed(user):
        await _log(raw, user, line_user_id, None, "logi_forbidden")
        return [flex.text_message("⛔ " + LOGISTICS_FORBIDDEN_MSG)]
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    if not line_user_id:
        return [flex.text_message("ใช้คำสั่งนี้ได้เฉพาะในแชทกับบอทครับ")]
    kind = cmd.query if cmd.query in db.SHIPMENT_PHOTO_KINDS else "packing"
    sh, _rows = await _logi_resolve(str(cmd.ref_no or ""))
    if not sh:
        return [flex.text_message(f"ไม่พบรายการจัดส่งของ \"{cmd.ref_no}\" 🔍")]
    if not s.storage_upload_enabled:
        return [flex.text_message("⚠️ ยังไม่ได้ตั้งค่า Supabase Storage จึงแนบรูปผ่าน LINE ไม่ได้ "
                                  "(เพิ่มรูปจากลิงก์ได้ที่หน้าเว็บ /admin/logistics)")]
    box_no = None
    if kind == "packing":
        m_box = re.search(r"กล่อง\s*(\d+)", raw or "")
        if m_box:
            box_no = int(m_box.group(1))
            if box_no < 1 or box_no > db.shipment_box_count(sh):
                return [flex.text_message(f"⚠️ กล่องที่ {box_no} เกินจำนวนกล่องของบิลนี้ ({db.shipment_box_count(sh)} กล่อง)")]
    if kind == "bill" and len(sh.get("bill_photos") or []) >= db.MAX_BILL_PHOTOS:
        return [flex.text_message(f"⚠️ {sh['shipment_id']} มีรูปบิลจัดของครบ {db.MAX_BILL_PHOTOS} รูปแล้ว")]
    await db.start_pending_logistics_photo(int(user["id"]), line_user_id, str(sh["shipment_id"]), kind, box_no)
    label = {"packing": "รูปแพ็ก", "pod": "รูปส่งของ (POD)", "bill": "รูปบิลจัดของ"}[kind]
    if box_no:
        label += f" กล่องที่ {box_no}/{db.shipment_box_count(sh)}"
    extra = " (สูงสุด 3 รูป)" if kind == "bill" else " (ส่งได้หลายรูปต่อเนื่อง"
    tail = " พิมพ์ เสร็จ หรือ ยกเลิก เพื่อจบ)" if kind == "bill" else " พิมพ์ เสร็จ หรือ ยกเลิก เพื่อจบ)"
    if kind == "packing" and not box_no and db.shipment_box_count(sh) > 1:
        tail += f"\nระบุกล่องได้ เช่น แนบรูปแพ็ก {sh['shipment_id']} กล่อง 2"
    await _log(raw, user, line_user_id, None, "logi_photo_pending")
    return [flex.text_message(f"📸 พร้อมรับ{label}สำหรับ {sh['shipment_id']} แล้วครับ — ส่งรูปมาได้เลยภายใน 10 นาที"
                              + extra + tail)]


async def handle_logistics_image(pending: dict[str, Any], message: dict[str, Any], user: dict[str, Any],
                                 line_user_id: str | None, s: Settings, line: Any) -> list[dict[str, Any]]:
    from app.line_client import LineApiError, LineContentTooLarge

    sid, kind = str(pending["shipment_id"]), str(pending["kind"])
    label = {"packing": "รูปแพ็ก", "pod": "รูปส่งของ", "bill": "รูปบิลจัดของ"}.get(kind, "รูป")
    if not await _logi_allowed(user):
        await db.clear_pending_logistics_photo(int(user["id"]), line_user_id or "")
        await _log("[image]", user, line_user_id, None, "logi_forbidden")
        return [flex.text_message("⛔ " + LOGISTICS_FORBIDDEN_MSG)]
    if not s.storage_upload_enabled:
        return [flex.text_message("⚠️ ยังไม่ได้ตั้งค่า Supabase Storage จึงแนบรูปผ่าน LINE ไม่ได้")]
    if line is None:
        return [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่อีกครั้ง")]
    try:
        data, _ctype = await line.get_message_content(str(message.get("id") or ""), max_bytes=s.max_upload_bytes)
    except LineContentTooLarge:
        return [flex.text_message(f"⚠️ รูปใหญ่เกิน {s.max_upload_mb} MB กรุณาส่งรูปที่เล็กลง (ระบบยังรอ{label}สำหรับ {sid} อยู่)")]
    except LineApiError:
        return [flex.text_message("⚠️ ดาวน์โหลดรูปจาก LINE ไม่สำเร็จ กรุณาส่งรูปใหม่อีกครั้ง")]
    if storage.detect_image_type(data) is None:
        return [flex.text_message(f"⚠️ ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP (ระบบยังรอ{label}สำหรับ {sid} อยู่)")]
    try:
        url, path = await storage.upload_logistics_image(s, sid, kind, data)
    except storage.StorageError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    try:
        photo: dict[str, Any] = {"url": url, "path": path}
        if kind == "packing" and pending.get("box_no"):
            photo["box_no"] = pending.get("box_no")
        state = await db.add_shipment_photo(sid, kind, photo, user, source="line",
                                            line_user_id=line_user_id)
    except db.ShipmentError as exc:
        await storage.delete_logistics_image(s, path)
        return [flex.text_message("⚠️ " + exc.message)]
    if kind == "bill" and len(state.get("bill_photos") or []) >= db.MAX_BILL_PHOTOS:
        await db.clear_pending_logistics_photo(int(user["id"]), line_user_id or "")
    else:
        await db.start_pending_logistics_photo(int(user["id"]), line_user_id or "", sid, kind, pending.get("box_no"))
    await _log("[image]", user, line_user_id, None, "logi_photo_uploaded")
    msgs = [flex.logistics_photo_added_card(state, kind, url, await _logi_buttons(state, user, line_user_id, s))]
    if kind == "bill":
        n = len(state.get("bill_photos") or [])
        msgs.append(flex.text_message(f"📄 แนบรูปบิลจัดของแล้ว {n}/{db.MAX_BILL_PHOTOS} รูป"
                                      + (" — ครบจำนวนสูงสุดแล้ว" if n >= db.MAX_BILL_PHOTOS else " — ส่งรูปเพิ่มได้ หรือพิมพ์ เสร็จ")))
    return msgs


async def handle_logistics_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                    line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    invalid = "ปุ่มนี้ไม่ถูกต้อง กรุณาพิมพ์  สถานะส่ง <เลขเอกสาร>  ใหม่"
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    sid = (params.get("i") or [""])[0]
    frm = (params.get("f") or [""])[0]
    to = (params.get("t") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if uid is None or exp is None or not sid:
        return [flex.text_message(invalid)]
    if not hmac.compare_digest(sig, _logi_sig(s.action_signing_secret, act, uid, exp, sid, frm, to)):
        return [flex.text_message(invalid)]
    if uid != user["id"]:
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message(f"⌛ ปุ่มนี้หมดอายุแล้ว (เกิน 10 นาที) กรุณาพิมพ์  สถานะส่ง {sid}  ใหม่")]
    if not await _logi_allowed(user):
        await _log("[postback] logistics denied", user, line_user_id, None, "logi_forbidden")
        return [flex.text_message("⛔ " + LOGISTICS_FORBIDDEN_MSG)]
    if act != "lgn" or to not in db.SHIPMENT_STATUSES or frm not in db.SHIPMENT_STATUSES:
        return [flex.text_message(invalid)]
    try:
        state = await db.update_shipment(sid, {"status": to}, user, source="line", line_user_id=line_user_id,
                                         expected_status=frm)
    except db.ShipmentError as exc:
        sh = await db.get_shipment(sid)
        msgs = [flex.text_message("⚠️ " + exc.message)]
        if sh:
            msgs.append(flex.logistics_shipment_card(sh, await _logi_buttons(sh, user, line_user_id, s),
                                                     _logi_track_for_line(s, sh, True)))
        return msgs
    await _log(f"[postback] logistics {sid} {frm}->{to}", user, line_user_id, None, "logi_status_changed")
    head = f"✅ อัปเดต {sid} เป็น \"{db.SHIPMENT_STATUS_TH.get(to, to)}\" แล้ว"
    return [flex.logistics_shipment_card(state, await _logi_buttons(state, user, line_user_id, s),
                                         _logi_track_for_line(s, state, True), headline=head)]


async def logistics_boxes_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                   s: Settings) -> list[dict[str, Any]]:
    if not await _logi_allowed(user):
        await _log(raw, user, line_user_id, None, "logi_forbidden")
        return [flex.text_message("⛔ " + LOGISTICS_FORBIDDEN_MSG)]
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    sh, _rows = await _logi_resolve(str(cmd.ref_no or ""))
    if not sh:
        return [flex.text_message(f"ไม่พบรายการจัดส่งของ \"{cmd.ref_no}\" 🔍")]
    num = str(cmd.note or "").translate(THAI_DIGITS).strip()
    try:
        n = db._shp_box_count(num)
    except db.ShipmentError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    changes = {"boxes_received": n} if cmd.query == "boxrecv" else {"box_count": n}
    try:
        state = await db.update_shipment(str(sh["shipment_id"]), changes, user, source="line", line_user_id=line_user_id)
    except db.ShipmentError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    if cmd.query == "boxrecv":
        if db.shipment_box_mismatch(state):
            head = (f"⚠️ บันทึกกล่องที่ได้รับ {n} กล่อง แต่บิลนี้มี {db.shipment_box_count(state)} กล่อง — จำนวนไม่ตรงกัน")
        else:
            head = f"✅ บันทึกกล่องที่ได้รับ {n} กล่อง ตรงกับจำนวนกล่องของบิล"
    else:
        head = f"✅ ตั้งจำนวนกล่องของ {state['shipment_id']} เป็น {db.shipment_box_count(state)} กล่องแล้ว"
    await _log(raw, user, line_user_id, None, "logi_boxes_updated")
    return [flex.logistics_shipment_card(state, await _logi_buttons(state, user, line_user_id, s),
                                         _logi_track_for_line(s, state, True), headline=head)]


async def logistics_settings_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                      s: Settings) -> list[dict[str, Any]]:
    if user.get("role") != "admin":
        return [flex.text_message("⛔ ตั้งค่าการจัดส่งได้เฉพาะผู้ดูแลระบบ (admin)")]
    cfg = await db.get_logistics_settings()
    rest = raw.strip()
    for w in ("ตั้งค่าจัดส่ง", "ตั้งค่าการจัดส่ง", "ตั้งค่าบิลจัดของ"):
        if rest.startswith(w):
            rest = rest[len(w):].strip()
            break
    if rest:
        if rest in ("บังคับบิลจัดของ", "บังคับ", "เปิดบังคับ"):
            cfg = await db.save_logistics_settings(True, user)
        elif rest in ("ไม่บังคับบิลจัดของ", "ไม่บังคับ", "ปิดบังคับ"):
            cfg = await db.save_logistics_settings(False, user)
        else:
            return [flex.text_message("พิมพ์: ตั้งค่าจัดส่ง บังคับบิลจัดของ  หรือ  ตั้งค่าจัดส่ง ไม่บังคับบิลจัดของ")]
    mode = "บังคับแนบ (ค่าเริ่มต้น)" if cfg["bill_photo_required"] else "ไม่บังคับ (แนบภายหลังได้)"
    await _log(raw, user, line_user_id, None, "logi_settings")
    return [flex.text_message(
        f"⚙️ ตั้งค่าการจัดส่ง\nรูปบิลจัดของตอนสร้างเอกสาร: {mode}\n\n"
        "เปลี่ยนได้โดยพิมพ์:\n• ตั้งค่าจัดส่ง บังคับบิลจัดของ\n• ตั้งค่าจัดส่ง ไม่บังคับบิลจัดของ\n"
        "หรือตั้งที่หน้าเว็บ /admin/logistics")]


async def _logistics_session_user(request: Request) -> dict[str, Any]:
    token = request.cookies.get(ADMIN_COOKIE)
    if not token or len(token) > 256:
        raise _admin_error(401, "กรุณาเข้าสู่ระบบ")
    user = await db.get_web_session_user(hash_token(token))
    if user is None:
        raise _admin_error(401, "เซสชันหมดอายุหรือถูกยกเลิก กรุณาเข้าสู่ระบบใหม่")
    return dict(user)


async def _logistics_me(request: Request) -> tuple[dict[str, Any], bool]:
    user = await _logistics_session_user(request)
    allowed = await db.can_manage_logistics(user)
    user["canManageLogistics"] = allowed
    return user, user["role"] == "admin"


async def require_logistics(request: Request) -> dict[str, Any]:
    user, _is_admin = await _logistics_me(request)
    if not user["canManageLogistics"]:
        raise _admin_error(403, LOGISTICS_FORBIDDEN_MSG)
    return user



# ------------------------------------------------------------------ UO-20: OCR / accounting / guide helpers
OCR_FORBIDDEN_MSG = "บัญชีของคุณไม่มีสิทธิ์จัดการสแกนเอกสาร/บัญชี (ติดต่อผู้ดูแลระบบเพื่อเปิดสิทธิ์)"
OCR_TTL_SECONDS = 600
OCR_ACTS = ("oca", "oci", "oco", "ocs", "ocx", "ocw")
OCR_ACT_ACTION = {"oca": "accounting", "oci": "stock_in", "oco": "stock_out", "ocs": "shipment", "ocx": "cancel"}
OCR_ACTION_STATUS = {"accounting": "confirmed_accounting", "stock_in": "confirmed_stock_in",
                     "stock_out": "confirmed_stock_out", "shipment": "confirmed_shipment"}
OCR_ACTION_TH = {"accounting": "บันทึกรายรับ-รายจ่าย", "stock_in": "รับเข้าสต็อก", "stock_out": "ตัดสต็อก",
                 "shipment": "สร้างงานจัดส่ง", "cancel": "ยกเลิก"}
_OCR_EDIT_KEYS = ("doc_type", "ref_no", "doc_date", "party_name", "bank_name", "bank_ref", "direction", "line_items",
                  "subtotal", "vat", "total", "currency", "notes")


class OcrScanRequest(BaseModel):
    data_base64: str | None = None
    doc_type_hint: str | None = Field(default=None, max_length=30)


class OcrManualRequest(BaseModel):
    branch_code: str | None = None
    doc_type: str | None = Field(default=None, max_length=30)
    ref_no: str | None = Field(default=None, max_length=100)
    doc_date: str | None = Field(default=None, max_length=40)
    party_name: str | None = Field(default=None, max_length=300)
    bank_name: str | None = Field(default=None, max_length=150)
    bank_ref: str | None = Field(default=None, max_length=150)
    direction: str | None = Field(default=None, max_length=20)
    line_items: list[dict[str, Any]] | None = Field(default=None, max_length=50)
    subtotal: Any = None
    vat: Any = None
    total: Any = None
    currency: str | None = Field(default=None, max_length=10)
    notes: str | None = Field(default=None, max_length=1000)
    warehouse_code: str | None = Field(default=None, max_length=32)


class OcrEditRequest(OcrManualRequest):
    pass


class OcrConfirmRequest(OcrManualRequest):
    action: str | None = Field(default=None, max_length=20)


async def require_ocr(request: Request) -> dict[str, Any]:
    user = await _logistics_session_user(request)
    if not await db.can_manage_ocr(user):
        raise _admin_error(403, OCR_FORBIDDEN_MSG)
    return user


def _ocr_day(v: str | None) -> str | None:
    s = (v or "").strip()
    if not s:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise _admin_error(400, "รูปแบบวันที่ไม่ถูกต้อง (YYYY-MM-DD)")
    return s


def _ocr_wh(v: Any) -> str | None:
    s = str(v or "").strip()
    if not s:
        return None
    from app.parser import normalize_warehouse

    return (normalize_warehouse(s) or s.upper())[:32]


def _ocr_scan_item(d: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in d.items() if not k.startswith("_") and k != "image_path"}
    st = d.get("status") or "pending_review"
    out["status_label"] = db.OCR_STATUS_TH.get(st, st)
    ex = d.get("extracted") or {}
    out["doc_type_label"] = ocr.DOC_TYPE_TH.get(ex.get("doc_type"), ex.get("doc_type"))
    out["direction_label"] = ocr.DIRECTION_TH.get(ex.get("direction"), ex.get("direction"))
    out["history"] = list(d.get("history") or [])[-20:]
    return out


def _accounting_item(e: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in e.items() if not k.startswith("_")}
    out["acct_date"] = db.entry_bkk_date(e)
    out["doc_type_label"] = ocr.DOC_TYPE_TH.get(e.get("doc_type"), e.get("doc_type"))
    out["direction_label"] = ocr.DIRECTION_TH.get(e.get("direction"), e.get("direction"))
    return out


def _filter_entries(entries: list[dict[str, Any]], direction: str | None, doc_type: str | None,
                    date_from: str | None, date_to: str | None) -> list[dict[str, Any]]:
    rows = list(entries)
    if direction and direction != "all":
        rows = [e for e in rows if e.get("direction") == direction]
    if doc_type and doc_type != "all":
        rows = [e for e in rows if e.get("doc_type") == doc_type]
    if date_from:
        rows = [e for e in rows if db.entry_bkk_date(e) >= date_from]
    if date_to:
        rows = [e for e in rows if db.entry_bkk_date(e) and db.entry_bkk_date(e) <= date_to]
    rows.sort(key=lambda e: (db.entry_bkk_date(e), e.get("_log_id", 0)), reverse=True)
    return rows


async def _ocr_match_products(ex: dict[str, Any]) -> None:
    try:
        products = await db.list_products_for_matching()
    except Exception:
        log.exception("ocr product matching failed")
        return
    warns = ocr.match_line_items(ex.get("line_items") or [], products)
    ex["warnings"] = list(ex.get("warnings") or []) + warns


async def _ocr_edit_changes(state: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    """Validate manual edits and return db.update_ocr_scan changes. Keeps SKU matches consistent."""
    cur = dict(state.get("extracted") or {})
    merged = dict(cur)
    manual_match: dict[int, str | None] = {}
    for k in _OCR_EDIT_KEYS:
        if k in fields:
            merged[k] = fields[k]
    if "doc_type" in fields and fields["doc_type"] and fields["doc_type"] not in ocr.DOC_TYPES:
        raise _admin_error(400, "ประเภทเอกสารไม่ถูกต้อง")
    if "direction" in fields and fields["direction"] and fields["direction"] not in ocr.DIRECTIONS:
        raise _admin_error(400, "ประเภทรายรับ/รายจ่ายไม่ถูกต้อง")
    if "doc_date" in fields and fields["doc_date"]:
        if not ocr.normalize_date(fields["doc_date"]):
            raise _admin_error(400, "รูปแบบวันที่เอกสารไม่ถูกต้อง")
    if isinstance(fields.get("line_items"), list):
        for idx, it in enumerate(fields["line_items"]):
            if isinstance(it, dict) and "matched_sku" in it:
                manual_match[idx] = (str(it.get("matched_sku") or "").strip() or None)
    new_ex = ocr.normalize_extracted(merged)
    # keep AI-origin warnings unrelated to consistency (e.g. manual note) minimal: recompute matches
    products = await db.list_products_for_matching()
    by_sku = {str(p["sku"]).upper(): p for p in products if p.get("is_active", True)}
    items = new_ex.get("line_items") or []
    ocr.match_line_items(items, products)
    for idx, sku in manual_match.items():
        if idx >= len(items):
            continue
        if sku is None:
            items[idx]["matched_sku"], items[idx]["matched_product_id"], items[idx]["match_type"] = None, None, None
        else:
            p = by_sku.get(sku.upper())
            if not p:
                raise _admin_error(400, f"ไม่พบรหัสสินค้า {sku} ในระบบ")
            items[idx]["matched_sku"], items[idx]["matched_product_id"], items[idx]["match_type"] = p["sku"], int(p["id"]), "manual"
    if isinstance(cur.get("warnings"), list) and any("กรอกข้อมูลเอง" in str(w) for w in cur["warnings"]):
        new_ex["warnings"] = ["กรอกข้อมูลเอง (ไม่ได้ใช้ AI อ่านเอกสาร)"] + new_ex["warnings"]
    new_ex["warnings"] = list(new_ex["warnings"]) + [
        f"รายการ '{i.get('description')}': จับคู่กับ {i['matched_sku']} ด้วยตนเอง" if i.get("match_type") == "manual" else ""
        for i in items if i.get("match_type") == "manual"]
    new_ex["warnings"] = [w for w in new_ex["warnings"] if w]
    # unmatched warnings for items that remain unmatched
    for i in items:
        if not i.get("matched_sku"):
            new_ex["warnings"].append(f"ไม่พบสินค้าในระบบที่ตรงกับ '{i.get('raw_code') or i.get('description')}' (ยังไม่จับคู่ SKU)")
    changes: dict[str, Any] = {"extracted": new_ex}
    if "warehouse_code" in fields:
        changes["warehouse_code"] = _ocr_wh(fields.get("warehouse_code"))
    return changes


async def process_ocr_image(s: Settings, data: bytes, user: dict[str, Any], source: str,
                            doc_type_hint: str | None = None, line_user_id: str | None = None) -> dict[str, Any]:
    """Upload (if storage configured), run AI OCR, store pending_review scan. Never posts anything."""
    scan_id = await db.allocate_scan_id()
    image_url = image_path = None
    upload_note = None
    if s.storage_upload_enabled:
        try:
            image_url, image_path = await storage.upload_ocr_image(s, scan_id, data)
        except storage.StorageError as exc:
            upload_note = exc.message
    else:
        upload_note = "ไม่ได้เก็บรูปต้นฉบับ (ยังไม่ได้ตั้งค่า Supabase Storage)"
    res = await ocr.analyze_image(s, data, doc_type_hint=doc_type_hint)
    ex = res["extracted"]
    await _ocr_match_products(ex)
    if upload_note and not image_url:
        ex["warnings"] = list(ex.get("warnings") or []) + [upload_note]
    return await db.create_ocr_scan(ex, user, source, res.get("provider"), image_url, image_path, line_user_id,
                                    scan_id=scan_id, ai_configured=bool(res.get("configured")),
                                    ai_error=res.get("error"))


def _ocr_int_qty(v: Any) -> int | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f <= 0 or not float(f).is_integer() or f > 1_000_000:
        return None
    return int(f)


async def confirm_ocr_action(scan_id: str, action: str, user: dict[str, Any], source: str,
                             line_user_id: str | None = None, warehouse_code: str | None = None) -> dict[str, Any]:
    """Human-confirmed posting. Returns {ok, message, status?, scan, already?, ...}."""
    sid = (scan_id or "").strip().upper()
    if not await db.can_manage_ocr(user):
        return {"ok": False, "status": 403, "message": OCR_FORBIDDEN_MSG, "scan": await db.get_ocr_scan(sid)}
    state = await db.get_ocr_scan(sid)
    if state is None:
        return {"ok": False, "status": 404, "message": "ไม่พบรายการสแกนนี้", "scan": None}

    if action == "cancel":
        try:
            new, changed = await db.cancel_ocr_scan(sid, user, source, line_user_id)
        except db.OcrScanError as exc:
            return {"ok": False, "status": exc.status, "message": exc.message, "scan": await db.get_ocr_scan(sid)}
        return {"ok": True, "already": not changed, "scan": new,
                "message": f"ยกเลิกรายการสแกน {sid} แล้ว ไม่มีการบันทึกใด ๆ" if changed
                else f"รายการสแกน {sid} ถูกยกเลิกไปแล้ว"}

    try:
        state = await db.claim_ocr_action(sid, action)
    except db.OcrScanError as exc:
        cur = await db.get_ocr_scan(sid)
        if exc.message == "ALREADY":
            prev = ((cur or {}).get("confirmations") or {}).get(action) or {}
            ref = prev.get("entry_id") or prev.get("shipment_id") or ""
            return {"ok": True, "already": True, "scan": cur,
                    "message": f"รายการสแกน {sid} ถูกยืนยัน '{OCR_ACTION_TH.get(action, action)}' ไปแล้ว"
                               + (f" ({ref})" if ref else "") + " จึงไม่บันทึกซ้ำ"}
        if exc.message == "ALREADY_STOCK":
            return {"ok": False, "status": 409, "already": True, "scan": cur,
                    "message": f"รายการสแกน {sid} ถูกยืนยันรับเข้า/ตัดสต็อกไปแล้ว จึงไม่บันทึกซ้ำ"}
        return {"ok": False, "status": exc.status, "message": exc.message, "scan": cur}

    ex = state.get("extracted") or {}
    if action == "accounting":
        direction = ex.get("direction")
        if direction not in ("income", "expense"):
            return {"ok": False, "status": 400, "scan": state,
                    "message": "กรุณาเลือกประเภท รายรับ หรือ รายจ่าย ก่อนบันทึกบัญชี (แก้ไขได้ที่หน้าเว็บ /admin/ocr)"}
        total = ex.get("total")
        if total is None:
            total = ex.get("subtotal")
        if total is None or float(total) < 0:
            return {"ok": False, "status": 400, "scan": state,
                    "message": "ไม่พบยอดรวมของเอกสาร กรุณากรอกยอดรวมก่อนบันทึกบัญชี (แก้ไขได้ที่หน้าเว็บ /admin/ocr)"}
        fields = {k: ex.get(k) for k in ("doc_type", "ref_no", "doc_date", "party_name", "bank_name", "bank_ref",
                                         "subtotal", "vat", "currency")}
        fields.update({"direction": direction, "total": float(total), "note": ex.get("notes"),
                       "currency": ex.get("currency") or "THB"})
        entry, created = await db.create_accounting_entry(sid, fields, user, source, line_user_id)
        new, _rec = await db.record_ocr_confirmation(sid, "accounting", "confirmed_accounting",
                                                     {"entry_id": entry["entry_id"]}, user, source, line_user_id)
        label = ocr.DIRECTION_TH.get(direction, direction)
        return {"ok": True, "already": not created, "entry": _accounting_item(entry), "scan": new,
                "message": (f"บันทึก{label} {entry['entry_id']} จำนวน {float(total):,.2f} {fields['currency']} แล้ว"
                            if created else f"รายการสแกน {sid} ถูกบันทึกบัญชีไปแล้ว ({entry['entry_id']}) จึงไม่บันทึกซ้ำ")}

    if action in ("stock_in", "stock_out"):
        if not permissions.can(user, "stock.receive" if action == "stock_in" else "stock.deduct"):
            return {"ok": False, "status": 403, "scan": state,
                    "message": "การรับเข้า/ตัดสต็อกทำได้เฉพาะผู้ดูแลระบบและพนักงานคลัง"}
        wh = _ocr_wh(warehouse_code) or state.get("warehouse_code")
        if not wh:
            return {"ok": False, "status": 400, "need_warehouse": True, "scan": state,
                    "message": "กรุณาเลือกคลังก่อนยืนยันรับเข้า/ตัดสต็อก"}
        ref = (ex.get("ref_no") or "").strip()
        ref_ok, ref_err = validate_ref_no(ref) if ref else (None, "กรุณาระบุเลขที่เอกสาร")
        if not ref_ok:
            return {"ok": False, "status": 400, "scan": state,
                    "message": "ต้องมีเลขที่เอกสารที่ถูกต้องก่อนรับเข้า/ตัดสต็อก: " + (ref_err or "")
                               + " (แก้ไขได้ที่หน้าเว็บ /admin/ocr)"}
        merged: dict[str, int] = {}
        skipped: list[str] = []
        for it in ex.get("line_items") or []:
            sku = it.get("matched_sku")
            qty = _ocr_int_qty(it.get("qty"))
            if sku and qty:
                merged[sku] = merged.get(sku, 0) + qty  # same SKU on several lines -> one movement
            else:
                skipped.append(str(it.get("description") or it.get("raw_code") or "-"))
        lines: list[tuple[str, int]] = list(merged.items())
        if not lines:
            return {"ok": False, "status": 400, "scan": state,
                    "message": "ไม่มีรายการสินค้าที่จับคู่ SKU และมีจำนวนเป็นจำนวนเต็มมากกว่า 0 "
                               "กรุณาจับคู่ SKU/แก้จำนวนที่หน้าเว็บ /admin/ocr"}
        done, failed = [], []
        for sku, qty in lines:
            key = f"ocr-{sid}-{action}-{sku}-{wh}"[:128]
            note = f"จากเอกสารสแกน {sid}"
            if action == "stock_in":
                r = await db.receive_stock(int(user["id"]), sku, wh, qty, ref_ok, note, key)
            else:
                r = await db.deduct_stock(int(user["id"]), sku, wh, qty, ref_ok, note, key)
            if r.get("success"):
                done.append({"sku": sku, "qty": qty, "on_hand_after": r.get("on_hand_after"),
                             "available_after": r.get("available_after")})
            else:
                failed.append({"sku": sku, "qty": qty, "message": r.get("message")})
        verb = "รับเข้า" if action == "stock_in" else "ตัด"
        if not done:
            return {"ok": False, "status": 400, "scan": state, "failed": failed,
                    "message": f"{verb}สต็อกไม่สำเร็จ: " + "; ".join(f"{f['sku']}: {f['message']}" for f in failed)}
        new, _rec = await db.record_ocr_confirmation(
            sid, action, OCR_ACTION_STATUS[action],
            {"warehouse_code": wh, "ref_no": ref_ok, "items": done, "failed": failed}, user, source, line_user_id)
        msg = f"{verb}สต็อกจาก {sid} ที่คลัง {wh} (เอกสาร {ref_ok}) แล้ว: " + ", ".join(
            f"{d['sku']} x{d['qty']}" for d in done)
        if failed:
            msg += " · ไม่สำเร็จ: " + "; ".join(f"{f['sku']}: {f['message']}" for f in failed)
        if skipped:
            msg += f" · ข้าม {len(skipped)} รายการที่ยังไม่จับคู่ SKU/จำนวนไม่ถูกต้อง"
        return {"ok": True, "scan": new, "done": done, "failed": failed, "message": msg}

    if action == "shipment":
        if not await db.can_manage_logistics(user):
            return {"ok": False, "status": 403, "scan": state,
                    "message": "บัญชีของคุณไม่มีสิทธิ์จัดการแพ็ก/จัดส่ง จึงสร้างงานจัดส่งไม่ได้"}
        ref = (ex.get("ref_no") or "").strip() or sid
        items = "; ".join(f"{i.get('matched_sku') or i.get('description') or '-'} x"
                          f"{'' if i.get('qty') is None else i.get('qty')}" for i in (ex.get("line_items") or []))[:1000]
        sh, created = await db.create_shipment(
            {"ref_no": ref[:64], "customer_name": ex.get("party_name"), "items_summary": items or None,
             "note": f"สร้างจากเอกสารสแกน {sid}"}, user, source=source, line_user_id=line_user_id, dedupe_ref=True)
        new, _rec = await db.record_ocr_confirmation(sid, "shipment", "confirmed_shipment",
                                                     {"shipment_id": sh["shipment_id"]}, user, source, line_user_id)
        return {"ok": True, "already": not created, "shipment_id": sh["shipment_id"], "scan": new,
                "message": (f"สร้างงานจัดส่ง {sh['shipment_id']} (เอกสาร {ref}) แล้ว"
                            if created else f"มีงานจัดส่ง {sh['shipment_id']} ของเอกสาร {ref} อยู่แล้ว จึงใช้รายการเดิม")}

    return {"ok": False, "status": 400, "message": "การกระทำไม่ถูกต้อง", "scan": state}


# ---------------------------- UO-20 LINE
def _ocr_sig(secret: str, *parts: Any) -> str:
    msg = "uo20-ocr:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def ocr_postback(secret: str, act: str, user_id: int, scan_id: str, wh: str = "", now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + OCR_TTL_SECONDS
    fields: dict[str, Any] = {"act": act, "u": int(user_id), "e": exp, "i": scan_id}
    if wh:
        fields["w"] = wh
    fields["s"] = _ocr_sig(secret, act, int(user_id), exp, scan_id, wh)
    return urlencode(fields)


_RUNTIME_WEB_BASE: dict[str, Any] = {"url": None, "verified": False}
_URL_TRIM_CHARS = "".join(map(chr, [9, 10, 13, 32, 34, 39, 60, 62, 96, 160, 0xFEFF, 0x200B, 0x200C, 0x200D, 0x201C, 0x201D, 0x2018, 0x2019]))


def _normalize_web_base(value: Any) -> str | None:
    """Normalize a configured public address into an https origin, or return None if unusable."""
    import ipaddress

    v = "" if value is None else str(value)
    for _ in range(5):
        before = v
        v = v.strip(_URL_TRIM_CHARS)
        # Accidental copies of the dashboard label, e.g. "Value https://example.com".
        v = re.sub(r"^(?:(?:PUBLIC_BASE_URL|RENDER_EXTERNAL_URL|RENDER_EXTERNAL_HOSTNAME|value|key)\s*[:=]\s*|value\s+)",
                   "", v, flags=re.IGNORECASE)
        if v == before:
            break
    if not v or any(ch.isspace() for ch in v) or chr(92) in v:
        return None
    scheme = ""
    if v.startswith("//"):
        v = v[2:]
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://", v)
    if m:
        scheme = m.group(1).lower()
        if scheme not in ("http", "https"):
            return None
        v = v[m.end():]
    elif re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", v) and not re.match(r"^[A-Za-z0-9.-]+:\d+(?:[/?#]|$)", v):
        return None
    authority = re.split(r"[/?#]", v, maxsplit=1)[0]
    if not authority or "@" in authority or "," in authority:
        return None
    try:
        parsed = urlparse("https://" + authority)
        host = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast:
            return None
        host_out = f"[{ip.compressed}]" if ip.version == 6 else str(ip)
    else:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
        labels = host.split(".")
        if len(labels) < 2 or len(host) > 253:
            return None
        if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
            return None
        host_out = host
    if port is not None:
        if port == 0:
            return None
        if port == 443 or (scheme == "http" and port == 80):
            port = None
    return f"https://{host_out}" + (f":{port}" if port else "")


def _web_base(s: Settings) -> str | None:
    """Public https base URL: normalized PUBLIC_BASE_URL, Render's automatic address,
    or the address learned from incoming requests."""
    candidates = (
        getattr(s, "public_base_url", ""),
        os.environ.get("RENDER_EXTERNAL_URL"),
        os.environ.get("RENDER_EXTERNAL_HOSTNAME"),
    )
    for candidate in candidates:
        base = _normalize_web_base(candidate)
        if base:
            return base
    return _RUNTIME_WEB_BASE.get("url") or None


def _remember_request_base(request: Request, *, verified: bool = False) -> None:
    host = (request.headers.get("host") or "").strip()
    if not host or any(c in host for c in "/?#@ ") or any(c.isspace() for c in host):
        return
    base = _normalize_web_base(host)
    if not base:
        return
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    hostname = (urlparse(base).hostname or "").lower()
    if proto != "https" and request.url.scheme != "https" and not hostname.endswith(".onrender.com"):
        return
    current = _RUNTIME_WEB_BASE.get("url")
    if verified:
        _RUNTIME_WEB_BASE.update(url=base, verified=True)
    elif not current or (not _RUNTIME_WEB_BASE.get("verified") and hostname.endswith(".onrender.com")
                         and not (urlparse(current).hostname or "").endswith(".onrender.com")):
        _RUNTIME_WEB_BASE["url"] = base
    request.app.state.runtime_web_base = _RUNTIME_WEB_BASE["url"]


def _web_url(s: Settings, path: str) -> str | None:
    base = _web_base(s)
    return (base + path) if base else None


async def ocr_review_messages(scan: dict[str, Any], user: dict[str, Any], s: Settings,
                              headline: str | None = None) -> list[dict[str, Any]]:
    sid = scan["scan_id"]
    secret = s.action_signing_secret
    buttons: list[dict[str, Any] | None] = []
    status = scan.get("status")
    confs = scan.get("confirmations") or {}
    existing_exp = await db.find_active_expense_by_scan(sid)
    card_scan = dict(scan, expense_claim_id=existing_exp["claim_id"]) if existing_exp else scan
    if status != "cancelled" and await db.can_manage_ocr(user):
        if "accounting" not in confs:
            buttons.append(flex._ocr_btn("💰 บันทึกรายรับ-รายจ่าย", data=ocr_postback(secret, "oca", user["id"], sid),
                                         style="primary", color=BRAND_GREEN))
        if user.get("role") in ("admin", "warehouse") and not ({"stock_in", "stock_out"} & set(confs)):
            buttons.append(flex._ocr_btn("📥 รับเข้าสต็อก", data=ocr_postback(secret, "oci", user["id"], sid)))
            buttons.append(flex._ocr_btn("✂️ ตัดสต็อก", data=ocr_postback(secret, "oco", user["id"], sid)))
        if "shipment" not in confs and await db.can_manage_logistics(user):
            buttons.append(flex._ocr_btn("🚚 สร้างงานจัดส่ง", data=ocr_postback(secret, "ocs", user["id"], sid)))
        if not confs:
            buttons.append(flex._ocr_btn("❌ ยกเลิก", data=ocr_postback(secret, "ocx", user["id"], sid)))
    if status != "cancelled" and not existing_exp and user.get("role") in ("admin", "sales", "warehouse"):
        buttons.append(flex._ocr_btn("🧾 ส่งเบิกค่าใช้จ่าย", data=expense_postback(secret, "exo", user["id"], sid)))
    if await db.can_manage_ocr(user):
        buttons.append(flex._ocr_btn("✏️ แก้ไขบนเว็บ", uri=_web_url(s, "/admin/ocr")))
    return [flex.ocr_review_card(card_scan, [b for b in buttons if b], headline)]


BRAND_GREEN = "#06C755"


async def ocr_start_messages(cmd: Any, text: str, user: dict[str, Any], line_user_id: str | None,
                             s: Settings) -> list[dict[str, Any]]:
    if not await db.can_manage_ocr(user):
        await _log(text, user, line_user_id, None, "ocr_forbidden")
        return [flex.text_message("⛔ " + OCR_FORBIDDEN_MSG)]
    if not line_user_id:
        return [flex.text_message("กรุณาใช้คำสั่งนี้ในแชตส่วนตัวกับบอท")]
    await db.start_pending_ocr(int(user["id"]), line_user_id, cmd.query or None)
    try:
        # a newer OCR request supersedes an older logistics photo request (otherwise its image would be attached there)
        if await db.get_pending_logistics_photo(line_user_id, user["id"]):
            await db.clear_pending_logistics_photo(int(user["id"]), line_user_id)
    except Exception:
        log.exception("clearing logistics photo pending before ocr failed")
    await _log(text, user, line_user_id, None, "ocr_pending_started")
    msg = ("🧾 พร้อมสแกนเอกสารแล้วครับ\nกรุณาส่งรูป ใบเสร็จ / สลิปโอนเงิน / ใบกำกับภาษี / ใบส่งของ / PO "
           "(JPEG, PNG หรือ WebP) ภายใน 10 นาที\nระบบจะอ่านข้อมูลแล้วส่งการ์ดสรุปให้ตรวจสอบก่อน "
           "โดยจะยังไม่บันทึกบัญชี สต็อก หรืองานจัดส่ง จนกว่าคุณจะกดยืนยัน\nพิมพ์  ยกเลิก  หรือ  เสร็จ  เพื่อออกจากโหมดนี้")
    if not s.effective_ocr_provider:
        msg += "\n\n" + ocr.UNCONFIGURED_MSG
    return [flex.text_message(msg)]


async def handle_ocr_image(pending: dict[str, Any], message: dict[str, Any], user: dict[str, Any],
                           line_user_id: str | None, s: Settings, line: Any) -> list[dict[str, Any]]:
    is_expense_mode = pending.get("doc_type_hint") == "expense_claim"
    if is_expense_mode:
        if user.get("role") not in ("admin", "sales", "warehouse") or not user.get("is_active", True):
            await db.clear_pending_ocr(int(user["id"]), line_user_id or "")
            await _log("[image]", user, line_user_id, None, "expense_forbidden")
            return [flex.text_message("⛔ บัญชีนี้ไม่มีสิทธิ์ส่งเบิกค่าใช้จ่าย")]
    elif not await db.can_manage_ocr(user):
        await db.clear_pending_ocr(int(user["id"]), line_user_id or "")
        await _log("[image]", user, line_user_id, None, "ocr_forbidden")
        return [flex.text_message("⛔ " + OCR_FORBIDDEN_MSG)]
    if line is None:
        return [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่อีกครั้ง")]
    try:
        data, _ctype = await line.get_message_content(str(message.get("id") or ""), max_bytes=s.max_upload_bytes)
    except LineContentTooLarge:
        return [flex.text_message(f"⚠️ รูปใหญ่เกิน {s.max_upload_mb} MB กรุณาส่งรูปที่เล็กลง (ระบบยังรอรูปเอกสารอยู่)")]
    except LineApiError:
        return [flex.text_message("⚠️ ดาวน์โหลดรูปจาก LINE ไม่สำเร็จ กรุณาส่งรูปใหม่อีกครั้ง")]
    if storage.detect_image_type(data) is None:
        await _log("[image]", user, line_user_id, None, "ocr_bad_format")
        return [flex.text_message("⚠️ ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP กรุณาส่งรูปเอกสารใหม่ (ระบบยังรอรูปเอกสารอยู่)")]
    try:
        hint = "receipt" if is_expense_mode else pending.get("doc_type_hint")
        scan = await process_ocr_image(s, data, user, "line", hint, line_user_id)
    except ocr.OcrError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await db.clear_pending_ocr(int(user["id"]), line_user_id or "")
    await _log("[image] ocr " + scan["scan_id"], user, line_user_id, None,
               "expense_scanned" if is_expense_mode else "ocr_scanned")
    if is_expense_mode:
        return await expense_confirm_messages(scan, user, s)
    return await ocr_review_messages(scan, user, s)


async def accounting_summary_messages(cmd: Any, text: str, user: dict[str, Any], line_user_id: str | None,
                                      s: Settings) -> list[dict[str, Any]]:
    if not await db.can_manage_ocr(user):
        return [flex.text_message("⛔ " + OCR_FORBIDDEN_MSG)]
    today = await db.accounting_summary("today")
    month = await db.accounting_summary("month")
    entries = await db.list_accounting_entries()
    entries.sort(key=lambda e: e.get("_log_id", 0), reverse=True)
    pending = len(await db.list_ocr_scans(status="pending_review"))
    await _log(text, user, line_user_id, None, "accounting_summary_view")
    return [flex.accounting_summary_card(today, month, entries, pending, cmd.query or "today",
                                         _web_url(s, "/admin/ocr"))]


async def ocr_list_messages(text: str, user: dict[str, Any], line_user_id: str | None,
                            s: Settings) -> list[dict[str, Any]]:
    if not await db.can_manage_ocr(user):
        return [flex.text_message("⛔ " + OCR_FORBIDDEN_MSG)]
    scans = await db.list_ocr_scans()
    await _log(text, user, line_user_id, None, "ocr_list_view")
    return [flex.ocr_scan_list_card(scans, _web_url(s, "/admin/ocr"))]


async def guide_messages(text: str, user: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    await _log(text, user, line_user_id, None, "guide_view")
    await permissions.ensure_loaded()
    allowed_feats = {f["key"] for f in permissions.FEATURES if permissions.can(user, f["key"])}
    return [flex.guide_carousel(_web_url(s, "/admin/guide"), permissions.user_group_label(user), allowed_features=allowed_feats)]


async def _ocr_warehouse_choices(user: dict[str, Any], action: str) -> list[dict[str, Any]]:
    rows = await db.list_warehouses()
    if user.get("role") == "admin":
        return rows
    await permissions.ensure_loaded()
    if permissions.has_custom_warehouse_scope(user):
        act_key = "receive" if action == "stock_in" else "deduct"
        return [w for w in rows if permissions.can_warehouse(user, w["code"], act_key)]
    flags = await db.scan_user_warehouse_flags(int(user["id"]))
    key = "can_receive" if action == "stock_in" else "can_deduct"
    return [w for w in rows if (flags.get(w["code"]) or {}).get(key)]


async def handle_ocr_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                              line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    invalid = "ปุ่มนี้ไม่ถูกต้อง กรุณาสแกนเอกสารใหม่ หรือเปิดหน้าเว็บ /admin/ocr"
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    sid = (params.get("i") or [""])[0]
    wh = (params.get("w") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if uid is None or exp is None or not sid or not re.fullmatch(r"OCR-\d{6}-[A-Z2-9]{4}", sid):
        return [flex.text_message(invalid)]
    if not hmac.compare_digest(sig, _ocr_sig(s.action_signing_secret, act, uid, exp, sid, wh)):
        return [flex.text_message(invalid)]
    if uid != user["id"]:
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message("⌛ ปุ่มนี้หมดอายุแล้ว (เกิน 10 นาที) กรุณาเปิดรายการที่หน้าเว็บ /admin/ocr "
                                  "หรือพิมพ์  รายการสแกน")]
    if not await db.can_manage_ocr(user):
        await _log("[postback] ocr denied", user, line_user_id, None, "ocr_forbidden")
        return [flex.text_message("⛔ " + OCR_FORBIDDEN_MSG)]
    scan = await db.get_ocr_scan(sid)
    if scan is None:
        return [flex.text_message("ไม่พบรายการสแกนนี้")]

    if act in ("oci", "oco") and not wh and scan.get("status") != "cancelled":
        action = OCR_ACT_ACTION[act]
        if not permissions.can(user, "stock.receive" if action == "stock_in" else "stock.deduct"):
            return [flex.text_message("⛔ การรับเข้า/ตัดสต็อกทำได้เฉพาะผู้ดูแลระบบและพนักงานคลัง")]
        if not scan.get("warehouse_code"):
            choices = await _ocr_warehouse_choices(user, action)
            if not choices:
                return [flex.text_message("⛔ คุณยังไม่ได้รับสิทธิ์" + ("รับเข้า" if action == "stock_in" else "ตัดสต็อก")
                                          + "ในคลังใด")]
            btns = [flex._ocr_btn(f"🏬 {w.get('name') or w['code']}"[:20],
                                  data=ocr_postback(s.action_signing_secret, act, user["id"], sid, w["code"]))
                    for w in choices[:8]]
            btns.append(flex._ocr_btn("↩️ กลับ", text="รายการสแกน"))
            return [flex.ocr_warehouse_picker_card(sid, OCR_ACTION_TH[action], [b for b in btns if b])]

    action = OCR_ACT_ACTION.get(act)
    if not action:
        return [flex.text_message(invalid)]
    res = await confirm_ocr_action(sid, action, user, "line", line_user_id, warehouse_code=wh or None)
    await _log(f"[postback] ocr {sid} {action} {'ok' if res.get('ok') else 'fail'}", user, line_user_id, None,
               "ocr_confirm_" + action if res.get("ok") else "ocr_confirm_failed")
    icon = "✅ " if res.get("ok") and not res.get("already") else ("ℹ️ " if res.get("ok") else "⚠️ ")
    msgs: list[dict[str, Any]] = [flex.text_message(icon + str(res.get("message") or ""))]
    if res.get("scan"):
        msgs += await ocr_review_messages(res["scan"], user, s)
    return msgs[:5]


# ------------------------------------------------------------------ UO-21: RMA / damaged returns + stock take
RMA_VIEW_FORBIDDEN_MSG = "กรุณาเข้าสู่ระบบ"
RMA_CREATE_FORBIDDEN_MSG = "บัญชีนี้ดูได้อย่างเดียว ไม่มีสิทธิ์เปิดเคสรับคืน/แนบรูป"
RMA_MANAGE_FORBIDDEN_MSG = "เฉพาะผู้ดูแลระบบ (admin) และพนักงานคลังเท่านั้นที่ตรวจ/ปิดเคสรับคืนได้"
RMA_RESTOCK_FORBIDDEN_MSG = "บัญชีนี้ไม่มีสิทธิ์คืนสินค้าเข้าสต็อกขายได้ (เฉพาะ admin และพนักงานคลัง)"
ST_COUNT_FORBIDDEN_MSG = "นับสต็อกได้เฉพาะผู้ดูแลระบบ (admin) และพนักงานคลัง"
ST_APPROVE_FORBIDDEN_MSG = "อนุมัติและปรับยอดได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น"
UO21_TTL_SECONDS = 600
RMA_ACTS = ("rmi", "rmr", "rmc", "rms", "rmd")
RMA_ACT_TARGET = {"rmi": "inspecting", "rmr": "restock", "rmc": "damaged_claim", "rms": "supplier_return",
                  "rmd": "scrap"}
ST_ACTS = ("sta",)


def rma_caps(user: dict[str, Any] | None) -> dict[str, bool]:
    active = bool(user) and bool(user.get("is_active", True))
    manage = active and permissions.can(user, "rma.manage")
    create = active and permissions.can(user, "rma.create")
    return {"canView": active and permissions.can(user, "rma.view"), "canCreate": create,
            "canPhoto": create, "canManage": manage,
            "canRestock": manage}


def st_caps(user: dict[str, Any] | None) -> dict[str, bool]:
    active = bool(user) and bool(user.get("is_active", True))
    count = active and permissions.can(user, "stocktake.count")
    return {"canView": active and permissions.can(user, "stocktake.view"), "canCount": count,
            "canApprove": active and permissions.can(user, "stocktake.approve")}


def _uo21_sig(secret: str, *parts: Any) -> str:
    msg = "uo21:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def uo21_postback(secret: str, act: str, user_id: int, target_id: str, from_status: str = "",
                  now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + UO21_TTL_SECONDS
    sig = _uo21_sig(secret, act, user_id, exp, target_id, from_status)
    return urlencode({"act": act, "u": user_id, "e": exp, "i": target_id, "f": from_status, "s": sig})


def _uo21_time(v: Any) -> str | None:
    return _shp_time_display(v) if v else None


def _rma_item(d: dict[str, Any]) -> dict[str, Any]:
    photos = [{"url": p.get("url"), "at": p.get("at"), "at_display": _uo21_time(p.get("at")), "by": p.get("by")}
              for p in (d.get("photos") or []) if str(p.get("url") or "").startswith("https://")]
    hist = []
    for h in d.get("history") or []:
        hist.append({"at": h.get("at"), "at_display": _uo21_time(h.get("at")), "event": h.get("event"),
                     "status": h.get("status"), "status_label": db.RMA_STATUS_TH.get(h.get("status"), h.get("status")),
                     "from_status": h.get("from_status"), "resolution": h.get("resolution"),
                     "resolution_label": db.RMA_RESOLUTION_TH.get(h.get("resolution")), "note": h.get("note"),
                     "by": h.get("by"), "by_name": h.get("by_name"), "source": h.get("source")})
    return {
        "rma_id": d.get("rma_id"), "ref_no": d.get("ref_no"), "sku": d.get("sku"),
        "product_id": d.get("product_id"), "product_name": d.get("product_name"), "unit": d.get("unit") or "ชิ้น",
        "warehouse_code": d.get("warehouse_code"), "warehouse_name": d.get("warehouse_name"),
        "quarantine_warehouse_code": d.get("quarantine_warehouse_code") or db.QUARANTINE_WAREHOUSE_CODE,
        "quarantine_warehouse_name": d.get("quarantine_warehouse_name") or db.QUARANTINE_WAREHOUSE_NAME,
        "quarantine_qty": int(d.get("quarantine_qty")) if d.get("quarantine_qty") is not None else int(d.get("qty") or 0),
        "disposed_qty": int(d.get("disposed_qty") or 0),
        "target_warehouse_code": d.get("target_warehouse_code") or d.get("warehouse_code"),
        "dispositions": list(d.get("dispositions") or []),
        "qty": d.get("qty"), "reason": d.get("reason"),
        "reason_label": db.RMA_REASON_TH.get(d.get("reason"), d.get("reason")), "note": d.get("note"),
        "party_name": d.get("party_name"), "photos": photos, "status": d.get("status"),
        "status_label": db.RMA_STATUS_TH.get(d.get("status"), d.get("status")), "resolution": d.get("resolution"),
        "resolution_label": db.RMA_RESOLUTION_TH.get(d.get("resolution")),
        "stock_posted": bool(d.get("stock_posted")), "resolution_note": d.get("resolution_note"),
        "created_at": d.get("created_at"), "created_at_display": _uo21_time(d.get("created_at")),
        "updated_at": d.get("updated_at"), "updated_at_display": _uo21_time(d.get("updated_at")),
        "created_by": d.get("created_by"), "source": d.get("source"), "history": hist,
    }


def variance_label(v: Any) -> str:
    if v is None:
        return "ยังไม่นับ"
    v = int(v)
    return "ตรง 0" if v == 0 else (f"ขาด -{abs(v)}" if v < 0 else f"เกิน +{v}")


def _st_item_out(i: dict[str, Any]) -> dict[str, Any]:
    v = i.get("variance")
    return {"product_id": i.get("product_id"), "sku": i.get("sku"), "name": i.get("name"),
            "unit": i.get("unit") or "ชิ้น", "system_on_hand": i.get("system_on_hand"),
            "reserved_qty": i.get("reserved_qty", 0), "live_on_hand": i.get("live_on_hand"),
            "live_reserved": i.get("live_reserved"), "counted_qty": i.get("counted_qty"), "variance": v,
            "variance_label": variance_label(v), "note": i.get("note"), "counted_by": i.get("counted_by"),
            "counted_at_display": _uo21_time(i.get("counted_at")),
            "approved_system_on_hand": i.get("approved_system_on_hand"), "posted_change": i.get("posted_change")}


def _st_out(d: dict[str, Any], detail: bool = True) -> dict[str, Any]:
    items = d.get("items") or []
    counted = [i for i in items if i.get("counted_qty") is not None]
    var = [i for i in counted if int(i.get("variance") or 0) != 0]
    out = {"count_id": d.get("count_id"), "warehouse_code": d.get("warehouse_code"),
           "warehouse_name": d.get("warehouse_name"), "ref_no": d.get("ref_no"), "title": d.get("title"),
           "status": d.get("status"), "status_label": db.STOCKTAKE_STATUS_TH.get(d.get("status"), d.get("status")),
           "item_count": len(items), "counted_count": len(counted), "variance_count": len(var),
           "variance_total": sum(int(i.get("variance") or 0) for i in counted),
           "created_at_display": _uo21_time(d.get("created_at")), "updated_at_display": _uo21_time(d.get("updated_at")),
           "created_by": d.get("created_by"), "submitted_by": d.get("submitted_by"),
           "approved_by": d.get("approved_by"), "approved_at_display": _uo21_time(d.get("approved_at")),
           "adjustments": d.get("adjustments")}
    if detail:
        out["items"] = [_st_item_out(i) for i in items]
        out["history"] = [{"at_display": _uo21_time(h.get("at")), "event": h.get("event"), "by": h.get("by"),
                           "source": h.get("source")} for h in (d.get("history") or [])[-50:]]
    return out


class RmaCreateRequest(BaseModel):
    ref_no: str | None = Field(default=None, max_length=200)
    sku: str | None = Field(default=None, max_length=128)
    warehouse_code: str | None = Field(default=None, max_length=64)
    qty: Any = None
    reason: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=1000)
    party_name: str | None = Field(default=None, max_length=400)
    data_base64: str | None = None
    image_url: str | None = Field(default=None, max_length=2000)


class RmaPhotoRequest(BaseModel):
    data_base64: str | None = None
    image_url: str | None = Field(default=None, max_length=2000)


class RmaActionRequest(BaseModel):
    action: str | None = Field(default=None, max_length=30)
    note: str | None = Field(default=None, max_length=1000)
    target_warehouse_code: str | None = Field(default=None, max_length=32)
    qty: int | None = Field(default=None, ge=1)


class StockTakeCreateRequest(BaseModel):
    warehouse_code: str | None = Field(default=None, max_length=64)
    title: str | None = Field(default=None, max_length=400)
    ref_no: str | None = Field(default=None, max_length=128)
    preload: bool | None = None


class StockTakeCountRequest(BaseModel):
    code: str | None = Field(default=None, max_length=128)
    counted_qty: Any = None
    note: str | None = Field(default=None, max_length=600)


async def _uo21_photo_from_payload(s: Settings, rma_id: str, data_base64: str | None,
                                   image_url: str | None) -> tuple[str, str | None]:
    if data_base64:
        if not s.storage_upload_enabled:
            raise _admin_error(503, "ยังไม่ได้ตั้งค่า Supabase Storage (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY) "
                                    "จึงอัปโหลดรูปไม่ได้ — ใช้วิธีวางลิงก์รูป https:// แทนได้")
        max_bytes = s.max_upload_bytes
        if len(data_base64) > (max_bytes * 4) // 3 + 1024:
            raise _admin_error(413, f"ไฟล์รูปใหญ่เกิน {s.max_upload_mb} MB")
        data = _decode_base64_image(data_base64)
        if not data:
            raise _admin_error(400, "ไม่พบข้อมูลรูป")
        if len(data) > max_bytes:
            raise _admin_error(413, f"ไฟล์รูปใหญ่เกิน {s.max_upload_mb} MB")
        if storage.detect_image_type(data) is None:
            raise _admin_error(400, "ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP")
        try:
            return await storage.upload_rma_image(s, rma_id, data)
        except storage.StorageError as exc:
            raise _admin_error(502, exc.message) from exc
    if image_url:
        return _validate_https_url(image_url), None
    raise _admin_error(400, "กรุณาเลือกรูปหรือระบุลิงก์รูป")


async def _rma_buttons(r: dict[str, Any], user: dict[str, Any], line_user_id: str | None,
                       s: Settings) -> list[dict[str, Any]]:
    caps = rma_caps(user)
    st = r.get("status")
    if not line_user_id or st not in ("open", "inspecting"):
        return []
    rid = str(r.get("rma_id"))
    secret = s.action_signing_secret
    btns: list[dict[str, Any]] = []

    def pb(label: str, act: str, style: str = "secondary", color: str | None = None) -> dict[str, Any]:
        b: dict[str, Any] = {"type": "button", "style": style, "height": "sm",
                             "action": {"type": "postback", "label": label[:20],
                                        "data": uo21_postback(secret, act, int(user["id"]), rid, str(st)),
                                        "displayText": f"{label} {rid}"[:300]}}
        if color:
            b["color"] = color
        return b

    if caps["canManage"]:
        if st == "open":
            btns.append(pb("🔍 กำลังตรวจ", "rmi", "primary", "#06C755"))
        btns.append(pb("⏸️ พักรอเคลม", "rmc"))
        btns.append(pb("📥 คืนเข้าสต็อก", "rmr"))
        btns.append(pb("📤 ส่งคืนซัพฯ", "rms"))
        btns.append(pb("🗑️ ตัดทิ้ง", "rmd"))
    if caps["canPhoto"]:
        btns.append({"type": "button", "style": "secondary", "height": "sm",
                     "action": {"type": "message", "label": "📸 แนบรูปคืน", "text": f"แนบรูปคืน {rid}"}})
    return btns


async def rma_list_messages(raw: str, user: dict[str, Any], line_user_id: str | None,
                            s: Settings) -> list[dict[str, Any]]:
    rows, meta = await db.list_rmas()
    active = [r for r in rows if r.get("status") in ("open", "inspecting")]
    show = (active + [r for r in rows if r.get("status") not in ("open", "inspecting")])[:9]
    btns = {}
    for r in show:
        btns[str(r.get("rma_id"))] = await _rma_buttons(r, user, line_user_id, s)
    await _log(raw, user, line_user_id, None, "rma_list_view")
    caps = rma_caps(user)
    head = f"↩️ เคสรับคืน/ของชำรุดที่ค้างอยู่ {len(active)} เคส"
    if not caps["canManage"]:
        head += "\n(บัญชีนี้" + ("เปิดเคส/แนบรูปได้ แต่ปิดเคส/คืนเข้าสต็อกไม่ได้)" if caps["canCreate"]
                                  else "ดูได้อย่างเดียว)")
    return [flex.text_message(head), flex.rma_list_carousel(show, meta["summary"], meta["counts"], btns)]


async def rma_quarantine_messages(raw: str, user: dict[str, Any], line_user_id: str | None,
                                  s: Settings) -> list[dict[str, Any]]:
    data = await db.list_quarantine_stock()
    live = await db.get_user_by_id(int(user["id"])) if user else None
    actor = dict(live) if live else dict(user)
    is_admin = _is_active_admin(actor)
    sec, uid = s.action_signing_secret, int(actor["id"])
    btns_by_id: dict[str, list[dict[str, Any]]] = {}
    for r in data["pending_cases"][:8]:
        rid = str(r["rma_id"])
        st = str(r.get("status") or "open")
        btns: list[dict[str, Any]] = []
        if is_admin and line_user_id:
            if st == "open":
                btns.append(flex.uo30_btn("🔍 เริ่มตรวจ", data=approval_postback(sec, uid, "rma", rid, "inspect", st),
                                          style="secondary", display_text=f"เริ่มตรวจ {rid}"))
            btns.append(flex.uo30_btn("✅ โอนไปสต๊อกขาย", data=approval_postback(sec, uid, "rma", rid, "restock", st),
                                      style="primary", display_text=f"โอนสต็อกขาย {rid}"))
            btns.append(flex.uo30_btn("📤 ส่งคืนซัพฯ", data=approval_postback(sec, uid, "rma", rid, "supplier_return", st),
                                      style="secondary", display_text=f"ส่งคืนซัพฯ {rid}"))
            btns.append(flex.uo30_btn("🗑️ ทำลายทิ้ง", data=approval_postback(sec, uid, "rma", rid, "scrap", st),
                                      style="link", color=flex.DANGER, display_text=f"ทำลายทิ้ง {rid}"))
            if st == "inspecting":
                btns.append(flex.uo30_btn("⏸️ พักรอเคลม", data=approval_postback(sec, uid, "rma", rid, "damaged_claim", st),
                                          style="link", display_text=f"พักรอเคลม {rid}"))
        elif rma_caps(actor)["canPhoto"]:
            btns.append({"type": "button", "style": "secondary", "height": "sm",
                         "action": {"type": "message", "label": "📸 แนบรูปคืน", "text": f"แนบรูปคืน {rid}"}})
        btns_by_id[rid] = btns
    sum_btns: list[dict[str, Any]] = []
    if is_admin and data["pending_count"] > 0 and line_user_id:
        sum_btns.append(flex.uo30_btn(
            f"📋 รออนุมัติรับคืน ({data['pending_count']})",
            data=approval_postback(sec, uid, "qflt", "rma", "view"),
            style="primary",
            display_text="รออนุมัติ rma",
        ))
    sum_btns.append({"type": "button", "style": "secondary", "height": "sm",
                     "action": {"type": "message", "label": "↩️ รายการรับคืน", "text": "รับคืน"}})
    web_rma = _web_url(s, "/admin/rma")
    if web_rma:
        sum_btns.append({"type": "button", "style": "secondary", "height": "sm",
                         "action": {"type": "uri", "label": "🌐 หน้าเว็บรับคืน", "uri": web_rma}})
    await _log(raw, actor, line_user_id, None, "rma_quarantine_view")
    return [flex.rma_quarantine_carousel(data, btns_by_id, sum_btns)]


async def rma_create_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                              s: Settings) -> list[dict[str, Any]]:
    caps = rma_caps(user)
    if not caps["canCreate"]:
        await _log(raw, user, line_user_id, None, "rma_forbidden")
        return [flex.text_message("⛔ " + RMA_CREATE_FORBIDDEN_MSG)]
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    wh = "WH-01"
    try:
        _, vis_codes = await _sales_warehouse_scope(user)
        if vis_codes is not None:
            sellable = sorted(c for c in vis_codes if c != "WH-RTN")
            if sellable:
                wh = sellable[0]
        else:
            assigned = await db.list_user_assigned_warehouses(int(user["id"]))
            if user.get("role") in ("warehouse", "sales") and assigned:
                wh = assigned[0]["code"]
    except Exception:
        pass
    try:
        state = await db.create_rma({"ref_no": cmd.ref_no, "sku": cmd.sku, "qty": cmd.qty, "reason": cmd.note,
                                     "warehouse_code": wh}, user, source="line", line_user_id=line_user_id)
    except db.RmaError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _log(raw, user, line_user_id, state.get("product_id"), "rma_created")
    head = (f"✅ รับคืนเข้าคลังพักสินค้า ({state.get('quarantine_warehouse_code') or 'WH-RTN'}) แล้ว — "
            f"เคส {state['rma_id']} (รอตรวจสอบ) ยังไม่เข้าสต็อกขายได้\n"
            f"แนบรูปหลักฐาน: แนบรูปคืน {state['rma_id']}")
    return [flex.rma_card(state, await _rma_buttons(state, user, line_user_id, s), headline=head)]


async def rma_photo_request_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                     s: Settings) -> list[dict[str, Any]]:
    if not rma_caps(user)["canPhoto"]:
        return [flex.text_message("⛔ " + RMA_CREATE_FORBIDDEN_MSG)]
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    if not line_user_id:
        return [flex.text_message("ใช้คำสั่งนี้ได้เฉพาะในแชทกับบอทครับ")]
    r = await db.get_rma(str(cmd.query or ""))
    if not r:
        return [flex.text_message(f"ไม่พบเคสรับคืน \"{cmd.query}\" 🔍")]
    if not s.storage_upload_enabled:
        return [flex.text_message("⚠️ ยังไม่ได้ตั้งค่า Supabase Storage จึงแนบรูปผ่าน LINE ไม่ได้ "
                                  "(เพิ่มรูปจากลิงก์ได้ที่หน้าเว็บ /admin/rma)")]
    await db.start_pending_rma_photo(int(user["id"]), line_user_id, str(r["rma_id"]))
    await _log(raw, user, line_user_id, None, "rma_photo_mode")
    return [flex.text_message(f"📸 พร้อมรับรูปหลักฐานสำหรับ {r['rma_id']} แล้วครับ — ส่งรูปมาได้เลยภายใน 10 นาที "
                              "(ส่งได้หลายรูปต่อเนื่อง พิมพ์ เสร็จ หรือ ยกเลิก เพื่อจบ)")]


async def handle_rma_image(pending: dict[str, Any], message: dict[str, Any], user: dict[str, Any],
                           line_user_id: str | None, s: Settings, line: Any) -> list[dict[str, Any]]:
    from app.line_client import LineApiError, LineContentTooLarge

    rid = str(pending["rma_id"])
    if not rma_caps(user)["canPhoto"]:
        await db.clear_pending_rma_photo(int(user["id"]), line_user_id or "")
        return [flex.text_message("⛔ " + RMA_CREATE_FORBIDDEN_MSG)]
    if not s.storage_upload_enabled:
        return [flex.text_message("⚠️ ยังไม่ได้ตั้งค่า Supabase Storage จึงแนบรูปผ่าน LINE ไม่ได้")]
    if line is None:
        return [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่อีกครั้ง")]
    try:
        data, _ctype = await line.get_message_content(str(message.get("id") or ""), max_bytes=s.max_upload_bytes)
    except LineContentTooLarge:
        return [flex.text_message(f"⚠️ รูปใหญ่เกิน {s.max_upload_mb} MB กรุณาส่งรูปที่เล็กลง (ระบบยังรอรูปสำหรับ {rid} อยู่)")]
    except LineApiError:
        return [flex.text_message("⚠️ ดาวน์โหลดรูปจาก LINE ไม่สำเร็จ กรุณาส่งรูปใหม่อีกครั้ง")]
    if storage.detect_image_type(data) is None:
        return [flex.text_message(f"⚠️ ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP (ระบบยังรอรูปสำหรับ {rid} อยู่)")]
    try:
        url, path = await storage.upload_rma_image(s, rid, data)
    except storage.StorageError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    try:
        state = await db.add_rma_photo(rid, {"url": url, "path": path}, user, source="line", line_user_id=line_user_id)
    except db.RmaError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await db.start_pending_rma_photo(int(user["id"]), line_user_id or "", rid)
    await _log("[image]", user, line_user_id, None, "rma_photo_uploaded")
    return [flex.rma_card(state, await _rma_buttons(state, user, line_user_id, s),
                          headline=f"📷 แนบรูปหลักฐานให้ {rid} แล้ว (รูปที่ {len(state.get('photos') or [])})")]


async def handle_rma_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                              line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    invalid = "ปุ่มนี้ไม่ถูกต้อง กรุณาพิมพ์  รับคืน  ใหม่"
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    rid = (params.get("i") or [""])[0]
    frm = (params.get("f") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if uid is None or exp is None or not rid:
        return [flex.text_message(invalid)]
    if not hmac.compare_digest(sig, _uo21_sig(s.action_signing_secret, act, uid, exp, rid, frm)):
        return [flex.text_message(invalid)]
    if uid != user["id"]:
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message("⌛ ปุ่มนี้หมดอายุแล้ว (เกิน 10 นาที) กรุณาพิมพ์  รับคืน  ใหม่")]
    live = await db.get_user_by_id(int(user["id"]))
    caps = rma_caps(live if live else user)
    if not caps["canManage"]:
        await _log("[postback] rma denied", user, line_user_id, None, "rma_forbidden")
        return [flex.text_message("⛔ " + RMA_MANAGE_FORBIDDEN_MSG)]
    target = RMA_ACT_TARGET.get(act)
    try:
        if target == "inspecting":
            state = await db.set_rma_status(rid, "inspecting", user, source="line", line_user_id=line_user_id,
                                            expected_status=frm)
            head = f"🔍 {rid} เปลี่ยนเป็น \"กำลังตรวจ\" แล้ว"
        else:
            if target == "restock" and not caps["canRestock"]:
                return [flex.text_message("⛔ " + RMA_RESTOCK_FORBIDDEN_MSG)]
            state = await db.resolve_rma(rid, str(target), user, source="line", line_user_id=line_user_id,
                                         expected_status=frm)
            head = f"✅ ปิดเคส {rid}: {db.RMA_RESOLUTION_TH.get(target, target)}"
            if target == "restock":
                p = state.get("_posted") or {}
                head += f"\n📥 บวกเข้าสต็อกขายได้ {state.get('qty')} (คงเหลือ {p.get('on_hand_after', '-')})"
            else:
                head += "\nสต็อกขายได้ไม่เปลี่ยนแปลง"
    except db.RmaError as exc:
        cur = await db.get_rma(rid)
        msgs = [flex.text_message("⚠️ " + exc.message)]
        if cur:
            msgs.append(flex.rma_card(cur, await _rma_buttons(cur, user, line_user_id, s)))
        return msgs
    await _log(f"[postback] rma {rid} {frm}->{target}", user, line_user_id, state.get("product_id"), "rma_updated")
    return [flex.rma_card(state, await _rma_buttons(state, user, line_user_id, s), headline=head)]


# ---------------------------- stock take LINE
async def _st_resolve_target(target: str) -> tuple[dict[str, Any] | None, str | None]:
    t = (target or "").strip().upper()
    if t.startswith("ST-"):
        st = await db.get_stocktake(t)
        return st, None if st else f"ไม่พบรอบนับ {t}"
    st = await db.find_open_stocktake_for_warehouse(t)
    if st:
        return st, None
    return None, f"ไม่มีรอบนับที่กำลังนับของคลัง {t} — เปิดรอบใหม่ด้วย:  เปิดนับ {t}"


async def _st_buttons(st: dict[str, Any], user: dict[str, Any], s: Settings) -> list[dict[str, Any]]:
    btns: list[dict[str, Any]] = []
    url = _web_url(s, "/admin/stocktake")
    if url:
        btns.append({"type": "button", "style": "primary", "color": "#06C755", "height": "sm",
                     "action": {"type": "uri", "label": "🌐 เปิดหน้านับสต็อก", "uri": url}})
    if st.get("status") == "draft" and st_caps(user)["canCount"]:
        btns.append({"type": "button", "style": "secondary", "height": "sm",
                     "action": {"type": "message", "label": "📨 ส่งขออนุมัติ", "text": f"ส่งอนุมัติ {st['count_id']}"}})
    return btns


async def stocktake_list_messages(raw: str, user: dict[str, Any], line_user_id: str | None,
                                  s: Settings) -> list[dict[str, Any]]:
    rows, counts = await db.list_stocktakes()
    active = [r for r in rows if r.get("status") in ("draft", "submitted")][:5]
    await _log(raw, user, line_user_id, None, "stocktake_list_view")
    caps = st_caps(user)
    lines = ["📋 นับสต็อก / ตรวจนับ",
             f"รอบที่กำลังนับ {counts.get('draft', 0)} · รออนุมัติ {counts.get('submitted', 0)}"]
    if caps["canCount"]:
        lines += [
            "",
            "วิธีใช้:",
            "1) เปิดนับ <WH-01>  เพื่อเปิดรอบนับของคลัง",
            "2) นับ <ST-... หรือ WH-01> <SKU> <จำนวน>  เพื่อบันทึกยอดนับ (แจ้ง ตรง/ขาด/เกิน)",
            "3) ส่งอนุมัติ <ST-...>  แล้วผู้ดูแลระบบอนุมัติบนเว็บ",
            "การนับไม่ปรับสต็อก จนกว่าผู้ดูแลระบบจะกดอนุมัติ",
        ]
    url = _web_url(s, "/admin/stocktake")
    if url:
        lines.append("🌐 " + url)
    msgs: list[dict[str, Any]] = [flex.text_message("\n".join(lines))]
    for st in active:
        msgs.append(flex.stocktake_card(st, await _st_buttons(st, user, s)))
    return msgs[:5]


async def stocktake_open_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                  s: Settings) -> list[dict[str, Any]]:
    if not st_caps(user)["canCount"]:
        await _log(raw, user, line_user_id, None, "stocktake_forbidden")
        return [flex.text_message("⛔ " + ST_COUNT_FORBIDDEN_MSG)]
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    try:
        st = await db.create_stocktake(str(cmd.warehouse_code), user, title=cmd.note, source="line",
                                       line_user_id=line_user_id)
    except db.StockTakeError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _log(raw, user, line_user_id, None, "stocktake_created")
    head = (f"✅ เปิดรอบนับ {st['count_id']} ของ {st['warehouse_code']} แล้ว\n"
            f"บันทึกยอดนับ: นับ {st['count_id']} <SKU> <จำนวน>")
    return [flex.stocktake_card(st, await _st_buttons(st, user, s), headline=head)]


async def stocktake_count_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                   s: Settings) -> list[dict[str, Any]]:
    if not st_caps(user)["canCount"]:
        await _log(raw, user, line_user_id, None, "stocktake_forbidden")
        return [flex.text_message("⛔ " + ST_COUNT_FORBIDDEN_MSG)]
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    st, err = await _st_resolve_target(str(cmd.query or ""))
    if not st:
        return [flex.text_message("⚠️ " + str(err))]
    product = await db.get_product_by_sku(str(cmd.sku or ""))
    if not product:
        return [flex.text_message(f"⚠️ ไม่พบรหัสสินค้า {cmd.sku}")]
    try:
        st, item = await db.count_stocktake_item(str(st["count_id"]), product, int(cmd.qty), user, note=cmd.note,
                                                 source="line", line_user_id=line_user_id)
    except db.StockTakeError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _log(raw, user, line_user_id, int(product["id"]), "stocktake_counted")
    v = item.get("variance")
    vt = "ตรง" if int(v or 0) == 0 else (f"ขาด {abs(int(v))}" if int(v) < 0 else f"เกิน {int(v)}")
    reserved = int(item.get("reserved_qty") or 0)
    text = (f"🔢 {st['count_id']} · {item['sku']} นับได้ {item['counted_qty']} / ระบบ {item['system_on_hand']} → {vt}"
            "\n(ยังไม่ปรับสต็อก)")
    if reserved and int(item["counted_qty"]) < reserved:
        text += f"\n⚠️ ยอดนับน้อยกว่ายอดที่ถูกจองไว้ {reserved} — จะอนุมัติปรับยอดไม่ได้จนกว่าจะจัดการการจอง"
    return [flex.text_message(text)]


async def stocktake_submit_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                    s: Settings) -> list[dict[str, Any]]:
    if not st_caps(user)["canCount"]:
        return [flex.text_message("⛔ " + ST_COUNT_FORBIDDEN_MSG)]
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    key = str(cmd.query or "").strip().upper()
    if not key.startswith("ST-"):
        st = await db.find_open_stocktake_for_warehouse(key)
        if not st:
            return [flex.text_message(f"⚠️ ไม่พบรอบนับที่กำลังนับของ {key}")]
        key = str(st["count_id"])
    try:
        st = await db.submit_stocktake(key, user, source="line", line_user_id=line_user_id)
    except db.StockTakeError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _log(raw, user, line_user_id, None, "stocktake_submitted")
    btns = await _st_buttons(st, user, s)
    if st_caps(user)["canApprove"]:
        btns.append({"type": "button", "style": "secondary", "height": "sm",
                     "action": {"type": "postback", "label": "✅ อนุมัติและปรับยอด",
                                "data": uo21_postback(s.action_signing_secret, "sta", int(user["id"]),
                                                      str(st["count_id"]), "submitted"),
                                "displayText": f"อนุมัติ {st['count_id']}"}})
    return [flex.stocktake_card(st, btns, headline=f"📨 ส่งรอบนับ {st['count_id']} ขออนุมัติแล้ว — รอผู้ดูแลระบบอนุมัติ")]


async def handle_stocktake_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                    line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    invalid = "ปุ่มนี้ไม่ถูกต้อง กรุณาพิมพ์  นับสต็อก  ใหม่"
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    cid = (params.get("i") or [""])[0]
    frm = (params.get("f") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if uid is None or exp is None or not cid:
        return [flex.text_message(invalid)]
    if not hmac.compare_digest(sig, _uo21_sig(s.action_signing_secret, act, uid, exp, cid, frm)):
        return [flex.text_message(invalid)]
    if uid != user["id"]:
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message("⌛ ปุ่มนี้หมดอายุแล้ว (เกิน 10 นาที)")]
    live = await db.get_user_by_id(int(user["id"]))
    actor = dict(live) if live else dict(user)
    if not st_caps(actor)["canApprove"]:
        await _log("[postback] stocktake approve denied", user, line_user_id, None, "stocktake_forbidden")
        return [flex.text_message("⛔ " + ST_APPROVE_FORBIDDEN_MSG)]
    try:
        st = await db.approve_stocktake(cid, actor, source="line", line_user_id=line_user_id)
    except db.StockTakeError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _log(f"[postback] stocktake approve {cid}", user, line_user_id, None, "stocktake_approved")
    n = sum(1 for a in (st.get("adjustments") or []) if a.get("change"))
    return [flex.stocktake_card(st, await _st_buttons(st, user, s),
                                headline=f"✅ อนุมัติ {cid} และปรับยอดแล้ว {n} รายการ")]

# UO-17: must run after every request model (e.g. ScanReceiveRequest) is defined

# ------------------------------------------------------------------ UO-22: suppliers / PO / incoming stock / cost & margin
PO_ACTS = ("por",)
PO_TTL_SECONDS = 600
PO_RECEIVE_FORBIDDEN_MSG = "รับสินค้าจากใบสั่งซื้อได้เฉพาะผู้ดูแลระบบ (admin) และพนักงานคลัง"
PO_ADMIN_ONLY_MSG = "จัดการใบสั่งซื้อ/ซัพพลายเออร์ได้เฉพาะผู้ดูแลระบบ (admin)"
COST_FORBIDDEN_MSG = "บัญชีของคุณไม่มีสิทธิ์ดู/แก้ไขต้นทุน (ผู้ดูแลระบบต้องเปิดสิทธิ์ ดูต้นทุน/กำไร ให้)"


def po_caps(user: dict[str, Any] | None, can_cost: bool = False) -> dict[str, bool]:
    role = (user or {}).get("role")
    active = bool(user) and bool(user.get("is_active", True))
    admin = active and role == "admin"
    manage = active and permissions.can(user, "po.manage")
    return {"canView": active and permissions.can(user, "po.view"), "canManage": manage,
            "canReceive": active and permissions.can(user, "po.receive"),
            "canViewCost": bool(can_cost) or admin, "canManageSuppliers": manage}


async def _uo22_session_user(request: Request) -> dict[str, Any]:
    return await _logistics_session_user(request)


def _po_sig(secret: str, *parts: Any) -> str:
    msg = "uo22:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def po_postback(secret: str, act: str, user_id: int, po_id: str, lines: list[dict[str, Any]],
                now: int | None = None) -> str:
    """lines: [{'sku','qty','received_before'}]; encoded compactly and signed (10 min)."""
    exp = (int(time.time()) if now is None else now) + PO_TTL_SECONDS
    enc = ";".join(f"{x['sku']}|{int(x['qty'])}|{int(x['received_before'])}" for x in lines)
    sig = _po_sig(secret, act, user_id, exp, po_id, enc)
    return urlencode({"act": act, "u": user_id, "e": exp, "i": po_id, "l": enc, "s": sig})


def _po_decode_lines(enc: str) -> list[dict[str, Any]] | None:
    out = []
    try:
        for part in [x for x in enc.split(";") if x]:
            sku, qty, before = part.rsplit("|", 2)
            out.append({"sku": sku, "qty": int(qty), "received_before": int(before)})
    except Exception:
        return None
    return out


async def _attach_costs(items: list[dict[str, Any]], id_key: str, price_key: str) -> None:
    costs = await db.latest_costs()
    for it in items:
        try:
            c = costs.get(int(it.get(id_key)))
        except Exception:
            c = None
        cp = db._uo22_num((c or {}).get("cost_price"))
        m, pct = db.cost_margin(it.get(price_key), cp)
        it["cost_price"] = cp
        it["margin"] = m
        it["margin_pct"] = pct
        if c:
            it["cost_method"] = c.get("method")
            it["cost_updated_at"] = c.get("updated_at")


def _fmt_eta_th(v: Any) -> str:
    s = str(v or "")
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    return s


async def _attach_incoming_eta(items: list[dict[str, Any]]) -> None:
    try:
        eta = await db.incoming_eta_map()
        whs = {w["code"]: int(w["id"]) for w in await db.list_warehouses()}
    except Exception:
        return
    for it in items:
        wid = whs.get(it.get("warehouse_code"))
        e = eta.get((int(it.get("product_id")), wid)) if wid is not None and it.get("product_id") is not None else None
        it["incoming_eta"] = e
        it["incoming_eta_display"] = _fmt_eta_th(e) if e else None


async def _incoming_note(product_id: int, stock: list[dict[str, Any]],
                         allowed_wh_ids: set[int] | None = None) -> str | None:
    try:
        total_in = sum(int(r.get("incoming_qty") or 0) for r in stock)
        etas = await db.incoming_eta_for_product(product_id)
        if allowed_wh_ids is not None:
            etas = {wid: e for wid, e in etas.items() if int(wid) in allowed_wh_ids}
    except Exception:
        return None
    if total_in <= 0 and not etas:
        return None
    parts = []
    by_wh = {int(r["warehouse_id"]): r for r in stock if r.get("warehouse_id") is not None}
    for wid, e in sorted(etas.items(), key=lambda kv: kv[1]):
        r = by_wh.get(wid)
        if r is not None and int(r.get("incoming_qty") or 0) <= 0:
            continue
        parts.append(f"{(r or {}).get('code') or wid} {_fmt_eta_th(e)}")
    txt = f"🚚 กำลังเข้า {total_in}"
    if parts:
        txt += " · คาดว่าจะได้รับ: " + ", ".join(parts[:5])
    return txt


def _po_item_out(po: dict[str, Any], show_cost: bool, detail: bool = True) -> dict[str, Any]:
    items = []
    total_cost = 0.0
    have_cost = False
    ordered_total = received_total = 0
    for i in po.get("items") or []:
        ordered = int(i.get("ordered_qty") or 0)
        received = int(i.get("received_qty") or 0)
        ordered_total += ordered
        received_total += received
        row = {"product_id": i.get("product_id"), "sku": i.get("sku"), "name": i.get("name"),
               "unit": i.get("unit") or "ชิ้น", "ordered_qty": ordered, "received_qty": received,
               "remaining_qty": max(0, ordered - received), "note": i.get("note")}
        if show_cost:
            row["unit_cost"] = i.get("unit_cost")
            if i.get("unit_cost") is not None:
                total_cost += float(i["unit_cost"]) * ordered
                have_cost = True
        items.append(row)
    out = {"po_id": po.get("po_id"), "supplier_id": po.get("supplier_id"), "supplier_name": po.get("supplier_name"),
           "warehouse_code": po.get("warehouse_code"), "warehouse_name": po.get("warehouse_name"),
           "eta_date": po.get("eta_date"), "eta_display": _fmt_eta_th(po.get("eta_date")) if po.get("eta_date") else None,
           "status": po.get("status"), "status_label": db.PO_STATUS_TH.get(po.get("status"), po.get("status")),
           "note": po.get("note"), "items": items, "item_count": len(items),
           "ordered_total": ordered_total, "received_total": received_total,
           "remaining_total": max(0, ordered_total - received_total),
           "created_at": po.get("created_at"), "created_at_display": _uo21_time(po.get("created_at")),
           "updated_at": po.get("updated_at"), "updated_at_display": _uo21_time(po.get("updated_at")),
           "created_by": po.get("created_by")}
    if show_cost:
        out["total_cost"] = round(total_cost, 2) if have_cost else None
    if detail:
        out["history"] = [{"at": h.get("at"), "at_display": _uo21_time(h.get("at")), "event": h.get("event"),
                           "status": h.get("status"), "from_status": h.get("from_status"),
                           "lines": h.get("lines"), "by": h.get("by"), "source": h.get("source")}
                          for h in po.get("history") or []]
        out["receipts"] = [{"seq": r.get("seq"), "at": r.get("at"), "at_display": _uo21_time(r.get("at")),
                            "by": r.get("by"), "source": r.get("source"), "note": r.get("note"),
                            "lines": [{"sku": x.get("sku"), "qty": x.get("qty")} for x in r.get("lines") or []]}
                           for r in po.get("receipts") or []]
    return out


def _supplier_out(s: dict[str, Any]) -> dict[str, Any]:
    return {k: s.get(k) for k in ("supplier_id", "name", "contact_name", "phone", "email", "lead_time_days",
                                  "payment_terms", "note", "is_active", "created_at", "updated_at", "updated_by")}


class SupplierRequest(BaseModel):
    name: str | None = Field(default=None, max_length=300)
    contact_name: str | None = Field(default=None, max_length=300)
    phone: str | None = Field(default=None, max_length=100)
    email: str | None = Field(default=None, max_length=300)
    lead_time_days: Any = None
    payment_terms: str | None = Field(default=None, max_length=300)
    note: str | None = Field(default=None, max_length=600)
    is_active: bool | None = None


class PoItemRequest(BaseModel):
    sku: str | None = Field(default=None, max_length=128)
    product_id: int | None = None
    ordered_qty: Any = None
    unit_cost: Any = None
    note: str | None = Field(default=None, max_length=400)


class PoRequest(BaseModel):
    branch_code: str | None = None
    supplier_id: str | None = Field(default=None, max_length=32)
    supplier_name: str | None = Field(default=None, max_length=300)
    warehouse_code: str | None = Field(default=None, max_length=32)
    eta_date: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=600)
    items: list[PoItemRequest] | None = None


class PoReceiveLine(BaseModel):
    sku: str | None = Field(default=None, max_length=128)
    product_id: int | None = None
    qty: Any = None


class PoReceiveRequest(BaseModel):
    confirm: bool = False
    items: list[PoReceiveLine] | None = None
    note: str | None = Field(default=None, max_length=400)


class PoCancelRequest(BaseModel):
    note: str | None = Field(default=None, max_length=400)


class CostRequest(BaseModel):
    cost_price: Any = None


def _po_fields(payload: PoRequest, can_cost: bool) -> dict[str, Any]:
    d = payload.model_dump(exclude_unset=True)
    if "items" in d and d["items"] is not None:
        items = []
        for it in d["items"]:
            it = dict(it)
            if not can_cost:
                it.pop("unit_cost", None)  # users without cost permission cannot set unit cost
            items.append(it)
        d["items"] = items
    return d



async def _uo22_require_admin(request: Request) -> dict[str, Any]:
    user = await _logistics_session_user(request)
    await permissions.ensure_loaded()
    if not permissions.can(user, "po.manage"):
        raise _admin_error(403, PO_ADMIN_ONLY_MSG)
    return user

def _register_uo22(app: FastAPI) -> None:
    @app.get("/admin/po", response_class=HTMLResponse)
    async def admin_po_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-po.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/admin/po/me")
    async def po_me(request: Request) -> JSONResponse:
        user = await _uo22_session_user(request)
        cc = await db.can_view_cost(user)
        perms = await db.get_product_permissions(int(user["id"]), user["role"])
        whs = await db.list_warehouses()
        sups = await db.list_suppliers(include_inactive=False)
        await permissions.ensure_loaded()
        return JSONResponse({
            "ok": True, "user": {"id": user["id"], "username": user["username"], "full_name": user["full_name"],
                                 "role": user["role"], "groupLabel": permissions.user_group_label(user)},
            "isAdmin": user["role"] == "admin", "canViewCost": cc, "caps": po_caps(user, cc),
            "canManageProducts": bool(perms["can_edit_products"] or perms["can_delete_products"]),
            "canManageLogistics": await db.can_manage_logistics(user),
            "canManageOcr": await db.can_manage_ocr(user),
            "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]), "groupLabel": permissions.user_group_label(user),
            "warehouses": [{"code": w["code"], "name": w["name"]} for w in whs],
            "suppliers": [_supplier_out(x) for x in sups], "statuses": db.PO_STATUS_TH,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/po/lookup")
    async def po_lookup(request: Request, code: str = "") -> JSONResponse:
        await _uo22_session_user(request)
        q = (code or "").strip()
        if not q or len(q) > 128:
            raise _admin_error(400, "กรุณาระบุรหัสสินค้า (SKU)")
        product, _m = await db.find_product_for_scan(q)
        if product is None:
            raise _admin_error(404, f"ไม่พบรหัสสินค้า {q}")
        return JSONResponse({"ok": True, "product": {"id": int(product["id"]), "sku": product["sku"],
                                                     "name": product["name"], "unit": product.get("unit") or "ชิ้น"}},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/suppliers")
    async def suppliers_list(request: Request, include_inactive: bool = True) -> JSONResponse:
        user = await _uo22_session_user(request)
        rows = await db.list_suppliers(include_inactive=include_inactive)
        return JSONResponse({"ok": True, "items": [_supplier_out(x) for x in rows],
                             "canManage": user["role"] == "admin"}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/suppliers")
    async def suppliers_create(payload: SupplierRequest, request: Request) -> JSONResponse:
        me = await _uo22_require_admin(request)
        _check_admin_csrf(request)
        try:
            st = await db.save_supplier(payload.model_dump(exclude_unset=True), me)
        except db.PoError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "supplier": _supplier_out(st)}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/suppliers/{supplier_id}")
    async def suppliers_update(supplier_id: str, payload: SupplierRequest, request: Request) -> JSONResponse:
        me = await _uo22_require_admin(request)
        _check_admin_csrf(request)
        try:
            st = await db.save_supplier(payload.model_dump(exclude_unset=True), me, supplier_id=supplier_id)
        except db.PoError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "supplier": _supplier_out(st)}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/po")
    async def po_list_api(request: Request, status: str | None = None, q: str | None = None, branch: str | None = None) -> JSONResponse:
        user = await _uo22_session_user(request)
        await branches.ensure_loaded()
        if status and status not in ("all", "incoming") and status not in db.PO_STATUSES:
            raise _admin_error(400, "สถานะไม่ถูกต้อง")
        cc = await db.can_view_cost(user)
        rows, counts = await db.list_pos(status, (q or "")[:100])
        rows = branches.filter_records_by_branch(rows, user, branch)
        _, wh_codes = await _sales_warehouse_scope(user)
        if wh_codes is not None:
            rows = [r for r in rows if str(r.get("warehouse_code") or "").upper() in wh_codes]
            counts = {k: 0 for k in counts}
            for r in rows:
                st_k = str(r.get("status") or "")
                if st_k in counts:
                    counts[st_k] += 1
            if "all" in counts:
                counts["all"] = len(rows)
        return JSONResponse({"ok": True, "items": [_po_item_out(r, cc, detail=False) for r in rows[:500]],
                             "counts": counts, "caps": po_caps(user, cc), "canViewCost": cc,
                             "statuses": db.PO_STATUS_TH}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/po")
    async def po_create_api(payload: PoRequest, request: Request) -> JSONResponse:
        me = await _uo22_require_admin(request)
        _check_admin_csrf(request)
        po_data = _po_fields(payload, True)
        po_data["branch_code"] = await _resolve_create_branch(me, getattr(payload, "branch_code", None))
        try:
            st = await db.create_po(po_data, me)
        except db.PoError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "po": _po_item_out(st, True)}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/export/po")
    async def export_po(request: Request, format: str | None = "csv", status: str | None = None,
                        q: str | None = None) -> Response:
        user = await _uo22_session_user(request)
        cc = await db.can_view_cost(user)
        rows, _c = await db.list_pos(status, (q or "")[:100])
        _, wh_codes = await _sales_warehouse_scope(user)
        if wh_codes is not None:
            rows = [r for r in rows if str(r.get("warehouse_code") or "").upper() in wh_codes]
        headers = ["เลขที่ใบสั่งซื้อ", "สถานะ", "ซัพพลายเออร์", "คลัง", "วันที่คาดว่าจะได้รับ", "SKU", "ชื่อสินค้า",
                   "จำนวนสั่ง", "รับแล้ว", "คงเหลือรับ", "หน่วย"]
        if cc:
            headers += ["ต้นทุน/หน่วย (บาท)", "มูลค่า (บาท)"]
        headers += ["หมายเหตุ", "สร้างเมื่อ (เวลาไทย UTC+7)", "ผู้สร้าง"]
        out = []
        for po in rows:
            for i in po.get("items") or [{}]:
                ordered = int(i.get("ordered_qty") or 0)
                received = int(i.get("received_qty") or 0)
                line: list[Any] = [po.get("po_id"), db.PO_STATUS_TH.get(po.get("status"), po.get("status")),
                                   po.get("supplier_name") or "", f"{po.get('warehouse_name') or ''} ({po.get('warehouse_code')})",
                                   po.get("eta_date") or "", i.get("sku") or "", i.get("name") or "", ordered, received,
                                   max(0, ordered - received), i.get("unit") or ""]
                if cc:
                    uc = i.get("unit_cost")
                    line += ["" if uc is None else uc, "" if uc is None else round(float(uc) * ordered, 2)]
                line += [po.get("note") or "", _uo21_time(po.get("created_at")) or "", po.get("created_by") or ""]
                out.append(line)
        return _export_response(format, "purchase-orders", "ใบสั่งซื้อ", headers, out)

    @app.get("/api/admin/po/{po_id}")
    async def po_get_api(po_id: str, request: Request) -> JSONResponse:
        user = await _uo22_session_user(request)
        po = await db.get_po(po_id)
        if not po:
            raise _admin_error(404, "ไม่พบใบสั่งซื้อนี้")
        await _require_branch(user, po.get("branch_code"), "view")
        cc = await db.can_view_cost(user)
        return JSONResponse({"ok": True, "po": _po_item_out(po, cc), "caps": po_caps(user, cc), "canViewCost": cc},
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/po/{po_id}")
    async def po_update_api(po_id: str, payload: PoRequest, request: Request) -> JSONResponse:
        me = await _uo22_require_admin(request)
        _check_admin_csrf(request)
        try:
            st = await db.update_draft_po(po_id, _po_fields(payload, True), me)
        except db.PoError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "po": _po_item_out(st, True)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/po/{po_id}/order")
    async def po_order_api(po_id: str, request: Request) -> JSONResponse:
        me = await _uo22_require_admin(request)
        _check_admin_csrf(request)
        try:
            st = await db.order_po(po_id, me)
        except db.PoError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "po": _po_item_out(st, True)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/po/{po_id}/receive")
    async def po_receive_api(po_id: str, payload: PoReceiveRequest, request: Request) -> JSONResponse:
        user = await _uo22_session_user(request)
        _check_admin_csrf(request)
        if not po_caps(user)["canReceive"]:
            raise _admin_error(403, PO_RECEIVE_FORBIDDEN_MSG)
        if not payload.confirm:
            raise _admin_error(400, "กรุณายืนยันการรับสินค้า (confirm) ก่อนบันทึก")
        lines = None
        if payload.items is not None:
            lines = [x.model_dump() for x in payload.items]
        try:
            st = await db.receive_po(po_id, lines, user, source="web", note=payload.note)
        except db.PoError as exc:
            raise _admin_error(exc.status, exc.message) from None
        except db.RmaError as exc:
            raise _admin_error(exc.status, "ยอดคงเหลือหลังรับเข้าสูงเกินกว่าที่ระบบรองรับ") from None
        cc = await db.can_view_cost(user)
        return JSONResponse({"ok": True, "po": _po_item_out(st, cc),
                             "received": [{"sku": x["sku"], "qty": x["qty"]} for x in st.get("_received") or []]},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/po/{po_id}/cancel")
    async def po_cancel_api(po_id: str, request: Request, payload: PoCancelRequest | None = None) -> JSONResponse:
        me = await _uo22_require_admin(request)
        _check_admin_csrf(request)
        try:
            st = await db.cancel_po(po_id, me, note=(payload.note if payload else None))
        except db.PoError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "po": _po_item_out(st, True)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/catalog/{product_id}/cost")
    async def catalog_set_cost(product_id: int, payload: CostRequest, request: Request) -> JSONResponse:
        user = await _uo22_session_user(request)
        _check_admin_csrf(request)
        if not await db.can_view_cost(user):
            raise _admin_error(403, COST_FORBIDDEN_MSG)
        if payload.cost_price in (None, ""):
            raise _admin_error(400, "กรุณาระบุต้นทุน")
        try:
            st = await db.set_manual_cost(product_id, payload.cost_price, user)
        except db.PoError as exc:
            raise _admin_error(exc.status, exc.message) from None
        except (TypeError, ValueError):
            raise _admin_error(400, "ต้นทุนต้องเป็นตัวเลข") from None
        product = await db.get_product_admin(product_id)
        item = _catalog_item(product) if product else {"id": product_id}
        await _attach_costs([item], "id", "sale_price")
        return JSONResponse({"ok": True, "product": item, "cost": {"cost_price": st["cost_price"],
                                                                   "method": st["method"]}},
                            headers={"Cache-Control": "no-store"})


# ---------------------------- UO-22 LINE
async def po_list_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                           s: Settings) -> list[dict[str, Any]]:
    _, wh_codes = await _sales_warehouse_scope(user)
    if wh_codes is not None and not wh_codes:
        return [flex.text_message(SALES_NO_WAREHOUSE_MSG)]
    cc = await db.can_view_cost(user)
    if getattr(cmd, "query", ""):
        po = await db.get_po(cmd.query)
        rows = [po] if po else []
    else:
        rows, _c = await db.list_pos("incoming")
    if wh_codes is not None:
        rows = [r for r in rows if str(r.get("warehouse_code") or "").upper() in wh_codes]
    await _log(raw, user, line_user_id, None, "po_list_view")
    if not rows:
        return [flex.text_message("🛒 ยังไม่มีใบสั่งซื้อที่สั่งซื้อแล้ว/รับบางส่วน (ของกำลังเข้า)\n"
                                  "สร้างและสั่งซื้อใบสั่งซื้อได้ที่หน้าเว็บ /admin/po")]
    btns: dict[str, list[dict[str, Any]]] = {}
    if permissions.can(user, "po.receive"):
        for po in rows[:10]:
            if po.get("status") in db.PO_ACTIVE_STATUSES:
                btns[str(po["po_id"])] = [flex._ocr_btn("📥 รับสินค้า PO นี้", text=f"รับpo {po['po_id']}")]
    btns = {k: [b for b in v if b] for k, v in btns.items()}
    head = f"🛒 ของกำลังเข้า / ใบสั่งซื้อที่ยังรับไม่ครบ {len(rows)} ใบ"
    if permissions.can(user, "po.receive"):
        head += "\nรับสินค้า: พิมพ์  รับpo <PO-...> [SKU] [จำนวน]  แล้วกดยืนยัน"
    return [flex.text_message(head), flex.po_list_carousel(rows, show_cost=cc, show_supplier=True, buttons_by_id=btns)]


async def po_receive_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                              s: Settings) -> list[dict[str, Any]]:
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    if not permissions.can(user, "po.receive"):
        await _log(raw, user, line_user_id, None, "po_receive_forbidden")
        return [flex.text_message("⛔ " + PO_RECEIVE_FORBIDDEN_MSG)]
    po = await db.get_po(str(cmd.ref_no or ""))
    if not po:
        return [flex.text_message(f"ไม่พบใบสั่งซื้อ {cmd.ref_no}")]
    if po.get("status") not in db.PO_ACTIVE_STATUSES:
        return [flex.text_message(f"ใบสั่งซื้อ {po['po_id']} มีสถานะ \"{db.PO_STATUS_TH.get(po.get('status'))}\" รับสินค้าไม่ได้")]
    items = po.get("items") or []
    open_items = [i for i in items if db.po_item_remaining(i) > 0]
    sku = (cmd.sku or "").strip()
    if sku:
        it = next((i for i in items if str(i["sku"]).upper() == sku.upper()), None)
        if not it:
            return [flex.text_message(f"ไม่พบสินค้า {sku} ในใบสั่งซื้อ {po['po_id']}")]
        targets = [it]
    elif len(open_items) == 1:
        targets = open_items
    else:
        lines = [f"ใบสั่งซื้อ {po['po_id']} มีหลายรายการ กรุณาระบุ SKU:"]
        lines += [f"• รับpo {po['po_id']} {i['sku']} {db.po_item_remaining(i)}  (เหลือรับ {db.po_item_remaining(i)})"
                  for i in open_items]
        lines.append(f"หรือรับทั้งหมดที่เหลือ: เปิดหน้าเว็บ /admin/po")
        return [flex.text_message("\n".join(lines))]
    confirm = []
    for it in targets:
        rem = db.po_item_remaining(it)
        qty = int(cmd.qty or 0) or rem
        if qty <= 0:
            return [flex.text_message(f"{it['sku']} รับครบแล้ว")]
        if qty > rem:
            return [flex.text_message(f"⚠️ รับเกินจำนวนที่สั่งไม่ได้: {it['sku']} เหลือรับได้อีก {rem}")]
        confirm.append({"sku": it["sku"], "qty": qty, "unit": it.get("unit"),
                        "received_before": int(it.get("received_qty") or 0)})
    data = po_postback(s.action_signing_secret, "por", int(user["id"]), str(po["po_id"]), confirm)
    btn = flex._ocr_btn("✅ ยืนยันรับสินค้า", data=data, style="primary", color=flex.BRAND)
    cancel = flex._ocr_btn("ยกเลิก", text="ของกำลังเข้า")
    cc = await db.can_view_cost(user)
    await _log(raw, user, line_user_id, None, "po_receive_preview")
    return [flex.po_card(po, show_cost=cc, buttons=[b for b in (btn, cancel) if b], confirm_lines=confirm)]


async def handle_po_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                             line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    invalid = "ปุ่มนี้ไม่ถูกต้อง กรุณาพิมพ์  รับpo  ใหม่"
    uid_ = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    pid = (params.get("i") or [""])[0]
    enc = (params.get("l") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if uid_ is None or exp is None or not pid or not enc:
        return [flex.text_message(invalid)]
    if not hmac.compare_digest(sig, _po_sig(s.action_signing_secret, act, uid_, exp, pid, enc)):
        return [flex.text_message(invalid)]
    if uid_ != user["id"]:
        return [flex.text_message("ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message("⌛ ปุ่มนี้หมดอายุแล้ว (เกิน 10 นาที) กรุณาพิมพ์  รับpo  ใหม่")]
    live = await db.get_user_by_id(int(user["id"])) or user
    if not permissions.can(live, "po.receive"):
        await _log("[postback] po receive denied", user, line_user_id, None, "po_receive_forbidden")
        return [flex.text_message("⛔ " + PO_RECEIVE_FORBIDDEN_MSG)]
    lines = _po_decode_lines(enc)
    if not lines:
        return [flex.text_message(invalid)]
    expected = {x["sku"]: x["received_before"] for x in lines}
    try:
        st = await db.receive_po(pid, [{"sku": x["sku"], "qty": x["qty"]} for x in lines], live, source="line",
                                 line_user_id=line_user_id, expected=expected)
    except db.PoError as exc:
        cur = await db.get_po(pid)
        msgs = [flex.text_message("⚠️ " + exc.message)]
        if cur:
            msgs.append(flex.po_card(cur, show_cost=await db.can_view_cost(live)))
        return msgs
    got = ", ".join(f"{x['sku']} x{x['qty']}" for x in st.get("_received") or [])
    await _log(f"[postback] po receive {pid}: {got}", live, line_user_id, None, "po_received")
    head = f"✅ รับสินค้าเข้าคลัง {st.get('warehouse_code')} จาก {pid}: {got}\nสถานะ: {db.PO_STATUS_TH.get(st.get('status'))}"
    return [flex.po_card(st, show_cost=await db.can_view_cost(live), headline=head)]




# ================================================================== UO-23: B2B CRM / AR aging, bulk import, backup export
AR_FORBIDDEN_MSG = "ข้อมูลลูกค้าโครงการและบิลค้างชำระ (ลูกหนี้) ดูได้เฉพาะผู้ดูแลระบบ (admin) และฝ่ายขาย"
AR_ADMIN_ONLY_MSG = "บันทึก/แก้ไขข้อมูลลูกหนี้ (สร้างบิล รับชำระ ยกเลิกบิล จัดการลูกค้า) ได้เฉพาะผู้ดูแลระบบ (admin)"
IMPORT_ADMIN_ONLY_MSG = "นำเข้าสินค้าจาก CSV/Excel ได้เฉพาะผู้ดูแลระบบ (admin)"
BACKUP_ADMIN_ONLY_MSG = "สำรองข้อมูลทั้งหมดได้เฉพาะผู้ดูแลระบบ (admin)"
IMPORT_PREVIEW_TTL = 15 * 60
_IMPORT_PREVIEWS: dict[str, dict[str, Any]] = {}


def ar_caps(user: dict[str, Any] | None) -> dict[str, bool]:
    active = bool(user) and bool(user.get("is_active", True))
    manage = active and permissions.can(user, "ar.manage")
    return {"canView": active and (permissions.can(user, "ar.view") or manage), "canManage": manage}


async def _ar_view_user(request: Request) -> dict[str, Any]:
    user = await _logistics_session_user(request)
    if not ar_caps(user)["canView"]:
        raise _admin_error(403, AR_FORBIDDEN_MSG)
    return user


async def _ar_manage_user(request: Request) -> dict[str, Any]:
    user = await _ar_view_user(request)
    _check_admin_csrf(request)
    if not ar_caps(user)["canManage"]:
        raise _admin_error(403, AR_ADMIN_ONLY_MSG)
    return user


def _ar_customer_out(c: dict[str, Any]) -> dict[str, Any]:
    bc = branches.normalize_branch_code(c.get("branch_code"))
    out = {k: c.get(k) for k in ("customer_id", "company_name", "project_name", "contact_name", "phone", "email",
                                 "tax_id", "address", "credit_limit", "payment_terms_days", "note", "is_active",
                                 "outstanding_balance", "credit_available", "over_credit", "invoice_count",
                                 "created_at", "updated_at", "updated_by")}
    out["created_at_display"] = _uo21_time(c.get("created_at"))
    out["branch_code"] = bc
    out["branch_name"] = branches.branch_label(bc)
    out["updated_at_display"] = _uo21_time(c.get("updated_at"))
    return out


def _ar_invoice_out(v: dict[str, Any]) -> dict[str, Any]:
    bc = branches.normalize_branch_code(v.get("branch_code"))
    out = {k: v.get(k) for k in ("invoice_id", "customer_id", "company_name", "project_name", "ref_no", "invoice_no",
                                 "installment_label", "issue_date", "due_date", "amount", "paid_amount", "remaining",
                                 "status", "status_label", "aging_bucket", "aging_label", "days_overdue", "note",
                                 "created_by", "cancel_note")}
    out["created_at_display"] = _uo21_time(v.get("created_at"))
    pays = []
    for p in v.get("payments") or []:
        q = dict(p)
        q["recorded_at_display"] = _uo21_time(p.get("recorded_at"))
        pays.append(q)
    out["payments"] = pays
    if "_credit" in v:
        out["credit"] = v["_credit"]
    out["branch_code"] = bc
    out["branch_name"] = branches.branch_label(bc)
    out["branch"] = branches.branch_print_info(bc)
    if "_payment" in v:
        out["payment"] = v["_payment"]
    return out


def _ar_filter_invoices(rows: list[dict[str, Any]], status: str | None, bucket: str | None,
                        customer_id: str | None, q: str | None) -> list[dict[str, Any]]:
    out = rows
    if status and status != "all":
        if status == "open":
            out = [r for r in out if r["status"] in ("unpaid", "partial")]
        else:
            out = [r for r in out if r["status"] == status]
    if bucket and bucket != "all":
        if bucket == "overdue":
            out = [r for r in out if r.get("aging_bucket") in ("overdue_1_30", "overdue_31_60", "overdue_61_plus")]
        else:
            out = [r for r in out if r.get("aging_bucket") == bucket]
    if customer_id:
        cid = customer_id.strip().upper()
        out = [r for r in out if r.get("customer_id") == cid]
    if q and q.strip():
        t = q.strip().lower()
        out = [r for r in out if t in " ".join(str(r.get(k) or "") for k in (
            "invoice_id", "invoice_no", "ref_no", "installment_label", "company_name", "project_name",
            "customer_id", "note")).lower()]
    return out


class CustomerRequest(BaseModel):
    branch_code: str | None = None
    company_name: str | None = Field(default=None, max_length=300)
    project_name: str | None = Field(default=None, max_length=300)
    contact_name: str | None = Field(default=None, max_length=300)
    phone: str | None = Field(default=None, max_length=100)
    email: str | None = Field(default=None, max_length=300)
    tax_id: str | None = Field(default=None, max_length=60)
    address: str | None = Field(default=None, max_length=800)
    credit_limit: Any = None
    payment_terms_days: Any = None
    note: str | None = Field(default=None, max_length=800)
    is_active: bool | None = None


class ArInvoiceRequest(BaseModel):
    branch_code: str | None = None
    customer_id: str | None = Field(default=None, max_length=32)
    ref_no: str | None = Field(default=None, max_length=150)
    invoice_no: str | None = Field(default=None, max_length=150)
    installment_label: str | None = Field(default=None, max_length=300)
    issue_date: str | None = Field(default=None, max_length=32)
    due_date: str | None = Field(default=None, max_length=32)
    amount: Any = None
    note: str | None = Field(default=None, max_length=800)


class ArPaymentRequest(BaseModel):
    amount: Any = None
    payment_date: str | None = Field(default=None, max_length=32)
    method: str | None = Field(default=None, max_length=30)
    bank_ref: str | None = Field(default=None, max_length=150)
    ocr_scan_id: str | None = Field(default=None, max_length=40)
    note: str | None = Field(default=None, max_length=800)
    confirm: bool = True


class ArCancelRequest(BaseModel):
    note: str | None = Field(default=None, max_length=400)


class ImportPreviewRequest(BaseModel):
    filename: str | None = Field(default=None, max_length=255)
    data_base64: str | None = None


class ImportCommitRequest(BaseModel):
    token: str | None = Field(default=None, max_length=128)


def _import_prune() -> None:
    now = time.time()
    for k in [k for k, v in _IMPORT_PREVIEWS.items() if v["expires"] < now]:
        _IMPORT_PREVIEWS.pop(k, None)
    if len(_IMPORT_PREVIEWS) > 50:
        for k in sorted(_IMPORT_PREVIEWS, key=lambda k: _IMPORT_PREVIEWS[k]["expires"])[:len(_IMPORT_PREVIEWS) - 50]:
            _IMPORT_PREVIEWS.pop(k, None)


def _import_row_out(r: dict[str, Any]) -> dict[str, Any]:
    return {"row": r["row"], "sku": r["sku"], "name": r.get("name"), "action": r["action"], "errors": r["errors"],
            "changes": {k: {"old": v[0], "new": v[1], "label": db.IMPORT_FIELD_TH.get(k, k)}
                        for k, v in (r.get("changes") or {}).items()}}


def build_backup_zip(data: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    import io
    import zipfile
    from datetime import datetime

    now = datetime.now(_bkk_tz())
    events = data.get("business_events") or []
    by_type: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        d = e.get("data")
        if isinstance(d, dict):
            by_type.setdefault(str(e.get("response_type")), []).append(dict(d, _event_id=e["id"], _logged_at=e["created_at"]))

    def latest(rt: str, key: str) -> list[dict[str, Any]]:
        m: dict[str, dict[str, Any]] = {}
        for d in by_type.get(rt, []):
            if d.get(key):
                m[str(d[key])] = d
        return list(m.values())

    csvs: dict[str, bytes] = {}
    prods = {int(p["id"]): p for p in data.get("products") or []}
    inv_rows = []
    for i in data.get("inventory") or []:
        p = prods.get(int(i.get("product_id") or 0), {})
        inv_rows.append([i.get("sku"), p.get("name"), i.get("warehouse_code"), i.get("on_hand_qty"),
                         i.get("reserved_qty"), i.get("incoming_qty"), i.get("available_qty"), p.get("unit")])
    csvs["csv/inventory.csv"] = exports.to_csv(
        ["SKU", "ชื่อสินค้า", "คลัง", "คงเหลือ", "จอง", "กำลังเข้า", "พร้อมขาย", "หน่วย"], inv_rows)
    csvs["csv/movements.csv"] = exports.to_csv(
        ["ID", "เวลา", "SKU", "คลัง", "ประเภท", "จำนวนเปลี่ยนแปลง", "เอกสาร", "หมายเหตุ", "ผู้ทำรายการ"],
        [[m.get("id"), m.get("created_at"), m.get("sku"), m.get("warehouse_code"), m.get("movement_type"),
          m.get("qty_change"), m.get("ref_no"), m.get("note"), m.get("created_by_username")]
         for m in data.get("stock_movements") or []])
    pays: dict[str, float] = {}
    for p in by_type.get(db.AR_PAYMENT_EVENT, []):
        pays[str(p.get("invoice_id"))] = pays.get(str(p.get("invoice_id")), 0.0) + float(p.get("amount") or 0)
    custs = {c.get("customer_id"): c for c in latest(db.CUSTOMER_EVENT, "customer_id")}
    ar_rows = []
    for inv in latest(db.AR_INVOICE_EVENT, "invoice_id"):
        amt = float(inv.get("amount") or 0)
        paid = round(pays.get(str(inv.get("invoice_id")), 0.0), 2)
        st = inv.get("status")
        if st != "cancelled":
            st = "paid" if paid >= amt - 0.004 else ("partial" if paid > 0 else "unpaid")
        c = custs.get(inv.get("customer_id")) or {}
        ar_rows.append([inv.get("invoice_id"), inv.get("invoice_no"), inv.get("customer_id"), c.get("company_name"),
                        c.get("project_name"), inv.get("ref_no"), inv.get("installment_label"), inv.get("issue_date"),
                        inv.get("due_date"), amt, paid, 0 if st in ("paid", "cancelled") else round(amt - paid, 2),
                        db.AR_STATUS_TH.get(st, st)])
    csvs["csv/ar_invoices.csv"] = exports.to_csv(
        ["รหัสบิล", "เลขที่ใบแจ้งหนี้", "รหัสลูกค้า", "บริษัท", "โครงการ", "เอกสารอ้างอิง", "งวด", "วันที่ออกบิล",
         "วันครบกำหนด", "ยอดบิล", "ชำระแล้ว", "คงค้าง", "สถานะ"], ar_rows)
    acct = by_type.get(db.ACCOUNTING_EVENT, [])
    csvs["csv/accounting.csv"] = exports.to_csv(
        ["รหัสรายการ", "วันที่", "ประเภท", "รับ/จ่าย", "คู่ค้า", "เลขเอกสาร", "ยอดรวม", "สแกนอ้างอิง"],
        [[a.get("entry_id"), a.get("doc_date") or a.get("created_at"), a.get("doc_type"), a.get("direction"),
          a.get("party_name"), a.get("ref_no"), a.get("total"), a.get("scan_id")] for a in acct])

    files: dict[str, bytes] = {}
    for name in ("products", "categories", "warehouses", "inventory", "stock_movements", "reservations",
                 "users_public", "product_images", "user_warehouses", "business_events"):
        files[f"{name}.json"] = json.dumps(data.get(name) or [], ensure_ascii=False, indent=1, default=str).encode()
    files.update(csvs)
    manifest = {
        "app": "line-stock-bot", "backup_format_version": 1, "schema": "001_schema.sql (11 tables, unchanged)",
        "created_at_bangkok": now.isoformat(timespec="seconds"), "timezone": "Asia/Bangkok (UTC+7)",
        "row_counts": {k: len(v) for k, v in files.items()},
        "business_event_counts": {k: len(v) for k, v in sorted(by_type.items())},
        "included": ["products, categories, warehouses, inventory, stock_movements, reservations, product_images",
                     "users_public: เฉพาะ id, username, full_name, role, is_active",
                     "user_warehouses: สิทธิ์รายคลัง",
                     "business_events: เหตุการณ์ธุรกิจจาก chatbot_logs (ซัพพลายเออร์, PO, ต้นทุน, จัดส่ง, สแกนเอกสาร, "
                     "บัญชี, รับคืน, นับสต็อก, ลูกค้าโครงการ, บิลลูกหนี้/รับชำระ, นำเข้าข้อมูล, สิทธิ์ผู้ใช้)"],
        "excluded_sensitive": db.BACKUP_EXCLUDED_FIELDS,
        "note": "ไฟล์นี้เป็นสำเนาข้อมูลธุรกิจเพื่อเก็บสำรอง ไม่ใช่ไฟล์ restore อัตโนมัติ · "
                "ควรสำรองฐานข้อมูล Supabase เพิ่มเติมตามรอบของแพ็กเกจ",
    }
    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=1).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files):
            z.writestr(name, files[name])
    return buf.getvalue(), manifest


def _register_uo23(app: FastAPI) -> None:
    from fastapi.responses import Response

    # ------------------------------------------------ web page
    @app.get("/admin/ar", response_class=HTMLResponse)
    async def admin_ar_page() -> HTMLResponse:
        html = (STATIC_DIR / "admin-ar.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers=ADMIN_PAGE_HEADERS)

    @app.get("/api/admin/ar/me")
    async def ar_me(request: Request) -> JSONResponse:
        user = await _ar_view_user(request)
        perms = await db.get_product_permissions(int(user["id"]), user["role"])
        await permissions.ensure_loaded()
        return JSONResponse({
            "ok": True, "user": {"id": user["id"], "username": user["username"], "full_name": user["full_name"],
                                 "role": user["role"], "groupLabel": permissions.user_group_label(user)},
            "isAdmin": user["role"] == "admin", "caps": ar_caps(user),
            "canManageProducts": bool(perms["can_edit_products"] or perms["can_delete_products"]),
            "canManageLogistics": await db.can_manage_logistics(user),
            "canManageOcr": await db.can_manage_ocr(user),
            "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]), "groupLabel": permissions.user_group_label(user),
            "statuses": db.AR_STATUS_TH, "buckets": db.AR_BUCKET_TH, "methods": db.AR_METHOD_TH,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ar/summary")
    async def ar_summary(request: Request, branch: str | None = None) -> JSONResponse:
        user = await _ar_view_user(request)
        await branches.ensure_loaded()
        snap = await db.ar_snapshot()
        invs = branches.filter_records_by_branch(snap["invoices"], user, branch)
        custs = branches.filter_records_by_branch(snap["customers"], user, branch)
        outstanding = round(sum(float(i.get("remaining") or 0) for i in invs if i.get("status") in ("unpaid", "partial")), 2)
        overdue = round(sum(float(i.get("remaining") or 0) for i in invs if i.get("status") in ("unpaid", "partial") and (i.get("days_overdue") or 0) > 0), 2)
        due_soon = round(sum(float(i.get("remaining") or 0) for i in invs if i.get("status") in ("unpaid", "partial") and i.get("bucket") == "due_soon"), 2)
        summary = dict(snap["summary"])
        summary.update({
            "customer_count": len(custs),
            "invoice_count": len(invs),
            "open_invoice_count": sum(1 for i in invs if i.get("status") in ("unpaid", "partial")),
            "total_outstanding": outstanding,
            "total_overdue": overdue,
            "total_due_soon": due_soon,
            "overdue_count": sum(1 for i in invs if i.get("status") in ("unpaid", "partial") and (i.get("days_overdue") or 0) > 0),
        })
        return JSONResponse({"ok": True, "summary": summary}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ar/customers")
    async def ar_customers(request: Request, q: str | None = None, include_inactive: bool = True, branch: str | None = None) -> JSONResponse:
        user = await _ar_view_user(request)
        await branches.ensure_loaded()
        snap = await db.ar_snapshot()
        rows = branches.filter_records_by_branch(snap["customers"], user, branch)
        if not include_inactive:
            rows = [c for c in rows if c.get("is_active", True)]
        if q and q.strip():
            t = q.strip().lower()
            rows = [c for c in rows if t in " ".join(str(c.get(k) or "") for k in (
                "customer_id", "company_name", "project_name", "contact_name", "phone", "tax_id")).lower()]
        return JSONResponse({"ok": True, "items": [_ar_customer_out(c) for c in rows], "caps": ar_caps(user)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/ar/customers")
    async def ar_customer_create(payload: CustomerRequest, request: Request) -> JSONResponse:
        me = await _ar_manage_user(request)
        data = payload.model_dump(exclude_unset=True)
        data["branch_code"] = await _resolve_create_branch(me, data.get("branch_code"))
        try:
            st = await db.save_customer(data, me)
        except db.ArError as exc:
            raise _admin_error(exc.status, exc.message) from None
        snap = await db.ar_snapshot()
        c = next(x for x in snap["customers"] if x["customer_id"] == st["customer_id"])
        return JSONResponse({"ok": True, "customer": _ar_customer_out(c)}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/ar/customers/{customer_id}")
    async def ar_customer_update(customer_id: str, payload: CustomerRequest, request: Request) -> JSONResponse:
        me = await _ar_manage_user(request)
        snap0 = await db.ar_snapshot()
        existing = next((x for x in snap0["customers"] if x["customer_id"] == customer_id.strip().upper()), None)
        if not existing:
            raise _admin_error(404, "ไม่พบลูกค้าโครงการนี้")
        data = payload.model_dump(exclude_unset=True)
        new_bc = await _require_branch_move(me, existing.get("branch_code"), data.get("branch_code"))
        if "branch_code" in data:
            data["branch_code"] = new_bc
        try:
            st = await db.save_customer(data, me, customer_id=customer_id)
        except db.ArError as exc:
            raise _admin_error(exc.status, exc.message) from None
        snap = await db.ar_snapshot()
        c = next(x for x in snap["customers"] if x["customer_id"] == st["customer_id"])
        return JSONResponse({"ok": True, "customer": _ar_customer_out(c)}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ar/customers/{customer_id}")
    async def ar_customer_get(customer_id: str, request: Request) -> JSONResponse:
        user = await _ar_view_user(request)
        snap = await db.ar_snapshot()
        cid = customer_id.strip().upper()
        c = next((x for x in snap["customers"] if x["customer_id"] == cid), None)
        if not c:
            raise _admin_error(404, "ไม่พบลูกค้าโครงการนี้")
        await _require_branch(user, c.get("branch_code"), "view")
        invs = [v for v in snap["invoices"] if v["customer_id"] == cid]
        return JSONResponse({"ok": True, "customer": _ar_customer_out(c),
                             "invoices": [_ar_invoice_out(v) for v in invs]}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ar/invoices")
    async def ar_invoices(request: Request, status: str | None = None, bucket: str | None = None,
                          customer_id: str | None = None, q: str | None = None, branch: str | None = None) -> JSONResponse:
        user = await _ar_view_user(request)
        await branches.ensure_loaded()
        if status and status not in ("all", "open") and status not in db.AR_STATUSES:
            raise _admin_error(400, "สถานะไม่ถูกต้อง")
        if bucket and bucket not in ("all", "overdue") and bucket not in db.AR_BUCKETS:
            raise _admin_error(400, "ช่วงอายุหนี้ไม่ถูกต้อง")
        snap = await db.ar_snapshot()
        vis_invs = branches.filter_records_by_branch(snap["invoices"], user, branch)
        rows = _ar_filter_invoices(vis_invs, status, bucket, customer_id, (q or "")[:100])
        return JSONResponse({"ok": True, "items": [_ar_invoice_out(v) for v in rows[:1000]],
                             "summary": snap["summary"], "caps": ar_caps(user)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/ar/invoices")
    async def ar_invoice_create(payload: ArInvoiceRequest, request: Request) -> JSONResponse:
        me = await _ar_manage_user(request)
        data = payload.model_dump()
        snap0 = await db.ar_snapshot()
        cid0 = str(data.get("customer_id") or "").strip().upper()
        cust0 = next((x for x in snap0["customers"] if x["customer_id"] == cid0), None)
        if cust0:
            await _require_branch(me, cust0.get("branch_code"), "view")
        data["branch_code"] = await _resolve_create_branch(me, data.get("branch_code") or (cust0.get("branch_code") if cust0 else None))
        try:
            inv = await db.create_ar_invoice(data, me)
        except db.ArError as exc:
            raise _admin_error(exc.status, exc.message) from None
        out = _ar_invoice_out(inv)
        warn = None
        if (out.get("credit") or {}).get("over_credit"):
            cr = out["credit"]
            warn = (f"⚠️ เกินวงเงินเครดิต: ลูกค้า {inv.get('company_name') or inv.get('customer_id')} ค้างชำระ "
                    f"{cr['outstanding_balance']:,.2f} บาท เกินวงเงิน {cr['credit_limit']:,.2f} บาท")
        return JSONResponse({"ok": True, "invoice": out, "warning": warn}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ar/ocr-candidates")
    async def ar_ocr_candidates(request: Request, branch: str | None = None) -> JSONResponse:
        user = await _ar_view_user(request)
        await branches.ensure_loaded()
        items = branches.filter_records_by_branch(await db.ar_ocr_candidates(), user, branch)
        return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ar/invoices/{invoice_id}")
    async def ar_invoice_get(invoice_id: str, request: Request) -> JSONResponse:
        user = await _ar_view_user(request)
        snap = await db.ar_snapshot()
        iid = invoice_id.strip().upper()
        v = next((x for x in snap["invoices"] if x["invoice_id"] == iid), None)
        if not v:
            raise _admin_error(404, "ไม่พบบิลนี้")
        await _require_branch(user, v.get("branch_code"), "view")
        return JSONResponse({"ok": True, "invoice": _ar_invoice_out(v)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/ar/invoices/{invoice_id}/payments")
    async def ar_payment_create(invoice_id: str, payload: ArPaymentRequest, request: Request) -> JSONResponse:
        me = await _ar_manage_user(request)
        snap0 = await db.ar_snapshot()
        inv0 = next((x for x in snap0["invoices"] if x["invoice_id"] == invoice_id.strip().upper()), None)
        if not inv0:
            raise _admin_error(404, "ไม่พบบิลนี้")
        await _require_branch(me, inv0.get("branch_code"), "edit")
        if not payload.confirm:
            raise _admin_error(400, "กรุณายืนยันการบันทึกรับชำระก่อน")
        try:
            inv = await db.record_ar_payment(invoice_id, payload.model_dump(), me)
        except db.ArError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "invoice": _ar_invoice_out(inv)}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/ar/invoices/{invoice_id}/cancel")
    async def ar_invoice_cancel(invoice_id: str, request: Request,
                                payload: ArCancelRequest | None = None) -> JSONResponse:
        me = await _ar_manage_user(request)
        snap0 = await db.ar_snapshot()
        inv0 = next((x for x in snap0["invoices"] if x["invoice_id"] == invoice_id.strip().upper()), None)
        if not inv0:
            raise _admin_error(404, "ไม่พบบิลนี้")
        await _require_branch(me, inv0.get("branch_code"), "delete")
        try:
            inv = await db.cancel_ar_invoice(invoice_id, me, payload.note if payload else None)
        except db.ArError as exc:
            raise _admin_error(exc.status, exc.message) from None
        return JSONResponse({"ok": True, "invoice": _ar_invoice_out(inv)}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ar/outstanding-report")
    async def ar_outstanding_report_api(
        request: Request,
        overdue_only: bool = False,
        q: str | None = None,
        format: str | None = "json",
        branch: str | None = None,
    ) -> Response:
        user = await _ar_view_user(request)
        await branches.ensure_loaded()
        fmt = (format or "json").strip().lower()
        if fmt not in ("json", "csv", "xlsx"):
            raise _admin_error(400, "รูปแบบไฟล์ไม่ถูกต้อง (ใช้ json, csv หรือ xlsx)")
        snap = await db.ar_snapshot()
        snap = {
            **snap,
            "customers": branches.filter_records_by_branch(snap["customers"], user, branch),
            "invoices": branches.filter_records_by_branch(snap["invoices"], user, branch),
        }
        report = db.build_ar_outstanding_report(snap, overdue_only=overdue_only, q=(q or "").strip()[:100] or None)
        if fmt == "json":
            return JSONResponse({"ok": True, "report": report}, headers={"Cache-Control": "no-store"})
        headers = [
            "รหัสลูกค้า", "บริษัท/ลูกค้า", "โครงการ", "จำนวนบิลค้าง",
            "ยังไม่ครบกำหนด", "เกินกำหนด 1–30 วัน", "เกินกำหนด 31–60 วัน",
            "เกินกำหนด 61–90 วัน", "เกินกำหนด > 90 วัน", "รวมเกินกำหนด",
            "ยอดคงเหลือรวม", "ครบกำหนดเก่าสุด", "เกินกำหนดสูงสุด (วัน)",
            "วงเงินเครดิต", "สถานะวงเงิน",
        ]
        out: list[list[Any]] = []
        for c in report["customers"]:
            b = c["buckets"]
            out.append([
                c["customer_id"],
                c["company_name"] or "",
                c.get("project_name") or "",
                c["invoice_count"],
                b["current"],
                b["overdue_1_30"],
                b["overdue_31_60"],
                b["overdue_61_90"],
                b["overdue_91_plus"],
                c["overdue_total"],
                c["outstanding_total"],
                c.get("oldest_due_date") or "",
                c["max_days_overdue"],
                c["credit_limit"],
                "เกินวงเงิน" if c.get("over_credit") else "ปกติ",
            ])
        s_rep = report["summary"]
        sb = s_rep["buckets"]
        out.append([
            "รวมทั้งหมด",
            f"{s_rep['customer_count']} ราย",
            "",
            s_rep["invoice_count"],
            sb["current"]["amount"],
            sb["overdue_1_30"]["amount"],
            sb["overdue_31_60"]["amount"],
            sb["overdue_61_90"]["amount"],
            sb["overdue_91_plus"]["amount"],
            s_rep["overdue_total"],
            s_rep["outstanding_total"],
            "",
            "",
            "",
            "",
        ])
        return _export_response(fmt, "ar-outstanding-report", "รายงานลูกหนี้คงเหลือ", headers, out)

    @app.get("/api/admin/export/ar")
    async def export_ar(request: Request, format: str | None = "csv", status: str | None = None,
                        bucket: str | None = None, customer_id: str | None = None, q: str | None = None) -> Response:
        await _ar_view_user(request)
        snap = await db.ar_snapshot()
        rows = _ar_filter_invoices(snap["invoices"], status, bucket if bucket in db.AR_BUCKETS + ("overdue",) else None,
                                   customer_id, (q or "")[:100])
        headers = ["รหัสบิล", "เลขที่ใบแจ้งหนี้", "รหัสลูกค้า", "บริษัท", "โครงการ", "เอกสารอ้างอิง", "งวด",
                   "วันที่ออกบิล", "วันครบกำหนด", "ยอดบิล (บาท)", "ชำระแล้ว (บาท)", "คงค้าง (บาท)", "สถานะ",
                   "อายุหนี้", "วันเกินกำหนด", "หมายเหตุ", "สร้างโดย"]
        out = [[v.get("invoice_id"), v.get("invoice_no") or "", v.get("customer_id"), v.get("company_name") or "",
                v.get("project_name") or "", v.get("ref_no") or "", v.get("installment_label") or "",
                v.get("issue_date") or "", v.get("due_date") or "", v.get("amount"), v.get("paid_amount"),
                v.get("remaining"), v.get("status_label"), v.get("aging_label") or "",
                "" if v.get("days_overdue") is None else max(0, int(v["days_overdue"])), v.get("note") or "",
                v.get("created_by") or ""] for v in rows]
        return _export_response(format, "ar-invoices", "ลูกหนี้", headers, out)

    # ------------------------------------------------ bulk import (admin only, dry-run first)
    async def _import_admin(request: Request) -> dict[str, Any]:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "products.import"):
            raise _admin_error(403, IMPORT_ADMIN_ONLY_MSG)
        return user

    @app.get("/api/admin/catalog/import/template")
    async def import_template(request: Request, format: str | None = "csv", example: bool = True) -> Response:
        await _import_admin(request)
        f = (format or "csv").strip().lower()
        if f not in ("csv", "xlsx"):
            raise _admin_error(400, "รูปแบบไฟล์ไม่ถูกต้อง (ใช้ csv หรือ xlsx)")
        rows = imports.template_rows(example)
        if f == "csv":
            content, media = exports.to_csv(imports.TEMPLATE_COLUMNS, rows), "text/csv; charset=utf-8"
        else:
            content = exports.to_xlsx("products", imports.TEMPLATE_COLUMNS, rows)
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return Response(content=content, media_type=media, headers={
            "Content-Disposition": f'attachment; filename="product-import-template.{f}"',
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.post("/api/admin/catalog/import/preview")
    async def import_preview(payload: ImportPreviewRequest, request: Request) -> JSONResponse:
        import base64
        import secrets

        me = await _import_admin(request)
        _check_admin_csrf(request)
        raw_b64 = payload.data_base64 or ""
        if not raw_b64:
            raise _admin_error(400, "กรุณาเลือกไฟล์ CSV หรือ Excel (.xlsx)")
        if "," in raw_b64[:100] and raw_b64.lstrip().startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        if len(raw_b64) > (imports.MAX_FILE_BYTES * 4) // 3 + 1024:
            raise _admin_error(413, "ไฟล์ใหญ่เกิน 5 MB")
        try:
            data = base64.b64decode(raw_b64, validate=False)
        except Exception:
            raise _admin_error(400, "อ่านไฟล์ไม่สำเร็จ") from None
        try:
            parsed = imports.parse_table(payload.filename, data)
        except imports.ImportFileError as exc:
            raise _admin_error(exc.status, exc.message) from None
        if not parsed["rows"]:
            raise _admin_error(400, "ไม่พบข้อมูลสินค้าในไฟล์")
        result = await db.import_preview_rows(parsed["rows"])
        _import_prune()
        token = secrets.token_urlsafe(24)
        _IMPORT_PREVIEWS[token] = {"user_id": int(me["id"]), "expires": time.time() + IMPORT_PREVIEW_TTL,
                                   "rows": result["rows"], "counts": result["counts"],
                                   "filename": payload.filename, "committed": False}
        return JSONResponse({"ok": True, "token": token, "kind": parsed["kind"], "counts": result["counts"],
                             "total": result["total"], "expires_in": IMPORT_PREVIEW_TTL,
                             "columns": sorted(parsed["columns"]),
                             "rows": [_import_row_out(r) for r in result["rows"][:2000]],
                             "valid_changes": result["counts"]["create"] + result["counts"]["update"]},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/catalog/import/commit")
    async def import_commit(payload: ImportCommitRequest, request: Request) -> JSONResponse:
        me = await _import_admin(request)
        _check_admin_csrf(request)
        _import_prune()
        tok = (payload.token or "").strip()
        staged = _IMPORT_PREVIEWS.get(tok) if tok else None
        if not staged:
            raise _admin_error(404, "ไม่พบผลตรวจสอบ หรือผลตรวจสอบหมดอายุ (15 นาที) กรุณาอัปโหลดและตรวจสอบใหม่")
        if staged["user_id"] != int(me["id"]):
            raise _admin_error(403, "ผลตรวจสอบนี้เป็นของผู้ใช้อื่น")
        if staged["committed"] or staged.get("busy"):
            raise _admin_error(409, "รายการนำเข้านี้ถูกยืนยันไปแล้ว (ป้องกันการนำเข้าซ้ำ)")
        staged["busy"] = True
        try:
            res = await db.import_commit_rows(staged["rows"], me, staged.get("filename"), staged["counts"])
        except db.ImportError_ as exc:
            staged["busy"] = False
            raise _admin_error(exc.status, exc.message) from None
        except Exception:
            staged["busy"] = False
            raise
        staged["committed"] = True
        return JSONResponse({"ok": True, **res, "unchanged": staged["counts"]["unchanged"],
                             "skipped_errors": staged["counts"]["error"]}, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------ backup export
    @app.get("/api/admin/backup/export")
    async def backup_export(request: Request) -> Response:
        from datetime import datetime

        user = await _logistics_session_user(request)
        if user["role"] != "admin":
            raise _admin_error(403, BACKUP_ADMIN_ONLY_MSG)
        data = await db.backup_collect()
        content, manifest = build_backup_zip(data)
        await db.write_audit(db.BACKUP_EVENT, int(user["id"]),
                             {"files": len(manifest["row_counts"]), "bytes": len(content)})
        stamp = datetime.now(_bkk_tz()).strftime("%Y%m%d-%H%M")
        return Response(content=content, media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="stock-bot-backup-{stamp}.zip"',
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


# ---------------------------- UO-23 LINE
async def ar_line_messages(text: str, user: dict[str, Any], line_user_id: str | None,
                           s: Settings) -> list[dict[str, Any]]:
    if not ar_caps(user)["canView"]:
        await _log(text, user, line_user_id, None, "ar_view_forbidden")
        return [flex.text_message("⛔ " + AR_FORBIDDEN_MSG)]
    snap = await db.ar_snapshot()
    await _log(text, user, line_user_id, None, "ar_view")
    return [flex.ar_aging_card(snap["summary"], snap["invoices"], _web_url(s, "/admin/ar"))]


async def ar_outstanding_line_messages(
    cmd: Command,
    text: str,
    user: dict[str, Any],
    line_user_id: str | None,
    s: Settings,
) -> list[dict[str, Any]]:
    if not ar_caps(user)["canView"]:
        await _log(text, user, line_user_id, None, "ar_report_forbidden")
        return [flex.text_message("⛔ " + AR_FORBIDDEN_MSG)]
    raw_q = (cmd.query or "").strip()
    overdue_only = False
    q: str | None = None
    filter_parts: list[str] = []
    if raw_q == "overdue":
        overdue_only = True
        filter_parts.append("เกินกำหนด")
    elif raw_q.startswith("overdue|"):
        overdue_only = True
        q = raw_q.split("|", 1)[1].strip() or None
        filter_parts.append("เกินกำหนด")
        if q:
            filter_parts.append(q)
    elif raw_q.startswith("q|"):
        q = raw_q.split("|", 1)[1].strip() or None
        if q:
            filter_parts.append(q)
    await branches.ensure_loaded()
    _snap_line = await db.ar_snapshot()
    _active_br = branches.get_active_line_branch(user) if len(branches.user_visible_branches(user)) > 1 else None
    _snap_line = {
        **_snap_line,
        "customers": branches.filter_records_by_branch(_snap_line["customers"], user, _active_br),
        "invoices": branches.filter_records_by_branch(_snap_line["invoices"], user, _active_br),
    }
    report = db.build_ar_outstanding_report(_snap_line, overdue_only=overdue_only, q=q)
    await _log(text, user, line_user_id, None, "ar_outstanding_report")
    return [flex.ar_outstanding_report_card(
        report,
        web_url=_web_url(s, "/admin/ar?tab=report"),
        can_manage=ar_caps(user)["canManage"],
        filter_label=" · ".join(filter_parts) if filter_parts else None,
    )]


async def product_category_line_messages(
    cmd: Command,
    text: str,
    user: dict[str, Any],
    line_user_id: str | None,
    s: Settings,
) -> list[dict[str, Any]]:
    wh_ids, _ = await _sales_warehouse_scope(user)
    if wh_ids is not None and not wh_ids:
        await _log(text, user, line_user_id, None, "product_category_report_no_wh")
        return [flex.text_message("⚠️ " + SALES_NO_WAREHOUSE_MSG)]

    raw_q = (cmd.query or "").strip()
    low_stock_only = False
    category: str | None = None
    filter_parts: list[str] = []
    if raw_q == "low":
        low_stock_only = True
        filter_parts.append("สต็อกต่ำ")
    elif raw_q.startswith("low|"):
        low_stock_only = True
        category = raw_q.split("|", 1)[1].strip() or None
        filter_parts.append("สต็อกต่ำ")
        if category:
            filter_parts.append(category)
    elif raw_q.startswith("cat|"):
        category = raw_q.split("|", 1)[1].strip() or None
        if category:
            filter_parts.append(category)

    show_cost = await db.can_view_cost(user)
    report = await db.product_category_report(
        category=category,
        low_stock_only=low_stock_only,
        include_inactive=False,
        include_cost=show_cost,
        include_quarantine=(wh_ids is None),
        warehouse_ids=sorted(wh_ids) if wh_ids is not None else None,
    )
    await _log(text, user, line_user_id, None, "product_category_report")
    return [flex.product_category_report_card(
        report,
        web_url=_web_url(s, "/admin/products?tab=report"),
        filter_label=" · ".join(filter_parts) if filter_parts else None,
    )]


# ================================================================== UO-24: quotations (ใบเสนอราคา)
QUOTE_FORBIDDEN_MSG = "ใบเสนอราคาใช้ได้เฉพาะผู้ดูแลระบบ (admin) และฝ่ายขาย"


def quote_caps(user: dict[str, Any] | None) -> dict[str, bool]:
    active = bool(user) and bool(user.get("is_active", True))
    ok = active and permissions.can(user, "quote.use")
    return {"canView": ok, "canManage": ok, "canDelete": ok}


async def _quote_user(request: Request) -> dict[str, Any]:
    user = await _logistics_session_user(request)
    if not quote_caps(user)["canView"]:
        raise _admin_error(403, QUOTE_FORBIDDEN_MSG)
    return user


async def _quote_writer(request: Request) -> dict[str, Any]:
    user = await _quote_user(request)
    _check_admin_csrf(request)
    return user


def _quote_out(q: dict[str, Any]) -> dict[str, Any]:
    return quotes.view(q)


async def _quote_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง") from None
    if not isinstance(body, dict):
        raise _admin_error(400, "ข้อมูลที่ส่งมาไม่ถูกต้อง")
    return body


def _register_uo24(app: FastAPI) -> None:
    page_headers = LOGISTICS_PAGE_HEADERS  # allows https product images
    public_headers = {**PUBLIC_TRACK_HEADERS, "Cache-Control": "no-store"}

    @app.get("/admin/quote", response_class=HTMLResponse)
    async def admin_quote_page() -> HTMLResponse:
        return HTMLResponse((STATIC_DIR / "admin-quote.html").read_text(encoding="utf-8"), headers=page_headers)

    @app.get("/api/admin/quote/me")
    async def quote_me(request: Request) -> JSONResponse:
        user = await _logistics_session_user(request)
        caps = quote_caps(user)
        if not caps["canView"]:
            raise _admin_error(403, QUOTE_FORBIDDEN_MSG)
        perms = await db.get_product_permissions(int(user["id"]), user["role"])
        await permissions.ensure_loaded()
        return JSONResponse({
            "ok": True, "user": {"id": user["id"], "username": user["username"], "full_name": user["full_name"],
                                 "role": user["role"], "groupLabel": permissions.user_group_label(user)},
            "isAdmin": user["role"] == "admin", "caps": caps,
            "canManageProducts": bool(perms["can_edit_products"] or perms["can_delete_products"]),
            "canManageLogistics": await db.can_manage_logistics(user),
            "canManageOcr": await db.can_manage_ocr(user),
            "roleLabel": flex.ROLE_LABELS.get(user["role"], user["role"]), "groupLabel": permissions.user_group_label(user),
            "statuses": quotes.QUOTE_STATUS_TH, "vatModes": quotes.VAT_MODE_TH,
            "today": quotes.bkk_today().isoformat(),
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/quote/profile")
    async def quote_profile_get(request: Request) -> JSONResponse:
        await _quote_user(request)
        return JSONResponse({"ok": True, "profile": await quotes.get_profile()}, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/quote/profile")
    async def quote_profile_put(request: Request) -> JSONResponse:
        user = await _quote_writer(request)
        body = await _quote_body(request)
        if not _is_active_admin(user):
            cur_prof = await quotes.get_profile()
            for pp_k in ("promptpay_id", "promptpay_name", "promptpay_enabled"):
                if pp_k in body and body.get(pp_k) != cur_prof.get(pp_k):
                    raise _admin_error(403, "เฉพาะผู้ดูแลระบบ (admin) เท่านั้นที่ตั้งค่าพร้อมเพย์ได้")
        try:
            prof = await quotes.save_profile(body, user)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "profile": prof}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/quote/catalog")
    async def quote_catalog(request: Request, search: str | None = None, limit: int = 30) -> JSONResponse:
        user = await _quote_user(request)
        wh_ids, _ = await _sales_warehouse_scope(user)
        items = await quotes.quote_catalog(search, limit,
                                           warehouse_ids=(sorted(wh_ids) if wh_ids is not None else None))
        return JSONResponse({"ok": True, "items": items}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/quote/customers")
    async def quote_customers(request: Request) -> JSONResponse:
        await _quote_user(request)
        snap = await db.ar_snapshot()
        out = []
        for c in snap["customers"]:
            if not c.get("is_active", True):
                continue
            out.append({k: c.get(k) for k in ("customer_id", "company_name", "project_name", "contact_name", "phone",
                                              "email", "tax_id", "address", "payment_terms_days")})
        return JSONResponse({"ok": True, "items": out}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/quotes")
    async def quotes_list(request: Request, status: str | None = None, q: str | None = None, branch: str | None = None) -> JSONResponse:
        user = await _quote_user(request)
        await branches.ensure_loaded()
        rows = branches.filter_records_by_branch(await quotes.list_quotes(status, (q or "")[:100]), user, branch)
        all_vis = branches.filter_records_by_branch(await quotes.list_quotes(), user, branch)
        counts: dict[str, int] = {st: 0 for st in quotes.QUOTE_STATUSES}
        for r in all_vis:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        return JSONResponse({"ok": True, "items": rows, "counts": counts, "total": sum(counts.values())},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/quotes")
    async def quotes_create(request: Request) -> JSONResponse:
        user = await _quote_writer(request)
        body = await _quote_body(request)
        body["branch_code"] = await _resolve_create_branch(user, body.get("branch_code"))
        try:
            q = await quotes.create_quote(body, user)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "quote": _quote_out(q)}, status_code=201, headers={"Cache-Control": "no-store"})

    # export routes before /{quote_id}
    @app.get("/api/admin/export/quotes")
    async def quotes_export(request: Request, format: str | None = "csv", status: str | None = None,
                            q: str | None = None, branch: str | None = None) -> Any:
        user = await _quote_user(request)
        await branches.ensure_loaded()
        rows = branches.filter_records_by_branch(await quotes.list_quotes(status, (q or "")[:100]), user, branch)
        headers = ["เลขที่ใบเสนอราคา", "วันที่ออก", "ยืนราคาถึง", "บริษัท/ลูกค้า", "โครงการ", "ผู้ติดต่อ", "อ้างอิง",
                   "จำนวนรายการ", "รวมเป็นเงิน", "ส่วนลดท้ายบิล", "รูปแบบ VAT", "VAT 7%", "ยอดสุทธิ", "สถานะ",
                   "สร้างโดย", "สร้างเมื่อ (UTC)"]
        out = []
        for r in rows:
            c = r.get("customer") or {}
            t = r.get("totals") or {}
            out.append([r.get("quote_no"), r.get("issue_date"), r.get("valid_until"), c.get("company_name") or "",
                        c.get("project_name") or "", c.get("contact_name") or "", r.get("reference") or "",
                        len(r.get("items") or []), t.get("subtotal"), t.get("overall_discount_amount"),
                        r.get("vat_mode_label"), t.get("vat_amount"), t.get("grand_total"), r.get("status_label"),
                        r.get("created_by") or "", r.get("created_at") or ""])
        return _export_response(format, "quotations", "ใบเสนอราคา", headers, out)

    @app.get("/api/admin/quotes/{quote_id}/export")
    async def quote_export_one(quote_id: str, request: Request, format: str | None = "csv") -> Any:
        user = await _quote_user(request)
        try:
            q = quotes.view(await quotes.get_quote(quote_id))
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        await _require_branch(user, q.get("branch_code"), "view")
        headers = ["ลำดับ", "รหัสสินค้า", "รายการ", "แบรนด์", "รายละเอียด", "จำนวน", "หน่วย", "ราคา/หน่วย",
                   "ส่วนลด", "รวมเงิน", "ลิงก์รูปสินค้า"]
        out = []
        for i, it in enumerate(q.get("items") or [], 1):
            disc = (f"{it.get('discount_value')}%" if it.get("discount_type") == "percent"
                    else it.get("discount_amount"))
            out.append([i, it.get("sku") or "", it.get("name"), it.get("brand") or "", it.get("description") or "",
                        it.get("qty"), it.get("unit"), it.get("unit_price"), disc, it.get("line_total"),
                        it.get("image_url") or ""])
        t = q.get("totals") or {}
        out.append([])
        out.append(["", "", "รวมเป็นเงิน", "", "", "", "", "", "", t.get("subtotal"), ""])
        out.append(["", "", "ส่วนลดท้ายบิล", "", "", "", "", "", "", t.get("overall_discount_amount"), ""])
        out.append(["", "", "มูลค่าก่อน VAT", "", "", "", "", "", "", t.get("amount_before_vat"), ""])
        out.append(["", "", "VAT 7%", "", "", "", "", "", "", t.get("vat_amount"), ""])
        out.append(["", "", "ยอดสุทธิรวมทั้งสิ้น", "", "", "", "", "", "", t.get("grand_total"), t.get("baht_text")])
        return _export_response(format, f"quotation-{q.get('quote_no')}", "ใบเสนอราคา", headers, out)

    @app.get("/api/admin/quotes/{quote_id}")
    async def quote_get(quote_id: str, request: Request) -> JSONResponse:
        user = await _quote_user(request)
        try:
            q = await quotes.get_quote(quote_id)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        await _require_branch(user, q.get("branch_code"), "view")
        return JSONResponse({"ok": True, "quote": _quote_out(q), "profile": await quotes.get_profile()},
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/quotes/{quote_id}")
    async def quote_update(quote_id: str, request: Request) -> JSONResponse:
        user = await _quote_writer(request)
        body = await _quote_body(request)
        try:
            existing = await quotes.get_quote(quote_id)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        new_bc = await _require_branch_move(user, existing.get("branch_code"), body.get("branch_code"))
        if "branch_code" in body:
            body["branch_code"] = new_bc
        try:
            q = await quotes.update_quote(quote_id, body, user)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "quote": _quote_out(q)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/quotes/{quote_id}/status")
    async def quote_status(quote_id: str, request: Request) -> JSONResponse:
        user = await _quote_writer(request)
        body = await _quote_body(request)
        try:
            existing = await quotes.get_quote(quote_id)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        await _require_branch(user, existing.get("branch_code"), "edit")
        try:
            q = await quotes.set_status(quote_id, str(body.get("status") or ""), user)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "quote": _quote_out(q)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/quotes/{quote_id}/duplicate")
    async def quote_duplicate(quote_id: str, request: Request) -> JSONResponse:
        user = await _quote_writer(request)
        try:
            existing = await quotes.get_quote(quote_id)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        await _require_branch(user, existing.get("branch_code"), "edit")
        try:
            q = await quotes.duplicate_quote(quote_id, user)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "quote": _quote_out(q)}, status_code=201, headers={"Cache-Control": "no-store"})

    @app.delete("/api/admin/quotes/{quote_id}")
    async def quote_delete(quote_id: str, request: Request) -> JSONResponse:
        user = await _quote_writer(request)
        try:
            existing = await quotes.get_quote(quote_id)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        await _require_branch(user, existing.get("branch_code"), "delete")
        try:
            await quotes.delete_quote(quote_id, user)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/quotes/{quote_id}/share")
    async def quote_share(quote_id: str, request: Request) -> JSONResponse:
        user = await _quote_writer(request)
        body = await _quote_body(request)
        try:
            existing = await quotes.get_quote(quote_id)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        await _require_branch(user, existing.get("branch_code"), "edit")
        try:
            q = await quotes.share_quote(quote_id, str(body.get("action") or "create"), user)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        out = _quote_out(q)
        s: Settings = request.app.state.settings
        base = (_web_base(s) or (s.public_base_url or "").rstrip("/")
                or str(request.base_url).rstrip("/"))
        out["share_url"] = base + out["share_path"] if out.get("share_path") else None
        return JSONResponse({"ok": True, "quote": out}, headers={"Cache-Control": "no-store"})


    @app.get("/q/{token}.pdf")
    async def public_quote_pdf(token: str, request: Request) -> Response:
        state = await quotes.find_by_token(token)
        if not state:
            raise HTTPException(status_code=404, detail="ไม่พบใบเสนอราคา หรือลิงก์ถูกยกเลิกแล้ว")
        s_pdf: Settings = request.app.state.settings
        view = await quotes.public_view(state, env_promptpay_id=s_pdf.promptpay_id, env_promptpay_name=s_pdf.promptpay_name)
        data = await quote_pdf.render_quotation_pdf(view)
        name = str(view.get("quote_no") or "quotation") + ".pdf"
        return Response(data, media_type="application/pdf", headers={
            "Content-Disposition": f'inline; filename="{name}"',
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
        })

    @app.get("/sign/{token}.pdf")
    async def public_sign_pdf(token: str, request: Request) -> Response:
        doc = await esign.get_by_token(token)
        if not doc:
            raise HTTPException(status_code=404, detail="ไม่พบเอกสารเซ็นชื่อนี้ หรือลิงก์ไม่ถูกต้อง")
        s_pdf: Settings = request.app.state.settings
        payload = await esign.build_public_payload(
            doc, base_url=_web_base(s_pdf) or "",
            env_promptpay_id=s_pdf.promptpay_id, env_promptpay_name=s_pdf.promptpay_name,
        )
        if payload.get("quote"):
            data = await quote_pdf.render_quotation_pdf(payload["quote"], signatures={
                "customer": payload.get("customer_sig"),
                "internal": payload.get("internal_sig"),
            })
            name = str(payload.get("quote_no") or payload.get("doc_id") or "signed") + ".pdf"
        else:
            data = await quote_pdf.render_contract_pdf(payload)
            name = str(payload.get("doc_id") or "document") + ".pdf"
        return Response(data, media_type="application/pdf", headers={
            "Content-Disposition": f'inline; filename="{name}"',
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
        })

    @app.get("/my/quote-draft/{draft_id}", response_class=HTMLResponse)
    async def quote_draft_page(draft_id: str) -> HTMLResponse:
        html = (STATIC_DIR / "quote-draft.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})

    async def _draft_session_user(request: Request) -> dict[str, Any]:
        user = await _logistics_session_user(request)
        await permissions.ensure_loaded()
        if not permissions.can(user, "quote.use"):
            raise _admin_error(403, "บัญชีของคุณไม่มีสิทธิ์สร้างใบเสนอราคา")
        return user

    @app.get("/api/my/quote-draft/{draft_id}")
    async def quote_draft_get(draft_id: str, request: Request) -> JSONResponse:
        user = await _draft_session_user(request)
        draft = await secretary.get_quote_draft(draft_id)
        if not draft:
            raise HTTPException(status_code=404, detail="ไม่พบร่างใบเสนอราคานี้")
        try:
            secretary._draft_owner_ok(draft, user)
        except secretary.SecretaryError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        customers = []
        try:
            await branches.ensure_loaded()
            vis = branches.visible_branch_codes(user)
            snap = await db.ar_snapshot()
            raw = snap.get("customers") or []
            rows = list(raw.values()) if isinstance(raw, dict) else list(raw)
            for c in rows:
                if not isinstance(c, dict) or c.get("deleted") or c.get("is_active") is False:
                    continue
                bcode = branches.normalize_branch_code(c.get("branch_code"))
                if vis is not None and bcode not in vis:
                    continue
                customers.append({k: c.get(k) for k in (
                    "customer_id", "company_name", "project_name", "contact_name", "phone",
                    "email", "tax_id", "address",
                )})
        except Exception:
            customers = []
        return JSONResponse({"ok": True, "draft": secretary.draft_public(draft), "customers": customers},
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/my/quote-draft/{draft_id}")
    async def quote_draft_put(draft_id: str, request: Request) -> JSONResponse:
        user = await _draft_session_user(request)
        _check_admin_csrf(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="ข้อมูลที่ส่งมาไม่ถูกต้อง") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="ข้อมูลที่ส่งมาไม่ถูกต้อง")
        try:
            draft = await secretary.update_quote_draft(draft_id, body, user, user.get("line_user_id"))
        except secretary.SecretaryError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        except quotes.QuoteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return JSONResponse({"ok": True, "draft": secretary.draft_public(draft)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/my/quote-draft/{draft_id}/confirm")
    async def quote_draft_confirm(draft_id: str, request: Request) -> JSONResponse:
        user = await _draft_session_user(request)
        _check_admin_csrf(request)
        try:
            q = await secretary.confirm_quote_draft(draft_id, user, user.get("line_user_id"))
            await esign.get_or_create_for_quote(q, user)
        except secretary.SecretaryError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        base = _web_base(request.app.state.settings) or ""
        edit = (base.rstrip("/") + "/admin/quote?id=" + str(q.get("quote_id"))) if base else "/admin/quote?id=" + str(q.get("quote_id"))
        return JSONResponse({
            "ok": True, "quote_id": q.get("quote_id"), "quote_no": q.get("quote_no"), "edit_url": edit,
        }, headers={"Cache-Control": "no-store"})


    @app.get("/quote/{token}", response_class=HTMLResponse)
    async def public_quote_page(token: str) -> HTMLResponse:
        html = (STATIC_DIR / "public-quote.html").read_text(encoding="utf-8")
        state = await quotes.find_by_token(token)
        return HTMLResponse(html, status_code=200 if state else 404, headers=public_headers)

    @app.get("/api/public/quote/{token}")
    async def public_quote_api(token: str) -> JSONResponse:
        state = await quotes.find_by_token(token)
        if not state:
            return JSONResponse({"ok": False, "detail": "ไม่พบใบเสนอราคา หรือลิงก์ถูกยกเลิกแล้ว"}, status_code=404,
                                headers=public_headers)
        s = get_settings()
        return JSONResponse(
            {"ok": True, "quote": await quotes.public_view(state, env_promptpay_id=s.promptpay_id, env_promptpay_name=s.promptpay_name)},
            headers=public_headers,
        )


# ---------------------------- UO-24 LINE
async def quote_line_messages(text: str, user: dict[str, Any], line_user_id: str | None,
                              s: Settings) -> list[dict[str, Any]]:
    if not quote_caps(user)["canView"]:
        await _log(text, user, line_user_id, None, "quote_view_forbidden")
        return [flex.text_message("⛔ " + QUOTE_FORBIDDEN_MSG)]
    rows = await quotes.list_quotes()
    counts: dict[str, int] = {st: 0 for st in quotes.QUOTE_STATUSES}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    await _log(text, user, line_user_id, None, "quote_view")
    is_admin = user.get("role") == "admin" and bool(user.get("is_active", True))
    await permissions.ensure_loaded()
    return [flex.quote_summary_card(rows, counts, _web_url(s, "/admin/quote"), is_admin=is_admin,
                                    can_change_logo=permissions.can(user, "admin.logo"))]



# ================================================================== UO-26: Per-user personal expense reimbursement
EXPENSE_ACTS = ("exo", "exf", "exc", "exx", "exd", "exs")
EXPENSE_TTL_SECONDS = 900
EXPENSE_ADMIN_FORBIDDEN = "หน้านี้สำหรับผู้ดูแลระบบ (admin) เท่านั้น"
EXPENSE_USER_FORBIDDEN = "บัญชีนี้ไม่มีสิทธิ์ใช้งานระบบเบิกค่าใช้จ่ายส่วนตัว"


def _expense_can_use(user: dict[str, Any] | None) -> bool:
    return bool(user) and bool(user.get("is_active", True)) and permissions.can(user, "expenses.use")


def _exp_sig(secret: str, *parts: Any) -> str:
    msg = "uo26-exp:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def expense_postback(secret: str, act: str, user_id: int, target_id: str, extra: str = "",
                     now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + EXPENSE_TTL_SECONDS
    fields: dict[str, Any] = {"act": act, "u": int(user_id), "e": exp, "i": target_id}
    if extra:
        fields["c"] = extra
    fields["s"] = _exp_sig(secret, act, int(user_id), exp, target_id, extra)
    return urlencode(fields)


def _verify_expense_pb(secret: str, act: str, params: dict[str, list[str]], user: dict[str, Any]) -> tuple[str | None, str, str | None]:
    """Return (target_id, extra, error_msg)."""
    uid = (params.get("u") or [""])[0]
    exp_s = (params.get("e") or [""])[0]
    tid = (params.get("i") or [""])[0]
    extra = (params.get("c") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if not uid.isdigit() or not exp_s.isdigit() or not tid or not sig:
        return None, "", "ลิงก์ยืนยันไม่ถูกต้อง"
    if int(uid) != int(user["id"]):
        return None, "", "ปุ่มนี้ไม่ใช่ของบัญชีคุณ"
    if int(exp_s) < int(time.time()):
        return None, "", "⌛ ปุ่มนี้หมดอายุแล้ว กรุณาสั่งใหม่อีกครั้ง"
    expected = _exp_sig(secret, act, int(uid), int(exp_s), tid, extra)
    if not hmac.compare_digest(sig, expected):
        return None, "", "ลายเซ็นปุ่มไม่ถูกต้อง"
    return tid, extra, None


def _resolve_expense_period(spec: str) -> tuple[dict[str, Any], str]:
    """Convert parser period string into filter kwargs + Thai display label."""
    today = db._bkk_today()
    s = (spec or "month").strip()
    if s == "today":
        iso = today.isoformat()
        return {"date_from": iso, "date_to": iso}, f"วันนี้ ({db.format_thai_date(iso)})"
    if s == "month":
        ym = today.strftime("%Y-%m")
        return {"month": ym}, f"เดือน {today.month:02d}/{today.year + 543}"
    if s == "year":
        return {"year": today.year}, f"ปี {today.year + 543}"
    if s.startswith("month:"):
        ym = s.split(":", 1)[1]
        parts = ym.split("-")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return {"month": ym}, f"เดือน {int(parts[1]):02d}/{int(parts[0]) + 543}"
    if s.startswith("year:"):
        yr = s.split(":", 1)[1]
        if yr.isdigit():
            return {"year": int(yr)}, f"ปี {int(yr) + 543}"
    ym = today.strftime("%Y-%m")
    return {"month": ym}, f"เดือน {today.month:02d}/{today.year + 543}"


async def expense_menu_messages(text: str, user: dict[str, Any], line_user_id: str | None,
                                s: Settings) -> list[dict[str, Any]]:
    if not _expense_can_use(user):
        await _log(text, user, line_user_id, None, "expense_forbidden")
        return [flex.text_message("⛔ " + EXPENSE_USER_FORBIDDEN)]
    start_th = db.format_thai_date(s.expense_start_date)
    web_path = "/admin/expenses" if user.get("role") == "admin" else "/my/expenses"
    await _log(text, user, line_user_id, None, "expense_menu_view")
    await permissions.ensure_loaded()
    return [flex.special_expense_menu_card(
        user, start_th, _web_url(s, web_path),
        can_approve=permissions.can(user, "expenses.approve"),
        can_approvals=permissions.can(user, "admin.approvals"),
    )]


async def expense_start_messages(text: str, user: dict[str, Any], line_user_id: str | None,
                                 s: Settings) -> list[dict[str, Any]]:
    if not _expense_can_use(user):
        await _log(text, user, line_user_id, None, "expense_forbidden")
        return [flex.text_message("⛔ " + EXPENSE_USER_FORBIDDEN)]
    if not line_user_id:
        return [flex.text_message("กรุณาใช้คำสั่งนี้ในแชตส่วนตัวกับบอท")]
    await db.start_pending_ocr(int(user["id"]), line_user_id, "expense_claim")
    try:
        if await db.get_pending_logistics_photo(line_user_id, user["id"]):
            await db.clear_pending_logistics_photo(int(user["id"]), line_user_id)
    except Exception:
        log.exception("clearing logistics photo pending before expense scan failed")
    await _log(text, user, line_user_id, None, "expense_pending_started")
    start_th = db.format_thai_date(s.expense_start_date)
    msg = (
        "🧾 พร้อมสแกนใบเสร็จเบิกค่าใช้จ่ายส่วนตัวแล้วครับ\n"
        "กรุณาส่งรูป ใบเสร็จ / บิลน้ำมัน / ทางด่วน / อาหาร / ที่พัก / อุปกรณ์ (JPEG, PNG หรือ WebP) ภายใน 10 นาที\n"
        "AI จะอ่านข้อมูลและจัดหมวดหมู่ให้อัตโนมัติ พร้อมส่งการ์ดให้ตรวจสอบก่อนบันทึก "
        f"(แยกจากบัญชีบริษัท · เริ่มเก็บยอดตั้งแต่ {start_th})\n"
        "พิมพ์  ยกเลิก  หรือ  เสร็จ  เพื่อออกจากโหมดนี้"
    )
    if not s.effective_ocr_provider:
        msg += "\n\n" + ocr.UNCONFIGURED_MSG
    return [flex.text_message(msg)]


async def expense_confirm_messages(scan: dict[str, Any], user: dict[str, Any], s: Settings,
                                   *, category: str | None = None) -> list[dict[str, Any]]:
    sid = scan["scan_id"]
    ex = scan.get("extracted") or {}
    cat = category if category in db.EXPENSE_CATEGORIES else ocr.classify_expense_category(ex)
    desc = ocr.summarize_expense_items(ex)
    secret = s.action_signing_secret
    confirm_data = expense_postback(secret, "exf", user["id"], sid, cat)
    cancel_data = expense_postback(secret, "exx", user["id"], sid)
    quick_cats = [
        ("⛽ ค่าน้ำมัน", "fuel"),
        ("🛣️ ทางด่วน", "toll"),
        ("🍜 อาหาร", "food"),
        ("🏨 ที่พัก", "lodging"),
        ("📎 อุปกรณ์", "supplies"),
        ("📦 อื่น ๆ", "other"),
    ]
    cat_buttons = [
        (lbl, expense_postback(secret, "exc", user["id"], sid, ck))
        for lbl, ck in quick_cats if ck != cat
    ][:6]
    web_path = "/admin/expenses" if user.get("role") == "admin" else "/my/expenses"
    return [flex.expense_confirm_card(
        scan, cat, desc, confirm_data, cat_buttons, cancel_data,
        start_date=s.expense_start_date,
        start_date_th=db.format_thai_date(s.expense_start_date),
        web_url=_web_url(s, web_path),
    )]


async def expense_summary_messages(cmd: Any, text: str, user: dict[str, Any], line_user_id: str | None,
                                   s: Settings) -> list[dict[str, Any]]:
    if not _expense_can_use(user):
        await _log(text, user, line_user_id, None, "expense_forbidden")
        return [flex.text_message("⛔ " + EXPENSE_USER_FORBIDDEN)]
    raw_q = str(cmd.query or "month")
    focus_cat = raw_q.startswith("cat|")
    period_spec = raw_q[4:] if focus_cat else raw_q
    filt, label = _resolve_expense_period(period_spec)
    all_claims = await db.list_expense_claims(user_id=int(user["id"]))
    summary = db.summarize_expenses(all_claims, user_id=int(user["id"]), min_date=s.expense_start_date, **filt)
    title = "🗂️ สรุปค่าใช้จ่ายแยกหมวด" if focus_cat else "🧾 สรุปค่าใช้จ่ายส่วนตัว"
    owner_name = str(user.get("full_name") or user.get("username") or "ผู้ใช้")
    web_path = "/admin/expenses" if user.get("role") == "admin" else "/my/expenses"
    await _log(text, user, line_user_id, None, "expense_summary_view")
    return [flex.expense_summary_card(
        summary,
        title=title,
        period_label=label,
        owner_name=owner_name,
        start_date_th=db.format_thai_date(s.expense_start_date),
        focus_category=focus_cat,
        web_url=_web_url(s, web_path),
    )]


async def expense_list_messages(text: str, user: dict[str, Any], line_user_id: str | None,
                                s: Settings) -> list[dict[str, Any]]:
    if not _expense_can_use(user):
        await _log(text, user, line_user_id, None, "expense_forbidden")
        return [flex.text_message("⛔ " + EXPENSE_USER_FORBIDDEN)]
    claims = await db.list_expense_claims(user_id=int(user["id"]))
    cancel_btns = [
        (f"❌ ยกเลิก {c['claim_id'][-4:]}", expense_postback(s.action_signing_secret, "exd", user["id"], c["claim_id"]))
        for c in claims[:8] if c.get("status") == "pending"
    ]
    web_path = "/admin/expenses" if user.get("role") == "admin" else "/my/expenses"
    await _log(text, user, line_user_id, None, "expense_list_view")
    return [flex.expense_list_card(
        claims, cancel_btns,
        start_date_th=db.format_thai_date(s.expense_start_date),
        web_url=_web_url(s, web_path),
    )]


async def expense_admin_summary_messages(cmd: Any, text: str, user: dict[str, Any], line_user_id: str | None,
                                         s: Settings) -> list[dict[str, Any]]:
    if user.get("role") != "admin" or not user.get("is_active", True):
        await _log(text, user, line_user_id, None, "expense_admin_forbidden")
        return [flex.text_message("⛔ " + EXPENSE_ADMIN_FORBIDDEN)]
    filt, label = _resolve_expense_period(str(cmd.query or "month"))
    all_claims = await db.list_expense_claims()
    summary = db.summarize_expenses(all_claims, min_date=s.expense_start_date, **filt)
    await _log(text, user, line_user_id, None, "expense_admin_summary_view")
    return [flex.expense_admin_summary_card(
        summary,
        period_label=label,
        start_date_th=db.format_thai_date(s.expense_start_date),
        web_url=_web_url(s, "/admin/expenses"),
    )]


async def handle_expense_postback(pact: str, params: dict[str, list[str]], user: dict[str, Any],
                                  line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    if not _expense_can_use(user):
        return [flex.text_message("⛔ " + EXPENSE_USER_FORBIDDEN)]
    tid, extra, err = _verify_expense_pb(s.action_signing_secret, pact, params, user)
    if err or not tid:
        return [flex.text_message("⚠️ " + (err or "คำสั่งไม่ถูกต้อง"))]

    if pact == "exx":
        await _log(f"[postback] expense cancel prompt {tid}", user, line_user_id, None, "expense_prompt_cancelled")
        return [flex.text_message("ยกเลิกการส่งเบิกค่าใช้จ่ายแล้ว (ยังไม่มีการบันทึก)")]

    if pact == "exs":
        try:
            claim = await db.submit_expense_claim(tid, user, line_user_id=line_user_id)
        except db.ExpenseClaimError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        await _log(f"[postback] expense submit {tid}", user, line_user_id, None, "expense_submitted")
        return [flex.expense_claim_card(
            claim,
            headline="✅ ส่งอนุมัติรายการเบิกแล้ว",
            cancel_data=expense_postback(s.action_signing_secret, "exd", user["id"], claim["claim_id"]),
            start_date=s.expense_start_date,
            start_date_th=db.format_thai_date(s.expense_start_date),
        )]

    if pact == "exd":
        try:
            claim, changed = await db.cancel_expense_claim(tid, user, line_user_id=line_user_id)
        except db.ExpenseClaimError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        await _log(f"[postback] expense cancel {tid}", user, line_user_id, None, "expense_cancelled")
        msg = f"✅ ยกเลิกรายการเบิก {claim['claim_id']} แล้ว" if changed else f"ℹ️ รายการ {claim['claim_id']} ถูกยกเลิกไว้แล้ว"
        return [flex.text_message(msg)]

    # Scan-based actions: exo (open), exc (change category), exf (finalize)
    scan = await db.get_ocr_scan(tid)
    if not scan:
        return [flex.text_message(f"⚠️ ไม่พบเอกสารสแกน {tid}")]
    # Non-admin can only submit their own scanned receipts
    if user.get("role") != "admin" and scan.get("created_by_id") is not None and int(scan["created_by_id"]) != int(user["id"]):
        return [flex.text_message("⛔ คุณไม่มีสิทธิ์ใช้เอกสารสแกนของผู้อื่น")]
    if scan.get("status") == "cancelled":
        return [flex.text_message(f"⚠️ เอกสารสแกน {tid} ถูกยกเลิกไปแล้ว")]

    existing = await db.find_active_expense_by_scan(tid)
    if existing:
        return [flex.text_message(f"ℹ️ ใบเสร็จ {tid} ถูกส่งเบิกไปแล้วในรายการ {existing['claim_id']}")]

    if pact in ("exo", "exc"):
        cat = extra if (pact == "exc" and extra in db.EXPENSE_CATEGORIES) else None
        return await expense_confirm_messages(scan, user, s, category=cat)

    if pact == "exf":
        ex = scan.get("extracted") or {}
        cat = extra if extra in db.EXPENSE_CATEGORIES else ocr.classify_expense_category(ex)
        desc = ocr.summarize_expense_items(ex)
        try:
            claim = await db.create_expense_claim(
                {
                    "scan_id": tid,
                    "image_url": scan.get("image_url"),
                    "expense_date": ex.get("doc_date"),
                    "category": cat,
                    "merchant": ex.get("party_name"),
                    "description": desc,
                    "ref_no": ex.get("ref_no"),
                    "subtotal": ex.get("subtotal"),
                    "vat": ex.get("vat"),
                    "total": ex.get("total"),
                    "payment_ref": ex.get("bank_ref"),
                    "note": ex.get("note"),
                },
                user,
                line_user_id=line_user_id,
            )
        except db.ExpenseClaimError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        await _log(f"[postback] expense created {claim['claim_id']} from {tid}", user, line_user_id, None, "expense_created")
        cancel_data = expense_postback(s.action_signing_secret, "exd", user["id"], claim["claim_id"])
        admin_actions = _expense_admin_buttons(s.action_signing_secret, user, claim)
        return [flex.expense_claim_card(
            claim,
            cancel_data=cancel_data,
            start_date=s.expense_start_date,
            start_date_th=db.format_thai_date(s.expense_start_date),
            admin_actions=admin_actions,
        )]

    return []


class ExpenseCreateRequest(BaseModel):
    branch_code: str | None = None
    user_id: int | None = None
    expense_date: str | None = Field(default=None, max_length=20)
    category: str = Field(default="other", max_length=30)
    merchant: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=240)
    ref_no: str | None = Field(default=None, max_length=100)
    subtotal: Any = None
    vat: Any = None
    total: Any = None
    payment_ref: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=400)
    scan_id: str | None = Field(default=None, max_length=64)
    image_url: str | None = Field(default=None, max_length=600)


class ExpenseUpdateRequest(BaseModel):
    branch_code: str | None = None
    expense_date: str | None = Field(default=None, max_length=20)
    category: str | None = Field(default=None, max_length=30)
    merchant: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=240)
    ref_no: str | None = Field(default=None, max_length=100)
    subtotal: Any = None
    vat: Any = None
    total: Any = None
    payment_ref: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=400)


class ExpenseReviewRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=300)
    reimbursement_ref: str | None = Field(default=None, max_length=120)


def _register_uo26(app: FastAPI) -> None:
    page_headers = LOGISTICS_PAGE_HEADERS

    async def _exp_admin_user(request: Request) -> dict[str, Any]:
        user = await _logistics_session_user(request)
        if user.get("role") != "admin":
            raise _admin_error(403, EXPENSE_ADMIN_FORBIDDEN)
        return user

    async def _exp_self_user(request: Request) -> dict[str, Any]:
        user = await _logistics_session_user(request)
        if not _expense_can_use(user):
            raise _admin_error(403, EXPENSE_USER_FORBIDDEN)
        return user

    def _parse_filter_params(
        s: Settings,
        date_from: str | None,
        date_to: str | None,
        year: str | None,
        month: str | None,
        category: str | None,
        status: str | None,
        search: str | None,
        include_before_start: bool,
    ) -> dict[str, Any]:
        df = _ocr_day(date_from)
        dt = _ocr_day(date_to)
        yr_v: int | None = None
        if year and year.strip():
            if not year.strip().isdigit():
                raise _admin_error(400, "รูปแบบปีไม่ถูกต้อง (YYYY)")
            yr_v = int(year.strip())
            if yr_v >= 2400:
                yr_v -= 543
        mo_v: str | None = None
        if month and month.strip():
            if not re.fullmatch(r"\d{4}-\d{2}", month.strip()):
                raise _admin_error(400, "รูปแบบเดือนไม่ถูกต้อง (YYYY-MM)")
            mo_v = month.strip()
        cat_v = category.strip().lower() if (category and category.strip()) else None
        if cat_v and cat_v not in db.EXPENSE_CATEGORIES:
            raise _admin_error(400, "หมวดหมู่ไม่ถูกต้อง")
        st_v = status.strip().lower() if (status and status.strip()) else None
        if st_v and st_v not in db.EXPENSE_STATUSES:
            raise _admin_error(400, "สถานะไม่ถูกต้อง")
        min_d = None if include_before_start else s.expense_start_date
        return {
            "date_from": df, "date_to": dt, "year": yr_v, "month": mo_v,
            "category": cat_v, "status": st_v, "search": search, "min_date": min_d,
        }

    # --- HTML pages ---
    @app.get("/admin/expenses", response_class=HTMLResponse)
    async def admin_expenses_page() -> HTMLResponse:
        return HTMLResponse((STATIC_DIR / "admin-expenses.html").read_text(encoding="utf-8"), headers=page_headers)

    @app.get("/my/expenses", response_class=HTMLResponse)
    async def my_expenses_page() -> HTMLResponse:
        return HTMLResponse((STATIC_DIR / "admin-expenses.html").read_text(encoding="utf-8"), headers=page_headers)

    # --- Admin APIs (strictly admin-only) ---
    @app.get("/api/admin/expenses/summary")
    async def admin_expenses_summary(
        request: Request,
        user_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        year: str | None = None,
        month: str | None = None,
        category: str | None = None,
        status: str | None = None,
        search: str | None = None,
        include_before_start: bool = False,
    ) -> JSONResponse:
        me = await _exp_admin_user(request)
        s: Settings = request.app.state.settings
        flt = _parse_filter_params(s, date_from, date_to, year, month, category, status, search, include_before_start)
        await branches.ensure_loaded()
        all_claims = branches.filter_records_by_branch(await db.list_expense_claims(), me, request.query_params.get("branch"))
        summary = db.summarize_expenses(all_claims, user_id=user_id, **flt)
        users_raw = await db.fetch_all("SELECT id, username, full_name, role, is_active FROM users ORDER BY id ASC")
        users = [{"id": u["id"], "username": u["username"], "full_name": u.get("full_name") or u["username"],
                  "role": u["role"], "groupLabel": permissions.user_group_display(u), "is_active": u.get("is_active", True)} for u in users_raw]
        await permissions.ensure_loaded()
        return JSONResponse({
            "ok": True,
            "mode": "admin",
            "user": {"id": me["id"], "username": me["username"], "full_name": me.get("full_name"), "role": me["role"], "groupLabel": permissions.user_group_label(me)},
            "start_date": s.expense_start_date,
            "start_date_th": db.format_thai_date(s.expense_start_date),
            "categories": db.EXPENSE_CATEGORY_TH,
            "statuses": db.EXPENSE_STATUS_TH,
            "today": db._bkk_today().isoformat(),
            "users": users,
            "summary": summary,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/expenses")
    async def admin_expenses_list(
        request: Request,
        user_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        year: str | None = None,
        month: str | None = None,
        category: str | None = None,
        status: str | None = None,
        search: str | None = None,
        include_before_start: bool = False,
    ) -> JSONResponse:
        me = await _exp_admin_user(request)
        await branches.ensure_loaded()
        s: Settings = request.app.state.settings
        flt = _parse_filter_params(s, date_from, date_to, year, month, category, status, search, include_before_start)
        all_claims = branches.filter_records_by_branch(await db.list_expense_claims(), me, request.query_params.get("branch"))
        items = db.filter_expense_claims(all_claims, user_id=user_id, **flt)
        summary = db.summarize_expenses(all_claims, user_id=user_id, **flt)
        return JSONResponse({
            "ok": True,
            "start_date": s.expense_start_date,
            "start_date_th": db.format_thai_date(s.expense_start_date),
            "items": [{k: v for k, v in c.items() if not k.startswith("_")} for c in items[:1000]],
            "summary": summary,
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/expenses")
    async def admin_expenses_create(request: Request, body: ExpenseCreateRequest) -> JSONResponse:
        me = await _exp_admin_user(request)
        target_user = None
        if body.user_id is not None and int(body.user_id) != int(me["id"]):
            target_user = await db.get_user_by_id(int(body.user_id))
            if not target_user:
                raise _admin_error(404, "ไม่พบผู้ใช้ที่ระบุ")
        exp_data = body.model_dump(exclude={"user_id"})
        exp_data["branch_code"] = await _resolve_create_branch(me, exp_data.get("branch_code"))
        try:
            claim = await db.create_expense_claim(exp_data, me, target_user=target_user)
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        s: Settings = request.app.state.settings
        warn = (f"วันที่ใบเสร็จ ({claim['expense_date']}) อยู่ก่อนวันที่เริ่มเก็บยอด ({db.format_thai_date(s.expense_start_date)})"
                if claim["expense_date"] < s.expense_start_date else None)
        return JSONResponse({"ok": True, "claim": claim, "warning": warn}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.patch("/api/admin/expenses/{claim_id}")
    async def admin_expenses_update(request: Request, claim_id: str, body: ExpenseUpdateRequest) -> JSONResponse:
        me = await _exp_admin_user(request)
        changes = body.model_dump(exclude_unset=True)
        try:
            claim = await db.update_expense_claim(claim_id, changes, me)
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "claim": claim}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/expenses/{claim_id}/approve")
    async def admin_expenses_approve(request: Request, claim_id: str) -> JSONResponse:
        me = await _exp_admin_user(request)
        try:
            claim = await db.review_expense_claim(claim_id, "approve", me)
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "claim": claim}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/expenses/{claim_id}/reject")
    async def admin_expenses_reject(request: Request, claim_id: str, body: ExpenseReviewRequest | None = None) -> JSONResponse:
        me = await _exp_admin_user(request)
        try:
            claim = await db.review_expense_claim(claim_id, "reject", me, reason=(body.reason if body else None))
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "claim": claim}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/expenses/{claim_id}/reimburse")
    async def admin_expenses_reimburse(request: Request, claim_id: str, body: ExpenseReviewRequest | None = None) -> JSONResponse:
        me = await _exp_admin_user(request)
        try:
            claim = await db.review_expense_claim(
                claim_id, "reimburse", me, reimbursement_ref=(body.reimbursement_ref if body else None))
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "claim": claim}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/expenses/{claim_id}/cancel")
    async def admin_expenses_cancel(request: Request, claim_id: str) -> JSONResponse:
        me = await _exp_admin_user(request)
        try:
            claim, _changed = await db.cancel_expense_claim(claim_id, me)
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "claim": claim}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/expenses/export")
    async def admin_expenses_export(
        request: Request,
        format: str = "csv",
        user_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        year: str | None = None,
        month: str | None = None,
        category: str | None = None,
        status: str | None = None,
        search: str | None = None,
        include_before_start: bool = False,
    ) -> Response:
        await _exp_admin_user(request)
        s: Settings = request.app.state.settings
        flt = _parse_filter_params(s, date_from, date_to, year, month, category, status, search, include_before_start)
        items = await db.list_expense_claims(user_id=user_id, **flt)
        headers, rows = exports.export_expense_claims(items, db.EXPENSE_CATEGORY_TH, db.EXPENSE_STATUS_TH)
        fmt = (format or "csv").strip().lower()
        stamp = db._bkk_today().strftime("%Y%m%d")
        if fmt == "xlsx":
            content = exports.to_xlsx("expenses", headers, rows)
            return Response(content=content,
                            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            headers={"Content-Disposition": f'attachment; filename="expenses-{stamp}.xlsx"',
                                     "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        content = exports.to_csv(headers, rows)
        return Response(content=content, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="expenses-{stamp}.csv"',
                                 "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    # --- Personal self-service APIs (strictly scoped to logged-in user's own user_id) ---
    @app.get("/api/my/expenses/summary")
    async def my_expenses_summary(
        request: Request,
        date_from: str | None = None,
        date_to: str | None = None,
        year: str | None = None,
        month: str | None = None,
        category: str | None = None,
        status: str | None = None,
        search: str | None = None,
        include_before_start: bool = False,
    ) -> JSONResponse:
        me = await _exp_self_user(request)
        s: Settings = request.app.state.settings
        flt = _parse_filter_params(s, date_from, date_to, year, month, category, status, search, include_before_start)
        own_claims = await db.list_expense_claims(user_id=int(me["id"]))
        summary = db.summarize_expenses(own_claims, user_id=int(me["id"]), **flt)
        await permissions.ensure_loaded()
        return JSONResponse({
            "ok": True,
            "mode": "self",
            "user": {"id": me["id"], "username": me["username"], "full_name": me.get("full_name"), "role": me["role"], "groupLabel": permissions.user_group_label(me)},
            "start_date": s.expense_start_date,
            "start_date_th": db.format_thai_date(s.expense_start_date),
            "categories": db.EXPENSE_CATEGORY_TH,
            "statuses": db.EXPENSE_STATUS_TH,
            "today": db._bkk_today().isoformat(),
            "users": [],
            "summary": summary,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/my/expenses")
    async def my_expenses_list(
        request: Request,
        date_from: str | None = None,
        date_to: str | None = None,
        year: str | None = None,
        month: str | None = None,
        category: str | None = None,
        status: str | None = None,
        search: str | None = None,
        include_before_start: bool = False,
    ) -> JSONResponse:
        me = await _exp_self_user(request)
        s: Settings = request.app.state.settings
        flt = _parse_filter_params(s, date_from, date_to, year, month, category, status, search, include_before_start)
        own_claims = await db.list_expense_claims(user_id=int(me["id"]))
        items = db.filter_expense_claims(own_claims, user_id=int(me["id"]), **flt)
        summary = db.summarize_expenses(own_claims, user_id=int(me["id"]), **flt)
        return JSONResponse({
            "ok": True,
            "start_date": s.expense_start_date,
            "start_date_th": db.format_thai_date(s.expense_start_date),
            "items": [{k: v for k, v in c.items() if not k.startswith("_")} for c in items[:1000]],
            "summary": summary,
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/my/expenses")
    async def my_expenses_create(request: Request, body: ExpenseCreateRequest) -> JSONResponse:
        me = await _exp_self_user(request)
        try:
            claim = await db.create_expense_claim(body.model_dump(exclude={"user_id"}), me)
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        s: Settings = request.app.state.settings
        warn = (f"วันที่ใบเสร็จ ({claim['expense_date']}) อยู่ก่อนวันที่เริ่มเก็บยอด ({db.format_thai_date(s.expense_start_date)})"
                if claim["expense_date"] < s.expense_start_date else None)
        return JSONResponse({"ok": True, "claim": claim, "warning": warn}, status_code=201,
                            headers={"Cache-Control": "no-store"})

    @app.patch("/api/my/expenses/{claim_id}")
    async def my_expenses_update(request: Request, claim_id: str, body: ExpenseUpdateRequest) -> JSONResponse:
        me = await _exp_self_user(request)
        changes = body.model_dump(exclude_unset=True)
        try:
            claim = await db.update_expense_claim(claim_id, changes, me)
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "claim": claim}, headers={"Cache-Control": "no-store"})

    @app.post("/api/my/expenses/{claim_id}/submit")
    async def my_expenses_submit(request: Request, claim_id: str) -> JSONResponse:
        _check_admin_csrf(request)
        me = await _exp_self_user(request)
        try:
            claim = await db.submit_expense_claim(claim_id, me)
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "claim": claim}, headers={"Cache-Control": "no-store"})

    @app.post("/api/admin/expenses/{claim_id}/submit")
    async def admin_expenses_submit(request: Request, claim_id: str) -> JSONResponse:
        _check_admin_csrf(request)
        me = await _exp_admin_user(request)
        try:
            claim = await db.submit_expense_claim(claim_id, me)
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "claim": claim}, headers={"Cache-Control": "no-store"})

    @app.post("/api/my/expenses/{claim_id}/cancel")
    async def my_expenses_cancel(request: Request, claim_id: str) -> JSONResponse:
        me = await _exp_self_user(request)
        try:
            claim, _changed = await db.cancel_expense_claim(claim_id, me)
        except db.ExpenseClaimError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        return JSONResponse({"ok": True, "claim": claim}, headers={"Cache-Control": "no-store"})

    @app.get("/api/my/expenses/export")
    async def my_expenses_export(
        request: Request,
        format: str = "csv",
        date_from: str | None = None,
        date_to: str | None = None,
        year: str | None = None,
        month: str | None = None,
        category: str | None = None,
        status: str | None = None,
        search: str | None = None,
        include_before_start: bool = False,
    ) -> Response:
        me = await _exp_self_user(request)
        s: Settings = request.app.state.settings
        flt = _parse_filter_params(s, date_from, date_to, year, month, category, status, search, include_before_start)
        items = await db.list_expense_claims(user_id=int(me["id"]), **flt)
        headers, rows = exports.export_expense_claims(items, db.EXPENSE_CATEGORY_TH, db.EXPENSE_STATUS_TH)
        fmt = (format or "csv").strip().lower()
        stamp = db._bkk_today().strftime("%Y%m%d")
        if fmt == "xlsx":
            content = exports.to_xlsx("my-expenses", headers, rows)
            return Response(content=content,
                            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            headers={"Content-Disposition": f'attachment; filename="my-expenses-{stamp}.xlsx"',
                                     "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        content = exports.to_csv(headers, rows)
        return Response(content=content, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="my-expenses-{stamp}.csv"',
                                 "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


# ================================================================== UO-27: create quotation in LINE chat (สร้างใบเสนอราคา)
QW_STATE_TYPE = "quote_wiz_state"
QW_CLEAR_TYPE = "quote_wiz_cleared"
QW_TTL_MINUTES = 60
QW_ACTS = ("qwcu", "qwpk", "qwx", "qwrm", "qwst", "qwve", "qwvi", "qwvn", "qwok", "qwsh", "qwsn")
QW_CANCEL_WORDS = {"ยกเลิก", "cancel", "ยกเลิกใบเสนอราคา", "หยุด"}
QW_BACK_WORDS = {"กลับ", "ย้อนกลับ", "back", "ดูร่าง", "ร่าง"}
QW_ADD_WORDS = {"เพิ่มสินค้าอีก", "เพิ่มสินค้า", "เพิ่มรายการ", "เพิ่มอีก"}
QW_CUSTOM_WORDS = {"รายการเอง", "เพิ่มรายการเอง", "สินค้าเอง", "รายการพิเศษ"}
QW_SKIP_WORDS = {"ข้าม", "skip", "-", "ไม่ใส่", "ใช้ราคาเดิม", "ราคาเดิม"}
QW_MAX_ITEMS = 50
QW_ITEM_HINT = ("📦 เพิ่มสินค้า: พิมพ์ SKU หรือชื่อสินค้า เช่น  SKU-101  หรือ  กาแฟ\n"
                "พิมพ์พร้อมจำนวน/ราคาได้ เช่น  SKU-101 10  หรือ  SKU-101 10 6.5\n"
                "รายการที่ไม่มีในสต็อก: พิมพ์  รายการเอง | ชื่อรายการ | จำนวน | ราคา\n"
                "พิมพ์  ยกเลิก  เพื่อออกจากการสร้างใบเสนอราคา")


async def _qw_save(user_id: int, line_user_id: str, state: dict[str, Any]) -> None:
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (user_id, line_user_id, json.dumps(state, ensure_ascii=False), QW_STATE_TYPE),
    )


async def _qw_clear(user_id: int, line_user_id: str | None) -> None:
    if not line_user_id:
        return
    try:
        await db.execute(
            "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
            (user_id, line_user_id, "[quote wizard] cleared", QW_CLEAR_TYPE),
        )
    except Exception:
        log.exception("quote wizard clear failed")


async def _qw_load(user_id: int, line_user_id: str | None) -> dict[str, Any] | None:
    if not line_user_id:
        return None
    try:
        row = await db.fetch_one(
        """
        SELECT raw_query, response_type, user_id,
               created_at >= NOW() - make_interval(mins => %s) AS fresh
        FROM chatbot_logs
        WHERE line_user_id = %s AND response_type IN (%s, %s)
        ORDER BY id DESC LIMIT 1
        """,
            (QW_TTL_MINUTES, line_user_id, QW_STATE_TYPE, QW_CLEAR_TYPE),
        )
    except Exception:
        return None
    if not row or row["response_type"] != QW_STATE_TYPE or not row["fresh"] or row["user_id"] != user_id:
        return None
    try:
        st = json.loads(row["raw_query"] or "{}")
    except Exception:
        return None
    return st if isinstance(st, dict) and st.get("step") else None


def _qw_sig(secret: str, *parts: Any) -> str:
    msg = "uo27-quote:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def quote_wiz_postback(secret: str, act: str, user_id: int, wid: str, extra: str = "",
                       now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + QW_TTL_MINUTES * 60
    fields: dict[str, Any] = {"act": act, "u": int(user_id), "e": exp, "i": wid}
    if extra:
        fields["c"] = extra
    fields["s"] = _qw_sig(secret, act, int(user_id), exp, wid, extra)
    return urlencode(fields)


def _qw_verify(secret: str, act: str, params: dict[str, list[str]], user: dict[str, Any]) -> tuple[str | None, str, str | None]:
    uid = (params.get("u") or [""])[0]
    exp_s = (params.get("e") or [""])[0]
    wid = (params.get("i") or [""])[0]
    extra = (params.get("c") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if not uid.isdigit() or not exp_s.isdigit() or not wid or not sig:
        return None, "", "ปุ่มไม่ถูกต้อง"
    if int(uid) != int(user["id"]):
        return None, "", "ปุ่มนี้ไม่ใช่ของบัญชีคุณ"
    if not hmac.compare_digest(sig, _qw_sig(secret, act, int(uid), int(exp_s), wid, extra)):
        return None, "", "ลายเซ็นปุ่มไม่ถูกต้อง"
    if int(exp_s) < int(time.time()):
        return None, "", "⌛ ปุ่มนี้หมดอายุแล้ว กรุณาพิมพ์  สร้างใบเสนอราคา  ใหม่"
    return wid, extra, None


def _qw_num(tok: str) -> float | None:
    t = tok.replace(",", "").replace("บาท", "").strip()
    try:
        v = float(t)
    except ValueError:
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _qw_split_qty_price(text: str) -> tuple[str, float | None, float | None]:
    """'SKU-101 10 6.5' -> ('SKU-101', 10, 6.5); 'กาแฟ 3' -> ('กาแฟ', 3, None)."""
    toks = text.split()
    nums: list[float] = []
    while len(toks) > 1 and len(nums) < 2:
        v = _qw_num(toks[-1])
        if v is None:
            break
        nums.insert(0, v)
        toks.pop()
    head = " ".join(toks).strip()
    if len(nums) == 2:
        return head, nums[0], nums[1]
    if len(nums) == 1:
        return head, nums[0], None
    return head, None, None


async def _qw_totals(st: dict[str, Any]) -> dict[str, Any]:
    items = quotes.clean_items(st.get("items") or []) if st.get("items") else []
    vat = st.get("vat_mode") or (await quotes.get_profile()).get("default_vat_mode") or "exclude"
    return quotes.compute_totals(items, st.get("discount_type") or "amount", st.get("discount_value") or 0, vat)


def _qw_draft_buttons(s: Settings, user: dict[str, Any], st: dict[str, Any]) -> dict[str, str]:
    sec, uid, wid = s.action_signing_secret, int(user["id"]), st["wid"]
    return {"settings": quote_wiz_postback(sec, "qwst", uid, wid),
            "create": quote_wiz_postback(sec, "qwok", uid, wid),
            "remove": quote_wiz_postback(sec, "qwrm", uid, wid),
            "cancel": quote_wiz_postback(sec, "qwx", uid, wid)}


async def _qw_draft_card(s: Settings, user: dict[str, Any], st: dict[str, Any], hint: str | None = None,
                         title: str = "🧾 ร่างใบเสนอราคา") -> dict[str, Any]:
    return flex.quote_draft_card(st, await _qw_totals(st), _qw_draft_buttons(s, user, st), title=title, hint=hint)


async def _qw_customers() -> list[dict[str, Any]]:
    try:
        snap = await db.ar_snapshot()
    except Exception:
        log.exception("quote wizard customer lookup failed")
        return []
    out = []
    for c in snap.get("customers") or []:
        if c.get("is_active", True):
            out.append({k: c.get(k) for k in ("customer_id", "company_name", "project_name", "contact_name", "phone",
                                              "email", "tax_id", "address")})
    return out


def _qw_customer_from_ar(c: dict[str, Any]) -> dict[str, Any]:
    return {k: c.get(k) for k in ("company_name", "project_name", "contact_name", "phone", "email", "tax_id",
                                  "address")}


async def _qw_customer_prompt(s: Settings, user: dict[str, Any], st: dict[str, Any]) -> dict[str, Any]:
    custs = (await _qw_customers())[:6]
    st["cust_choices"] = [c.get("customer_id") for c in custs]
    data = [quote_wiz_postback(s.action_signing_secret, "qwcu", int(user["id"]), st["wid"], str(i))
            for i in range(len(custs))]
    return flex.quote_customer_prompt_card(custs, data)


async def quote_wizard_start(customer: str, text: str, user: dict[str, Any], line_user_id: str | None,
                             s: Settings) -> list[dict[str, Any]]:
    if not quote_caps(user)["canManage"]:
        await _log(text, user, line_user_id, None, "quote_create_forbidden")
        return [flex.text_message("⛔ " + QUOTE_FORBIDDEN_MSG)]
    if not line_user_id:
        return [flex.text_message("⚠️ กรุณาสร้างใบเสนอราคาในแชตส่วนตัวกับบอทครับ")]
    st: dict[str, Any] = {"wid": secrets.token_hex(4), "step": "customer", "customer": {}, "customer_id": None,
                          "items": []}
    msgs: list[dict[str, Any]] = []
    customer = (customer or "").strip()
    if customer:
        st["customer"] = {"company_name": customer[:200]}
        st["step"] = "cust_extra"
        await _qw_save(user["id"], line_user_id, st)
        await _log(text, user, line_user_id, None, "quote_create_start")
        return [flex.text_message(_qw_extra_prompt(customer))]
    card = await _qw_customer_prompt(s, user, st)
    await _qw_save(user["id"], line_user_id, st)
    await _log(text, user, line_user_id, None, "quote_create_start")
    msgs.append(card)
    return msgs


def _qw_extra_prompt(name: str) -> str:
    return (f"👤 ลูกค้า: {name}\n\n"
            "ถ้าต้องการใส่เบอร์โทร/เลขผู้เสียภาษี พิมพ์ได้เลย เช่น  โทร 081-234-5678 เลขผู้เสียภาษี 0123456789012\n"
            "ถ้าไม่ต้องใส่ พิมพ์  ข้าม  เพื่อไปเพิ่มสินค้าต่อครับ")


async def _qw_catalog(query: str, user: dict[str, Any], limit: int = 8) -> list[dict[str, Any]]:
    wh_ids, _ = await _sales_warehouse_scope(user)
    return await quotes.quote_catalog(query, limit, warehouse_ids=(sorted(wh_ids) if wh_ids is not None else None))


def _qw_item_from_product(p: dict[str, Any], qty: float | None, price: float | None) -> dict[str, Any]:
    return {"product_id": p.get("id"), "sku": p.get("sku"), "name": p.get("name"), "brand": p.get("brand"),
            "description": "", "unit": p.get("unit") or "ชิ้น", "qty": qty if qty is not None else 1,
            "unit_price": price if price is not None else float(p.get("sale_price") or 0),
            "discount_type": "amount", "discount_value": 0, "image_url": p.get("image_url") or ""}


def _qw_safe_image(url: Any) -> str:
    u = str(url or "").strip()
    return u if u.lower().startswith("https://") else ""


async def _qw_add_item(s: Settings, user: dict[str, Any], line_user_id: str, st: dict[str, Any],
                       item: dict[str, Any]) -> list[dict[str, Any]]:
    if len(st.get("items") or []) >= QW_MAX_ITEMS:
        return [flex.text_message(f"⚠️ เพิ่มได้สูงสุด {QW_MAX_ITEMS} รายการต่อใบในแชตครับ กด  ✅ ออกใบเสนอราคา  ได้เลย")]
    item["image_url"] = _qw_safe_image(item.get("image_url"))
    try:
        cleaned = quotes.clean_items((st.get("items") or []) + [item])
    except quotes.QuoteError as exc:
        return [flex.text_message("⚠️ " + exc.message + "\nกรุณาพิมพ์ใหม่ หรือพิมพ์  ยกเลิก")]
    st["items"] = cleaned
    st["step"] = "items"
    st.pop("pending", None)
    st.pop("pick", None)
    await _qw_save(user["id"], line_user_id, st)
    return [await _qw_draft_card(s, user, st, hint="✅ เพิ่มรายการแล้ว · พิมพ์ SKU/ชื่อสินค้าเพื่อเพิ่มต่อ หรือกดปุ่มด้านล่าง")]


async def _qw_ask_qty(s: Settings, user: dict[str, Any], line_user_id: str, st: dict[str, Any],
                      item: dict[str, Any], qty: float | None, price: float | None) -> list[dict[str, Any]]:
    if qty is not None and price is not None:
        item["qty"], item["unit_price"] = qty, price
        return await _qw_add_item(s, user, line_user_id, st, item)
    st["pending"] = item
    if qty is None:
        st["step"] = "qty"
        await _qw_save(user["id"], line_user_id, st)
        return [flex.text_message(f"📦 {item.get('name')}\nจำนวนเท่าไหร่ครับ? พิมพ์ตัวเลข เช่น  10\n"
                                  "ใส่ราคาพิเศษต่อท้ายได้ เช่น  10 6.5   (พิมพ์  ยกเลิก  เพื่อออก)")]
    item["qty"] = qty
    st["step"] = "price"
    await _qw_save(user["id"], line_user_id, st)
    return [flex.text_message(f"📦 {item.get('name')} × {qty:g} {item.get('unit') or 'ชิ้น'}\n"
                              f"ราคา/หน่วย: ใช้ราคาขาย {_qw_money(item.get('unit_price'))} บาท — พิมพ์  ข้าม\n"
                              "หรือพิมพ์ราคาพิเศษ เช่น  6.5")]


def _qw_money(v: Any) -> str:
    try:
        return f"{float(v or 0):,.2f}"
    except (TypeError, ValueError):
        return str(v)


async def _qw_search_item(s: Settings, user: dict[str, Any], line_user_id: str, st: dict[str, Any],
                          text: str) -> list[dict[str, Any]]:
    head, qty, price = _qw_split_qty_price(text)
    if not head:
        return [flex.text_message("⚠️ " + QW_ITEM_HINT)]
    found = await _qw_catalog(head, user)
    exact = [p for p in found if str(p.get("sku") or "").lower() == head.lower()]
    if len(exact) == 1:
        found = exact
    if not found:
        st["step"] = "items"
        st["custom_name"] = head[:500]
        await _qw_save(user["id"], line_user_id, st)
        msg = flex.text_message(f"🔎 ไม่พบสินค้า '{head}' ในระบบ\n"
                                "ถ้าต้องการเพิ่มเป็นรายการพิมพ์เอง ให้พิมพ์:\n"
                                f"รายการเอง | {head} | จำนวน | ราคา\n"
                                "หรือพิมพ์ SKU/ชื่ออื่นเพื่อค้นหาใหม่")
        return [msg]
    if len(found) == 1:
        return await _qw_ask_qty(s, user, line_user_id, st, _qw_item_from_product(found[0], None, None), qty, price)
    st["step"] = "pick"
    st["pick"] = [{"p": p, "qty": qty, "price": price} for p in found]
    st["pick"] = [{"p": {k: p.get(k) for k in ("id", "sku", "name", "brand", "unit", "sale_price", "image_url",
                                                "available_qty")}, "qty": qty, "price": price} for p in found]
    await _qw_save(user["id"], line_user_id, st)
    data = [quote_wiz_postback(s.action_signing_secret, "qwpk", int(user["id"]), st["wid"], str(i))
            for i in range(len(found))]
    custom = quote_wiz_postback(s.action_signing_secret, "qwpk", int(user["id"]), st["wid"], "c")
    return [flex.quote_product_pick_carousel(head, found, data, custom),
            flex.text_message("👆 เลื่อนดูแล้วกด  ✅ เลือกสินค้านี้  หรือพิมพ์ SKU/ชื่อใหม่เพื่อค้นหาอีกครั้ง")]


async def _qw_custom_item(s: Settings, user: dict[str, Any], line_user_id: str, st: dict[str, Any],
                          text: str) -> list[dict[str, Any]]:
    parts = [p.strip() for p in text.split("|")]
    if parts and parts[0].lower() in QW_CUSTOM_WORDS:
        parts = parts[1:]
    elif len(parts) == 3 and st.get("step") == "custom":
        pass
    if len(parts) < 3 or not parts[0]:
        st["step"] = "custom"
        await _qw_save(user["id"], line_user_id, st)
        return [flex.text_message("✍️ เพิ่มรายการเอง: พิมพ์รูปแบบ\nรายการเอง | ชื่อรายการ | จำนวน | ราคา\n"
                                  "เช่น  รายการเอง | ค่าขนส่ง | 1 | 500\n(พิมพ์  กลับ  เพื่อกลับไปร่าง)")]
    qty = _qw_num(parts[1])
    price = _qw_num(parts[2])
    if qty is None or qty <= 0 or price is None or price < 0:
        return [flex.text_message("⚠️ จำนวนและราคาต้องเป็นตัวเลข เช่น  รายการเอง | ค่าขนส่ง | 1 | 500")]
    item = {"product_id": None, "sku": "", "name": parts[0][:500], "brand": "", "unit": "งาน",
            "description": parts[3][:1000] if len(parts) > 3 else "", "qty": qty, "unit_price": price,
            "discount_type": "amount", "discount_value": 0, "image_url": ""}
    return await _qw_add_item(s, user, line_user_id, st, item)


async def _qw_settings_card(s: Settings, user: dict[str, Any], st: dict[str, Any]) -> dict[str, Any]:
    prof = await quotes.get_profile()
    totals = await _qw_totals(st)
    vd = st.get("validity_days")
    if vd is None:
        vd = int(prof.get("default_validity_days") or 30)
    sec, uid, wid = s.action_signing_secret, int(user["id"]), st["wid"]
    btns = {"vat_exclude": quote_wiz_postback(sec, "qwve", uid, wid),
            "vat_include": quote_wiz_postback(sec, "qwvi", uid, wid),
            "vat_none": quote_wiz_postback(sec, "qwvn", uid, wid),
            "cancel": quote_wiz_postback(sec, "qwx", uid, wid)}
    d = dict(st)
    if st.get("notes") is None and prof.get("default_terms"):
        d["notes"] = prof.get("default_terms")
    return flex.quote_settings_card(d, totals, int(vd), btns)


def _qw_fields(st: dict[str, Any]) -> dict[str, Any]:
    f: dict[str, Any] = {"customer": st.get("customer") or {}, "items": st.get("items") or [],
                         "overall_discount_type": st.get("discount_type") or "amount",
                         "overall_discount_value": st.get("discount_value") or 0}
    if st.get("customer_id"):
        f["customer_id"] = st["customer_id"]
    if st.get("vat_mode"):
        f["vat_mode"] = st["vat_mode"]
    if st.get("validity_days") is not None:
        f["validity_days"] = st["validity_days"]
    if st.get("notes") is not None:
        f["notes"] = st["notes"]
    return f


async def _qw_created_messages(s: Settings, user: dict[str, Any], q: dict[str, Any]) -> list[dict[str, Any]]:
    v = quotes.view(q)
    sec, uid, qid = s.action_signing_secret, int(user["id"]), str(q["quote_id"])
    btns = {
        "share": quote_wiz_postback(sec, "qwsh", uid, qid),
        "sent": quote_wiz_postback(sec, "qwsn", uid, qid),
        "promptpay": promptpay_postback(sec, "ppq", uid, qid),
    }
    if _is_active_admin(user) and q.get("status") in ("draft", "sent"):
        st_cur = str(q.get("status") or "draft")
        btns["approve"] = approval_postback(sec, uid, "qt", qid, "approve", st_cur)
        btns["reject"] = approval_postback(sec, uid, "qt", qid, "reject", st_cur)
    return [flex.quote_created_card(v, btns, _web_url(s, "/admin/quote"))]


async def _qw_create(s: Settings, user: dict[str, Any], line_user_id: str, st: dict[str, Any]) -> list[dict[str, Any]]:
    if not st.get("items"):
        return [flex.text_message("⚠️ ยังไม่มีรายการสินค้า กรุณาเพิ่มสินค้าอย่างน้อย 1 รายการก่อนครับ")]
    if st.get("created_id"):
        try:
            q = await quotes.get_quote(st["created_id"])
            return await _qw_created_messages(s, user, q)
        except quotes.QuoteError:
            pass
    try:
        q = await quotes.create_quote(_qw_fields(st), user)
    except quotes.QuoteError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _qw_clear(user["id"], line_user_id)
    await _log(f"[quote wizard] created {q['quote_no']}", user, line_user_id, None, "quote_created_line")
    return await _qw_created_messages(s, user, q)


async def quote_wizard_text(text: str, st: dict[str, Any], user: dict[str, Any], line_user_id: str,
                            s: Settings) -> list[dict[str, Any]] | None:
    """Handle text while the quotation wizard is open. Returns None to let the text run as a normal command."""
    raw = " ".join(text.translate(THAI_DIGITS).split())
    low = raw.lower()
    if low in QW_CANCEL_WORDS:
        await _qw_clear(user["id"], line_user_id)
        await _log(text, user, line_user_id, None, "quote_create_cancelled")
        return [flex.text_message("❌ ยกเลิกการสร้างใบเสนอราคาแล้ว (ยังไม่มีการบันทึก)")]
    cmd = parse_message(text)
    if cmd.kind == "quote_create":
        return await quote_wizard_start(cmd.query, text, user, line_user_id, s)
    if cmd.kind not in ("search", "photo_done", "empty"):
        # Another recognised command ends the draft and runs normally.
        await _qw_clear(user["id"], line_user_id)
        return None
    step = st.get("step")

    if step == "customer":
        if low in QW_SKIP_WORDS or low in QW_BACK_WORDS:
            return [flex.text_message("👤 กรุณาพิมพ์ชื่อลูกค้า หรือกดเลือกลูกค้าจากการ์ดด้านบนครับ")]
        match = next((c for c in await _qw_customers()
                      if raw.lower() in {str(c.get(k) or "").strip().lower() for k in ("company_name", "project_name")}
                      - {""}), None)
        if match:
            st["customer"] = _qw_customer_from_ar(match)
            st["customer_id"] = match.get("customer_id")
            st["step"] = "items"
            await _qw_save(user["id"], line_user_id, st)
            return [await _qw_draft_card(s, user, st, title="🧾 ร่างใบเสนอราคา · ขั้นที่ 2/3"),
                    flex.text_message(QW_ITEM_HINT)]
        st["customer"] = {"company_name": raw[:200]}
        st["customer_id"] = None
        st["step"] = "cust_extra"
        await _qw_save(user["id"], line_user_id, st)
        return [flex.text_message(_qw_extra_prompt(raw[:200]))]

    if step == "cust_extra":
        if low not in QW_SKIP_WORDS and low not in QW_BACK_WORDS:
            cust = dict(st.get("customer") or {})
            m = re.search(r"(?:โทร|เบอร์|tel\.?)\s*[:.]?\s*([0-9+\-() ]{6,30})", raw, re.I)
            if m:
                cust["phone"] = m.group(1).strip()
            m = re.search(r"(?:เลขผู้เสียภาษี|เลขประจำตัวผู้เสียภาษี|tax(?:\s*id)?)\s*[:.]?\s*([0-9\- ]{10,20})", raw, re.I)
            if m:
                cust["tax_id"] = re.sub(r"\D", "", m.group(1))[:30]
            if not m and not cust.get("phone") and re.fullmatch(r"[0-9+\-() ]{8,20}", raw):
                cust["phone"] = raw
            if not cust.get("phone") and not cust.get("tax_id"):
                cust["contact_name"] = raw[:200]
            st["customer"] = cust
        st["step"] = "items"
        await _qw_save(user["id"], line_user_id, st)
        return [await _qw_draft_card(s, user, st, title="🧾 ร่างใบเสนอราคา · ขั้นที่ 2/3"),
                flex.text_message(QW_ITEM_HINT)]

    if low in QW_BACK_WORDS:
        st["step"] = "items"
        st.pop("pending", None)
        await _qw_save(user["id"], line_user_id, st)
        return [await _qw_draft_card(s, user, st)]

    if step == "qty":
        item = dict(st.get("pending") or {})
        if low in QW_SKIP_WORDS:
            qty, price = 1.0, None
        else:
            toks = raw.replace("x", " ").replace("×", " ").split()
            nums = [_qw_num(t) for t in toks]
            if not toks or any(n is None for n in nums) or len(nums) > 2:
                return [flex.text_message("⚠️ กรุณาพิมพ์จำนวนเป็นตัวเลข เช่น  10  หรือ  10 6.5 (จำนวน + ราคาพิเศษ)")]
            qty, price = nums[0], (nums[1] if len(nums) == 2 else None)
        if qty is None or qty <= 0:
            return [flex.text_message("⚠️ จำนวนต้องมากกว่า 0")]
        return await _qw_ask_qty_done(s, user, line_user_id, st, item, qty, price)

    if step == "price":
        item = dict(st.get("pending") or {})
        if low not in QW_SKIP_WORDS:
            v = _qw_num(raw)
            if v is None or v < 0:
                return [flex.text_message("⚠️ กรุณาพิมพ์ราคาเป็นตัวเลข เช่น  6.5  หรือพิมพ์  ข้าม  เพื่อใช้ราคาขาย")]
            item["unit_price"] = v
        return await _qw_add_item(s, user, line_user_id, st, item)

    if step == "custom" or raw.split("|")[0].strip().lower() in QW_CUSTOM_WORDS:
        if step == "custom" and "|" not in raw and low not in QW_CUSTOM_WORDS:
            return [flex.text_message("✍️ กรุณาพิมพ์รูปแบบ  ชื่อรายการ | จำนวน | ราคา  เช่น  ค่าขนส่ง | 1 | 500\n"
                                      "(หรือพิมพ์  กลับ  เพื่อกลับไปร่าง)")]
        return await _qw_custom_item(s, user, line_user_id, st, raw)

    if step == "settings":
        m = re.fullmatch(r"(?:ส่วนลด|ลด)\s*([0-9.,]+)\s*(%|เปอร์เซ็นต์|บาท)?", raw)
        if m:
            v = _qw_num(m.group(1))
            pct = m.group(2) in ("%", "เปอร์เซ็นต์")
            if v is None or v < 0 or (pct and v > 100):
                return [flex.text_message("⚠️ ส่วนลดไม่ถูกต้อง")]
            trial = dict(st, discount_type="percent" if pct else "amount", discount_value=v)
            try:
                await _qw_totals(trial)
            except quotes.QuoteError as exc:
                return [flex.text_message("⚠️ " + exc.message)]
            st.update(discount_type=trial["discount_type"], discount_value=v)
            await _qw_save(user["id"], line_user_id, st)
            return [await _qw_settings_card(s, user, st)]
        m = re.fullmatch(r"(?:ยืนราคา|อายุใบเสนอราคา)\s*([0-9]+)\s*(?:วัน)?", raw)
        if m:
            n = int(m.group(1))
            if n > 3650:
                return [flex.text_message("⚠️ จำนวนวันที่ยืนราคาต้องอยู่ระหว่าง 0–3650")]
            st["validity_days"] = n
            await _qw_save(user["id"], line_user_id, st)
            return [await _qw_settings_card(s, user, st)]
        if raw.startswith("vat") or raw.startswith("แวต") or raw.startswith("ภาษี"):
            mode = ("none" if ("ไม่" in raw or "none" in low) else
                    "include" if ("รวม" in raw or "include" in low) else
                    "exclude" if ("แยก" in raw or "exclude" in low) else None)
            if mode:
                st["vat_mode"] = mode
                await _qw_save(user["id"], line_user_id, st)
                return [await _qw_settings_card(s, user, st)]
        m = re.match(r"^(?:หมายเหตุ|note)\s*[:.]?\s*(.*)$", raw, re.I)
        if m:
            st["notes"] = m.group(1).strip()[:3000]
            await _qw_save(user["id"], line_user_id, st)
            return [await _qw_settings_card(s, user, st)]
        return [flex.text_message("⚙️ ตั้งค่า: พิมพ์  ส่วนลด 500 / ส่วนลด 5% / ยืนราคา 15 / หมายเหตุ ...\n"
                                  "หรือกดปุ่ม VAT แล้วพิมพ์  กลับ  เพื่อกลับไปร่าง")]

    if low in QW_ADD_WORDS:
        st["step"] = "items"
        await _qw_save(user["id"], line_user_id, st)
        return [flex.text_message(QW_ITEM_HINT)]

    if low in ("ออกใบเสนอราคาเลย", "ยืนยันออกใบเสนอราคา"):
        return await _qw_create(s, user, line_user_id, st)

    # items / pick: treat text as product search
    return await _qw_search_item(s, user, line_user_id, st, raw)


async def _qw_ask_qty_done(s: Settings, user: dict[str, Any], line_user_id: str, st: dict[str, Any],
                           item: dict[str, Any], qty: float, price: float | None) -> list[dict[str, Any]]:
    item["qty"] = qty
    if price is not None:
        item["unit_price"] = price
        return await _qw_add_item(s, user, line_user_id, st, item)
    st["pending"] = item
    st["step"] = "price"
    await _qw_save(user["id"], line_user_id, st)
    return [flex.text_message(f"📦 {item.get('name')} × {qty:g} {item.get('unit') or 'ชิ้น'}\n"
                              f"ราคา/หน่วย: ใช้ราคาขาย {_qw_money(item.get('unit_price'))} บาท — พิมพ์  ข้าม\n"
                              "หรือพิมพ์ราคาพิเศษ เช่น  6.5")]


async def handle_quote_wiz_postback(pact: str, params: dict[str, list[str]], user: dict[str, Any],
                                    line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    if not quote_caps(user)["canManage"]:
        return [flex.text_message("⛔ " + QUOTE_FORBIDDEN_MSG)]
    wid, extra, err = _qw_verify(s.action_signing_secret, pact, params, user)
    if err or not wid:
        return [flex.text_message("⚠️ " + (err or "ปุ่มไม่ถูกต้อง"))]

    if pact in ("qwsh", "qwsn"):
        try:
            if pact == "qwsh":
                q = await quotes.share_quote(wid, "create", user)
            else:
                cur = await quotes.get_quote(wid)
                q = cur if cur.get("status") == "sent" else await quotes.set_status(wid, "sent", user)
        except quotes.QuoteError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        v = quotes.view(q)
        if pact == "qwsn":
            await _log(f"[postback] quote sent {v['quote_no']}", user, line_user_id, None, "quote_marked_sent")
            return [flex.text_message(f"📨 เปลี่ยนสถานะ {v['quote_no']} เป็น \"ส่งแล้ว\" เรียบร้อยครับ")]
        await _log(f"[postback] quote share {v['quote_no']}", user, line_user_id, None, "quote_share_line")
        base = _web_url(s, "")
        if not v.get("share_path"):
            return [flex.text_message("⚠️ สร้างลิงก์ไม่สำเร็จ กรุณาลองที่หน้าเว็บ /admin/quote")]
        if not base:
            return [flex.text_message("⚠️ ยังไม่ได้ตั้งค่าลิงก์เว็บหลัก (PUBLIC_BASE_URL) จึงยังสร้างลิงก์เต็มให้ลูกค้าไม่ได้\n"
                                      "สร้างลิงก์ได้ที่หน้าเว็บ /admin/quote ครับ")]
        url = base + v["share_path"]
        cust = flex._quote_customer_name(v)
        t = v.get("totals") or {}
        share = (f"เรียน {cust}\nบริษัทขอส่งใบเสนอราคาเลขที่ {v['quote_no']} "
                 f"ยอดสุทธิ {_qw_money(t.get('grand_total'))} บาท (ยืนราคาถึง {v.get('valid_until') or '-'})\n"
                 f"ดูใบเสนอราคาได้ที่: {url}\nขอบคุณครับ")
        return [flex.text_message(f"🔗 ลิงก์ใบเสนอราคา {v['quote_no']} สำหรับลูกค้า:\n{url}"),
                flex.text_message(share)]

    if not line_user_id:
        return []
    st = await _qw_load(user["id"], line_user_id)
    if not st or st.get("wid") != wid:
        return [flex.text_message("⌛ ร่างใบเสนอราคานี้หมดอายุหรือถูกยกเลิกแล้ว กรุณาพิมพ์  สร้างใบเสนอราคา  เพื่อเริ่มใหม่ครับ")]

    if pact == "qwx":
        await _qw_clear(user["id"], line_user_id)
        await _log("[postback] quote wizard cancel", user, line_user_id, None, "quote_create_cancelled")
        return [flex.text_message("❌ ยกเลิกการสร้างใบเสนอราคาแล้ว (ยังไม่มีการบันทึก)")]

    if pact == "qwcu":
        choices = st.get("cust_choices") or []
        if not extra.isdigit() or int(extra) >= len(choices):
            return [flex.text_message("⚠️ ไม่พบลูกค้าที่เลือก กรุณาพิมพ์ชื่อลูกค้าแทน")]
        cid = choices[int(extra)]
        cust = next((c for c in await _qw_customers() if c.get("customer_id") == cid), None)
        if not cust:
            return [flex.text_message("⚠️ ไม่พบลูกค้าที่เลือก กรุณาพิมพ์ชื่อลูกค้าแทน")]
        st["customer"] = _qw_customer_from_ar(cust)
        st["customer_id"] = cid
        st["step"] = "items"
        await _qw_save(user["id"], line_user_id, st)
        return [await _qw_draft_card(s, user, st, title="🧾 ร่างใบเสนอราคา · ขั้นที่ 2/3"),
                flex.text_message(QW_ITEM_HINT)]

    if pact == "qwpk":
        if extra == "c":
            return await _qw_custom_item(s, user, line_user_id, st, "รายการเอง")
        picks = st.get("pick") or []
        if not extra.isdigit() or int(extra) >= len(picks):
            return [flex.text_message("⚠️ ตัวเลือกนี้หมดอายุแล้ว กรุณาค้นหาสินค้าใหม่")]
        pk = picks[int(extra)]
        return await _qw_ask_qty(s, user, line_user_id, st, _qw_item_from_product(pk["p"], None, None),
                                 pk.get("qty"), pk.get("price"))

    if pact == "qwrm":
        if st.get("items"):
            st["items"] = st["items"][:-1]
        st["step"] = "items"
        await _qw_save(user["id"], line_user_id, st)
        return [await _qw_draft_card(s, user, st, hint="🗑️ ลบรายการล่าสุดแล้ว")]

    if pact == "qwst":
        if not st.get("items"):
            return [flex.text_message("⚠️ เพิ่มสินค้าอย่างน้อย 1 รายการก่อนตั้งค่าครับ")]
        st["step"] = "settings"
        await _qw_save(user["id"], line_user_id, st)
        return [await _qw_settings_card(s, user, st)]

    if pact in ("qwve", "qwvi", "qwvn"):
        st["vat_mode"] = {"qwve": "exclude", "qwvi": "include", "qwvn": "none"}[pact]
        st["step"] = "settings"
        await _qw_save(user["id"], line_user_id, st)
        return [await _qw_settings_card(s, user, st)]

    if pact == "qwok":
        return await _qw_create(s, user, line_user_id, st)
    return []



# ------------------------------------------------------------------ UO-29: change the quotation company logo via LINE chat
QL_STATE_TYPE = "quote_logo_wait"
QL_CLEAR_TYPE = "quote_logo_cleared"
QL_TTL_MINUTES = 30
QL_MAX_BYTES = 5 * 1024 * 1024
QUOTE_LOGO_FORBIDDEN = "เปลี่ยนโลโก้ใบเสนอราคาได้เฉพาะผู้ดูแลระบบ (admin) ที่ผูกบัญชี LINE แล้วเท่านั้นครับ"


def _quote_logo_admin(user: dict[str, Any] | None) -> bool:
    return bool(user) and user.get("role") == "admin" and bool(user.get("is_active", True))


async def _ql_save(user_id: int, line_user_id: str) -> None:
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (user_id, line_user_id, "[quote logo] waiting for image", QL_STATE_TYPE),
    )


async def _ql_clear(user_id: int, line_user_id: str | None) -> None:
    if not line_user_id:
        return
    try:
        await db.execute(
            "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
            (user_id, line_user_id, "[quote logo] cleared", QL_CLEAR_TYPE),
        )
    except Exception:
        log.exception("quote logo state clear failed")


async def _ql_load(user_id: int, line_user_id: str | None) -> bool:
    if not line_user_id:
        return False
    try:
        row = await db.fetch_one(
            """
            SELECT response_type, user_id, created_at >= NOW() - make_interval(mins => %s) AS fresh
            FROM chatbot_logs
            WHERE line_user_id = %s AND response_type IN (%s, %s)
            ORDER BY id DESC LIMIT 1
            """,
            (QL_TTL_MINUTES, line_user_id, QL_STATE_TYPE, QL_CLEAR_TYPE),
        )
    except Exception:
        log.exception("quote logo state lookup failed")
        return False
    return bool(row and row["response_type"] == QL_STATE_TYPE and row["fresh"] and row["user_id"] == user_id)


async def _ql_clear_competing(user: dict[str, Any], line_user_id: str) -> None:
    """Drop other pending image modes / an open quotation draft so the next image becomes the logo."""
    uid = int(user["id"])
    for getter, clearer in (
        ("get_pending_photo", "clear_pending_photo"),
        ("get_pending_ocr", "clear_pending_ocr"),
        ("get_pending_logistics_photo", "clear_pending_logistics_photo"),
        ("get_pending_rma_photo", "clear_pending_rma_photo"),
    ):
        try:
            if await getattr(db, getter)(line_user_id, uid):
                await getattr(db, clearer)(uid, line_user_id)
        except Exception:
            log.exception("quote logo: clearing %s failed", getter)
    try:
        if await _qw_load(uid, line_user_id):
            await _qw_clear(uid, line_user_id)
    except Exception:
        log.exception("quote logo: clearing quote draft failed")


async def quote_logo_start(text: str, user: dict[str, Any], line_user_id: str | None,
                           s: Settings) -> list[dict[str, Any]]:
    if not _quote_logo_admin(user):
        await _log(text, user, line_user_id, None, "quote_logo_forbidden")
        return [flex.text_message("⛔ " + QUOTE_LOGO_FORBIDDEN)]
    if not line_user_id:
        return [flex.text_message("⚠️ กรุณาเปลี่ยนโลโก้ในแชตส่วนตัวกับบอทครับ")]
    if not s.storage_upload_enabled:
        await _log(text, user, line_user_id, None, "quote_logo_storage_off")
        return [flex.text_message("⚠️ " + LINE_STORAGE_NOT_CONFIGURED
                                  + "\nหรือใส่ลิงก์โลโก้ (https://...) ที่หน้าเว็บ /admin/quote → ข้อมูลบริษัทผู้ขาย")]
    if s.supabase_url_problem:
        return [flex.text_message("⚠️ " + s.supabase_url_problem)]
    await _ql_clear_competing(user, line_user_id)
    await _ql_save(int(user["id"]), line_user_id)
    await _log(text, user, line_user_id, None, "quote_logo_start")
    try:
        current = (await quotes.get_profile()).get("logo_url") or None
    except Exception:
        current = None
    return [flex.quote_logo_prompt_card(current)]


async def handle_quote_logo_image(message: dict[str, Any], user: dict[str, Any], line_user_id: str,
                                  s: Settings, line: Any) -> list[dict[str, Any]]:
    uid = int(user["id"])
    if not _quote_logo_admin(user):
        await _ql_clear(uid, line_user_id)
        await _log("[image]", user, line_user_id, None, "quote_logo_forbidden")
        return [flex.text_message("⛔ " + QUOTE_LOGO_FORBIDDEN)]
    if not s.storage_upload_enabled:
        return [flex.text_message("⚠️ " + LINE_STORAGE_NOT_CONFIGURED)]
    if line is None:
        return [flex.text_message("ขออภัย ระบบขัดข้องชั่วคราว กรุณาลองใหม่อีกครั้ง")]
    limit = min(QL_MAX_BYTES, s.max_upload_bytes)
    try:
        data, _ctype = await line.get_message_content(str(message.get("id") or ""), max_bytes=limit)
    except LineContentTooLarge:
        await _log("[image]", user, line_user_id, None, "quote_logo_too_large")
        return [flex.text_message(f"⚠️ รูปใหญ่เกิน {limit // (1024 * 1024)} MB กรุณาส่งรูปที่เล็กลง "
                                  "(โลโก้ยังไม่เปลี่ยน ระบบยังรอรูปโลโก้อยู่)")]
    except LineApiError:
        await _log("[image]", user, line_user_id, None, "quote_logo_download_failed")
        return [flex.text_message("⚠️ ดาวน์โหลดรูปจาก LINE ไม่สำเร็จ กรุณาส่งรูปโลโก้ใหม่อีกครั้ง (โลโก้ยังไม่เปลี่ยน)")]
    if len(data) > limit:
        await _log("[image]", user, line_user_id, None, "quote_logo_too_large")
        return [flex.text_message(f"⚠️ รูปใหญ่เกิน {limit // (1024 * 1024)} MB กรุณาส่งรูปที่เล็กลง "
                                  "(โลโก้ยังไม่เปลี่ยน ระบบยังรอรูปโลโก้อยู่)")]
    if storage.detect_image_type(data) is None:
        await _log("[image]", user, line_user_id, None, "quote_logo_bad_format")
        return [flex.text_message("⚠️ ไฟล์ไม่ใช่รูปภาพ JPEG, PNG หรือ WebP กรุณาส่งรูปโลโก้ใหม่ "
                                  "(โลโก้ยังไม่เปลี่ยน ระบบยังรอรูปโลโก้อยู่) หรือพิมพ์ ยกเลิก")]
    try:
        url = await storage.upload_company_logo(s, data)
    except storage.StorageError as exc:
        await _log("[image]", user, line_user_id, None, "quote_logo_upload_failed")
        return [flex.text_message("⚠️ " + exc.message + "\n(โลโก้ยังไม่เปลี่ยน ส่งรูปใหม่ได้เลย หรือพิมพ์ ยกเลิก)")]
    try:
        # Only logo_url is passed: save_profile merges into the current company profile.
        prof = await quotes.save_profile({"logo_url": url}, user)
    except quotes.QuoteError as exc:
        await storage.delete_product_image_if_owned(s, url)
        await _log("[image]", user, line_user_id, None, "quote_logo_save_failed")
        return [flex.text_message("⚠️ บันทึกโลโก้ไม่สำเร็จ: " + exc.message + " (โลโก้ยังไม่เปลี่ยน)")]
    except Exception:
        await storage.delete_product_image_if_owned(s, url)
        raise
    await _ql_clear(uid, line_user_id)
    await _log("[image]", user, line_user_id, None, "quote_logo_updated")
    return [flex.quote_logo_done_card(prof.get("logo_url") or url, _web_url(s, "/admin/quote"))]




# ================================================================== UO-30: LINE document flows & Admin approval center
APV_ACTS = ("apv",)
APV_TTL_SECONDS = 30 * 60
APV_FORBIDDEN_MSG = "ศูนย์อนุมัติและปุ่มอนุมัติใช้ได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น"

DW_ACTS = ("dw",)
DW_TTL_MINUTES = 60
DW_STATE_TYPE = "uo30_doc_wizard_state"
DW_CLEAR_TYPE = "uo30_doc_wizard_clear"
DW_CANCEL_WORDS = {"ยกเลิก", "cancel", "ออก", "จบ"}
DW_DONE_WORDS = {"เสร็จ", "done", "สร้าง", "บันทึก", "ยืนยัน"}
DW_SKIP_WORDS = {"ข้าม", "skip", "-"}


def _is_active_admin(user: dict[str, Any] | None) -> bool:
    return bool(user) and bool(user.get("is_active", True)) and user.get("role") == "admin"


def _apv_sig(secret: str, *parts: Any) -> str:
    msg = "uo30-apv:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def approval_postback(secret: str, user_id: int, kind: str, item_id: str, op: str,
                      expected_status: str = "", now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + APV_TTL_SECONDS
    fields: dict[str, Any] = {
        "act": "apv",
        "u": int(user_id),
        "e": exp,
        "k": kind,
        "i": str(item_id),
        "o": op,
    }
    if expected_status:
        fields["f"] = expected_status
    fields["s"] = _apv_sig(secret, "apv", int(user_id), exp, kind, item_id, op, expected_status)
    return urlencode(fields)


def _expense_admin_buttons(secret: str, user: dict[str, Any] | None, claim: dict[str, Any]) -> list[dict[str, Any]]:
    if not _is_active_admin(user):
        return []
    uid = int(user["id"])
    cid = str(claim.get("claim_id") or "")
    st = str(claim.get("status") or "")
    if not cid:
        return []
    out: list[dict[str, Any]] = []
    if st == "pending":
        out.append(flex.uo30_btn(
            "✅ อนุมัติ",
            data=approval_postback(secret, uid, "exp", cid, "approve", "pending"),
            style="primary",
            display_text=f"อนุมัติ {cid}",
        ))
        out.append(flex.uo30_btn(
            "💰 จ่ายคืนแล้ว",
            data=approval_postback(secret, uid, "exp", cid, "reimburse", "pending"),
            style="secondary",
            display_text=f"จ่ายคืน {cid}",
        ))
        out.append(flex.uo30_btn(
            "❌ ไม่อนุมัติ",
            data=approval_postback(secret, uid, "exp", cid, "reject", "pending"),
            style="link",
            color=flex.DANGER,
            display_text=f"ไม่อนุมัติ {cid}",
        ))
    elif st == "approved":
        out.append(flex.uo30_btn(
            "💰 จ่ายคืนแล้ว",
            data=approval_postback(secret, uid, "exp", cid, "reimburse", "approved"),
            style="primary",
            display_text=f"จ่ายคืน {cid}",
        ))
    return out


# ---------------------------- Modular Approval Queue Collectors (UO-31 plugs into approval_queue_rma_items)
async def approval_queue_expense_items(s: Settings, user: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int]:
    sec, uid = s.action_signing_secret, int(user["id"])
    pending = await db.list_expense_claims(status="pending")
    approved = await db.list_expense_claims(status="approved")
    items: list[dict[str, Any]] = []
    for c in pending[:6]:
        cid = str(c["claim_id"])
        cat = str(c.get("category") or "other")
        items.append({
            "group": "expense",
            "badge": "🧾 เบิกค่าใช้จ่าย · รออนุมัติ",
            "badge_color": "#D97706",
            "title": cid,
            "subtitle": f"{c.get('user_name') or c.get('username') or '-'} · {c.get('expense_date') or '-'}",
            "rows": [
                ("หมวดหมู่", f"{flex.EXPENSE_CAT_EMOJI.get(cat, '📦')} {flex.EXPENSE_CAT_TH.get(cat, cat)}"),
                ("ร้านค้า", str(c.get("merchant") or "-")),
                ("รายละเอียด", str(c.get("description") or c.get("note") or "-")),
                ("ยอดเบิก", f"{float(c.get('total') or 0):,.2f} บาท"),
            ],
            "buttons": [
                flex.uo30_btn("✅ อนุมัติ", data=approval_postback(sec, uid, "exp", cid, "approve", "pending"),
                              style="primary", display_text=f"อนุมัติ {cid}"),
                flex.uo30_btn("💰 จ่ายคืนแล้ว", data=approval_postback(sec, uid, "exp", cid, "reimburse", "pending"),
                              style="secondary", display_text=f"จ่ายคืน {cid}"),
                flex.uo30_btn("❌ ไม่อนุมัติ", data=approval_postback(sec, uid, "exp", cid, "reject", "pending"),
                              style="link", color=flex.DANGER, display_text=f"ไม่อนุมัติ {cid}"),
            ],
        })
    for c in approved[:4]:
        cid = str(c["claim_id"])
        items.append({
            "group": "expense",
            "badge": "💰 เบิกค่าใช้จ่าย · รอจ่ายคืน",
            "badge_color": "#0284C7",
            "title": cid,
            "subtitle": f"{c.get('user_name') or c.get('username') or '-'} · อนุมัติแล้ว",
            "rows": [
                ("ร้านค้า", str(c.get("merchant") or "-")),
                ("ยอดจ่ายคืน", f"{float(c.get('total') or 0):,.2f} บาท"),
            ],
            "buttons": [
                flex.uo30_btn("💰 จ่ายคืนแล้ว", data=approval_postback(sec, uid, "exp", cid, "reimburse", "approved"),
                              style="primary", display_text=f"จ่ายคืน {cid}"),
            ],
        })
    return items, len(pending), len(approved)


async def approval_queue_quote_items(s: Settings, user: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    sec, uid = s.action_signing_secret, int(user["id"])
    all_q = await quotes.list_quotes()
    waiting = [q for q in all_q if q.get("status") in ("draft", "sent")]
    items: list[dict[str, Any]] = []
    for q in waiting[:6]:
        v = quotes.view(q)
        qid = str(v["quote_id"])
        st = str(v.get("status") or "draft")
        cust = (v.get("customer") or {}).get("company_name") or (v.get("customer") or {}).get("contact_name") or "-"
        gt = float((v.get("totals") or {}).get("grand_total") or 0)
        items.append({
            "group": "quote",
            "badge": f"📄 ใบเสนอราคา · {v.get('status_label') or st}",
            "badge_color": "#2563EB",
            "title": str(v.get("quote_no") or qid),
            "subtitle": f"ลูกค้า: {cust}",
            "rows": [
                ("วันที่", str(v.get("issue_date") or "-")),
                ("จำนวนรายการ", f"{len(v.get('items') or [])} รายการ"),
                ("ยอดสุทธิ", f"{gt:,.2f} บาท"),
            ],
            "buttons": [
                flex.uo30_btn("✅ อนุมัติ", data=approval_postback(sec, uid, "qt", qid, "approve", st),
                              style="primary", display_text=f"อนุมัติ {v.get('quote_no') or qid}"),
                flex.uo30_btn("❌ ไม่อนุมัติ", data=approval_postback(sec, uid, "qt", qid, "reject", st),
                              style="link", color=flex.DANGER, display_text=f"ไม่อนุมัติ {v.get('quote_no') or qid}"),
            ],
        })
    return items, len(waiting)


async def approval_queue_po_items(s: Settings, user: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    sec, uid = s.action_signing_secret, int(user["id"])
    rows, _counts = await db.list_pos(status="draft")
    items: list[dict[str, Any]] = []
    for po in rows[:6]:
        pid = str(po["po_id"])
        n_items = len(po.get("items") or [])
        tot_qty = sum(int(i.get("ordered_qty") or i.get("qty") or 0) for i in (po.get("items") or []))
        items.append({
            "group": "po",
            "badge": "📦 ใบสั่งซื้อ PO · ร่าง",
            "badge_color": "#7C3AED",
            "title": pid,
            "subtitle": f"ผู้ขาย: {po.get('supplier_name') or '-'} · คลัง {po.get('warehouse_code') or '-'}",
            "rows": [
                ("รายการสินค้า", f"{n_items} รายการ (รวม {tot_qty} ชิ้น)"),
                ("กำหนดเข้า", str(po.get("eta_date") or "-")),
            ],
            "buttons": [
                flex.uo30_btn("✅ อนุมัติสั่งซื้อ", data=approval_postback(sec, uid, "po", pid, "order", "draft"),
                              style="primary", display_text=f"อนุมัติสั่งซื้อ {pid}"),
                flex.uo30_btn("❌ ยกเลิก PO", data=approval_postback(sec, uid, "po", pid, "cancel", "draft"),
                              style="link", color=flex.DANGER, display_text=f"ยกเลิก {pid}"),
            ],
        })
    return items, len(rows)


async def approval_queue_stocktake_items(s: Settings, user: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    sec, uid = s.action_signing_secret, int(user["id"])
    rows, _counts = await db.list_stocktakes(status="submitted")
    items: list[dict[str, Any]] = []
    for st in rows[:6]:
        cid = str(st["count_id"])
        n_items = len(st.get("items") or {})
        items.append({
            "group": "stocktake",
            "badge": "🧮 รอบตรวจนับสต็อก · รออนุมัติ",
            "badge_color": "#0F766E",
            "title": cid,
            "subtitle": f"คลัง {st.get('warehouse_code') or '-'} · โดย {st.get('submitted_by') or st.get('created_by') or '-'}",
            "rows": [
                ("หัวข้อ", str(st.get("title") or "-")),
                ("รายการที่นับ", f"{n_items} SKU"),
            ],
            "buttons": [
                flex.uo30_btn("✅ อนุมัติปรับยอด", data=approval_postback(sec, uid, "st", cid, "approve", "submitted"),
                              style="primary", display_text=f"อนุมัติ {cid}"),
                flex.uo30_btn("❌ ยกเลิกรอบนับ", data=approval_postback(sec, uid, "st", cid, "cancel", "submitted"),
                              style="link", color=flex.DANGER, display_text=f"ยกเลิก {cid}"),
            ],
        })
    return items, len(rows)


async def approval_queue_rma_items(s: Settings, user: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Quarantine return staging approvals (WH-RTN -> restock / supplier_return / scrap / damaged_claim)."""
    sec, uid = s.action_signing_secret, int(user["id"])
    rows, _summary = await db.list_rmas()
    waiting = [r for r in rows if r.get("status") in ("open", "inspecting")]
    items: list[dict[str, Any]] = []
    for r in waiting[:6]:
        rid = str(r["rma_id"])
        st = str(r.get("status") or "open")
        qrem = int(r.get("quarantine_qty") if r.get("quarantine_qty") is not None else (r.get("qty") or 0))
        qwh = str(r.get("quarantine_warehouse_code") or db.QUARANTINE_WAREHOUSE_CODE)
        dst = str(r.get("warehouse_code") or "WH-01")
        btns: list[dict[str, Any]] = []
        if st == "open":
            btns.append(flex.uo30_btn("🔍 เริ่มตรวจ", data=approval_postback(sec, uid, "rma", rid, "inspect", st),
                                      style="secondary", display_text=f"เริ่มตรวจ {rid}"))
        btns.append(flex.uo30_btn("✅ โอนไปสต๊อกขาย", data=approval_postback(sec, uid, "rma", rid, "restock", st),
                                  style="primary", display_text=f"โอนสต็อกขาย {rid}"))
        btns.append(flex.uo30_btn("📤 ส่งคืนซัพฯ", data=approval_postback(sec, uid, "rma", rid, "supplier_return", st),
                                  style="secondary", display_text=f"ส่งคืนซัพฯ {rid}"))
        btns.append(flex.uo30_btn("🗑️ ทำลายทิ้ง", data=approval_postback(sec, uid, "rma", rid, "scrap", st),
                                  style="link", color=flex.DANGER, display_text=f"ทำลายทิ้ง {rid}"))
        if st == "inspecting":
            btns.append(flex.uo30_btn("⏸️ พักรอเคลม", data=approval_postback(sec, uid, "rma", rid, "damaged_claim", st),
                                      style="link", display_text=f"พักรอเคลม {rid}"))
        items.append({
            "group": "rma",
            "badge": f"📦 คลังพักรับคืน · {db.RMA_STATUS_TH.get(st, st)}",
            "badge_color": "#EA580C",
            "title": rid,
            "subtitle": f"{r.get('sku') or '-'} x{qrem} {r.get('unit') or 'ชิ้น'} · เอกสาร {r.get('ref_no') or '-'}",
            "rows": [
                ("คลังพัก", f"{qwh} → ปลายทาง {dst}"),
                ("เหตุผล", str(db.RMA_REASON_TH.get(r.get("reason"), r.get("reason") or "-"))),
            ],
            "buttons": btns[:4],
        })
    return items, len(waiting)


async def approval_queue_ocr_items(s: Settings, user: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    sec, uid = s.action_signing_secret, int(user["id"])
    scans = await db.list_ocr_scans(status="pending_review")
    items: list[dict[str, Any]] = []
    web_ocr = _web_url(s, "/admin/ocr")
    for sc in scans[:4]:
        sid = str(sc["scan_id"])
        ex = sc.get("extracted") or {}
        btns: list[dict[str, Any]] = []
        if web_ocr:
            btns.append(flex.uo30_btn("📄 เปิดตรวจบนเว็บ", uri=web_ocr, style="primary"))
        btns.append(flex.uo30_btn("❌ ยกเลิกสแกน", data=approval_postback(sec, uid, "ocr", sid, "cancel", "pending_review"),
                                  style="link", color=flex.DANGER, display_text=f"ยกเลิก {sid}"))
        items.append({
            "group": "ocr",
            "badge": "🔍 สแกน OCR · รอตรวจ",
            "badge_color": "#64748B",
            "title": sid,
            "subtitle": str(ex.get("party_name") or ex.get("doc_type") or "เอกสาร"),
            "rows": [
                ("เลขที่เอกสาร", str(ex.get("ref_no") or "-")),
                ("ยอดรวม", f"{float(ex.get('total') or 0):,.2f} บาท"),
            ],
            "buttons": btns,
        })
    return items, len(scans)


async def collect_approval_queue(s: Settings, user: dict[str, Any], filter_key: str = "all") -> tuple[dict[str, int], int, list[dict[str, Any]]]:
    exp_items, exp_p, exp_r = await approval_queue_expense_items(s, user)
    qt_items, qt_n = await approval_queue_quote_items(s, user)
    po_items, po_n = await approval_queue_po_items(s, user)
    st_items, st_n = await approval_queue_stocktake_items(s, user)
    rma_items, rma_n = await approval_queue_rma_items(s, user)
    ocr_items, ocr_n = await approval_queue_ocr_items(s, user)
    counts = {
        "expense_pending": exp_p,
        "expense_reimburse": exp_r,
        "quote": qt_n,
        "po": po_n,
        "stocktake": st_n,
        "rma": rma_n,
        "ocr": ocr_n,
    }
    total = sum(counts.values())
    by_group = {
        "expense": exp_items,
        "quote": qt_items,
        "po": po_items,
        "stocktake": st_items,
        "rma": rma_items,
        "ocr": ocr_items,
    }
    if filter_key in by_group:
        items = by_group[filter_key]
    else:
        items = exp_items + qt_items + po_items + st_items + rma_items + ocr_items
    return counts, total, items


async def approval_queue_messages(filter_key: str, raw: str, user: dict[str, Any],
                                  line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    live = await db.get_user_by_id(int(user["id"])) if user else None
    actor = dict(live) if live else dict(user)
    if not _is_active_admin(actor):
        await _log(raw, actor, line_user_id, None, "approval_queue_forbidden")
        return [flex.text_message("⛔ " + APV_FORBIDDEN_MSG)]
    counts, total, items = await collect_approval_queue(s, actor, filter_key or "all")
    sec, uid = s.action_signing_secret, int(actor["id"])
    fbtns: list[dict[str, Any]] = []
    tab_defs = [
        ("expense", f"🧾 เบิก ({counts['expense_pending'] + counts['expense_reimburse']})"),
        ("quote", f"📄 ใบเสนอราคา ({counts['quote']})"),
        ("po", f"📦 PO ({counts['po']})"),
        ("stocktake", f"🧮 นับสต็อก ({counts['stocktake']})"),
        ("rma", f"↩️ รับคืน ({counts['rma']})"),
        ("ocr", f"🔍 สแกน ({counts['ocr']})"),
    ]
    active_tabs = [(k, lbl) for k, lbl in tab_defs if (
        (counts["expense_pending"] + counts["expense_reimburse"]) if k == "expense" else counts[k]
    ) > 0]
    if len(active_tabs) > 1:
        for k, lbl in active_tabs[:5]:
            fbtns.append(flex.uo30_btn(
                lbl,
                data=approval_postback(sec, uid, "qflt", k, "view"),
                style="secondary",
                display_text=f"รออนุมัติ {k}",
            ))
    await _log(raw, actor, line_user_id, None, "approval_queue_view")
    msgs = [flex.approval_summary_card(counts, total, filter_key or "all", fbtns, _web_url(s, "/admin/expenses"))]
    car = flex.approval_queue_carousel(items)
    if car:
        msgs.append(car)
    return msgs


async def handle_approval_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                   line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    invalid = "⚠️ ปุ่มอนุมัตินี้ไม่ถูกต้อง กรุณาพิมพ์  รออนุมัติ  ใหม่"
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    kind = (params.get("k") or [""])[0]
    item_id = (params.get("i") or [""])[0]
    op = (params.get("o") or [""])[0]
    expected_status = (params.get("f") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if uid is None or exp is None or not kind or not item_id or not op:
        return [flex.text_message(invalid)]
    if not hmac.compare_digest(sig, _apv_sig(s.action_signing_secret, act, uid, exp, kind, item_id, op, expected_status)):
        return [flex.text_message(invalid)]
    if uid != user["id"]:
        return [flex.text_message("⛔ ปุ่มอนุมัตินี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message("⌛ ปุ่มอนุมัตินี้หมดอายุแล้ว กรุณาพิมพ์  รออนุมัติ  ใหม่")]
    live = await db.get_user_by_id(int(user["id"]))
    if not _is_active_admin(live):
        await _log(f"[postback] approval denied {kind}:{item_id}:{op}", user, line_user_id, None, "approval_forbidden")
        return [flex.text_message("⛔ " + APV_FORBIDDEN_MSG)]
    actor = dict(live)
    actor_name = str(actor.get("full_name") or actor.get("username") or "admin")

    if kind == "qflt":
        return await approval_queue_messages(item_id, f"[postback] filter {item_id}", actor, line_user_id, s)

    if kind == "exp":
        cur = await db.get_expense_claim(item_id)
        if not cur:
            return [flex.text_message(f"⚠️ ไม่พบรายการเบิก {item_id}")]
        if expected_status and cur.get("status") != expected_status:
            return [flex.text_message(
                f"ℹ️ รายการ {item_id} ถูกดำเนินการไปแล้ว (สถานะปัจจุบัน: {flex.EXPENSE_STATUS_TH.get(str(cur.get('status')), str(cur.get('status')))})"
            )]
        try:
            updated = await db.review_expense_claim(item_id, op, actor, line_user_id=line_user_id)
        except db.ExpenseClaimError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        await _log(f"[postback] approval exp:{item_id}:{op}", actor, line_user_id, None, f"approval_exp_{op}")
        lbl = {"approve": "✅ อนุมัติรายการเบิกแล้ว", "reject": "❌ ไม่อนุมัติรายการเบิกแล้ว", "reimburse": "💰 บันทึกจ่ายคืนแล้ว"}[op]
        extra = []
        if op == "approve":
            extra.append(flex.uo30_btn(
                "💰 จ่ายคืนแล้ว",
                data=approval_postback(s.action_signing_secret, int(actor["id"]), "exp", item_id, "reimburse", "approved"),
                style="secondary",
                display_text=f"จ่ายคืน {item_id}",
            ))
        return [flex.approval_result_card(
            lbl,
            f"{item_id} · โดย {actor_name}",
            [
                ("ผู้เบิก", str(updated.get("user_name") or updated.get("username") or "-")),
                ("ร้านค้า", str(updated.get("merchant") or "-")),
                ("ยอดเงิน", f"{float(updated.get('total') or 0):,.2f} บาท"),
                ("สถานะใหม่", flex.EXPENSE_STATUS_TH.get(str(updated.get("status")), str(updated.get("status")))),
            ],
            color=flex.DANGER if op == "reject" else flex.BRAND,
            extra_buttons=extra,
        )]

    if kind == "qt":
        try:
            cur = await quotes.get_quote(item_id)
        except quotes.QuoteError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        if expected_status and cur.get("status") != expected_status:
            vcur = quotes.view(cur)
            return [flex.text_message(
                f"ℹ️ ใบเสนอราคา {vcur.get('quote_no')} ถูกเปลี่ยนสถานะไปแล้ว (ปัจจุบัน: {vcur.get('status_label')})"
            )]
        new_st = "approved" if op == "approve" else "rejected"
        try:
            updated = await quotes.set_status(item_id, new_st, actor)
        except quotes.QuoteError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        v = quotes.view(updated)
        await _log(f"[postback] approval qt:{item_id}:{op}", actor, line_user_id, None, f"approval_qt_{op}")
        lbl = "✅ อนุมัติใบเสนอราคาแล้ว" if new_st == "approved" else "❌ ไม่อนุมัติใบเสนอราคาแล้ว"
        cust = (v.get("customer") or {}).get("company_name") or (v.get("customer") or {}).get("contact_name") or "-"
        return [flex.approval_result_card(
            lbl,
            f"{v.get('quote_no')} · โดย {actor_name}",
            [
                ("ลูกค้า", cust),
                ("ยอดสุทธิ", f"{float((v.get('totals') or {}).get('grand_total') or 0):,.2f} บาท"),
                ("สถานะใหม่", str(v.get("status_label") or new_st)),
            ],
            color=flex.DANGER if new_st == "rejected" else flex.BRAND,
        )]

    if kind == "po":
        cur = await db.get_po(item_id)
        if not cur:
            return [flex.text_message(f"⚠️ ไม่พบใบสั่งซื้อ {item_id}")]
        if expected_status and cur.get("status") != expected_status:
            return [flex.text_message(
                f"ℹ️ ใบสั่งซื้อ {item_id} ถูกดำเนินการไปแล้ว (สถานะปัจจุบัน: {db.PO_STATUS_TH.get(cur.get('status'), cur.get('status'))})"
            )]
        try:
            if op == "order":
                updated = await db.order_po(item_id, actor, source="line")
                lbl = "✅ อนุมัติและสั่งซื้อ PO แล้ว"
            elif op == "cancel":
                updated = await db.cancel_po(item_id, actor, source="line")
                lbl = "❌ ยกเลิกใบสั่งซื้อ PO แล้ว"
            else:
                return [flex.text_message(invalid)]
        except db.PoError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        await _log(f"[postback] approval po:{item_id}:{op}", actor, line_user_id, None, f"approval_po_{op}")
        return [flex.approval_result_card(
            lbl,
            f"{item_id} · โดย {actor_name}",
            [
                ("ผู้ขาย", str(updated.get("supplier_name") or "-")),
                ("คลัง", str(updated.get("warehouse_code") or "-")),
                ("สถานะใหม่", str(db.PO_STATUS_TH.get(updated.get("status"), updated.get("status")))),
            ],
            color=flex.DANGER if op == "cancel" else flex.BRAND,
        )]

    if kind == "st":
        cur = await db.get_stocktake(item_id)
        if not cur:
            return [flex.text_message(f"⚠️ ไม่พบรอบนับ {item_id}")]
        if expected_status and cur.get("status") != expected_status:
            return [flex.text_message(
                f"ℹ️ รอบนับ {item_id} ถูกดำเนินการไปแล้ว (สถานะปัจจุบัน: {db.STOCKTAKE_STATUS_TH.get(cur.get('status'), cur.get('status'))})"
            )]
        try:
            if op == "approve":
                updated = await db.approve_stocktake(item_id, actor, source="line", line_user_id=line_user_id)
                n = sum(1 for a in (updated.get("adjustments") or []) if a.get("change"))
                lbl = f"✅ อนุมัติรอบนับแล้ว (ปรับยอด {n} รายการ)"
            elif op == "cancel":
                updated = await db.cancel_stocktake(item_id, actor, source="line", line_user_id=line_user_id)
                lbl = "❌ ยกเลิกรอบตรวจนับแล้ว"
            else:
                return [flex.text_message(invalid)]
        except db.StockTakeError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        await _log(f"[postback] approval st:{item_id}:{op}", actor, line_user_id, None, f"approval_st_{op}")
        return [flex.approval_result_card(
            lbl,
            f"{item_id} · โดย {actor_name}",
            [
                ("คลัง", str(updated.get("warehouse_code") or "-")),
                ("สถานะใหม่", str(db.STOCKTAKE_STATUS_TH.get(updated.get("status"), updated.get("status")))),
            ],
            color=flex.DANGER if op == "cancel" else flex.BRAND,
        )]

    if kind == "rma":
        cur = await db.get_rma(item_id)
        if not cur:
            return [flex.text_message(f"⚠️ ไม่พบเคสรับคืน {item_id}")]
        if expected_status and cur.get("status") != expected_status:
            return [flex.text_message(
                f"ℹ️ เคสรับคืน {item_id} ถูกดำเนินการไปแล้ว (สถานะปัจจุบัน: {db.RMA_STATUS_TH.get(cur.get('status'), cur.get('status'))})"
            )]
        try:
            if op == "inspect":
                updated = await db.set_rma_status(item_id, "inspecting", actor, source="line",
                                                  line_user_id=line_user_id, expected_status=expected_status)
                lbl = "🔍 เปลี่ยนสถานะเป็นกำลังตรวจแล้ว"
                audit_act = "RMA_STATUS"
            elif op in ("restock", "damaged_claim", "supplier_return", "scrap"):
                updated = await db.resolve_rma(item_id, op, actor, source="line",
                                               line_user_id=line_user_id, expected_status=expected_status)
                lbl = f"✅ ปิดเคสรับคืนแล้ว ({db.RMA_RESOLUTION_TH.get(op, op)})"
                audit_act = "RMA_RESOLVE"
            else:
                return [flex.text_message(invalid)]
        except db.RmaError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        await db.write_audit(f"audit_{audit_act.lower()}", int(actor["id"]), {
            "rma_id": item_id, "op": op, "status": updated.get("status"),
            "resolution": updated.get("resolution"), "source": "line_approval",
            "quarantine_warehouse_code": updated.get("quarantine_warehouse_code"),
            "target_warehouse_code": updated.get("target_warehouse_code") or updated.get("warehouse_code"),
        }, product_id=updated.get("product_id"))
        await _log(f"[postback] approval rma:{item_id}:{op}", actor, line_user_id, updated.get("product_id"), f"approval_rma_{op}")
        qwh_c = str(updated.get("quarantine_warehouse_code") or db.QUARANTINE_WAREHOUSE_CODE)
        dst_c = str(updated.get("target_warehouse_code") or updated.get("warehouse_code") or "WH-01")
        if op == "restock":
            flow_txt = f"โอนจาก {qwh_c} → {dst_c} (สต็อกขายได้)"
        elif op == "supplier_return":
            flow_txt = f"นำออกจาก {qwh_c} (ส่งคืนซัพพลายเออร์)"
        elif op == "scrap":
            flow_txt = f"ตัดออกจาก {qwh_c} (ทำลายทิ้ง/ตัดชำรุด)"
        elif op == "damaged_claim":
            flow_txt = f"พักไว้ใน {qwh_c} (รอเคลม)"
        else:
            flow_txt = f"อยู่ใน {qwh_c} (กำลังตรวจเช็ค)"
        return [flex.approval_result_card(
            lbl,
            f"{item_id} · โดย {actor_name}",
            [
                ("สินค้า", f"{updated.get('sku') or '-'} x{updated.get('qty') or 0}"),
                ("การย้ายคลัง", flow_txt),
                ("สถานะใหม่", str(db.RMA_STATUS_TH.get(updated.get("status"), updated.get("status")))),
            ],
            color=flex.DANGER if op == "scrap" else flex.BRAND,
        )]

    if kind == "ocr":
        cur = await db.get_ocr_scan(item_id)
        if not cur:
            return [flex.text_message(f"⚠️ ไม่พบรายการสแกน {item_id}")]
        if expected_status and cur.get("status") != expected_status:
            return [flex.text_message(f"ℹ️ รายการสแกน {item_id} ถูกดำเนินการไปแล้ว (สถานะปัจจุบัน: {cur.get('status')})")]
        try:
            updated = await db.cancel_ocr_scan(item_id, actor, source="line", line_user_id=line_user_id)
        except db.OcrScanError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
        await _log(f"[postback] approval ocr:{item_id}:{op}", actor, line_user_id, None, f"approval_ocr_{op}")
        return [flex.approval_result_card(
            "❌ ยกเลิกรายการสแกนแล้ว",
            f"{item_id} · โดย {actor_name}",
            [("สถานะใหม่", str(updated.get("status") or "cancelled"))],
            color=flex.DANGER,
        )]

    return [flex.text_message(invalid)]


# ---------------------------- Persisted Document Wizard (PO, AR Customer/Invoice/Payment, Manual Accounting)
def _dw_sig(secret: str, *parts: Any) -> str:
    msg = "uo30-dw:" + ":".join(str(x) for x in parts)
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")[:16]


def doc_wiz_postback(secret: str, user_id: int, op: str, val: str = "", now: int | None = None) -> str:
    exp = (int(time.time()) if now is None else now) + DW_TTL_MINUTES * 60
    fields: dict[str, Any] = {"act": "dw", "u": int(user_id), "e": exp, "o": op}
    if val:
        fields["v"] = val[:64]
    fields["s"] = _dw_sig(secret, "dw", int(user_id), exp, op, val[:64])
    return urlencode(fields)


async def _dw_save(user_id: int, line_user_id: str | None, state: dict[str, Any]) -> None:
    if not line_user_id:
        return
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (int(user_id), line_user_id, json.dumps(state, ensure_ascii=False), DW_STATE_TYPE),
    )


async def _dw_clear(user_id: int, line_user_id: str | None) -> None:
    if not line_user_id:
        return
    try:
        await db.execute(
            "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
            (int(user_id), line_user_id, "{}", DW_CLEAR_TYPE),
        )
    except Exception:
        log.exception("doc wizard clear failed")


async def _dw_load(user_id: int, line_user_id: str | None) -> dict[str, Any] | None:
    if not line_user_id:
        return None
    try:
        row = await db.fetch_one(
            """
            SELECT raw_query, response_type, user_id,
                   created_at >= NOW() - make_interval(mins => %s) AS fresh
            FROM chatbot_logs
            WHERE line_user_id = %s AND response_type IN (%s, %s)
            ORDER BY id DESC LIMIT 1
            """,
            (DW_TTL_MINUTES, line_user_id, DW_STATE_TYPE, DW_CLEAR_TYPE),
        )
    except Exception:
        return None
    if not row or row["response_type"] != DW_STATE_TYPE or not row["fresh"] or row["user_id"] != user_id:
        return None
    try:
        st = json.loads(row["raw_query"] or "{}")
    except Exception:
        return None
    return st if isinstance(st, dict) and st.get("doc") and st.get("step") else None


def _parse_money_token(tok: str) -> float | None:
    cleaned = tok.replace(",", "").replace("฿", "").replace("บาท", "").strip()
    try:
        v = float(cleaned)
        return round(v, 2) if v > 0 else None
    except ValueError:
        return None


def _parse_ar_method(tok: str) -> str | None:
    t = tok.strip().lower()
    if t in ("โอน", "โอนเงิน", "bank", "transfer", "bank_transfer"):
        return "bank_transfer"
    if t in ("เงินสด", "สด", "cash"):
        return "cash"
    if t in ("เช็ค", "cheque", "check"):
        return "cheque"
    if t in ("อื่น", "อื่นๆ", "other"):
        return "other"
    return None


# ---- 1. PO creation wizard (สร้าง PO)
async def _po_render_step(st: dict[str, Any], user: dict[str, Any], s: Settings) -> list[dict[str, Any]]:
    sec, uid = s.action_signing_secret, int(user["id"])
    cancel = doc_wiz_postback(sec, uid, "cancel")
    step = st.get("step")
    if step == "supplier":
        sups = await db.list_suppliers(include_inactive=False)
        qbtns = [
            flex.uo30_btn(f"🏢 {sp['name'][:16]}", data=doc_wiz_postback(sec, uid, "po_sup", str(sp["supplier_id"])))
            for sp in sups[:5]
        ]
        qbtns.append(flex.uo30_btn("⏭️ ข้ามผู้ขาย", data=doc_wiz_postback(sec, uid, "po_sup", "_skip")))
        return [flex.doc_wizard_card(
            "📦 สร้างใบสั่งซื้อ (PO)",
            "ขั้นตอนที่ 1/3 · เลือกซัพพลายเออร์",
            "กดเลือกซัพพลายเออร์ด้านล่าง หรือพิมพ์ชื่อซัพพลายเออร์ใหม่ (หรือพิมพ์  ข้าม)",
            quick_buttons=qbtns,
            cancel_data=cancel,
        )]
    if step == "warehouse":
        whs = await db.list_warehouses()
        qbtns = [
            flex.uo30_btn(f"🏬 {w['code']} {w['name'][:12]}", data=doc_wiz_postback(sec, uid, "po_wh", str(w["code"])))
            for w in whs[:6]
        ]
        return [flex.doc_wizard_card(
            "📦 สร้างใบสั่งซื้อ (PO)",
            "ขั้นตอนที่ 2/3 · เลือกคลังรับสินค้า",
            "กดเลือกคลังปลายทาง หรือพิมพ์รหัสคลัง เช่น  WH-01",
            rows=[("ผู้ขาย", str(st.get("supplier_name") or "-"))],
            quick_buttons=qbtns,
            cancel_data=cancel,
        )]
    # step == "items"
    items = st.get("items") or []
    rows: list[tuple[str, str]] = [
        ("ผู้ขาย", str(st.get("supplier_name") or "-")),
        ("คลังรับเข้า", str(st.get("warehouse_code") or "WH-01")),
    ]
    if st.get("eta_date"):
        rows.append(("กำหนดเข้า", str(st["eta_date"])))
    if st.get("note"):
        rows.append(("หมายเหตุ", str(st["note"])))
    for idx, it in enumerate(items[:5], 1):
        c_txt = f" @{float(it['unit_cost']):,.2f}" if it.get("unit_cost") is not None else ""
        rows.append((f"#{idx} {it['sku']}", f"x{it['qty']}{c_txt}"))
    if len(items) > 5:
        rows.append(("เพิ่มเติม", f"อีก {len(items) - 5} รายการ"))
    prim = (
        flex.uo30_btn(f"✅ สร้าง PO ({len(items)} รายการ)", data=doc_wiz_postback(sec, uid, "po_done"), style="primary")
        if items else None
    )
    return [flex.doc_wizard_card(
        "📦 สร้างใบสั่งซื้อ (PO)",
        f"ขั้นตอนที่ 3/3 · เพิ่มรายการสินค้า ({len(items)} รายการ)",
        "พิมพ์  <SKU> <จำนวน> [ต้นทุนต่อหน่วย]  เช่น  SKU-101 10 250\n"
        "เพิ่มเติมได้:  eta YYYY-MM-DD  ·  หมายเหตุ ...  ·  ลบ 1\n"
        "เมื่อครบแล้วกดปุ่ม ✅ สร้าง PO หรือพิมพ์  เสร็จ",
        rows=rows,
        primary_button=prim,
        cancel_data=cancel,
    )]


async def _po_finalize(st: dict[str, Any], user: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    items = st.get("items") or []
    if not items:
        return [flex.text_message("⚠️ กรุณาเพิ่มสินค้าอย่างน้อย 1 รายการก่อนสร้าง PO ครับ")]
    fields: dict[str, Any] = {
        "warehouse_code": st.get("warehouse_code") or "WH-01",
        "items": [{"sku": i["sku"], "ordered_qty": int(i["qty"]), "unit_cost": i.get("unit_cost")} for i in items],
    }
    if st.get("supplier_id"):
        fields["supplier_id"] = st["supplier_id"]
    elif st.get("supplier_name"):
        fields["supplier_name"] = st["supplier_name"]
    if st.get("eta_date"):
        fields["eta_date"] = st["eta_date"]
    if st.get("note"):
        fields["note"] = st["note"]
    try:
        po = await db.create_po(fields, user, source="line")
    except db.PoError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _dw_clear(user["id"], line_user_id)
    pid = str(po["po_id"])
    await _log(f"[doc wizard] created PO {pid}", user, line_user_id, None, "po_created_line")
    sec, uid = s.action_signing_secret, int(user["id"])
    rows = [
        ("ผู้ขาย", str(po.get("supplier_name") or "-")),
        ("คลังรับเข้า", f"{po.get('warehouse_code')} ({po.get('warehouse_name') or '-'})"),
        ("จำนวนรายการ", f"{len(po.get('items') or [])} รายการ"),
        ("กำหนดเข้า", str(po.get("eta_date") or "-")),
        ("สถานะ", str(db.PO_STATUS_TH.get(po.get("status"), po.get("status")))),
    ]
    btns = [
        flex.uo30_btn("✅ อนุมัติสั่งซื้อ", data=approval_postback(sec, uid, "po", pid, "order", "draft"),
                      style="primary", display_text=f"อนุมัติสั่งซื้อ {pid}"),
        flex.uo30_btn("❌ ยกเลิก PO", data=approval_postback(sec, uid, "po", pid, "cancel", "draft"),
                      style="link", color=flex.DANGER, display_text=f"ยกเลิก {pid}"),
    ]
    return [flex.doc_created_card(
        "✅ สร้างใบสั่งซื้อ (ร่าง) แล้ว",
        f"{pid} · กดอนุมัติสั่งซื้อด้านล่างได้เลย",
        rows,
        buttons=btns,
        web_url=_web_url(s, "/admin/po"),
        web_label="📄 เปิดหน้า PO",
    )]


async def po_wizard_start(initial_supplier: str | None, raw: str, user: dict[str, Any],
                          line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    if not permissions.can(user, "po.manage"):
        await _log(raw, user, line_user_id, None, "po_create_forbidden")
        return [flex.text_message("⛔ " + PO_ADMIN_ONLY_MSG)]
    if not line_user_id:
        return [flex.text_message("⚠️ กรุณาสร้าง PO ในแชตส่วนตัวกับบอทครับ")]
    st: dict[str, Any] = {"doc": "po", "step": "supplier", "items": []}
    if initial_supplier and initial_supplier.strip():
        st["supplier_name"] = initial_supplier.strip()[:200]
        st["step"] = "warehouse"
    await _dw_save(int(user["id"]), line_user_id, st)
    await _log(raw, user, line_user_id, None, "po_create_start")
    return await _po_render_step(st, user, s)


# ---- 2. Supplier creation (สร้างซัพพลายเออร์)
async def supplier_create_messages(rest: str | None, raw: str, user: dict[str, Any],
                                   line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    if not permissions.can(user, "po.manage"):
        await _log(raw, user, line_user_id, None, "supplier_create_forbidden")
        return [flex.text_message("⛔ " + PO_ADMIN_ONLY_MSG)]
    text_arg = (rest or "").strip()
    if not text_arg:
        st = {"doc": "supplier", "step": "name"}
        await _dw_save(int(user["id"]), line_user_id, st)
        return [flex.doc_wizard_card(
            "🏢 สร้างซัพพลายเออร์ใหม่",
            "ระบุข้อมูลผู้ขาย",
            "พิมพ์ชื่อซัพพลายเออร์ หรือใส่รายละเอียดคั่นด้วย |\nเช่น  บจก.เอบีซี | 0812345678 | เครดิต 30",
            cancel_data=doc_wiz_postback(s.action_signing_secret, int(user["id"]), "cancel"),
        )]
    return await _supplier_save_from_text(text_arg, user, line_user_id, s)


async def _supplier_save_from_text(text_arg: str, user: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    parts = [p.strip() for p in text_arg.split("|")]
    fields: dict[str, Any] = {"name": parts[0]}
    if len(parts) >= 2 and parts[1]:
        fields["phone"] = parts[1]
    if len(parts) >= 3 and parts[2]:
        fields["note"] = parts[2]
    try:
        sp = await db.save_supplier(fields, user)
    except db.PoError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _dw_clear(user["id"], line_user_id)
    await _log(f"[line] created supplier {sp['supplier_id']}", user, line_user_id, None, "supplier_created_line")
    return [flex.doc_created_card(
        "✅ เพิ่มซัพพลายเออร์แล้ว",
        f"{sp['supplier_id']} · {sp['name']}",
        [("เบอร์โทร", str(sp.get("phone") or "-")), ("หมายเหตุ", str(sp.get("note") or "-"))],
        buttons=[flex.uo30_btn("📦 สร้าง PO ทันที", text=f"สร้าง PO {sp['name']}", style="primary")],
        web_url=_web_url(s, "/admin/po"),
        web_label="📄 เปิดหน้า PO",
    )]


# ---- 3. AR Customer creation (สร้างลูกค้า)
async def ar_customer_create_messages(rest: str | None, raw: str, user: dict[str, Any],
                                      line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    if not ar_caps(user)["canManage"]:
        await _log(raw, user, line_user_id, None, "ar_customer_forbidden")
        return [flex.text_message("⛔ " + AR_ADMIN_ONLY_MSG)]
    text_arg = (rest or "").strip()
    if not text_arg:
        st = {"doc": "ar_customer", "step": "name"}
        await _dw_save(int(user["id"]), line_user_id, st)
        return [flex.doc_wizard_card(
            "🏢 สร้างลูกค้าโครงการใหม่",
            "ระบุข้อมูลลูกค้า",
            "พิมพ์ชื่อบริษัทลูกค้า หรือใส่รายละเอียดคั่นด้วย |\nเช่น  บจก.สมชาย | โครงการเอ | 0812345678 | 30",
            cancel_data=doc_wiz_postback(s.action_signing_secret, int(user["id"]), "cancel"),
        )]
    return await _ar_customer_save_from_text(text_arg, user, line_user_id, s)


async def _ar_customer_save_from_text(text_arg: str, user: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    parts = [p.strip() for p in text_arg.split("|")]
    fields: dict[str, Any] = {"company_name": parts[0]}
    if len(parts) >= 2 and parts[1]:
        fields["project_name"] = parts[1]
    if len(parts) >= 3 and parts[2]:
        fields["phone"] = parts[2]
    if len(parts) >= 4 and parts[3]:
        digits = re.sub(r"[^0-9]", "", parts[3])
        if digits:
            fields["payment_terms_days"] = int(digits)
    try:
        cust = await db.save_customer(fields, user)
    except db.ArError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _dw_clear(user["id"], line_user_id)
    await _log(f"[line] created customer {cust['customer_id']}", user, line_user_id, None, "ar_customer_created_line")
    return [flex.doc_created_card(
        "✅ สร้างลูกค้าโครงการแล้ว",
        f"{cust['customer_id']} · {cust['company_name']}",
        [
            ("โครงการ", str(cust.get("project_name") or "-")),
            ("เบอร์โทร", str(cust.get("phone") or "-")),
            ("เครดิตเทอม", f"{int(cust.get('payment_terms_days') or 30)} วัน"),
        ],
        buttons=[flex.uo30_btn("🧾 สร้างใบแจ้งหนี้", text=f"สร้างใบแจ้งหนี้ {cust['customer_id']}", style="primary")],
        web_url=_web_url(s, "/admin/ar"),
        web_label="📄 เปิดหน้าลูกหนี้",
    )]


# ---- 4. AR Invoice creation wizard (สร้างใบแจ้งหนี้)
async def _ar_inv_render_step(st: dict[str, Any], user: dict[str, Any], s: Settings) -> list[dict[str, Any]]:
    sec, uid = s.action_signing_secret, int(user["id"])
    cancel = doc_wiz_postback(sec, uid, "cancel")
    if st.get("step") == "customer":
        snap = await db.ar_snapshot()
        custs = [c for c in (snap.get("customers") or []) if c.get("is_active", True)]
        qbtns = [
            flex.uo30_btn(f"🏢 {str(c.get('company_name') or c['customer_id'])[:16]}",
                          data=doc_wiz_postback(sec, uid, "inv_cust", str(c["customer_id"])))
            for c in custs[:6]
        ]
        return [flex.doc_wizard_card(
            "🧾 สร้างใบแจ้งหนี้ลูกหนี้",
            "ขั้นตอนที่ 1/2 · เลือกลูกค้า",
            "กดเลือกลูกค้าโครงการด้านล่าง หรือพิมพ์ชื่อบริษัท/รหัสลูกค้า (ถ้ายังไม่มีในระบบ บอทจะสร้างลูกค้าใหม่ให้ทันที)",
            quick_buttons=qbtns,
            cancel_data=cancel,
        )]
    return [flex.doc_wizard_card(
        "🧾 สร้างใบแจ้งหนี้ลูกหนี้",
        "ขั้นตอนที่ 2/2 · ระบุยอดเงินและรายละเอียด",
        "พิมพ์  <ยอดเงิน> [เลขที่บิล] [วันครบกำหนด YYYY-MM-DD] [หมายเหตุ]\n"
        "เช่น  25000 INV-2026-001 2027-01-25 งวดที่ 1\n"
        "หรือพิมพ์แค่ยอดเงิน เช่น  25000  (ระบบคำนวณวันครบกำหนดตามเครดิตเทอมให้อัตโนมัติ)",
        rows=[("ลูกค้า", f"{st.get('customer_name')} ({st.get('customer_id')})")],
        cancel_data=cancel,
    )]


async def _ar_inv_resolve_customer(query: str, user: dict[str, Any]) -> dict[str, Any]:
    q = query.strip()
    snap = await db.ar_snapshot()
    custs = [c for c in (snap.get("customers") or []) if c.get("is_active", True)]
    for c in custs:
        if str(c.get("customer_id") or "").upper() == q.upper():
            return c
    for c in custs:
        if str(c.get("company_name") or "").strip().lower() == q.lower():
            return c
    for c in custs:
        if q.lower() in str(c.get("company_name") or "").lower():
            return c
    # Auto-create new customer so user never gets blocked in LINE chat
    return await db.save_customer({"company_name": q[:200]}, user)


async def ar_invoice_wizard_start(initial: str | None, raw: str, user: dict[str, Any],
                                  line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    if not ar_caps(user)["canManage"]:
        await _log(raw, user, line_user_id, None, "ar_invoice_forbidden")
        return [flex.text_message("⛔ " + AR_ADMIN_ONLY_MSG)]
    if not line_user_id:
        return [flex.text_message("⚠️ กรุณาสร้างใบแจ้งหนี้ในแชตส่วนตัวกับบอทครับ")]
    st: dict[str, Any] = {"doc": "ar_invoice", "step": "customer"}
    if initial and initial.strip():
        try:
            cust = await _ar_inv_resolve_customer(initial.strip(), user)
            st["customer_id"] = cust["customer_id"]
            st["customer_name"] = cust["company_name"]
            st["step"] = "details"
        except db.ArError as exc:
            return [flex.text_message("⚠️ " + exc.message)]
    await _dw_save(int(user["id"]), line_user_id, st)
    await _log(raw, user, line_user_id, None, "ar_invoice_start")
    return await _ar_inv_render_step(st, user, s)


# ---- 5. AR Payment wizard (รับชำระ)
async def _ar_pay_render_step(st: dict[str, Any], user: dict[str, Any], s: Settings) -> list[dict[str, Any]]:
    sec, uid = s.action_signing_secret, int(user["id"])
    cancel = doc_wiz_postback(sec, uid, "cancel")
    if st.get("step") == "invoice":
        snap = await db.ar_snapshot()
        open_invs = [i for i in (snap.get("invoices") or []) if i.get("status") in ("unpaid", "partial")]
        if not open_invs:
            await _dw_clear(user["id"], st.get("_line_user_id"))
            return [flex.text_message("🎉 ไม่มีบิลลูกหนี้ค้างชำระในระบบครับ")]
        qbtns = [
            flex.uo30_btn(
                f"{str(i.get('invoice_no') or i['invoice_id'])[:10]} ({float(i['remaining']):,.0f})",
                data=doc_wiz_postback(sec, uid, "pay_inv", str(i["invoice_id"])),
            )
            for i in open_invs[:6]
        ]
        return [flex.doc_wizard_card(
            "💳 บันทึกรับชำระลูกหนี้",
            "ขั้นตอนที่ 1/2 · เลือกบิลที่รับชำระ",
            "กดเลือกบิลค้างชำระด้านล่าง หรือพิมพ์รหัสบิล / เลขที่บิล",
            quick_buttons=qbtns,
            cancel_data=cancel,
        )]
    rem = float(st.get("remaining") or 0)
    full_btn = flex.uo30_btn(
        f"✅ ชำระเต็มจำนวน ({rem:,.2f})",
        data=doc_wiz_postback(sec, uid, "pay_full", str(st.get("invoice_id") or "")),
        style="primary",
    )
    return [flex.doc_wizard_card(
        "💳 บันทึกรับชำระลูกหนี้",
        "ขั้นตอนที่ 2/2 · ระบุยอดรับชำระ",
        "กดปุ่ม ✅ ชำระเต็มจำนวน ด้านล่าง หรือพิมพ์  <ยอดเงิน> [โอน|เงินสด|เช็ค] [เลขอ้างอิง]\nเช่น  5000 โอน KBANK-001",
        rows=[
            ("บิล", str(st.get("invoice_no") or st.get("invoice_id"))),
            ("ลูกค้า", str(st.get("company_name") or "-")),
            ("ยอดคงค้าง", f"{rem:,.2f} บาท"),
        ],
        primary_button=full_btn,
        cancel_data=cancel,
    )]


async def _ar_pay_commit(invoice_id: str, amount: float, method: str, bank_ref: str | None, note: str | None,
                         user: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    try:
        inv = await db.record_ar_payment(invoice_id, {
            "amount": amount,
            "method": method,
            "bank_ref": bank_ref,
            "note": note,
        }, user)
    except db.ArError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _dw_clear(user["id"], line_user_id)
    pay = inv.get("_payment") or {}
    await _log(f"[line] ar payment {pay.get('payment_id')} on {inv['invoice_id']} {amount}", user, line_user_id, None, "ar_payment_line")
    return [flex.doc_created_card(
        "✅ บันทึกรับชำระแล้ว",
        f"{pay.get('payment_id') or '-'} · บิล {inv.get('invoice_no') or inv['invoice_id']}",
        [
            ("ลูกค้า", str(inv.get("company_name") or "-")),
            ("ยอดรับชำระ", f"{float(amount):,.2f} บาท"),
            ("วิธีชำระ", str(db.AR_METHOD_TH.get(method, method))),
            ("คงเหลือค้างชำระ", f"{float(inv.get('remaining') or 0):,.2f} บาท"),
            ("สถานะบิล", str(inv.get("status_label") or inv.get("status"))),
        ],
        buttons=[flex.uo30_btn("📊 ดูสรุปลูกหนี้", text="ลูกหนี้")],
        web_url=_web_url(s, "/admin/ar"),
        web_label="📄 เปิดหน้าลูกหนี้",
    )]


async def ar_payment_wizard_start(rest: str | None, raw: str, user: dict[str, Any],
                                  line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    if not ar_caps(user)["canManage"]:
        await _log(raw, user, line_user_id, None, "ar_payment_forbidden")
        return [flex.text_message("⛔ " + AR_ADMIN_ONLY_MSG)]
    if not line_user_id:
        return [flex.text_message("⚠️ กรุณาบันทึกรับชำระในแชตส่วนตัวกับบอทครับ")]
    toks = (rest or "").strip().split()
    if len(toks) >= 2:
        # Direct 1-line: รับชำระ <INV-...> <amount> [method] [ref]
        key = toks[0].strip()
        amt = _parse_money_token(toks[1])
        if amt is None:
            return [flex.text_message("⚠️ ยอดรับชำระต้องเป็นตัวเลขมากกว่า 0 เช่น  รับชำระ INV-261225-AB12 5000 โอน")]
        snap = await db.ar_snapshot()
        inv = next(
            (i for i in (snap.get("invoices") or [])
             if str(i.get("invoice_id") or "").upper() == key.upper()
             or str(i.get("invoice_no") or "").upper() == key.upper()),
            None,
        )
        if not inv:
            return [flex.text_message(f"⚠️ ไม่พบบิล \"{key}\"")]
        method = "bank_transfer"
        ref_toks = toks[2:]
        if ref_toks:
            m = _parse_ar_method(ref_toks[0])
            if m:
                method = m
                ref_toks = ref_toks[1:]
        bank_ref = " ".join(ref_toks)[:100] or None
        return await _ar_pay_commit(str(inv["invoice_id"]), amt, method, bank_ref, None, user, line_user_id, s)

    st: dict[str, Any] = {"doc": "ar_payment", "step": "invoice", "_line_user_id": line_user_id}
    if len(toks) == 1:
        key = toks[0].strip()
        snap = await db.ar_snapshot()
        inv = next(
            (i for i in (snap.get("invoices") or [])
             if str(i.get("invoice_id") or "").upper() == key.upper()
             or str(i.get("invoice_no") or "").upper() == key.upper()),
            None,
        )
        if inv and inv.get("status") in ("unpaid", "partial"):
            st.update({
                "step": "amount",
                "invoice_id": inv["invoice_id"],
                "invoice_no": inv.get("invoice_no"),
                "company_name": inv.get("company_name"),
                "remaining": inv.get("remaining"),
            })
    await _dw_save(int(user["id"]), line_user_id, st)
    await _log(raw, user, line_user_id, None, "ar_payment_start")
    return await _ar_pay_render_step(st, user, s)


# ---- 6. Manual Accounting Entry (บันทึกรายรับ / บันทึกรายจ่าย)
async def _acct_save_direct(direction: str, body_text: str, user: dict[str, Any],
                            line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    toks = body_text.strip().split()
    if not toks:
        return [flex.text_message("⚠️ กรุณาระบุยอดเงินและรายละเอียด เช่น  บันทึกรายรับ 15000 ขายสินค้าหน้าร้าน")]
    amt = _parse_money_token(toks[0])
    if amt is None:
        return [flex.text_message("⚠️ ยอดเงินต้องเป็นตัวเลขมากกว่า 0 เช่น  บันทึกรายจ่าย 850 ค่าน้ำมันรถส่งของ")]
    desc = " ".join(toks[1:]).strip() or ("รายรับทั่วไป" if direction == "income" else "รายจ่ายทั่วไป")
    ref_no = None
    m_ref = re.search(r"(?:เลขที่|ref)[:=]?([A-Za-z0-9._/-]{2,40})", desc, flags=re.IGNORECASE)
    if m_ref:
        ref_no = m_ref.group(1)
    from datetime import datetime, timedelta, timezone
    import uuid

    today_bkk = datetime.now(timezone(timedelta(hours=7))).date().isoformat()
    scan_key = "MAN-" + uuid.uuid4().hex[:10].upper()
    fields = {
        "direction": direction,
        "doc_type": "manual_income" if direction == "income" else "manual_expense",
        "party_name": desc[:120],
        "ref_no": ref_no,
        "doc_date": today_bkk,
        "subtotal": amt,
        "vat": 0.0,
        "total": amt,
        "note": desc[:300],
    }
    entry, _created = await db.create_accounting_entry(scan_key, fields, user, source="line", line_user_id=line_user_id)
    await _dw_clear(user["id"], line_user_id)
    await _log(f"[line] manual accounting {entry['entry_id']} {direction} {amt}", user, line_user_id, None, "acct_manual_line")
    lbl = "💰 บันทึกรายรับแล้ว" if direction == "income" else "💸 บันทึกรายจ่ายแล้ว"
    return [flex.doc_created_card(
        lbl,
        f"{entry['entry_id']} · วันที่ {today_bkk}",
        [
            ("ประเภท", "รายรับ" if direction == "income" else "รายจ่าย"),
            ("ยอดเงิน", f"{amt:,.2f} บาท"),
            ("รายละเอียด", desc[:80]),
            ("เลขที่อ้างอิง", str(ref_no or "-")),
        ],
        buttons=[flex.uo30_btn("📊 สรุปบัญชีวันนี้", text="สรุปบัญชี")],
        web_url=_web_url(s, "/admin/ocr"),
        web_label="📄 เปิดหน้าบัญชี",
    )]


async def acct_create_messages(query: str | None, raw: str, user: dict[str, Any],
                               line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    if not await db.can_manage_ocr(user):
        await _log(raw, user, line_user_id, None, "acct_create_forbidden")
        return [flex.text_message("⛔ " + OCR_FORBIDDEN_MSG)]
    q = str(query or "expense|")
    direction, _, rest = q.partition("|")
    direction = "income" if direction == "income" else "expense"
    if rest.strip():
        return await _acct_save_direct(direction, rest.strip(), user, line_user_id, s)
    if not line_user_id:
        return [flex.text_message("⚠️ กรุณาพิมพ์ยอดเงินและรายละเอียดต่อท้ายคำสั่ง เช่น  บันทึกรายรับ 15000 ขายหน้าร้าน")]
    st = {"doc": "acct", "step": "details", "direction": direction}
    await _dw_save(int(user["id"]), line_user_id, st)
    title = "💰 บันทึกรายรับ (บัญชีบริษัท)" if direction == "income" else "💸 บันทึกรายจ่าย (บัญชีบริษัท)"
    ex = "15000 ขายสินค้าหน้าร้าน" if direction == "income" else "850 ค่าน้ำมันรถส่งของ"
    return [flex.doc_wizard_card(
        title,
        "ระบุยอดเงินและรายละเอียด",
        f"พิมพ์  <ยอดเงิน> <รายละเอียด> [เลขที่:...]\nเช่น  {ex}",
        cancel_data=doc_wiz_postback(s.action_signing_secret, int(user["id"]), "cancel"),
    )]


# ---- Unified Document Wizard Text & Postback Handlers
async def doc_wizard_text(text: str, st: dict[str, Any], user: dict[str, Any], line_user_id: str,
                          s: Settings) -> list[dict[str, Any]] | None:
    raw = " ".join(text.translate(THAI_DIGITS).split())
    low = raw.lower()
    if low in DW_CANCEL_WORDS:
        await _dw_clear(user["id"], line_user_id)
        await _log(text, user, line_user_id, None, "doc_wizard_cancelled")
        return [flex.text_message("❌ ยกเลิกการสร้างเอกสารแล้วครับ")]

    doc = st.get("doc")
    step = st.get("step")

    if doc == "supplier" and step == "name":
        return await _supplier_save_from_text(raw, user, line_user_id, s)

    if doc == "ar_customer" and step == "name":
        return await _ar_customer_save_from_text(raw, user, line_user_id, s)

    if doc == "acct" and step == "details":
        return await _acct_save_direct(str(st.get("direction") or "expense"), raw, user, line_user_id, s)

    if doc == "po":
        if step == "supplier":
            if low not in DW_SKIP_WORDS:
                st["supplier_name"] = raw[:200]
            st["step"] = "warehouse"
            await _dw_save(int(user["id"]), line_user_id, st)
            return await _po_render_step(st, user, s)
        if step == "warehouse":
            wh_code = normalize_warehouse(raw.split()[0]) or raw.split()[0].upper()
            wh = await db.get_warehouse_by_code(wh_code)
            if not wh:
                return [flex.text_message(f"⚠️ ไม่พบคลัง \"{raw}\" กรุณากดปุ่มเลือกคลังหรือพิมพ์เช่น  WH-01")]
            st["warehouse_code"] = wh["code"]
            st["step"] = "items"
            await _dw_save(int(user["id"]), line_user_id, st)
            return await _po_render_step(st, user, s)
        if step == "items":
            if low in DW_DONE_WORDS:
                return await _po_finalize(st, user, line_user_id, s)
            if low.startswith("eta ") or low.startswith("กำหนดเข้า "):
                st["eta_date"] = raw.split(None, 1)[1].strip()[:10]
                await _dw_save(int(user["id"]), line_user_id, st)
                return await _po_render_step(st, user, s)
            if low.startswith("หมายเหตุ ") or low.startswith("note "):
                st["note"] = raw.split(None, 1)[1].strip()[:500]
                await _dw_save(int(user["id"]), line_user_id, st)
                return await _po_render_step(st, user, s)
            if low.startswith("ลบ ") and raw.split()[1].isdigit():
                idx = int(raw.split()[1]) - 1
                items = list(st.get("items") or [])
                if 0 <= idx < len(items):
                    items.pop(idx)
                    st["items"] = items
                    await _dw_save(int(user["id"]), line_user_id, st)
                return await _po_render_step(st, user, s)
            toks = raw.split()
            if len(toks) >= 2 and toks[1].isdigit() and int(toks[1]) > 0:
                prod = await db.find_product_exact(toks[0]) or await db.get_product_by_sku(toks[0])
                if not prod:
                    return [flex.text_message(f"⚠️ ไม่พบสินค้า \"{toks[0]}\" กรุณาตรวจสอบรหัส SKU")]
                unit_cost = _parse_money_token(toks[2]) if len(toks) >= 3 else None
                items = list(st.get("items") or [])
                items.append({"sku": prod["sku"], "name": prod.get("name"), "qty": int(toks[1]), "unit_cost": unit_cost})
                st["items"] = items
                await _dw_save(int(user["id"]), line_user_id, st)
                return await _po_render_step(st, user, s)
            return [flex.text_message("⚠️ รูปแบบเพิ่มสินค้า:  <SKU> <จำนวน> [ต้นทุนต่อหน่วย]  เช่น  SKU-101 10 250  หรือพิมพ์  เสร็จ")]

    if doc == "ar_invoice":
        if step == "customer":
            try:
                cust = await _ar_inv_resolve_customer(raw, user)
            except db.ArError as exc:
                return [flex.text_message("⚠️ " + exc.message)]
            st["customer_id"] = cust["customer_id"]
            st["customer_name"] = cust["company_name"]
            st["step"] = "details"
            await _dw_save(int(user["id"]), line_user_id, st)
            return await _ar_inv_render_step(st, user, s)
        if step == "details":
            toks = raw.split()
            amt = _parse_money_token(toks[0]) if toks else None
            if amt is None:
                return [flex.text_message("⚠️ กรุณาระบุยอดเงินเป็นตัวเลขมากกว่า 0 เช่น  25000 INV-001 2027-01-25")]
            inv_no = None
            due_date = None
            note_parts: list[str] = []
            for t in toks[1:]:
                if due_date is None and re.fullmatch(r"d{4}-d{2}-d{2}", t):
                    due_date = t
                elif inv_no is None and not note_parts and re.fullmatch(r"[A-Za-z0-9._/-]{2,40}", t):
                    inv_no = t
                else:
                    note_parts.append(t)
            fields: dict[str, Any] = {
                "customer_id": st["customer_id"],
                "amount": amt,
                "invoice_no": inv_no,
                "due_date": due_date,
                "note": " ".join(note_parts) or None,
            }
            try:
                inv = await db.create_ar_invoice(fields, user)
            except db.ArError as exc:
                return [flex.text_message("⚠️ " + exc.message)]
            await _dw_clear(user["id"], line_user_id)
            await _log(f"[line] created ar invoice {inv['invoice_id']}", user, line_user_id, None, "ar_invoice_created_line")
            sec, uid = s.action_signing_secret, int(user["id"])
            return [flex.doc_created_card(
                "✅ สร้างใบแจ้งหนี้แล้ว",
                f"{inv.get('invoice_no') or inv['invoice_id']} · {inv.get('company_name') or st.get('customer_name')}",
                [
                    ("รหัสบิล", str(inv["invoice_id"])),
                    ("ยอดบิล", f"{float(inv.get('amount') or 0):,.2f} บาท"),
                    ("วันที่ออกบิล", str(inv.get("issue_date") or "-")),
                    ("วันครบกำหนด", str(inv.get("due_date") or "-")),
                    ("สถานะ", str(inv.get("status_label") or inv.get("status"))),
                ],
                buttons=[
                    flex.uo30_btn("📱 QR พร้อมเพย์", data=promptpay_postback(sec, "ppi", uid, str(inv["invoice_id"])),
                                  style="primary", color="#003D6A",
                                  display_text=f"QR พร้อมเพย์ {inv.get('invoice_no') or inv['invoice_id']}"),
                    flex.uo30_btn("💳 บันทึกรับชำระ", data=doc_wiz_postback(sec, uid, "pay_inv", str(inv["invoice_id"])),
                                  display_text=f"รับชำระ {inv['invoice_id']}"),
                    flex.uo30_btn("📊 ดูสรุปลูกหนี้", text="ลูกหนี้"),
                ],
                web_url=_web_url(s, "/admin/ar"),
                web_label="📄 เปิดหน้าลูกหนี้",
            )]

    if doc == "ar_payment":
        if step == "invoice":
            snap = await db.ar_snapshot()
            inv = next(
                (i for i in (snap.get("invoices") or [])
                 if str(i.get("invoice_id") or "").upper() == raw.upper()
                 or str(i.get("invoice_no") or "").upper() == raw.upper()),
                None,
            )
            if not inv or inv.get("status") not in ("unpaid", "partial"):
                return [flex.text_message(f"⚠️ ไม่พบบิลค้างชำระ \"{raw}\" กรุณากดเลือกจากปุ่มหรือพิมพ์รหัสบิลให้ถูกต้อง")]
            st.update({
                "step": "amount",
                "invoice_id": inv["invoice_id"],
                "invoice_no": inv.get("invoice_no"),
                "company_name": inv.get("company_name"),
                "remaining": inv.get("remaining"),
            })
            await _dw_save(int(user["id"]), line_user_id, st)
            return await _ar_pay_render_step(st, user, s)
        if step == "amount":
            toks = raw.split()
            amt = _parse_money_token(toks[0]) if toks else None
            if amt is None:
                return [flex.text_message("⚠️ ยอดรับชำระต้องเป็นตัวเลขมากกว่า 0 เช่น  5000 โอน KBANK-001")]
            method = "bank_transfer"
            ref_toks = toks[1:]
            if ref_toks:
                m = _parse_ar_method(ref_toks[0])
                if m:
                    method = m
                    ref_toks = ref_toks[1:]
            bank_ref = " ".join(ref_toks)[:100] or None
            return await _ar_pay_commit(str(st["invoice_id"]), amt, method, bank_ref, None, user, line_user_id, s)

    return None


async def handle_doc_wiz_postback(act: str, params: dict[str, list[str]], user: dict[str, Any],
                                  line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    invalid = "⚠️ ปุ่มนี้ไม่ถูกต้อง กรุณาเริ่มคำสั่งใหม่อีกครั้ง"
    uid = _menu_int(params, "u")
    exp = _menu_int(params, "e")
    op = (params.get("o") or [""])[0]
    val = (params.get("v") or [""])[0]
    sig = (params.get("s") or [""])[0]
    if uid is None or exp is None or not op:
        return [flex.text_message(invalid)]
    if not hmac.compare_digest(sig, _dw_sig(s.action_signing_secret, act, uid, exp, op, val)):
        return [flex.text_message(invalid)]
    if uid != user["id"]:
        return [flex.text_message("⛔ ปุ่มนี้ไม่ใช่ของคุณ")]
    if exp < int(time.time()):
        return [flex.text_message("⌛ ปุ่มนี้หมดอายุแล้ว กรุณาเริ่มคำสั่งใหม่อีกครั้ง")]

    if op == "cancel":
        await _dw_clear(user["id"], line_user_id)
        return [flex.text_message("❌ ยกเลิกการสร้างเอกสารแล้วครับ")]

    if op == "pay_inv":
        if not ar_caps(user)["canManage"]:
            return [flex.text_message("⛔ " + AR_ADMIN_ONLY_MSG)]
        snap = await db.ar_snapshot()
        inv = next((i for i in (snap.get("invoices") or []) if str(i.get("invoice_id")) == val), None)
        if not inv or inv.get("status") not in ("unpaid", "partial"):
            return [flex.text_message("⚠️ บิลนี้ชำระครบแล้วหรือไม่พบในระบบ")]
        st = {
            "doc": "ar_payment",
            "step": "amount",
            "invoice_id": inv["invoice_id"],
            "invoice_no": inv.get("invoice_no"),
            "company_name": inv.get("company_name"),
            "remaining": inv.get("remaining"),
        }
        await _dw_save(int(user["id"]), line_user_id, st)
        return await _ar_pay_render_step(st, user, s)

    if op == "pay_full":
        if not ar_caps(user)["canManage"]:
            return [flex.text_message("⛔ " + AR_ADMIN_ONLY_MSG)]
        snap = await db.ar_snapshot()
        inv = next((i for i in (snap.get("invoices") or []) if str(i.get("invoice_id")) == val), None)
        if not inv or inv.get("status") not in ("unpaid", "partial"):
            return [flex.text_message("⚠️ บิลนี้ชำระครบแล้วหรือไม่พบในระบบ")]
        return await _ar_pay_commit(str(inv["invoice_id"]), float(inv["remaining"]), "bank_transfer", None, "ชำระเต็มจำนวนผ่าน LINE", user, line_user_id, s)

    st = await _dw_load(user["id"], line_user_id)
    if not st:
        return [flex.text_message("⌛ เซสชันสร้างเอกสารหมดอายุแล้ว กรุณาพิมพ์คำสั่งใหม่อีกครั้ง")]

    if op == "po_sup" and st.get("doc") == "po":
        if not permissions.can(user, "po.manage"):
            return [flex.text_message("⛔ " + PO_ADMIN_ONLY_MSG)]
        if val != "_skip":
            sp = await db.get_supplier(val)
            if sp:
                st["supplier_id"] = sp["supplier_id"]
                st["supplier_name"] = sp["name"]
        st["step"] = "warehouse"
        await _dw_save(int(user["id"]), line_user_id, st)
        return await _po_render_step(st, user, s)

    if op == "po_wh" and st.get("doc") == "po":
        if not permissions.can(user, "po.manage"):
            return [flex.text_message("⛔ " + PO_ADMIN_ONLY_MSG)]
        st["warehouse_code"] = val
        st["step"] = "items"
        await _dw_save(int(user["id"]), line_user_id, st)
        return await _po_render_step(st, user, s)

    if op == "po_done" and st.get("doc") == "po":
        if not permissions.can(user, "po.manage"):
            return [flex.text_message("⛔ " + PO_ADMIN_ONLY_MSG)]
        return await _po_finalize(st, user, line_user_id, s)

    if op == "inv_cust" and st.get("doc") == "ar_invoice":
        if not ar_caps(user)["canManage"]:
            return [flex.text_message("⛔ " + AR_ADMIN_ONLY_MSG)]
        snap = await db.ar_snapshot()
        cust = next((c for c in (snap.get("customers") or []) if str(c.get("customer_id")) == val), None)
        if not cust:
            return [flex.text_message("⚠️ ไม่พบลูกค้านี้")]
        st["customer_id"] = cust["customer_id"]
        st["customer_name"] = cust["company_name"]
        st["step"] = "details"
        await _dw_save(int(user["id"]), line_user_id, st)
        return await _ar_inv_render_step(st, user, s)

    return [flex.text_message(invalid)]



# ================================================================== UO-34: PromptPay QR (locked amount)
PP_ACTS = ("ppq", "ppi", "ppimg")
PP_POSTBACK_TTL = 86400 * 7
PP_FORBIDDEN_MSG = "สิทธิ์ไม่เพียงพอ — การสร้าง QR พร้อมเพย์ใช้งานได้เฉพาะผู้ดูแลระบบและฝ่ายขาย"
PP_ADMIN_ONLY_MSG = "เฉพาะผู้ดูแลระบบ (admin) เท่านั้นที่ตั้งค่าพร้อมเพย์รับเงินได้"


def _can_use_promptpay(user: dict[str, Any]) -> bool:
    return bool(user.get("is_active", True)) and permissions.can(user, "promptpay.use")


async def _get_promptpay_cfg(s: Settings) -> dict[str, Any]:
    prof = await quotes.get_profile()
    return quotes.resolve_promptpay_config(prof, env_id=s.promptpay_id, env_name=s.promptpay_name)


def promptpay_postback(
    secret: str,
    act: str,
    user_id: int,
    target: str,
    extra: str = "",
    *,
    now: int | None = None,
) -> str:
    ts = int(time.time()) if now is None else int(now)
    tgt = str(target or "")[:64]
    ext = str(extra or "")[:40]
    msg = f"{act}|{user_id}|{tgt}|{ext}|{ts}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:16]
    params: dict[str, str] = {"act": act, "u": str(user_id), "t": tgt, "ts": str(ts), "s": sig}
    if ext:
        params["x"] = ext
    return urlencode(params)


def _verify_promptpay_postback(
    secret: str,
    act: str,
    params: dict[str, list[str]],
    user_id: int,
) -> tuple[str, str] | None:
    try:
        uid = int((params.get("u") or [""])[0])
        ts = int((params.get("ts") or [""])[0])
    except ValueError:
        return None
    if uid != int(user_id):
        return None
    if abs(int(time.time()) - ts) > PP_POSTBACK_TTL:
        return None
    tgt = (params.get("t") or [""])[0]
    ext = (params.get("x") or [""])[0]
    sig = (params.get("s") or [""])[0]
    msg = f"{act}|{uid}|{tgt}|{ext}|{ts}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:16]
    if not hmac.compare_digest(expected, sig):
        return None
    return tgt, ext


def _pp_image_error(s: Settings) -> str:
    configured = str(getattr(s, "public_base_url", "") or "").strip()
    if configured and not _normalize_web_base(configured):
        return ("ไม่สามารถแสดงรูป QR ได้ เนื่องจากค่า PUBLIC_BASE_URL ไม่ใช่ที่อยู่เว็บสาธารณะที่ใช้ได้ "
                "และระบบหาที่อยู่สำรองไม่พบ กรุณาให้ผู้ดูแลระบบแก้ค่า PUBLIC_BASE_URL "
                "ให้เหลือเฉพาะที่อยู่เว็บ https:// ของบอท")
    return ("ไม่สามารถแสดงรูป QR ได้ เนื่องจากระบบยังไม่ทราบที่อยู่เว็บสาธารณะของบอท "
            "กรุณาให้ผู้ดูแลระบบตั้งค่า PUBLIC_BASE_URL เป็นที่อยู่เว็บ https:// ของบอท")


def _promptpay_card_for_amount(
    s: Settings,
    user: dict[str, Any],
    cfg: dict[str, Any],
    amount: Any,
    *,
    ref_label: str = "",
    web_path: str | None = None,
    web_label: str = "📄 เปิดหน้าเว็บ",
) -> dict[str, Any]:
    amt_dec = promptpay.normalize_amount(amount)
    amt_str = f"{amt_dec:.2f}"
    amt_text = f"{float(amt_dec):,.2f}"
    base = _web_base(s)
    qr_url = promptpay.build_signed_qr_url(base, s.action_signing_secret, amt_dec, ref_label) if base else None
    if base and qr_url and len(qr_url) > 2000:
        # The reference is display-only; omit it from the image URL if needed to stay within LINE limits.
        qr_url = promptpay.build_signed_qr_url(base, s.action_signing_secret, amt_dec, "")
    img_pb = promptpay_postback(s.action_signing_secret, "ppimg", int(user["id"]), amt_str, ref_label[:40])
    return flex.promptpay_qr_card(
        amount_text=amt_text,
        promptpay_id_display=cfg["promptpay_id_display"],
        account_name=cfg.get("promptpay_name") or "",
        target_type_label=cfg.get("target_type_label") or "",
        ref_label=ref_label,
        qr_image_url=qr_url,
        image_error=_pp_image_error(s) if not qr_url else None,
        image_only_postback=img_pb,
        web_url=_web_url(s, web_path) if web_path else None,
        web_label=web_label,
    )


async def promptpay_setup_line_messages(
    cmd: Command,
    text: str,
    user: dict[str, Any],
    line_user_id: str | None,
    s: Settings,
) -> list[dict[str, Any]]:
    if not _is_active_admin(user):
        await _log(text, user, line_user_id, None, "promptpay_setup_forbidden")
        return [flex.text_message("⛔ " + PP_ADMIN_ONLY_MSG)]

    raw = (cmd.query or "").strip()
    if not raw:
        cfg = await _get_promptpay_cfg(s)
        return [flex.promptpay_setup_card(cfg, web_url=_web_url(s, "/admin/quote"))]

    low = raw.lower()
    if low in ("off", "ปิด", "ปิดใช้งาน", "disable"):
        await quotes.save_profile({"promptpay_enabled": False}, user)
        cfg = await _get_promptpay_cfg(s)
        await _log(text, user, line_user_id, None, "promptpay_disabled")
        return [flex.promptpay_setup_card(cfg, title="⏸️ ปิดใช้งาน QR พร้อมเพย์แล้ว", web_url=_web_url(s, "/admin/quote"))]

    if low in ("on", "เปิด", "เปิดใช้งาน", "enable"):
        await quotes.save_profile({"promptpay_enabled": True}, user)
        cfg = await _get_promptpay_cfg(s)
        await _log(text, user, line_user_id, None, "promptpay_enabled")
        return [flex.promptpay_setup_card(cfg, title="✅ เปิดใช้งาน QR พร้อมเพย์แล้ว", web_url=_web_url(s, "/admin/quote"))]

    # Parse "<id> | <name>" or "<id> <name>" or "<id>"
    if "|" in raw:
        left, right = raw.split("|", 1)
        pp_id_raw = left.strip()
        pp_name = right.strip()[:120]
    elif raw.startswith("0002"):
        # UO-35: raw EMVCo merchant QR may contain spaces (e.g. merchant name) -> never split on spaces.
        pp_id_raw = raw
        pp_name = ""
    else:
        parts = raw.split(None, 1)
        pp_id_raw = parts[0].strip()
        pp_name = parts[1].strip()[:120] if len(parts) > 1 else ""

    try:
        digits, _ = promptpay.clean_promptpay_id(pp_id_raw)
    except promptpay.PromptPayError as exc:
        return [flex.text_message(f"⚠️ {exc}\nตัวอย่าง: ตั้งพร้อมเพย์ 0812345678 | ชื่อบัญชี\nหรือวางโค้ด QR ร้านค้า (K SHOP / Bill Payment ที่ขึ้นต้นด้วย 000201): ตั้งพร้อมเพย์ 000201... | ชื่อบัญชี")]

    update: dict[str, Any] = {"promptpay_id": digits, "promptpay_enabled": True}
    if pp_name:
        update["promptpay_name"] = pp_name
    try:
        await quotes.save_profile(update, user)
    except quotes.QuoteError as exc:
        return [flex.text_message("⚠️ " + exc.message)]

    cfg = await _get_promptpay_cfg(s)
    await _log(text, user, line_user_id, None, "promptpay_configured")
    return [flex.promptpay_setup_card(
        cfg,
        title="✅ บันทึกพร้อมเพย์รับเงินแล้ว",
        note="พร้อมใช้งานทันที ทั้งสั่งพิมพ์  พร้อมเพย์ <ยอด>  ใบเสนอราคา และใบแจ้งหนี้ลูกหนี้",
        web_url=_web_url(s, "/admin/quote"),
    )]


# ================================================================== UO-36: guided PromptPay amount entry
PP_WAIT_TYPE = "promptpay_amount_wait"
PP_WAIT_CLEAR_TYPE = "promptpay_amount_clear"
PP_WAIT_TTL_MINUTES = 30
_PP_AMOUNT_RE = re.compile(r"^(\d[\d,]*(?:\.\d{1,2})?|\.\d{1,2})\s*(?:บาท|฿|thb)?(?:\s+(.*))?$", re.IGNORECASE)


async def _pp_wait_save(user_id: int, line_user_id: str) -> None:
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (int(user_id), line_user_id, "[promptpay] waiting for amount", PP_WAIT_TYPE),
    )


async def _pp_wait_clear(user_id: int, line_user_id: str | None) -> None:
    if not line_user_id:
        return
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (int(user_id), line_user_id, "[promptpay] amount entry ended", PP_WAIT_CLEAR_TYPE),
    )


async def _pp_wait_load(user_id: int, line_user_id: str | None) -> bool:
    if not line_user_id:
        return False
    try:
        row = await db.fetch_one(
            """
            SELECT response_type, user_id, created_at >= NOW() - make_interval(mins => %s) AS fresh
            FROM chatbot_logs
            WHERE line_user_id = %s AND response_type IN (%s, %s)
            ORDER BY id DESC LIMIT 1
            """,
            (PP_WAIT_TTL_MINUTES, line_user_id, PP_WAIT_TYPE, PP_WAIT_CLEAR_TYPE),
        )
    except Exception:
        log.exception("promptpay state lookup failed")
        return False
    return bool(isinstance(row, dict) and row.get("response_type") == PP_WAIT_TYPE
                and row.get("fresh") and row.get("user_id") == user_id)


def _pp_amount_prompt(error: str = "") -> dict[str, Any]:
    text = (
        "📱 สร้าง QR พร้อมเพย์\n"
        "พิมพ์ยอดเงิน เช่น 1500 หรือ 1,500.50 [หมายเหตุ]\n"
        "ตัวอย่าง: 1500 มัดจำ\n"
        "หากไม่ต้องการสร้าง ให้พิมพ์ ยกเลิก (ระบบรอรับยอดเงิน 30 นาที)"
    )
    msg = flex.text_message((f"⚠️ {error}\n\n" if error else "") + text)
    choices = [("100 บาท", "100"), ("500 บาท", "500"), ("1,000 บาท", "1000"),
               ("5,000 บาท", "5000"), ("❌ ยกเลิก", "ยกเลิก")]
    msg["quickReply"] = {"items": [
        {"type": "action", "action": {"type": "message", "label": label, "text": value}}
        for label, value in choices
    ]}
    return msg


async def _pp_wait_start(user: dict[str, Any], line_user_id: str) -> list[dict[str, Any]]:
    uid = int(user["id"])
    for getter, clearer in (
        ("get_pending_stock", "clear_pending_stock"),
        ("get_pending_transfer", "clear_pending_transfer"),
        ("get_pending_edit", "clear_pending_edit"),
    ):
        try:
            if await getattr(db, getter)(line_user_id, uid):
                await getattr(db, clearer)(uid, line_user_id)
        except Exception:
            log.exception("promptpay: clearing %s failed", getter)
    if await _qw_load(uid, line_user_id):
        await _qw_clear(uid, line_user_id)
    if await _dw_load(uid, line_user_id):
        await _dw_clear(uid, line_user_id)
    await _pp_wait_save(uid, line_user_id)
    return [_pp_amount_prompt()]


async def _pp_wait_reply(text: str, user: dict[str, Any], line_user_id: str,
                         s: Settings) -> list[dict[str, Any]]:
    uid = int(user["id"])
    raw = " ".join(text.translate(THAI_DIGITS).split())
    if raw.lower() in ("ยกเลิก", "❌ ยกเลิก", "cancel"):
        await _pp_wait_clear(uid, line_user_id)
        await _log(text, user, line_user_id, None, "promptpay_cancelled")
        return [flex.text_message("❌ ยกเลิกการสร้าง QR พร้อมเพย์แล้วครับ")]
    if not _can_use_promptpay(user):
        await _pp_wait_clear(uid, line_user_id)
        return [flex.text_message("⛔ " + PP_FORBIDDEN_MSG)]
    if raw.startswith("฿"):
        raw = raw[1:].strip()
    m = _PP_AMOUNT_RE.match(raw)
    if not m or not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?|\.\d{1,2}", m.group(1)):
        return [_pp_amount_prompt("ยอดเงินไม่ถูกต้อง กรุณาพิมพ์เป็นตัวเลข")]
    try:
        promptpay.normalize_amount(m.group(1))
    except (promptpay.PromptPayError, ArithmeticError):
        return [_pp_amount_prompt("ยอดเงินไม่ถูกต้อง กรุณาระบุยอดเงินมากกว่า 0 และไม่เกิน 99,999,999.99 บาท")]

    cfg = await _get_promptpay_cfg(s)
    await _pp_wait_clear(uid, line_user_id)
    if not cfg["configured"]:
        return [flex.promptpay_setup_card(
            cfg,
            title="⚠️ ยังไม่ได้ตั้งค่าพร้อมเพย์รับเงิน",
            note="ผู้ดูแลระบบสามารถตั้งค่าได้ทันทีด้วยคำสั่งด้านล่าง หรือที่หน้าเว็บ /admin/quote",
            web_url=_web_url(s, "/admin/quote"),
        )]
    amt = promptpay.normalize_amount(m.group(1))
    ref = (m.group(2) or "").strip()[:80]
    await _log(text, user, line_user_id, None, "promptpay_qr_generated")
    return [_promptpay_card_for_amount(s, user, cfg, amt, ref_label=ref)]


async def promptpay_qr_line_messages(
    cmd: Command,
    text: str,
    user: dict[str, Any],
    line_user_id: str | None,
    s: Settings,
) -> list[dict[str, Any]]:
    if not _can_use_promptpay(user):
        await _log(text, user, line_user_id, None, "promptpay_qr_forbidden")
        return [flex.text_message("⛔ " + PP_FORBIDDEN_MSG)]

    cfg = await _get_promptpay_cfg(s)
    if not cfg["configured"]:
        await _log(text, user, line_user_id, None, "promptpay_not_configured")
        return [flex.promptpay_setup_card(
            cfg,
            title="⚠️ ยังไม่ได้ตั้งค่าพร้อมเพย์รับเงิน",
            note="ผู้ดูแลระบบสามารถตั้งค่าได้ทันทีด้วยคำสั่งด้านล่าง หรือที่หน้าเว็บ /admin/quote",
            web_url=_web_url(s, "/admin/quote"),
        )]

    raw = (cmd.query or "").strip()
    if not raw:
        if line_user_id:
            return await _pp_wait_start(user, line_user_id)
        return [_pp_amount_prompt()]

    # Extract leading numeric amount (optional trailing บาท/฿/THB) and optional note
    m_amt = re.match(r"^(\d[\d,]*(?:\.\d{1,2})?|\.\d{1,2})\s*(?:บาท|฿|thb)?(?:\s+(.*))?$", raw, re.IGNORECASE)
    if not m_amt:
        return [flex.text_message("⚠️ กรุณาระบุยอดเงินเป็นตัวเลข เช่น: พร้อมเพย์ 1500 หรือ พร้อมเพย์ 1,500.50 มัดจำ")]

    try:
        amt_dec = promptpay.normalize_amount(m_amt.group(1))
    except promptpay.PromptPayError as exc:
        return [flex.text_message("⚠️ " + str(exc))]

    ref_label = (m_amt.group(2) or "").strip()[:80]
    await _log(text, user, line_user_id, None, "promptpay_qr_generated")
    return [_promptpay_card_for_amount(s, user, cfg, amt_dec, ref_label=ref_label)]


async def handle_promptpay_postback(
    pact: str,
    params: dict[str, list[str]],
    user: dict[str, Any],
    line_user_id: str | None,
    s: Settings,
) -> list[dict[str, Any]]:
    if not _can_use_promptpay(user):
        return [flex.text_message("⛔ " + PP_FORBIDDEN_MSG)]

    verified = _verify_promptpay_postback(s.action_signing_secret, pact, params, int(user["id"]))
    if verified is None:
        return [flex.text_message("⚠️ ปุ่มหมดอายุหรือไม่ถูกต้อง กรุณาสั่งสร้าง QR ใหม่อีกครั้ง")]
    tgt, ext = verified

    cfg = await _get_promptpay_cfg(s)
    if not cfg["configured"]:
        return [flex.promptpay_setup_card(
            cfg,
            title="⚠️ ยังไม่ได้ตั้งค่าพร้อมเพย์รับเงิน",
            note="กรุณาให้ผู้ดูแลระบบตั้งค่าพร้อมเพย์ก่อนใช้งาน",
            web_url=_web_url(s, "/admin/quote"),
        )]

    if pact == "ppimg":
        try:
            amt_dec = promptpay.normalize_amount(tgt)
        except promptpay.PromptPayError:
            return [flex.text_message("⚠️ ยอดเงินไม่ถูกต้อง")]
        base = _web_base(s) or ""
        if not base.lower().startswith("https://"):
            return [flex.text_message("⚠️ " + _pp_image_error(s))]
        url = promptpay.build_signed_qr_url(base, s.action_signing_secret, amt_dec, ext)
        await _log(f"[postback] ppimg {amt_dec:.2f}", user, line_user_id, None, "promptpay_qr_image_sent")
        return [{"type": "image", "originalContentUrl": url, "previewImageUrl": url}]

    if pact == "ppq":
        try:
            q = await quotes.get_quote(tgt)
        except quotes.QuoteError:
            return [flex.text_message("⚠️ ไม่พบใบเสนอราคานี้")]
        v = quotes.view(q)
        grand = float((v.get("totals") or {}).get("grand_total") or 0)
        if grand <= 0:
            return [flex.text_message("⚠️ ยอดรวมใบเสนอราคาเป็น 0 บาท ไม่สามารถสร้าง QR พร้อมเพย์ได้")]
        ref = str(v.get("quote_no") or tgt)
        await _log(f"[postback] ppq {ref}", user, line_user_id, None, "promptpay_qr_quote")
        return [_promptpay_card_for_amount(
            s, user, cfg, grand,
            ref_label=f"ใบเสนอราคา {ref}",
            web_path="/admin/quote",
            web_label="📄 เปิดหน้าใบเสนอราคา",
        )]

    if pact == "ppi":
        snap = await db.ar_snapshot()
        inv = next((i for i in (snap.get("invoices") or []) if str(i.get("invoice_id")) == tgt), None)
        if not inv:
            return [flex.text_message("⚠️ ไม่พบใบแจ้งหนี้นี้")]
        if inv.get("status") not in ("unpaid", "partial"):
            return [flex.text_message(f"⚠️ บิล {inv.get('invoice_no') or tgt} ชำระครบหรือยกเลิกแล้ว ไม่ต้องสร้าง QR รับชำระ")]
        rem = float(inv.get("remaining") or 0)
        if rem <= 0:
            return [flex.text_message("⚠️ ไม่มียอดค้างชำระสำหรับบิลนี้")]
        ref = str(inv.get("invoice_no") or tgt)
        cust = str(inv.get("company_name") or "").strip()
        ref_label = f"บิล {ref}" + (f" · {cust}" if cust else "")
        await _log(f"[postback] ppi {ref}", user, line_user_id, None, "promptpay_qr_invoice")
        return [_promptpay_card_for_amount(
            s, user, cfg, rem,
            ref_label=ref_label[:80],
            web_path="/admin/ar",
            web_label="📄 เปิดหน้าลูกหนี้",
        )]

    return [flex.text_message("⚠️ คำสั่งปุ่มไม่ถูกต้อง")]


def _register_uo34(app: FastAPI) -> None:
    img_headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }

    @app.get("/api/admin/promptpay/settings")
    async def promptpay_settings_get(request: Request) -> JSONResponse:
        user = await _logistics_session_user(request)
        if not (quote_caps(user)["canView"] or ar_caps(user)["canView"]):
            raise _admin_error(403, PP_FORBIDDEN_MSG)
        s = get_settings()
        cfg = await _get_promptpay_cfg(s)
        out = dict(cfg)
        out["can_edit"] = _is_active_admin(user)
        return JSONResponse({"ok": True, "settings": out}, headers={"Cache-Control": "no-store"})

    @app.put("/api/admin/promptpay/settings")
    async def promptpay_settings_put(request: Request) -> JSONResponse:
        user = await _logistics_session_user(request)
        _check_admin_csrf(request)
        if not _is_active_admin(user):
            raise _admin_error(403, PP_ADMIN_ONLY_MSG)
        body = await _quote_body(request)
        fields: dict[str, Any] = {}
        if "promptpay_id" in body:
            fields["promptpay_id"] = body.get("promptpay_id")
        if "promptpay_name" in body:
            fields["promptpay_name"] = body.get("promptpay_name")
        if "promptpay_enabled" in body:
            fields["promptpay_enabled"] = bool(body.get("promptpay_enabled"))
        try:
            await quotes.save_profile(fields, user)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        s = get_settings()
        cfg = await _get_promptpay_cfg(s)
        out = dict(cfg)
        out["can_edit"] = True
        return JSONResponse({"ok": True, "settings": out}, headers={"Cache-Control": "no-store"})

    @app.get("/api/admin/ar/invoices/{invoice_id}/promptpay-qr")
    async def ar_invoice_promptpay_qr(
        invoice_id: str,
        request: Request,
        format: str = "json",
    ) -> Response:
        await _ar_view_user(request)
        snap = await db.ar_snapshot()
        inv = next((i for i in (snap.get("invoices") or []) if str(i.get("invoice_id")) == invoice_id), None)
        if not inv:
            raise _admin_error(404, "ไม่พบใบแจ้งหนี้นี้")
        if inv.get("status") not in ("unpaid", "partial"):
            raise _admin_error(409, "ใบแจ้งหนี้นี้ชำระครบหรือยกเลิกแล้ว ไม่สามารถสร้าง QR รับชำระได้")
        rem = float(inv.get("remaining") or 0)
        if rem <= 0:
            raise _admin_error(409, "ไม่มียอดค้างชำระสำหรับใบแจ้งหนี้นี้")
        s = get_settings()
        cfg = await _get_promptpay_cfg(s)
        if not cfg["configured"]:
            raise _admin_error(400, "ยังไม่ได้ตั้งค่าพร้อมเพย์รับเงิน กรุณาตั้งค่าก่อนสร้าง QR")
        payload = promptpay.build_promptpay_payload(cfg["promptpay_id"], rem)
        fmt = (format or "json").lower()
        if fmt == "png":
            return Response(content=promptpay.render_qr_png(payload), media_type="image/png", headers=img_headers)
        if fmt == "svg":
            return Response(content=promptpay.render_qr_svg(payload), media_type="image/svg+xml", headers=img_headers)
        return JSONResponse(
            {
                "ok": True,
                "invoice_id": inv["invoice_id"],
                "invoice_no": inv.get("invoice_no"),
                "company_name": inv.get("company_name"),
                "amount": round(rem, 2),
                "amount_text": f"{rem:,.2f}",
                "promptpay_id_display": cfg["promptpay_id_display"],
                "promptpay_name": cfg["promptpay_name"],
                "target_type_label": cfg["target_type_label"],
                "payload": payload,
                "svg": promptpay.render_qr_svg(payload),
                "png_url": f"/api/admin/ar/invoices/{inv['invoice_id']}/promptpay-qr?format=png",
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/admin/quote/{quote_id}/promptpay-qr")
    async def admin_quote_promptpay_qr(
        quote_id: str,
        request: Request,
        format: str = "json",
    ) -> Response:
        await _quote_user(request)
        try:
            q = await quotes.get_quote(quote_id)
        except quotes.QuoteError as exc:
            raise _admin_error(exc.status, exc.message) from exc
        v = quotes.view(q)
        grand = float((v.get("totals") or {}).get("grand_total") or 0)
        if grand <= 0:
            raise _admin_error(400, "ยอดรวมใบเสนอราคาต้องมากกว่า 0 บาท")
        s = get_settings()
        cfg = await _get_promptpay_cfg(s)
        if not cfg["configured"]:
            raise _admin_error(400, "ยังไม่ได้ตั้งค่าพร้อมเพย์รับเงิน กรุณาตั้งค่าก่อนสร้าง QR")
        payload = promptpay.build_promptpay_payload(cfg["promptpay_id"], grand)
        fmt = (format or "json").lower()
        if fmt == "png":
            return Response(content=promptpay.render_qr_png(payload), media_type="image/png", headers=img_headers)
        if fmt == "svg":
            return Response(content=promptpay.render_qr_svg(payload), media_type="image/svg+xml", headers=img_headers)
        return JSONResponse(
            {
                "ok": True,
                "quote_id": v["quote_id"],
                "quote_no": v.get("quote_no"),
                "amount": round(grand, 2),
                "amount_text": f"{grand:,.2f}",
                "promptpay_id_display": cfg["promptpay_id_display"],
                "promptpay_name": cfg["promptpay_name"],
                "target_type_label": cfg["target_type_label"],
                "payload": payload,
                "svg": promptpay.render_qr_svg(payload),
                "png_url": f"/api/admin/quote/{v['quote_id']}/promptpay-qr?format=png",
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/public/quote/{token}/promptpay-qr.png")
    async def public_quote_promptpay_qr_png(token: str) -> Response:
        state = await quotes.find_by_token(token)
        if not state:
            return Response(status_code=404, headers=img_headers)
        v = quotes.view(state)
        grand = float((v.get("totals") or {}).get("grand_total") or 0)
        if grand <= 0:
            return Response(status_code=404, headers=img_headers)
        s = get_settings()
        cfg = await _get_promptpay_cfg(s)
        if not cfg["configured"]:
            return Response(status_code=404, headers=img_headers)
        payload = promptpay.build_promptpay_payload(cfg["promptpay_id"], grand)
        return Response(content=promptpay.render_qr_png(payload), media_type="image/png", headers=img_headers)

    @app.get("/api/public/promptpay-qr.png")
    async def public_signed_promptpay_qr_png(
        amt: str = "",
        ref: str = "",
        exp: int = 0,
        sig: str = "",
    ) -> Response:
        s = get_settings()
        if not promptpay.verify_promptpay_qr_params(s.action_signing_secret, amt, ref, exp, sig):
            return JSONResponse({"ok": False, "detail": "ลิงก์ QR ไม่ถูกต้องหรือหมดอายุ"}, status_code=403, headers=img_headers)
        cfg = await _get_promptpay_cfg(s)
        if not cfg["configured"]:
            return JSONResponse({"ok": False, "detail": "ยังไม่ได้ตั้งค่าพร้อมเพย์"}, status_code=404, headers=img_headers)
        try:
            payload = promptpay.build_promptpay_payload(cfg["promptpay_id"], amt)
        except promptpay.PromptPayError:
            return JSONResponse({"ok": False, "detail": "ยอดเงินไม่ถูกต้อง"}, status_code=400, headers=img_headers)
        modules = len(promptpay.encode_qr_matrix(payload)) + 8
        scale = max(2, min(20, 1000 // modules))
        return Response(content=promptpay.render_qr_png(payload, scale=scale), media_type="image/png", headers=img_headers)



# ================================================================== UO-37: admin-editable permissions

_UO37_BUTTON_FEATURES = {
    "รายงาน": "reports.movement", "รายงานสินค้าตามหมวด": "reports.category",
    "รายงานลูกหนี้คงเหลือ": "ar.view", "ใบเสนอราคา": "quote.use", "พร้อมเพย์": "promptpay.use",
    "เมนูพิเศษ": "expenses.use", "สแกนเอกสาร": "ocr.manage", "รออนุมัติ": "admin.approvals",
}


def _uo37_button_allowed(user: dict[str, Any], text: str) -> bool:
    feat = _UO37_BUTTON_FEATURES.get(text)
    return True if feat is None else permissions.can(user, feat)


def _uo37_postback_feature(pact: str, params: dict[str, list[str]], action: str) -> str | None:
    if pact in ("sm", "sw"):
        k = (params.get("k") or [""])[0]
        return {"in": "stock.receive", "out": "stock.deduct", "adjust": "stock.adjust"}.get(k)
    if pact in TRANSFER_ACTS:
        return "stock.transfer"
    if pact == "spc":
        return "products.spec"
    if pact in RESERVE_ACTS:
        return "stock.reserve"
    if pact in LOGI_ACTS:
        return "logistics.manage" if pact in ("lgn", "lgp") else "logistics.view"
    if pact in EXPENSE_ACTS:
        return "expenses.use"
    if pact in QW_ACTS:
        return "quote.use"
    if pact in OCR_ACTS:
        return "ocr.manage"
    if pact in RMA_ACTS:
        return "rma.manage"
    if pact in ST_ACTS:
        return "stocktake.approve"
    if pact in PO_ACTS:
        return "po.receive"
    if pact in PP_ACTS:
        return "promptpay.use"
    if pact in PHOTO_DELETE_ACTS or pact in ("cp_ok", "cp_no", "pe", "ef", "ex"):
        return "products.edit"
    if pact in ("pda", "pdo", "pdr", "pdc"):
        return "products.delete"
    if pact == "rp" or action == "rp":
        return "reports.movement"
    return None

_UO37_CMD_FEATURES = {
    "search": "stock.view",
    "receive": "stock.receive", "adjust": "stock.adjust", "deduct": "stock.deduct",
    "transfer": "stock.transfer", "transfer_start": "stock.transfer",
    "reserve": "stock.reserve", "release": "stock.reserve", "reservations": "stock.reservations",
    "low_stock": "stock.low", "summary": "stock.summary",
    "report": "reports.movement", "product_category_report": "reports.category",
    "create_product": "products.edit", "bind_photo": "products.edit", "delete_photo": "products.edit",
    "edit_product": "products.edit", "delete_product": "products.delete", "spec": "products.spec",
    "logi_list": "logistics.view", "logi_status": "logistics.view",
    "logi_create": "logistics.manage", "logi_photo": "logistics.manage",
    "logi_boxes": "logistics.manage", "logi_settings": "logistics.manage",
    "logi_amount": "logistics.manage", "logi_kpi": "logistics.view",
    "kpi_summary": "kpi.own", "sales_daily_report": "sales.daily_report",
    "ocr_start": "ocr.manage", "ocr_list": "ocr.manage", "accounting_summary": "ocr.manage",
    "acct_create": "ocr.manage",
    "expense_menu": "expenses.use", "expense_start": "expenses.use", "expense_list": "expenses.use",
    "expense_summary": "expenses.use",
    "rma_list": "rma.view", "rma_create": "rma.create", "rma_photo": "rma.create",
    "rma_quarantine": "rma.view",
    "st_list": "stocktake.view", "st_open": "stocktake.count", "st_count": "stocktake.count",
    "st_submit": "stocktake.count",
    "po_list": "po.view", "po_receive": "po.receive",
    "ar_aging": "ar.view", "ar_outstanding_report": "ar.view",
    "quote_list": "quote.use", "quote_create": "quote.use",
    "promptpay_qr": "promptpay.use",
    "attendance_menu": "attendance.checkin",
    "attendance_report": "attendance.view_all",
    "trip_plan_menu": "trips.own",
    "trip_plan_day": "trips.own",
    "promotions_list": "promo.view",
    "sales_push_settings": "admin.sales_push",
    "category_list": "products.categories",
    "category_add": "products.categories",
    "category_rename": "products.categories",
    "category_delete": "products.categories",
}


def _uo37_command_feature(text: str, cmd: Any) -> str | None:
    return _UO37_CMD_FEATURES.get(getattr(cmd, "kind", ""))


def _uo37_api_feature(method: str, path: str) -> tuple[str, ...] | None:
    """Feature(s) required for an API path; any one is enough. None = not gated here."""
    m = method.upper()
    p = path.rstrip("/") or "/"
    if p.startswith("/api/admin/permissions"):
        return None  # checked admin-only inside the endpoints
    if p.startswith("/api/admin/rma"):
        if p.endswith("/action") or p.endswith("/quarantine"):
            return ("rma.manage",) if not p.endswith("/quarantine") else ("rma.view", "rma.manage")
        if m == "POST":
            return ("rma.create",)
        return ("rma.view",)
    if p.startswith("/api/admin/stocktake") or p == "/api/admin/export/stocktake":
        if p.endswith("/approve"):
            return None  # locked admin approval checked inside
        if m in ("POST", "DELETE"):
            return ("stocktake.count",)
        return ("stocktake.view",)
    if p.startswith("/api/admin/po") or p.startswith("/api/admin/suppliers") or p == "/api/admin/export/po":
        if p.endswith("/receive"):
            return ("po.receive",)
        if m in ("POST", "PUT", "DELETE"):
            return ("po.manage",)
        return ("po.view",)
    if p.startswith("/api/admin/ar") or p == "/api/admin/export/ar":
        if p.startswith("/api/admin/ar/promptpay") or p.endswith("/promptpay-qr"):
            return ("promptpay.use", "ar.view")
        if m in ("POST", "PUT", "PATCH", "DELETE"):
            return ("ar.manage",)
        return ("ar.view", "ar.manage")
    if p.startswith("/api/admin/quote") or p.startswith("/api/admin/quotes") or p == "/api/admin/export/quotes":
        if p.endswith("/promptpay-qr"):
            return ("promptpay.use", "quote.use")
        return ("quote.use",)
    if p.startswith("/api/admin/logistics") or p == "/api/admin/export/shipments":
        if p == "/api/admin/logistics/me":
            return None
        if m in ("POST", "PUT", "PATCH", "DELETE"):
            return ("logistics.manage",)
        return ("logistics.view", "logistics.manage")
    if p.startswith("/api/admin/ocr") or p in ("/api/admin/export/ocr", "/api/admin/export/accounting"):
        if p == "/api/admin/ocr/me":
            return None
        return ("ocr.manage",)
    if p.startswith("/api/my/expenses") or p == "/api/admin/expenses" and m == "GET":
        return ("expenses.use",)
    if p == "/api/admin/products/category-report":
        return ("reports.category",)
    if p.startswith("/api/admin/catalog/import"):
        return ("products.import",)
    if p.startswith("/api/admin/attendance") or p == "/api/admin/export/attendance":
        return ("attendance.view_all",)
    if p == "/api/admin/export/trips":
        return ("trips.view_all",)
    if p.startswith("/api/admin/sales-push"):
        return ("admin.sales_push",)
    if p.startswith("/api/admin/kpi"):
        return ("kpi.own", "kpi.view_all")
    if p.startswith("/api/admin/sales-report"):
        return ("sales.daily_report", "kpi.view_all")
    if p == "/admin/secretary":
        return ("ai.secretary",)
    if p == "/admin/chat-archive" or p.startswith("/api/chat-archive"):
        return ("chat.archive.view",)
    if p == "/admin/backup" or p.startswith("/api/admin/backup"):
        return ("admin.audit", "admin.users")
    if p == "/pos" or p == "/api/pos/bootstrap" or p == "/api/pos/catalog" or p == "/api/pos/daily-close":
        return ("pos.sell", "pos.void", "pos.settings")
    if p == "/admin/pos" or p.startswith("/api/pos/sales") or p == "/api/pos/export.xlsx":
        return ("pos.sell", "pos.void", "pos.settings")
    if p == "/admin/pos-settings" or p.startswith("/api/pos/settings"):
        return ("pos.settings",)
    if p.startswith("/api/secretary/esign"):
        return ("ai.secretary", "quote.use")
    if p.startswith("/api/secretary"):
        return ("ai.secretary",)
    if p == "/api/admin/alerts/low-stock":
        return ("stock.low", "products.edit", "products.delete")
    return None


def _uo37_norm(text: str) -> str:
    return " ".join(str(text or "").translate(THAI_DIGITS).split())


async def _uo37_permission_command(text: str, user: dict[str, Any], line_user_id: str | None,
                                  s: Settings) -> list[dict[str, Any]] | None:
    t = _uo37_norm(re.sub("[\u200b-\u200d\u2060\ufeff]", "", str(text or "")))
    low = t.lower()
    # Bare "สิทธิ์" / "สิทธิ" stay menu triggers (existing behaviour); "ตั้งสิทธิ์" opens permission settings.
    mine = low in ("สิทธิ์ของฉัน", "สิทธิของฉัน", "my permissions")
    admin_cmd = low in ("ตั้งสิทธิ์", "ตั้งสิทธิ", "สิทธิ์การใช้งาน") or \
        low.startswith(("ตั้งสิทธิ์ ", "ตั้งสิทธิ ", "สิทธิ์ ", "สิทธิ "))
    group_cmd = low == "ตั้งกลุ่ม" or low.startswith("ตั้งกลุ่ม ") or low in ("กลุ่มสิทธิ์", "กลุ่มสิทธิ")
    if not mine and not admin_cmd and not group_cmd:
        return None
    await permissions.ensure_loaded()
    if group_cmd:
        if not (user.get("role") == "admin" and user.get("is_active", True)):
            await _log(text, user, line_user_id, None, "perm_admin_forbidden")
            return [flex.text_message("⛔ ตั้งกลุ่มได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น")]
        await _log(text, user, line_user_id, None, "perm_group_assign")
        return await _uo38_assign_group_command(t, user, s)
    if mine:
        await _log(text, user, line_user_id, None, "perm_mine")
        return [await _uo37_user_card_async(user, own=True)]
    if not (user.get("role") == "admin" and user.get("is_active", True)):
        await _log(text, user, line_user_id, None, "perm_admin_forbidden")
        return [flex.text_message("⛔ ตั้งค่าสิทธิ์ได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น\nพิมพ์  สิทธิ์ของฉัน  เพื่อดูสิทธิ์ของบัญชีคุณ")]
    arg = ""
    for pre in ("ตั้งสิทธิ์", "ตั้งสิทธิ", "สิทธิ์การใช้งาน", "สิทธิ์", "สิทธิ"):
        if low.startswith(pre):
            arg = t[len(pre):].strip()
            break
    await _log(text, user, line_user_id, None, "perm_admin_view")
    if arg:
        target = await db.get_user_by_username(arg)
        if target is None:
            users = await db.list_users_with_warehouses()
            target = next((u for u in users if str(u.get("full_name") or "").strip() == arg), None)
        if target is None:
            return [flex.text_message(f"ไม่พบผู้ใช้ \"{arg}\" ครับ\nพิมพ์  สิทธิ์ <ชื่อผู้ใช้>  เช่น  สิทธิ์ user1")]
        return [await _uo37_user_card_async(target, own=False, s=s)]
    return [await _uo38_roles_card_async(s)]


def _uo37_uri_button(s: Settings | None, label: str, path: str) -> dict[str, Any] | None:
    url = _web_url(s, path) if s is not None else None
    if not url:
        return None
    return {"type": "button", "style": "primary", "height": "sm",
            "action": {"type": "uri", "label": label[:20], "uri": url}}


def _uo37_roles_lines() -> list[dict[str, Any]]:
    matrix = permissions.role_matrix()
    body: list[dict[str, Any]] = [
        {"type": "text", "text": "🔐 สิทธิ์การใช้งานตามกลุ่ม", "weight": "bold", "size": "lg"},
        {"type": "text", "text": "สรุปจำนวนเมนูที่แต่ละกลุ่มใช้ได้ (ไม่รวมเมนูที่ล็อกเฉพาะ admin)",
         "size": "xs", "wrap": True, "color": "#666666"},
    ]
    editable = [f for f in permissions.FEATURES if not f["locked"]]
    for role in ("sales", "warehouse", "viewer"):
        n = sum(1 for f in editable if matrix[role][f["key"]]["allowed"])
        changed = sum(1 for f in editable if matrix[role][f["key"]]["source"] == "role")
        body.append({"type": "text", "size": "sm", "wrap": True,
                     "text": f"• {permissions.role_label(role)}: ใช้ได้ {n}/{len(editable)} เมนู"
                              + (f" (ปรับเอง {changed})" if changed else " (ค่าเริ่มต้น)")})
    return body


async def _uo38_roles_card_async(s: Settings) -> dict[str, Any]:
    data = await _uo38_group_counts()
    body = _uo37_roles_lines()
    editable = [f for f in permissions.FEATURES if not f["locked"]]
    for i, role in enumerate(("sales", "warehouse", "viewer")):
        body[2 + i]["text"] += f" · {data['builtin'].get(role, 0)} คน"
    groups = permissions.groups_public()
    if groups:
        body.append({"type": "separator", "margin": "sm"})
        body.append({"type": "text", "text": "👥 กลุ่มที่สร้างเอง", "weight": "bold", "size": "sm", "margin": "sm"})
        members = permissions.members_by_group()
        for g in groups[:MAX_LINE_GROUPS]:
            gm = g["matrix"]
            n = sum(1 for f in editable if gm[f["key"]]["allowed"])
            body.append({"type": "text", "size": "sm", "wrap": True,
                         "text": f"• {g['name']} (ต้นแบบ {permissions.role_label(g['base'])}): "
                                 f"ใช้ได้ {n}/{len(editable)} เมนู · {len(members.get(g['id'], []))} คน"})
        if len(groups) > MAX_LINE_GROUPS:
            body.append({"type": "text", "size": "xs", "text": f"… และอีก {len(groups) - MAX_LINE_GROUPS} กลุ่ม (ดูบนเว็บ)"})
    else:
        body.append({"type": "text", "size": "xs", "wrap": True, "color": "#666666", "margin": "sm",
                     "text": "ยังไม่มีกลุ่มที่สร้างเอง · เพิ่มกลุ่มได้บนเว็บ ปุ่ม ➕ เพิ่มกลุ่ม/ตำแหน่ง"})
    body.append({"type": "text", "size": "xs", "wrap": True, "color": "#666666", "margin": "sm",
                 "text": "ดูรายคน: พิมพ์  สิทธิ์ <ชื่อผู้ใช้>\n"
                         "กำหนดกลุ่มให้ผู้ใช้: พิมพ์  ตั้งกลุ่ม <ชื่อผู้ใช้> <ชื่อกลุ่ม>\n"
                         "คืนเป็นตามตำแหน่ง: พิมพ์  ตั้งกลุ่ม <ชื่อผู้ใช้> ตามตำแหน่ง\n"
                         "เพิ่ม/แก้/ลบกลุ่ม: เปิดหน้าเว็บ /admin/users → แท็บ 🔐 สิทธิ์การใช้งาน: ตามกลุ่ม"})
    bubble: dict[str, Any] = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "spacing": "sm",
                                                          "contents": body}}
    btn = _uo37_uri_button(s, "🔐 เปิดหน้าตั้งค่าสิทธิ์", "/admin/users?tab=permissions")
    if btn:
        bubble["footer"] = {"type": "box", "layout": "vertical", "contents": [btn]}
    return flex._flex("สิทธิ์การใช้งาน", bubble) if hasattr(flex, "_flex") else {
        "type": "flex", "altText": "สิทธิ์การใช้งาน", "contents": bubble}


MAX_LINE_GROUPS = 20


async def _uo38_group_counts() -> dict[str, Any]:
    users = await db.list_users_with_warehouses()
    builtin: dict[str, int] = {}
    for u in users:
        role = u["role"]
        if role != "admin" and permissions.user_group_id(int(u["id"])):
            continue
        builtin[role] = builtin.get(role, 0) + 1
    return {"builtin": builtin}


async def _uo38_assign_group_command(t: str, actor: dict[str, Any], s: Settings) -> list[dict[str, Any]]:
    usage = ("วิธีใช้:  ตั้งกลุ่ม <ชื่อผู้ใช้> <ชื่อกลุ่ม>\n"
             "เช่น  ตั้งกลุ่ม sale1 หัวหน้าฝ่ายขาย\n"
             "คืนเป็นตามตำแหน่ง:  ตั้งกลุ่ม sale1 ตามตำแหน่ง\n"
             "ดูรายชื่อกลุ่ม: พิมพ์  ตั้งสิทธิ์")
    t = re.sub("[\u200b-\u200d\u2060\ufeff]", "", t).strip()
    rest = t[len("ตั้งกลุ่ม"):].strip() if t.lower().startswith("ตั้งกลุ่ม") else ""
    if not rest:
        return [await _uo38_roles_card_async(s), flex.text_message(usage)]
    parts = rest.split(" ", 1)
    if len(parts) < 2 or not parts[1].strip():
        # Allow the bare username to show group choices.
        only = await db.get_user_by_username(rest)
        if only is not None and only["role"] != "admin":
            return [_uo40_group_choices(only, s)]
        return [flex.text_message("กรุณาระบุชื่อกลุ่มด้วยครับ\n" + usage)]
    uname, gname = parts[0].strip(), parts[1].strip()
    await permissions.ensure_loaded(force=True)
    target = await db.get_user_by_username(uname)
    if target is None:
        users = await db.list_users_with_warehouses()
        # Full names may contain spaces; prefer the longest matching full name.
        matches = []
        for u in users:
            full = " ".join(str(u.get("full_name") or "").split())
            if full and rest.startswith(full + " "):
                matches.append((len(full), u, rest[len(full):].strip()))
        if matches:
            _, target, gname = max(matches, key=lambda m: m[0])
    if target is None:
        return [flex.text_message(f'ไม่พบผู้ใช้ "{uname}" ครับ\n' + usage)]
    if target["role"] == "admin":
        return [flex.text_message("ผู้ดูแลระบบ (admin) มีสิทธิ์เต็มเสมอ ไม่ต้องกำหนดกลุ่มครับ")]
    gname = gname.strip()
    for left, right in (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"), ("«", "»")):
        if len(gname) >= 2 and gname.startswith(left) and gname.endswith(right):
            gname = gname[len(left):-len(right)].strip()
            break
    gid: str | None = permissions.find_group_by_name(gname)
    new_role: str | None = None
    if gid is None and gname not in ("ตามตำแหน่ง", "ตามกลุ่มเดิม", "ค่าเริ่มต้น", "-", "ไม่มี"):
        b = permissions.builtin_by_name(gname)
        if b == "admin":
            return [flex.text_message("กำหนดให้เป็นผู้ดูแลระบบด้วยคำสั่งนี้ไม่ได้ครับ เปลี่ยนตำแหน่งได้ที่หน้าจัดการผู้ใช้")]
        if b is not None:
            new_role = b
        elif re.fullmatch(r"g[0-9]+", gname) and permissions.resolve_group_ref(gname):
            gid = permissions.resolve_group_ref(gname)
        else:
            names = [g["name"] for g in permissions.groups_public()]
            return [flex.text_message(f'ไม่พบกลุ่ม "{gname}" ครับ\n'
                                      + ("กลุ่มที่มี: " + ", ".join(names) if names else
                                         "ยังไม่มีกลุ่มที่สร้างเอง เพิ่มได้บนเว็บ /admin/users → แท็บ 🔐 สิทธิ์การใช้งาน: ตามกลุ่ม")
                                      + "\n" + usage)]
    try:
        await permissions.set_user_group_with_base(int(target["id"]), gid, int(actor["id"]), new_role)
    except ValueError as exc:
        return [flex.text_message("⛔ " + str(exc))]
    target = await db.get_admin_user(int(target["id"])) or target
    label = permissions.user_group_display(target)
    head = f"✅ ตั้งกลุ่มของ {target['username']} เป็น \"{label}\" แล้ว"
    card = await _uo37_user_card_async(target, own=False, s=s)
    return [flex.text_message(head), card]


def _uo40_group_choices(target: dict[str, Any], s: Settings) -> dict[str, Any]:
    """LINE buttons for choosing any built-in or custom group for a non-admin user."""
    choices: list[dict[str, Any]] = []
    options = [(permissions.role_label(r), f"{permissions.role_label(r)}") for r in permissions.EDITABLE_ROLES]
    options += [(g["name"], g["name"]) for g in permissions.groups_public()]
    for title, command_name in options:
        cmd = f"ตั้งกลุ่ม {target['username']} {command_name}"
        choices.append({
            "type": "button", "style": "secondary", "height": "sm",
            "action": {"type": "message", "label": title[:20], "text": cmd},
        })
    bubbles = []
    # Keep each bubble readable; LINE carousels allow up to 12 bubbles.
    for i in range(0, len(choices), 12):
        bubbles.append({"type": "bubble", "size": "kilo", "body": {
            "type": "box", "layout": "vertical", "spacing": "sm", "contents": [
                {"type": "text", "text": f"เลือกกลุ่ม / ตำแหน่งให้ {target['username']}", "weight": "bold",
                 "size": "sm", "wrap": True},
                {"type": "text", "text": "กลุ่มปัจจุบัน: " + permissions.user_group_display(target),
                 "size": "xs", "wrap": True, "color": "#666666"},
                *choices[i:i + 12],
            ]}})
    contents = bubbles[0] if len(bubbles) == 1 else {"type": "carousel", "contents": bubbles}
    msg = flex._flex("เลือกกลุ่มให้ผู้ใช้", contents) if hasattr(flex, "_flex") else {
        "type": "flex", "altText": "เลือกกลุ่มให้ผู้ใช้", "contents": contents}
    items = []
    for title, command_name in options[:13]:
        items.append({"type": "action", "action": {
            "type": "message", "label": title[:20],
            "text": f"ตั้งกลุ่ม {target['username']} {command_name}"}})
    msg["quickReply"] = {"items": items}
    return msg


def _uo37_roles_card(s: Settings) -> dict[str, Any]:
    body = _uo37_roles_lines()
    body.append({"type": "text", "size": "xs", "wrap": True, "color": "#666666",
                 "text": "ดูรายคน: พิมพ์  สิทธิ์ <ชื่อผู้ใช้>\nแก้ไข: เปิดหน้าเว็บ /admin/users → แท็บ 🔐 สิทธิ์การใช้งาน"})
    bubble: dict[str, Any] = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "spacing": "sm",
                                                          "contents": body}}
    btn = _uo37_uri_button(s, "🔐 เปิดหน้าตั้งค่าสิทธิ์", "/admin/users?tab=permissions")
    if btn:
        bubble["footer"] = {"type": "box", "layout": "vertical", "contents": [btn]}
    return flex._flex("สิทธิ์การใช้งาน", bubble) if hasattr(flex, "_flex") else {
        "type": "flex", "altText": "สิทธิ์การใช้งาน", "contents": bubble}


async def _uo37_user_card_async(user: dict[str, Any], own: bool, s: Settings | None = None) -> dict[str, Any]:
    wh_summary = ""
    role = user.get("role")
    if role == "admin":
        wh_summary = "ทุกคลัง (ผู้ดูแลระบบ)"
    else:
        eff = permissions.effective_warehouses(user)
        if eff is not None:
            vis = sorted(c for c, acts in eff.items() if acts.get("view"))
            if vis:
                parts = []
                for c in vis:
                    acts = eff.get(c) or {}
                    tags = [permissions.WH_ACTION_LABELS[a] for a in permissions.WH_ACTIONS if a != "view" and acts.get(a)]
                    parts.append(f"{c} ({'/'.join(tags)})" if tags else f"{c} (ดูอย่างเดียว)")
                wh_summary = ", ".join(parts)
            else:
                wh_summary = "ยังไม่ได้กำหนดคลังที่มองเห็น"
        elif role == "sales":
            whs = await db.list_user_assigned_warehouses(int(user["id"]))
            wh_summary = ", ".join(w["code"] for w in whs) if whs else "ยังไม่ได้กำหนดคลัง"
        else:
            wh_summary = "ทุกคลัง"
    return _uo37_user_card(user, own=own, s=s, wh_summary=wh_summary)


def _uo37_user_card(user: dict[str, Any], own: bool, s: Settings | None = None,
                    wh_summary: str | None = None) -> dict[str, Any]:
    role = user.get("role")
    src_th = {"admin": "admin", "user": "เฉพาะคน", "legacy": "เฉพาะคน", "role": "กลุ่ม", "default": "ค่าเริ่มต้น",
              "locked": "ล็อก", "inactive": "ปิดใช้งาน", "group": "กลุ่ม"}
    title = "🔐 สิทธิ์ของฉัน" if own else f"🔐 สิทธิ์ของ {user.get('username')}"
    has_custom_grp = role != "admin" and permissions.user_group_id(user.get("id"))
    sub_text = (f"{user.get('full_name') or ''} · กลุ่ม {permissions.user_group_label(user)}"
                if has_custom_grp else f"{user.get('full_name') or ''} · ตำแหน่ง {permissions.user_group_label(user)}")
    if not user.get("is_active", True):
        sub_text += " · ปิดใช้งาน"
    body: list[dict[str, Any]] = [
        {"type": "text", "text": title, "weight": "bold", "size": "lg"},
        {"type": "text", "size": "xs", "color": "#666666", "wrap": True, "text": sub_text},
        {"type": "separator", "margin": "sm"},
    ]
    if wh_summary:
        body.append({"type": "text", "text": "🏭 คลังที่มีสิทธิ์ดู", "weight": "bold", "size": "sm", "margin": "sm"})
        body.append({"type": "text", "text": wh_summary, "size": "xs", "wrap": True, "color": "#333333"})
    allowed, denied = [], []
    for f in permissions.FEATURES:
        if f["locked"] and role != "admin":
            continue
        e = permissions.explain(user, f["key"])
        (allowed if e["allowed"] else denied).append(f"{f['label']} ({src_th.get(e['source'], e['source'])})")
    body.append({"type": "text", "text": "✅ ใช้ได้", "weight": "bold", "size": "sm", "margin": "sm"})
    body += [{"type": "text", "text": "• " + x, "size": "xs", "wrap": True} for x in allowed] or [
        {"type": "text", "text": "- ไม่มี -", "size": "xs"}]
    if denied:
        body.append({"type": "text", "text": "⛔ ใช้ไม่ได้", "weight": "bold", "size": "sm", "margin": "sm"})
        body += [{"type": "text", "text": "• " + x, "size": "xs", "wrap": True} for x in denied]
    bubble: dict[str, Any] = {"type": "bubble", "size": "mega",
                              "body": {"type": "box", "layout": "vertical", "spacing": "xs", "contents": body}}
    if not own:
        footer = []
        if role != "admin":
            footer.append({"type": "button", "style": "secondary", "height": "sm",
                           "action": {"type": "message", "label": "👥 เปลี่ยนกลุ่ม/ตำแหน่ง",
                                      "text": f"ตั้งกลุ่ม {user.get('username')}"}})
        btn = _uo37_uri_button(s, "🔐 แก้ไขสิทธิ์บนเว็บ", "/admin/users?tab=permissions")
        if btn:
            footer.append(btn)
        if footer:
            bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return flex._flex(title, bubble) if hasattr(flex, "_flex") else {"type": "flex", "altText": title, "contents": bubble}




# ================================================================== UO-42/43/44/Promotions LINE handlers
async def trip_plan_line_messages(
    cmd: Command, text: str, user: dict[str, Any], line_user_id: str | None, s: Settings
) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "trips.own"):
        await _log(text, user, line_user_id, None, "perm_denied")
        return [flex.text_message("⛔ " + permissions.DENIED_MSG)]
    now = sales_suite.now_bkk()
    if cmd.kind == "trip_plan_day" and cmd.query == "tomorrow":
        target_date = (now.date() + sales_suite.timedelta(days=1)).isoformat()
        title = "แผนเดินทางพรุ่งนี้"
    else:
        target_date = now.date().isoformat()
        title = "แผนเดินทางวันนี้"
    data = await sales_suite.list_trip_plans(
        date_from=target_date, date_to=target_date, user_id=int(user["id"]), include_cancelled=False, enrich_attendance=True
    )
    base = _web_base(s) or ""
    trips_url = f"{base.rstrip('/')}/liff/trips" if base else None
    checkin_url = f"{base.rstrip('/')}/liff/attendance?type=visit" if base else None
    await _log(text, user, line_user_id, None, "trip_plan_line")
    return [flex.trip_plan_day_card(
        title, sales_suite.format_thai_date(target_date), data["plans"],
        trips_url=trips_url, checkin_url=checkin_url,
    )]


async def promotions_line_messages(
    cmd: Command, text: str, user: dict[str, Any], line_user_id: str | None, s: Settings
) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "promo.view"):
        await _log(text, user, line_user_id, None, "perm_denied")
        return [flex.text_message("⛔ " + permissions.DENIED_MSG)]
    allowed_wh_ids, _ = await _sales_warehouse_scope(user)
    promos = await sales_suite.list_promotions(
        active_only=True, allowed_warehouse_ids=allowed_wh_ids, can_view_cost=False
    )
    base = _web_base(s) or ""
    promos_url = f"{base.rstrip('/')}/liff/promotions" if base else None
    await _log(text, user, line_user_id, None, "promotions_line")
    return [flex.promotions_carousel_card(promos, promos_url=promos_url)]


async def sales_push_settings_line_messages(
    cmd: Command, text: str, user: dict[str, Any], line_user_id: str | None, s: Settings
) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "admin.sales_push"):
        await _log(text, user, line_user_id, None, "perm_denied")
        return [flex.text_message("⛔ " + permissions.DENIED_MSG)]
    cfg = await sales_suite.get_push_settings()
    usage = await sales_suite.get_monthly_push_usage()
    base = _web_base(s) or ""
    web_url = f"{base.rstrip('/')}/admin/sales-push" if base else None
    await _log(text, user, line_user_id, None, "sales_push_settings_line")
    return [flex.sales_push_settings_card(cfg, usage, web_url=web_url)]


async def category_add_messages(user: dict[str, Any], name: str) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "products.categories"):
        return [flex.text_message("⛔ บัญชีนี้ไม่มีสิทธิ์จัดการหมวดหมู่สินค้าครับ")]
    clean = " ".join((name or "").split())[:150]
    if not clean:
        return [flex.text_message("กรุณาระบุชื่อหมวดหมู่ เช่น: เพิ่มหมวด กระเบื้องยาง")]
    try:
        cat = await db.create_category(clean, actor=user, reject_duplicate=True)
    except ValueError as exc:
        return [flex.text_message(f"⚠️ {exc}")]
    return [flex.text_message(f'✅ เพิ่มหมวดหมู่ "{cat["name"]}" เรียบร้อยแล้วครับ')]


async def branch_permission_messages(user: dict[str, Any], cmd: Any) -> list[dict[str, Any]]:
    if not user or user.get("role") != "admin" or not user.get("is_active", True):
        return [flex.text_message("⛔ เฉพาะผู้ดูแลระบบเท่านั้นที่ดูหรือตั้งค่าสิทธิ์สาขาของผู้ใช้ได้")]
    parts = (cmd.query or "").split()
    if cmd.kind == "branch_permission_view":
        if len(parts) != 1:
            return [flex.text_message("ใช้คำสั่ง: สิทธิ์สาขา <ชื่อผู้ใช้>")]
    else:
        if len(parts) < 3:
            return [flex.text_message("ใช้คำสั่ง: ตั้งสาขา <ชื่อผู้ใช้> <สาขา> ดู|แก้ไข|ลบ|ไม่มี")]
    username = parts[0]
    await permissions.ensure_loaded(force=True)
    await branches.ensure_loaded(force=True)
    target = await db.get_user_by_username(username.lstrip("@"))
    if not target:
        return [flex.text_message(f'ไม่พบผู้ใช้ "{username}"')]

    prefix = ""
    if cmd.kind == "branch_permission_set":
        if target.get("role") == "admin":
            return [flex.text_message("ผู้ดูแลระบบมีสิทธิ์ทุกสาขาเสมอ ไม่ต้องกำหนดสิทธิ์")]
        level = parts[-1]
        levels = {
            "ดู": {"view": True, "edit": False, "delete": False},
            "แก้ไข": {"view": True, "edit": True, "delete": False},
            "แก้ไข/เพิ่ม": {"view": True, "edit": True, "delete": False},
            "ลบ": {"view": True, "edit": True, "delete": True},
            "ไม่มี": {"view": False, "edit": False, "delete": False},
        }
        if level not in levels:
            return [flex.text_message("ระดับสิทธิ์ต้องเป็น ดู, แก้ไข, ลบ หรือ ไม่มี")]
        bq = " ".join(parts[1:-1])
        br = branches.find_branch_by_query(bq)
        if not br:
            return [flex.text_message(f'ไม่พบสาขา "{bq}"')]
        saved = branches.user_branch_override(int(target["id"]))
        mp = dict(saved["branches"]) if saved["mode"] == "custom" else {}
        mp.update({c: dict(v) for c, v in branches.effective_branch_matrix(dict(target)).items()})
        mp[br["code"]] = levels[level]
        await branches.save_user_branch_override(int(target["id"]), "custom", mp, int(user["id"]))
        prefix = "✅ บันทึกสิทธิ์สาขาแล้ว\n"

    ov = branches.user_branch_override(int(target["id"]))
    if target.get("role") == "admin":
        source = "ผู้ดูแลระบบ (สิทธิ์เต็มทุกสาขา)"
    elif ov["mode"] == "custom":
        source = "กำหนดเอง"
    else:
        source = "ตามกลุ่ม " + permissions.user_group_label(dict(target))
    mat = branches.effective_branch_matrix(dict(target))
    lines = [f'{prefix}🏢 สิทธิ์สาขาของ {target["username"]} ({target.get("full_name") or target["username"]})', f"ที่มา: {source}"]
    all_br = branches.list_branches()
    for b in all_br[:40]:
        a = mat.get(b["code"]) or {}
        acts = [label for key, label in (("view", "ดู"), ("edit", "แก้ไข/เพิ่ม"), ("delete", "ลบ")) if a.get(key)]
        lines.append(f'• {b["name"]} ({b["code"]}): ' + (", ".join(acts) if acts else "ไม่มีสิทธิ์"))
    if len(all_br) > 40:
        lines.append(f"… และอีก {len(all_br) - 40} สาขา ดูทั้งหมดได้ที่หน้า ผู้ใช้และสิทธิ์")
    return [flex.text_message("\n".join(lines)[:4900])]


async def ai_toggle_messages(user: dict[str, Any], turn_on: bool) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "ai.assistant"):
        return [flex.text_message("⛔ " + permissions.DENIED_MSG)]
    await ai_agent.set_user_ai_enabled(int(user["id"]), turn_on)
    if turn_on:
        return [flex.text_message("✅ เปิดผู้ช่วย AI สำหรับบัญชีคุณแล้ว พิมพ์คำถามภาษาไทยได้เลย หรือพิมพ์ 'ถาม <คำถาม>'")]
    return [flex.text_message("🔕 ปิดผู้ช่วย AI สำหรับบัญชีคุณแล้ว (คำสั่งปกติยังใช้ได้เหมือนเดิม พิมพ์ 'AI เปิด' เพื่อเปิดใหม่)")]


async def ai_line_messages(question: str, user: dict[str, Any], line_user_id: str | None, s: Settings) -> list[dict[str, Any]]:
    line_client = getattr(getattr(app, "state", None), "line", None)
    if line_user_id and line_client is not None and hasattr(line_client, "start_loading_animation"):
        try:
            await line_client.start_loading_animation(line_user_id, 20)
        except Exception:
            pass
    res = await ai_agent.ask(question, user=user, settings=s, source="line")
    if not res.ok:
        return [flex.text_message(res.answer)]
    return [flex.ai_answer_card(res.answer, tools_used=res.tools_used, suggestions=res.suggestions)]


async def branch_switch_messages(user: dict[str, Any], query: str) -> list[dict[str, Any]]:
    await branches.ensure_loaded()
    vis = branches.user_visible_branches(user)
    if not vis:
        return [flex.text_message("⛔ บัญชีนี้ยังไม่ได้กำหนดสิทธิ์เข้าถึงสาขาใดเลย กรุณาติดต่อผู้ดูแลระบบครับ")]
    q = (query or "").strip()
    if q:
        target = branches.find_branch_by_query(q)
        if not target:
            names = ", ".join(f"{b['name']} ({b['code']})" for b in vis)
            return [flex.text_message(f'ไม่พบสาขา "{q}" ครับ\nสาขาที่คุณเข้าถึงได้: {names}')]
        try:
            chosen = await branches.set_active_line_branch(user, target["code"])
        except PermissionError as exc:
            return [flex.text_message(f"⛔ {exc}")]
        except ValueError as exc:
            return [flex.text_message(f"⚠️ {exc}")]
        return [flex.text_message(f"✅ เปลี่ยนสาขาปัจจุบันเป็น {chosen['name']} ({chosen['code']}) แล้วครับ")]
    active = branches.get_active_line_branch(user)
    return [flex.branch_switch_card(active, vis)]


async def category_manage_line_messages(
    cmd: Command, text: str, user: dict[str, Any], line_user_id: str | None, s: Settings
) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not permissions.can(user, "products.categories"):
        await _log(text, user, line_user_id, None, "perm_denied")
        return [flex.text_message("⛔ " + permissions.DENIED_MSG)]
    cats = await db.list_categories()
    if cmd.kind == "category_list":
        lines = ["🗂️ รายการหมวดหมู่สินค้า:"]
        for c in cats[:30]:
            lines.append(f"• {c['name']} ({int(c.get('product_count') or 0)} สินค้า)")
        lines.append("\nวิธีแก้ชื่อทาง LINE: พิมพ์  แก้หมวด ชื่อเดิม -> ชื่อใหม่")
        lines.append("หรือจัดการ/ลบหมวดหมู่บนเว็บที่ /admin/products")
        await _log(text, user, line_user_id, None, "category_list_line")
        return [flex.text_message("\n".join(lines))]
    if cmd.kind == "category_rename":
        raw = cmd.query or ""
        sep = "->" if "->" in raw else ("|" if "|" in raw else None)
        if not sep:
            return [flex.text_message("รูปแบบไม่ถูกต้อง ตัวอย่าง: แก้หมวด กระเบื้องเดิม -> กระเบื้องใหม่")]
        old_n, new_n = [x.strip() for x in raw.split(sep, 1)]
        match = next((c for c in cats if str(c["name"]).strip().lower() == old_n.lower()), None)
        if not match:
            return [flex.text_message(f'ไม่พบหมวดหมู่ "{old_n}"')]
        try:
            res = await db.rename_category(int(match["id"]), new_n, actor=user)
        except (ValueError, LookupError) as e:
            return [flex.text_message(f"ไม่สามารถเปลี่ยนชื่อหมวดหมู่ได้: {e}")]
        await _log(text, user, line_user_id, None, "category_rename_line")
        return [flex.text_message(
            f'✅ เปลี่ยนชื่อหมวดหมู่ "{res["old_name"]}" เป็น "{res["name"]}" แล้ว (อัปเดตสินค้า {res["affected_products"]} รายการ)'
        )]
    target_n = (cmd.query or "").strip()
    match = next((c for c in cats if str(c["name"]).strip().lower() == target_n.lower()), None)
    if not match:
        return [flex.text_message(f'ไม่พบหมวดหมู่ "{target_n}"')]
    cnt = int(match.get("product_count") or 0)
    if cnt > 0:
        return [flex.text_message(
            f'⚠️ หมวดหมู่ "{match["name"]}" มีสินค้าอยู่ {cnt} รายการ\n'
            f'กรุณาลบผ่านหน้าเว็บ /admin/products เพื่อเลือกย้ายสินค้าไปหมวดอื่นหรือ "ไม่ระบุหมวด" ก่อนยืนยันลบครับ'
        )]
    res = await db.delete_category(int(match["id"]), move_to_category_id=None, actor=user)
    await _log(text, user, line_user_id, None, "category_delete_line")
    return [flex.text_message(f'✅ ลบหมวดหมู่ "{res["name"]}" เรียบร้อยแล้ว')]


async def logistics_amount_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                    s: Settings) -> list[dict[str, Any]]:
    if not await _logi_allowed(user):
        await _log(raw, user, line_user_id, None, "logi_forbidden")
        return [flex.text_message("⛔ " + LOGISTICS_FORBIDDEN_MSG)]
    if cmd.error:
        return [flex.text_message("⚠️ " + cmd.error)]
    sh, _rows = await _logi_resolve(str(cmd.ref_no or ""))
    if not sh:
        return [flex.text_message(f'ไม่พบรายการจัดส่งของ "{cmd.ref_no}" 🔍')]
    num = str(cmd.note or "").translate(THAI_DIGITS).strip()
    try:
        amt = db._shp_bill_amount(num)
    except db.ShipmentError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    try:
        state = await db.update_shipment(str(sh["shipment_id"]), {"bill_amount": amt}, user, source="line", line_user_id=line_user_id)
    except db.ShipmentError as exc:
        return [flex.text_message("⚠️ " + exc.message)]
    await _log(raw, user, line_user_id, None, "logi_amount_updated")
    head = f"✅ บันทึกยอดเงินรวมบิล {state['shipment_id']} = {amt:,.2f} บาทแล้ว"
    return [flex.logistics_shipment_card(state, await _logi_buttons(state, user, line_user_id, s),
                                         _logi_track_for_line(s, state, True), headline=head)]


async def logistics_kpi_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                 s: Settings) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    if not (permissions.can(user, "logistics.view") or permissions.can(user, "logistics.manage") or permissions.can(user, "kpi.view_all")):
        return [flex.text_message("⛔ บัญชีนี้ไม่มีสิทธิ์ดูสรุปการจัดส่ง")]
    await branches.ensure_loaded()
    vis_wh = permissions.visible_warehouse_codes(user)
    vis_br = branches.visible_branch_codes(user)
    data = await kpi.compute_shipping_kpi(period=cmd.query or "week", visible_warehouses=vis_wh, visible_branches=vis_br)
    await _log(raw, user, line_user_id, None, "logi_kpi_view")
    return [flex.shipping_kpi_card(data, web_url=_web_url(s, "/admin/logistics"))]


async def kpi_summary_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                               s: Settings) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    can_own = permissions.can(user, "kpi.own")
    can_all = permissions.can(user, "kpi.view_all")
    if not (can_own or can_all):
        return [flex.text_message("⛔ บัญชีนี้ไม่มีสิทธิ์ดูรายงาน KPI")]
    await branches.ensure_loaded()
    vis_wh = permissions.visible_warehouse_codes(user)
    vis_br = branches.visible_branch_codes(user)
    data = await kpi.compute_all_kpi(
        period=cmd.query or "month", user=user, can_view_all=can_all,
        filter_user_id=None if can_all else int(user["id"]),
        visible_warehouses=vis_wh, visible_branches=vis_br,
    )
    await _log(raw, user, line_user_id, None, "kpi_summary_view")
    return [flex.kpi_summary_card(data, web_url=_web_url(s, "/admin/kpi"))]


async def sales_daily_report_messages(cmd: Any, raw: str, user: dict[str, Any], line_user_id: str | None,
                                      s: Settings) -> list[dict[str, Any]]:
    await permissions.ensure_loaded()
    can_rep = permissions.can(user, "sales.daily_report")
    can_all = permissions.can(user, "kpi.view_all")
    if not (can_rep or can_all):
        return [flex.text_message("⛔ บัญชีนี้ไม่มีสิทธิ์ดูรายงานยอดขายรายวัน")]
    await branches.ensure_loaded()
    vis_wh = permissions.visible_warehouse_codes(user)
    vis_br = branches.visible_branch_codes(user)
    can_cost = permissions.can(user, "cost.view")
    try:
        period_args = kpi.parse_sales_line_query(cmd.query or "today")
        rep = await kpi.compute_daily_sales_report(
            user=user, can_view_all=can_all,
            filter_user_id=None if can_all else int(user["id"]),
            visible_warehouses=vis_wh, visible_branches=vis_br, can_view_cost=can_cost,
            **period_args,
        )
    except ValueError as exc:
        return [flex.text_message("⚠️ " + str(exc))]
    await _log(raw, user, line_user_id, None, "sales_daily_report_view")
    return [flex.daily_sales_report_card(rep, web_url=_web_url(s, "/admin/sales-report"))]


app = create_app()
