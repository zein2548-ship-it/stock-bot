"""UO-37: admin-editable per-menu permissions (role groups + per-user overrides).

Storage (no SQL migration): rows in chatbot_logs
  * perm_role_cfg  one row per change: {"roles": {"sales": {"<feature>": true/false}}}  (latest row wins)
  * perm_user_cfg  one row per user change:
        {"target_user_id": N, "features": {"<feature>": "allow"|"deny"|"inherit"}}  (latest row per user wins)
Legacy per-user flags already stored by /admin/users (user_perm_product_manage, user_perm_logistics,
user_perm_ocr, user_perm_cost) are honoured for the matching features; whichever of the legacy row and the
new per-user row is newer wins, so both the old toggles and the new page keep working.

Resolution: inactive -> False; admin -> True; locked feature -> False for non-admin;
per-user (new or legacy, newest wins) > role override > role default.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

log = logging.getLogger("stockbot.permissions")

ROLE_EVENT = "perm_role_cfg"
USER_EVENT = "perm_user_cfg"
AUDIT_EVENT = "audit_perm_change"

ROLES = ("admin", "warehouse", "sales", "viewer")
EDITABLE_ROLES = ("sales", "warehouse", "viewer")
ROLE_LABELS = {"admin": "ผู้ดูแลระบบ", "warehouse": "พนักงานคลัง", "sales": "ฝ่ายขาย", "viewer": "ผู้ดูข้อมูล"}

A, W, S, V = "admin", "warehouse", "sales", "viewer"
ALL = (A, W, S, V)


def _f(key: str, label: str, section: str, roles: tuple[str, ...], *, locked: bool = False,
       legacy: str | None = None, hint: str = "") -> dict[str, Any]:
    return {"key": key, "label": label, "section": section, "defaults": {r: (r in roles) for r in ROLES},
            "locked": locked, "legacy": legacy, "hint": hint}


FEATURES: list[dict[str, Any]] = [
    _f("stock.view", "เช็กสต็อก (ค้นหาสินค้า)", "สต็อก", ALL),
    _f("stock.receive", "รับเข้าสต็อก", "สต็อก", (A, W), hint="ยังจำกัดตามคลังที่ได้รับมอบหมาย"),
    _f("stock.deduct", "ตัดสต็อก", "สต็อก", (A, W, S), hint="ยังจำกัดตามคลังที่ได้รับมอบหมาย"),
    _f("stock.transfer", "โอนย้ายระหว่างคลัง", "สต็อก", (A, W)),
    _f("stock.adjust", "ปรับยอดคงเหลือ", "สต็อก", (A,)),
    _f("stock.reserve", "จอง / ปลดจองสต็อก", "สต็อก", (A, W, S)),
    _f("stock.reservations", "ดูรายการจอง", "สต็อก", (A, W, S)),
    _f("stock.low", "สินค้าใกล้หมด", "สต็อก", ALL),
    _f("stock.summary", "สรุปสต็อกประจำวัน", "สต็อก", (A, W, S)),
    _f("stock.web", "หน้าเว็บสต็อก /admin/stock (ดู/รับเข้า/โอน)", "สต็อก", (A,)),
    _f("products.edit", "สร้าง / แก้ไขสินค้าและรูป", "สินค้า", (A, W, S), legacy="edit"),
    _f("products.delete", "ลบสินค้า / ปลดรหัส SKU", "สินค้า", (A,), legacy="delete"),
    _f("products.spec", "แชร์สเปกสินค้าให้ลูกค้า", "สินค้า", ALL),
    _f("products.import", "นำเข้าสินค้า CSV/Excel", "สินค้า", (A,)),
    _f("reports.movement", "รายงานเข้า-ออก", "รายงาน", (A, W, S)),
    _f("reports.category", "รายงานสินค้าตามหมวดหมู่", "รายงาน", ALL),
    _f("cost.view", "ดูต้นทุน / กำไร", "รายงาน", (A,), legacy="cost"),
    _f("logistics.view", "ดูรายการแพ็ก / จัดส่ง", "จัดส่ง", ALL),
    _f("logistics.manage", "จัดการแพ็ก / จัดส่ง", "จัดส่ง", (A, W), legacy="logistics"),
    _f("ocr.manage", "สแกนเอกสาร / บัญชีรายรับรายจ่าย", "เอกสาร/บัญชี", (A, W, S), legacy="ocr"),
    _f("expenses.use", "เบิกค่าใช้จ่ายส่วนตัว (เมนูพิเศษ)", "เอกสาร/บัญชี", (A, W, S)),
    _f("rma.view", "ดูรายการรับคืน / ของชำรุด", "รับคืน/นับสต็อก", ALL),
    _f("rma.create", "เปิดเคสรับคืน / แนบรูป", "รับคืน/นับสต็อก", (A, W, S)),
    _f("rma.manage", "ตรวจ/จัดการคลังพักสินค้ารับคืน", "รับคืน/นับสต็อก", (A, W)),
    _f("stocktake.view", "ดูรอบนับสต็อก", "รับคืน/นับสต็อก", ALL),
    _f("stocktake.count", "เปิดรอบ / บันทึก / ส่งอนุมัตินับสต็อก", "รับคืน/นับสต็อก", (A, W)),
    _f("po.view", "ดูใบสั่งซื้อ / ของกำลังเข้า", "ใบสั่งซื้อ", ALL),
    _f("po.receive", "รับสินค้าตามใบสั่งซื้อ", "ใบสั่งซื้อ", (A, W)),
    _f("po.manage", "สร้าง / แก้ไขใบสั่งซื้อและซัพพลายเออร์", "ใบสั่งซื้อ", (A,)),
    _f("ar.view", "ดูลูกหนี้ / รายงานลูกหนี้คงเหลือ", "ลูกหนี้", (A, S)),
    _f("ar.manage", "สร้างลูกค้า / ใบแจ้งหนี้ / รับชำระ", "ลูกหนี้", (A,)),
    _f("quote.use", "ใบเสนอราคา (ดู / สร้าง / แก้ไข)", "ใบเสนอราคา", (A, S)),
    _f("promptpay.use", "สร้าง QR พร้อมเพย์", "ใบเสนอราคา", (A, S)),
    _f("admin.approvals", "ศูนย์อนุมัติ (รออนุมัติ)", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("stocktake.approve", "อนุมัติรอบนับสต็อก", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("expenses.approve", "อนุมัติ / จ่ายคืนค่าใช้จ่าย", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.users", "จัดการผู้ใช้", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.permissions", "ตั้งค่าสิทธิ์การใช้งาน", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.promptpay", "ตั้งค่าบัญชีพร้อมเพย์รับเงิน", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.logo", "เปลี่ยนโลโก้ใบเสนอราคา", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.warehouses", "จัดการคลังสินค้า", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.audit", "บันทึกการใช้งาน / สำรองข้อมูล", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
]
FEATURE_BY_KEY = {f["key"]: f for f in FEATURES}
LEGACY_FEATURES = {f["legacy"]: f["key"] for f in FEATURES if f["legacy"]}

DENIED_MSG = ("บัญชีของคุณไม่มีสิทธิ์ใช้เมนูนี้ (ผู้ดูแลระบบปิดสิทธิ์ไว้) "
              "พิมพ์  สิทธิ์ของฉัน  เพื่อดูสิทธิ์ของบัญชี")

_CACHE: dict[str, Any] = {"at": 0.0, "loaded": False, "roles": {}, "users": {}, "legacy": {}}
CACHE_TTL = 0.0  # reload on each ensure_loaded so legacy toggles and other instances apply immediately


def invalidate() -> None:
    _CACHE["loaded"] = False
    _CACHE["at"] = 0.0


def _parse(raw: Any) -> dict[str, Any] | None:
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else None
    except Exception:
        return None


async def _load(conn: Any = None) -> None:
    from app import db

    roles: dict[str, dict[str, bool]] = {}
    users: dict[int, dict[str, Any]] = {}
    legacy: dict[int, dict[str, tuple[int, bool]]] = {}
    async def _one(sql: str, params: Any):
        if conn is None:
            return await db.fetch_one(sql, params)
        cur = await conn.execute(sql, params)
        return await cur.fetchone()

    async def _all(sql: str, params: Any):
        if conn is None:
            return await db.fetch_all(sql, params)
        cur = await conn.execute(sql, params)
        return list(await cur.fetchall())

    row = await _one(
        "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 1", (ROLE_EVENT,))
    if row:
        d = _parse(row["raw_query"]) or {}
        for role, feats in (d.get("roles") or {}).items():
            if role in EDITABLE_ROLES and isinstance(feats, dict):
                roles[role] = {k: v for k, v in feats.items()
                               if k in FEATURE_BY_KEY and isinstance(v, bool) and not FEATURE_BY_KEY[k]["locked"]}
    for r in await _all(
            "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC", (USER_EVENT,)):
        d = _parse(r["raw_query"])
        if not d:
            continue
        try:
            tid = int(d["target_user_id"])
        except Exception:
            continue
        feats = d.get("features")
        if isinstance(feats, dict):
            users[tid] = {"id": int(r["id"]), "features": {
                k: v for k, v in feats.items()
                if k in FEATURE_BY_KEY and v in ("allow", "deny", "inherit") and not FEATURE_BY_KEY[k]["locked"]}}
    legacy_types = {"user_perm_product_manage": "product", "user_perm_logistics": "logistics",
                    "user_perm_ocr": "ocr", "user_perm_cost": "cost"}
    for r in await _all(
            "SELECT id, response_type, raw_query FROM chatbot_logs WHERE response_type = ANY(%s) ORDER BY id ASC",
            (list(legacy_types),)):
        d = _parse(r["raw_query"])
        if not d:
            continue
        try:
            tid = int(d["target_user_id"])
        except Exception:
            continue
        kind = legacy_types.get(r["response_type"])
        slot = legacy.setdefault(tid, {})
        if kind == "product":
            for lk, col in (("edit", "can_edit_products"), ("delete", "can_delete_products")):
                if isinstance(d.get(col), bool):
                    slot[lk] = (int(r["id"]), d[col])
        elif kind in ("logistics", "ocr", "cost"):
            v = d.get({"logistics": "can_manage_logistics", "ocr": "can_manage_ocr", "cost": "can_view_cost"}[kind])
            if isinstance(v, bool):
                slot[kind] = (int(r["id"]), v)
    _CACHE.update({"roles": roles, "users": users, "legacy": legacy, "loaded": True, "at": time.monotonic()})


def _pool_key() -> Any:
    from app import db

    return getattr(db, "_pool", None)


async def ensure_loaded(force: bool = False, conn: Any = None) -> None:
    """Reload overrides. Pass *conn* when already holding a pooled connection inside a transaction,
    so the reload does not need a second pool connection (avoids pool starvation under concurrency)."""
    pool = _pool_key()
    if pool is None:
        # No database (unit tests with fakes): behave exactly like the defaults.
        if _CACHE["loaded"] or _CACHE["roles"] or _CACHE["users"] or _CACHE["legacy"]:
            _CACHE.update({"roles": {}, "users": {}, "legacy": {}, "loaded": False})
        return
    if _CACHE.get("pool") is not pool:
        force = True
    if not force and _CACHE["loaded"] and (time.monotonic() - _CACHE["at"]) < CACHE_TTL:
        return
    try:
        await _load(conn)
        _CACHE["pool"] = pool
    except Exception as exc:  # DB error -> keep previous data of the same pool / defaults
        if _CACHE["loaded"] and _CACHE.get("pool") is pool:
            _CACHE["at"] = time.monotonic()
        else:
            _CACHE.update({"roles": {}, "users": {}, "legacy": {}, "loaded": False, "pool": None})
            log.debug("permission load failed, using defaults: %s", exc)


def _legacy_newer(uid: int, feature: str) -> tuple[int, bool] | None:
    f = FEATURE_BY_KEY[feature]
    if not f["legacy"]:
        return None
    lv = (_CACHE["legacy"].get(uid) or {}).get(f["legacy"])
    if lv is None:
        return None
    new = _CACHE["users"].get(uid) or {}
    if feature in (new.get("features") or {}) and lv[0] < int(new.get("id") or 0):
        return None
    return lv


def explain(user: dict[str, Any] | None, feature: str) -> dict[str, Any]:
    """Return {"allowed": bool, "source": str} using the cached overrides."""
    f = FEATURE_BY_KEY.get(feature)
    if f is None or not user:
        return {"allowed": False, "source": "default"}
    if not user.get("is_active", True):
        return {"allowed": False, "source": "inactive"}
    role = user.get("role")
    if role == "admin":
        return {"allowed": True, "source": "admin"}
    if f["locked"]:
        return {"allowed": False, "source": "locked"}
    try:
        uid = int(user["id"])
    except Exception:
        uid = -1
    lv = _legacy_newer(uid, feature)
    if lv is not None:
        return {"allowed": bool(lv[1]), "source": "legacy"}
    v = ((_CACHE["users"].get(uid) or {}).get("features") or {}).get(feature)
    if v in ("allow", "deny"):
        return {"allowed": v == "allow", "source": "user"}
    rv = (_CACHE["roles"].get(role) or {}).get(feature)
    if isinstance(rv, bool):
        return {"allowed": rv, "source": "role"}
    return {"allowed": bool(f["defaults"].get(role, False)), "source": "default"}


def can(user: dict[str, Any] | None, feature: str) -> bool:
    return bool(explain(user, feature)["allowed"])


async def can_async(user: dict[str, Any] | None, feature: str) -> bool:
    await ensure_loaded()
    return can(user, feature)


def user_setting(uid: int, feature: str) -> str:
    """Raw per-user setting for the UI: allow / deny / inherit."""
    uid = int(uid)
    lv = _legacy_newer(uid, feature)
    if lv is not None:
        return "allow" if lv[1] else "deny"
    v = ((_CACHE["users"].get(uid) or {}).get("features") or {}).get(feature)
    return v if v in ("allow", "deny") else "inherit"


def role_matrix() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for role in ROLES:
        out[role] = {}
        for f in FEATURES:
            if role == "admin":
                out[role][f["key"]] = {"allowed": True, "source": "admin"}
            elif f["locked"]:
                out[role][f["key"]] = {"allowed": False, "source": "locked"}
            else:
                rv = (_CACHE["roles"].get(role) or {}).get(f["key"])
                if isinstance(rv, bool):
                    out[role][f["key"]] = {"allowed": rv, "source": "role"}
                else:
                    out[role][f["key"]] = {"allowed": bool(f["defaults"][role]), "source": "default"}
    return out


def features_public() -> list[dict[str, Any]]:
    return [{"key": f["key"], "label": f["label"], "section": f["section"], "locked": f["locked"],
             "legacy": bool(f["legacy"]), "hint": f["hint"],
             "defaults": {r: bool(f["defaults"][r]) for r in ROLES}} for f in FEATURES]


async def save_roles(changes: dict[str, dict[str, Any]], actor_id: int,
                     reset_roles: list[str] | None = None) -> None:
    from app import db

    await ensure_loaded(force=True)
    roles = {r: dict(v) for r, v in _CACHE["roles"].items()}
    for r in reset_roles or []:
        if r not in EDITABLE_ROLES:
            raise ValueError("กลุ่มผู้ใช้ไม่ถูกต้อง")
        roles.pop(r, None)
    for role, feats in (changes or {}).items():
        if role not in EDITABLE_ROLES or not isinstance(feats, dict):
            raise ValueError("กลุ่มผู้ใช้ไม่ถูกต้อง")
        cur = roles.setdefault(role, {})
        for k, v in feats.items():
            f = FEATURE_BY_KEY.get(k)
            if f is None:
                raise ValueError("ไม่รู้จักเมนู " + str(k))
            if f["locked"]:
                raise ValueError("เมนูนี้ล็อกไว้เฉพาะผู้ดูแลระบบ แก้ไขไม่ได้")
            if v is None or v == "default":
                cur.pop(k, None)
            elif isinstance(v, bool):
                if v == bool(f["defaults"][role]):
                    cur.pop(k, None)
                else:
                    cur[k] = v
            else:
                raise ValueError("ค่าสิทธิ์ต้องเป็น true/false")
    roles = {r: v for r, v in roles.items() if v}
    payload = json.dumps({"roles": roles, "by": int(actor_id)}, ensure_ascii=False)
    await db.execute("INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                     (int(actor_id), payload, ROLE_EVENT))
    await db.write_audit(AUDIT_EVENT, int(actor_id),
                         {"scope": "roles", "changes": changes, "reset": reset_roles or [], "roles": roles})
    invalidate()
    await ensure_loaded(force=True)


async def save_user(target_id: int, changes: dict[str, Any], actor_id: int, reset: bool = False) -> None:
    from app import db

    target_id = int(target_id)
    await ensure_loaded(force=True)
    cur: dict[str, str] = {}
    for f in FEATURES:
        if not f["locked"]:
            cur[f["key"]] = user_setting(target_id, f["key"])
    if reset:
        cur = {k: "inherit" for k in cur}
    for k, v in (changes or {}).items():
        f = FEATURE_BY_KEY.get(k)
        if f is None:
            raise ValueError("ไม่รู้จักเมนู " + str(k))
        if f["locked"]:
            raise ValueError("เมนูนี้ล็อกไว้เฉพาะผู้ดูแลระบบ แก้ไขไม่ได้")
        if v not in ("allow", "deny", "inherit"):
            raise ValueError("ค่าสิทธิ์ต้องเป็น allow / deny / inherit")
        cur[k] = v
    payload = json.dumps({"target_user_id": target_id, "features": cur, "by": int(actor_id)}, ensure_ascii=False)
    await db.execute("INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                     (int(actor_id), payload, USER_EVENT))
    # "inherit" also cancels an older legacy flag because the new row is newer and wins.
    await db.write_audit(AUDIT_EVENT, int(actor_id),
                         {"scope": "user", "target_user_id": target_id, "changes": changes, "reset": reset})
    invalidate()
    await ensure_loaded(force=True)
