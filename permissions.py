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
import re
import time
import unicodedata
from typing import Any

log = logging.getLogger("stockbot.permissions")

ROLE_EVENT = "perm_role_cfg"
USER_EVENT = "perm_user_cfg"
AUDIT_EVENT = "audit_perm_change"
GROUPS_EVENT = "perm_groups_cfg"   # UO-38: custom groups/positions + built-in display names (latest row wins)
USER_GROUP_EVENT = "perm_user_group"  # UO-38: {"target_user_id": N, "group": "g3"|null} (latest row per user wins)
USER_WH_EVENT = "perm_user_wh"        # UO-41: {"target_user_id": N, "mode": "inherit"|"custom", "warehouses": {...}}

WH_ACTIONS = ("view", "deduct", "reserve", "receive", "transfer_out", "transfer_in")
WH_ACTION_LABELS = {
    "view": "ดูสต็อก",
    "deduct": "ตัด",
    "reserve": "จอง",
    "receive": "รับเข้า",
    "transfer_out": "โอนออก",
    "transfer_in": "โอนเข้า",
}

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
    _f("products.categories", "แก้ไข / ลบหมวดหมู่สินค้า", "สินค้า", (A,)),
    _f("reports.movement", "รายงานเข้า-ออก", "รายงาน", (A, W, S)),
    _f("reports.category", "รายงานสินค้าตามหมวดหมู่", "รายงาน", ALL),
    _f("kpi.own", "ดู KPI ของฉัน", "รายงาน", ALL, hint="ดูรายงาน KPI ส่วนตัวของคุณในแต่ละช่วงเวลา"),
    _f("kpi.view_all", "ดูรายงาน KPI ทั้งบริษัท / ตั้งเป้าหมาย KPI", "รายงาน", (A,), hint="ดู KPI ทุกแผนก/พนักงาน และตั้งเป้าหมาย KPI"),
    _f("sales.daily_report", "รายงานยอดขายแยกหมวดสินค้า", "รายงาน", (A, S), hint="ดูยอดขายแยกหมวดสินค้าตามช่วงเวลา (พนักงานขายเห็นเฉพาะของตนเอง ผู้จัดการ/แอดมินเห็นทุกคน)"),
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
    _f("attendance.checkin", "ลงเวลา / เช็คอิน GPS นอกสถานที่", "ลงเวลาทำงาน", (A, W, S), hint="เช็คอินเข้า-ออกงานและหน้างานพร้อม GPS + รูปถ่าย"),
    _f("admin.approvals", "ศูนย์อนุมัติ (รออนุมัติ)", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("stocktake.approve", "อนุมัติรอบนับสต็อก", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("expenses.approve", "อนุมัติ / จ่ายคืนค่าใช้จ่าย", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.users", "จัดการผู้ใช้", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.permissions", "ตั้งค่าสิทธิ์การใช้งาน", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.promptpay", "ตั้งค่าบัญชีพร้อมเพย์รับเงิน", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.logo", "เปลี่ยนโลโก้ใบเสนอราคา", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.warehouses", "จัดการคลังสินค้า", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("admin.audit", "บันทึกการใช้งาน / สำรองข้อมูล", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("trips.own", "แผนเดินทางของฉัน (ปฏิทิน)", "แผนเดินทาง/โปรโมชั่น", (A, S), hint="วางแผนเข้าพบลูกค้าและเช็กเทียบการเช็คอิน GPS"),
    _f("trips.view_all", "ดูแผนเดินทางเซลล์ทั้งหมด / ส่งออก", "แผนเดินทาง/โปรโมชั่น", (A,)),
    _f("promo.view", "ดูสินค้าโปรโมชั่น", "แผนเดินทาง/โปรโมชั่น", ALL),
    _f("promo.manage", "สร้าง / แก้ไข / จบโปรโมชั่นและส่งแจ้งเตือน", "แผนเดินทาง/โปรโมชั่น", (A,)),
    _f("attendance.view_all", "ดูรายงานลงเวลาพนักงานทั้งหมด", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("ai.assistant", "ผู้ช่วย AI ถาม-ตอบภาษาธรรมชาติ", "ผู้ช่วย AI", (A,), hint="ถาม-ตอบข้อมูลสต็อก ยอดขาย ลูกหนี้ ด้วยภาษาไทยผ่าน LINE (อ่านอย่างเดียว)"),
    _f("ai.secretary", "เลขาส่วนตัว AI (ใบเสนอราคา, เซ็นเอกสาร, ตั้งเตือน, กลุ่มงาน)", "ผู้ช่วย AI", (A,), hint="สั่งทำใบเสนอราคาด้วยภาษาไทย, ส่งเซ็นเอกสาร 2 ฝ่าย, เก็บบิล, ตั้งเตือน, ความจำ และงานค้าง"),
    _f("admin.sales_push", "ตั้งค่าแจ้งเตือนกระตุ้นยอดขายรายวัน", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
    _f("chat.archive.view", "ดูและค้นหาคลังแชท LINE", "ผู้ช่วย AI", (A,), hint="ค้นหาข้อความ รูปภาพ และไฟล์ที่บันทึกจากกลุ่มงาน LINE (จำกัดตามสิทธิ์รายกลุ่ม)"),
    _f("pos.sell", "ขายหน้าร้าน POS เงินสด และพิมพ์ใบเสร็จอย่างย่อ", "ขายหน้าร้าน POS", (A,)),
    _f("pos.void", "ยกเลิกใบเสร็จ POS (คืนสต็อก)", "ขายหน้าร้าน POS", (A,)),
    _f("pos.settings", "ออกแบบใบเสร็จ POS / ตั้งค่า ภ.พ.06 / ออกใบกำกับเต็มรูป", "ขายหน้าร้าน POS", (A,)),
    _f("wholesale.sell", "ขายส่ง (ลูกค้า, ใบสั่งขาย, ใบส่งของ, ใบแจ้งหนี้, ใบวางบิล, ใบเสร็จ)", "ขายส่ง", (A, S)),
    _f("wholesale.approve", "อนุมัติขายส่ง / ออกใบลดหนี้-เพิ่มหนี้ / ตั้งราคาส่ง", "ขายส่ง", (A,)),
    _f("companies.manage", "จัดการหัวบิลบริษัท (หลายนิติบุคคล)", "ผู้ดูแลระบบ (ล็อกเฉพาะ admin)", (A,), locked=True),
]
FEATURE_BY_KEY = {f["key"]: f for f in FEATURES}
LEGACY_FEATURES = {f["legacy"]: f["key"] for f in FEATURES if f["legacy"]}

GROUP_NAME_MAX = 40
MAX_GROUPS = 30

DENIED_MSG = ("บัญชีของคุณไม่มีสิทธิ์ใช้เมนูนี้ (ผู้ดูแลระบบปิดสิทธิ์ไว้) "
              "พิมพ์  สิทธิ์ของฉัน  เพื่อดูสิทธิ์ของบัญชี")

_CACHE: dict[str, Any] = {"at": 0.0, "loaded": False, "roles": {}, "users": {}, "legacy": {},
                         "groups": {}, "labels": {}, "user_groups": {}, "user_warehouses": {}, "next_group": 1}


def normalize_warehouses(raw: Any) -> dict[str, dict[str, bool]]:
    """Normalize {WH_CODE: {action: bool}} keeping only known actions and codes with >=1 True flag."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, bool]] = {}
    for code, acts in raw.items():
        c = str(code or "").strip().upper()
        if not c or not isinstance(acts, dict):
            continue
        cleaned = {a: bool(acts.get(a, False)) for a in WH_ACTIONS}
        if any(cleaned.values()):
            out[c] = cleaned
    return out
CACHE_TTL = 0.0  # reload on each ensure_loaded so legacy toggles and other instances apply immediately


_LOAD_STATE = {"started": 0, "applied": 0, "invalidated": 0}


def invalidate() -> None:
    _LOAD_STATE["invalidated"] += 1
    _CACHE["loaded"] = False
    _CACHE["at"] = 0.0


def _parse(raw: Any) -> dict[str, Any] | None:
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else None
    except Exception:
        return None


async def _load(conn: Any = None) -> bool:
    from app import db

    _LOAD_STATE["started"] += 1
    load_seq = _LOAD_STATE["started"]
    load_invalidation = _LOAD_STATE["invalidated"]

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
    groups: dict[str, dict[str, Any]] = {}
    labels: dict[str, str] = {}
    next_group = 1
    grow = await _one(
        "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 1", (GROUPS_EVENT,))
    if grow:
        d = _parse(grow["raw_query"]) or {}
        for gid, g in (d.get("groups") or {}).items():
            if not isinstance(g, dict):
                continue
            name = str(g.get("name") or "").strip()
            if not name:
                continue
            base = g.get("base") if g.get("base") in EDITABLE_ROLES else None
            feats = g.get("features") if isinstance(g.get("features"), dict) else {}
            whs = normalize_warehouses(g.get("warehouses"))
            groups[str(gid)] = {"name": name[:GROUP_NAME_MAX], "base": base, "features": {
                k: v for k, v in feats.items()
                if k in FEATURE_BY_KEY and isinstance(v, bool) and not FEATURE_BY_KEY[k]["locked"]},
                "warehouses": whs}
            try:
                next_group = max(next_group, int(str(gid).lstrip("g")) + 1)
            except Exception:
                pass
        for role, lab in (d.get("labels") or {}).items():
            if role in EDITABLE_ROLES and isinstance(lab, str) and lab.strip():
                labels[role] = lab.strip()[:GROUP_NAME_MAX]
        try:
            next_group = max(next_group, int(d.get("next") or 1))
        except Exception:
            pass
    user_groups: dict[int, str | None] = {}
    for r in await _all(
            "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC", (USER_GROUP_EVENT,)):
        d = _parse(r["raw_query"])
        if not d:
            continue
        try:
            tid = int(d["target_user_id"])
        except Exception:
            continue
        g = d.get("group")
        user_groups[tid] = str(g) if isinstance(g, str) and g else None
    # A slower, older read must not overwrite a newer snapshot or undo a local write.
    if load_invalidation != _LOAD_STATE["invalidated"]:
        return False
    if load_seq < _LOAD_STATE["applied"]:
        return True
    _LOAD_STATE["applied"] = load_seq
    user_warehouses: dict[int, dict[str, Any]] = {}
    for r in await _all(
            "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC", (USER_WH_EVENT,)):
        d = _parse(r["raw_query"])
        if not d:
            continue
        try:
            tid = int(d["target_user_id"])
        except Exception:
            continue
        mode = "custom" if d.get("mode") == "custom" else "inherit"
        user_warehouses[tid] = {"mode": mode, "warehouses": normalize_warehouses(d.get("warehouses")) if mode == "custom" else {}}
    _CACHE.update({"roles": roles, "users": users, "legacy": legacy, "groups": groups, "labels": labels,
                   "user_groups": user_groups, "user_warehouses": user_warehouses,
                   "next_group": next_group, "loaded": True, "at": time.monotonic()})
    return True


def _pool_key() -> Any:
    from app import db

    return getattr(db, "_pool", None)


async def ensure_loaded(force: bool = False, conn: Any = None) -> None:
    """Reload overrides. Pass *conn* when already holding a pooled connection inside a transaction,
    so the reload does not need a second pool connection (avoids pool starvation under concurrency)."""
    pool = _pool_key()
    if pool is None:
        # No database (unit tests with fakes): behave exactly like the defaults.
        if _CACHE["loaded"] or _CACHE["roles"] or _CACHE["users"] or _CACHE["legacy"] or _CACHE.get("groups") \
                or _CACHE.get("user_groups") or _CACHE.get("user_warehouses"):
            _CACHE.update({"roles": {}, "users": {}, "legacy": {}, "groups": {}, "labels": {}, "user_groups": {},
                           "user_warehouses": {}, "next_group": 1, "loaded": False})
        return
    if _CACHE.get("pool") is not pool:
        force = True
    if not force and _CACHE["loaded"] and (time.monotonic() - _CACHE["at"]) < CACHE_TTL:
        return
    try:
        for _attempt in range(5):
            if await _load(conn) is not False:
                break
        else:
            raise RuntimeError("permission settings changed repeatedly while loading")
        _CACHE["pool"] = pool
    except Exception as exc:  # DB error -> keep previous data of the same pool / defaults
        if _CACHE["loaded"] and _CACHE.get("pool") is pool:
            _CACHE["at"] = time.monotonic()
        else:
            _CACHE.update({"roles": {}, "users": {}, "legacy": {}, "groups": {}, "labels": {}, "user_groups": {},
                           "user_warehouses": {}, "next_group": 1, "loaded": False, "pool": None})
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
    g = user_group(uid)
    if g is not None:
        gv = g["features"].get(feature)
        return {"allowed": bool(gv) if isinstance(gv, bool) else False, "source": "group"}
    return _role_effective(role, feature)


def _role_effective(role: Any, feature: str) -> dict[str, Any]:
    f = FEATURE_BY_KEY[feature]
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


# ------------------------------------------------------------------ UO-38: custom groups / positions
def role_label(role: Any) -> str:
    """Display name of a built-in role group (admin can rename sales / warehouse / viewer)."""
    if role in EDITABLE_ROLES:
        lab = (_CACHE.get("labels") or {}).get(role)
        if lab:
            return lab
    return ROLE_LABELS.get(role, str(role))


def role_labels() -> dict[str, str]:
    return {r: role_label(r) for r in ROLES}


def user_group_id(uid: Any) -> str | None:
    try:
        uid = int(uid)
    except Exception:
        return None
    gid = (_CACHE.get("user_groups") or {}).get(uid)
    return gid if gid and gid in (_CACHE.get("groups") or {}) else None


def user_group(uid: Any) -> dict[str, Any] | None:
    gid = user_group_id(uid)
    return (_CACHE["groups"][gid] if gid else None)


def group_name(gid: str) -> str:
    g = (_CACHE.get("groups") or {}).get(gid)
    return g["name"] if g else ""


def user_group_label(user: dict[str, Any] | None) -> str:
    """Name of the permission group a user effectively belongs to."""
    if not user:
        return ""
    if user.get("role") == "admin":
        return ROLE_LABELS["admin"]
    try:
        g = user_group(int(user["id"]))
    except Exception:
        g = None
    return g["name"] if g else role_label(user.get("role"))


def group_matrix(gid: str) -> dict[str, dict[str, Any]]:
    g = _CACHE["groups"][gid]
    out: dict[str, dict[str, Any]] = {}
    for f in FEATURES:
        if f["locked"]:
            out[f["key"]] = {"allowed": False, "source": "locked"}
            continue
        gv = g["features"].get(f["key"])
        out[f["key"]] = {"allowed": bool(gv) if isinstance(gv, bool) else False, "source": "group"}
    return out


def group_warehouses(gid: str) -> dict[str, dict[str, bool]]:
    g = (_CACHE.get("groups") or {}).get(gid)
    if not g:
        return {}
    return {c: dict(acts) for c, acts in (g.get("warehouses") or {}).items()}


def groups_public() -> list[dict[str, Any]]:
    out = []
    for gid, g in sorted((_CACHE.get("groups") or {}).items(), key=lambda kv: int(kv[0][1:] or 0)
                         if kv[0][1:].isdigit() else 0):
        base = g.get("base")
        out.append({"id": gid, "name": g["name"], "base": base,
                    "baseLabel": role_label(base) if base in EDITABLE_ROLES else "",
                    "matrix": group_matrix(gid),
                    "warehouses": group_warehouses(gid)})
    return out


_THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")


def normalize_group_name(name: Any) -> str:
    """Equivalent Thai spellings (Sara Am, invisible characters, digits) compare as the same name."""
    s = re.sub("[\u200b-\u200d\u2060\ufeff]", "", str(name or ""))
    s = s.replace("\u0e4d\u0e32", "\u0e33")
    s = unicodedata.normalize("NFC", s)
    return " ".join(s.split()).casefold().translate(_THAI_DIGITS)

def find_group_by_name(name: str) -> str | None:
    want = normalize_group_name(name)
    for gid, g in (_CACHE.get("groups") or {}).items():
        if normalize_group_name(g["name"]) == want:
            return gid
    return None


def resolve_group_ref(ref: Any) -> str | None:
    """Resolve a custom group by stable id first, then by its display name."""
    ref = str(ref or "").strip()
    if ref in (_CACHE.get("groups") or {}):
        return ref
    return find_group_by_name(ref)


def builtin_by_name(name: str) -> str | None:
    want = normalize_group_name(name)
    for r in EDITABLE_ROLES:
        if want in (normalize_group_name(role_label(r)), normalize_group_name(ROLE_LABELS[r]), r):
            return r
    if want in (normalize_group_name(ROLE_LABELS["admin"]), "admin"):
        return "admin"
    return None


def _clean_name(name: Any) -> str:
    n = " ".join(re.sub("[\u200b-\u200d\u2060\ufeff]", "", str(name or "")).split())
    if not n:
        raise ValueError("กรุณาใส่ชื่อกลุ่ม")
    if len(n) > GROUP_NAME_MAX:
        raise ValueError(f"ชื่อกลุ่มยาวได้ไม่เกิน {GROUP_NAME_MAX} ตัวอักษร")
    return n


def _check_unique(name: str, skip_gid: str | None = None, skip_role: str | None = None) -> None:
    low = normalize_group_name(name)
    for r in ROLES:
        if r != skip_role and low in (normalize_group_name(role_label(r)), normalize_group_name(ROLE_LABELS[r]), r):
            raise ValueError(f'มีกลุ่มชื่อ "{name}" อยู่แล้ว กรุณาใช้ชื่ออื่น')
    for gid, g in (_CACHE.get("groups") or {}).items():
        if gid != skip_gid and normalize_group_name(g["name"]) == low:
            raise ValueError(f'มีกลุ่มชื่อ "{name}" อยู่แล้ว กรุณาใช้ชื่ออื่น')


def _groups_snapshot() -> dict[str, Any]:
    return {"groups": {gid: {"name": g["name"], "base": g.get("base"), "features": dict(g["features"]),
                             "warehouses": group_warehouses(gid)}
                       for gid, g in (_CACHE.get("groups") or {}).items()},
            "labels": dict(_CACHE.get("labels") or {}),
            "next": int(_CACHE.get("next_group") or 1)}


async def _save_groups(snap: dict[str, Any], actor_id: int, audit: dict[str, Any]) -> None:
    from app import db

    payload = json.dumps(dict(snap, by=int(actor_id)), ensure_ascii=False)
    await db.execute("INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                     (int(actor_id), payload, GROUPS_EVENT))
    await db.write_audit(AUDIT_EVENT, int(actor_id), audit)
    invalidate()
    await ensure_loaded(force=True)


async def create_group(name: Any, base: Any = None, actor_id: int = 0, copy_from: str | None = None,
                       warehouses: dict[str, Any] | None = None) -> str:
    await ensure_loaded(force=True)
    name = _clean_name(name)
    if base in ("", None):
        base = None
    elif base not in EDITABLE_ROLES:
        raise ValueError("กลุ่มที่ระบุไม่ถูกต้อง (ต้องเป็น ฝ่ายขาย / พนักงานคลัง / ผู้ดูข้อมูล หรือเว้นว่าง)")
    if len(_CACHE.get("groups") or {}) >= MAX_GROUPS:
        raise ValueError(f"สร้างกลุ่มได้ไม่เกิน {MAX_GROUPS} กลุ่ม")
    _check_unique(name)
    feats: dict[str, bool] = {}
    whs: dict[str, dict[str, bool]] = {}
    cf = str(copy_from or "").strip()
    if cf.startswith("group:"):
        cf = cf[6:]
    elif cf.startswith("role:"):
        cf = cf[5:]
    src_group = (_CACHE.get("groups") or {}).get(cf) if cf else None
    src_role = cf if (cf in EDITABLE_ROLES and src_group is None) else None
    for f in FEATURES:
        if f["locked"]:
            continue
        if src_group is not None:
            feats[f["key"]] = bool(src_group["features"].get(f["key"], False))
        elif src_role is not None:
            feats[f["key"]] = bool(_role_effective(src_role, f["key"])["allowed"])
        elif base is not None:
            feats[f["key"]] = bool(_role_effective(base, f["key"])["allowed"])
        else:
            feats[f["key"]] = False
    if warehouses is not None:
        whs = normalize_warehouses(warehouses)
    elif src_group is not None:
        whs = group_warehouses(cf)
    snap = _groups_snapshot()
    gid = "g" + str(snap["next"])
    snap["next"] = snap["next"] + 1
    snap["groups"][gid] = {"name": name, "base": base, "features": feats, "warehouses": whs}
    await _save_groups(snap, actor_id, {"scope": "group_create", "group": gid, "name": name, "base": base,
                                        "copy_from": cf or None})
    return gid


async def update_group(gid: str, actor_id: int, name: Any = None, features: dict[str, Any] | None = None,
                       reset_to_base: bool = False, warehouses: dict[str, Any] | None = None) -> None:
    await ensure_loaded(force=True)
    gid = str(gid)
    if gid not in (_CACHE.get("groups") or {}):
        raise ValueError("ไม่พบกลุ่มนี้ (อาจถูกลบไปแล้ว)")
    snap = _groups_snapshot()
    g = snap["groups"][gid]
    if name is not None:
        new_name = _clean_name(name)
        _check_unique(new_name, skip_gid=gid)
        g["name"] = new_name
    if reset_to_base:
        if g.get("base") in EDITABLE_ROLES:
            g["features"] = {f["key"]: bool(_role_effective(g["base"], f["key"])["allowed"])
                             for f in FEATURES if not f["locked"]}
        else:
            g["features"] = {f["key"]: False for f in FEATURES if not f["locked"]}
            g["warehouses"] = {}
    for k, v in (features or {}).items():
        f = FEATURE_BY_KEY.get(k)
        if f is None:
            raise ValueError("ไม่รู้จักเมนู " + str(k))
        if f["locked"]:
            raise ValueError("เมนูนี้ล็อกไว้เฉพาะผู้ดูแลระบบ แก้ไขไม่ได้")
        if not isinstance(v, bool):
            raise ValueError("ค่าสิทธิ์ต้องเป็น true/false")
        g["features"][k] = v
    if warehouses is not None:
        g["warehouses"] = normalize_warehouses(warehouses)
    await _save_groups(snap, actor_id, {"scope": "group_update", "group": gid, "name": g["name"],
                                        "features": features or {}, "warehouses": g.get("warehouses") or {},
                                        "reset_to_base": bool(reset_to_base)})

async def rename_builtin(role: str, name: Any, actor_id: int) -> None:
    await ensure_loaded(force=True)
    if role not in EDITABLE_ROLES:
        raise ValueError("เปลี่ยนชื่อได้เฉพาะกลุ่ม ฝ่ายขาย / พนักงานคลัง / ผู้ดูข้อมูล")
    snap = _groups_snapshot()
    if name is None or not str(name).strip() or " ".join(str(name).split()) == ROLE_LABELS[role]:
        snap["labels"].pop(role, None)
        new_name = ROLE_LABELS[role]
    else:
        new_name = _clean_name(name)
        _check_unique(new_name, skip_role=role)
        snap["labels"][role] = new_name
    await _save_groups(snap, actor_id, {"scope": "role_rename", "role": role, "name": new_name})


async def _write_user_group(uid: int, gid: str | None, actor_id: int) -> None:
    from app import db

    payload = json.dumps({"target_user_id": int(uid), "group": gid, "by": int(actor_id)}, ensure_ascii=False)
    await db.execute("INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                     (int(actor_id), payload, USER_GROUP_EVENT))


async def delete_group(gid: str, actor_id: int) -> list[int]:
    """Delete a custom group; its members go back to their base-role group."""
    await ensure_loaded(force=True)
    gid = str(gid)
    if gid not in (_CACHE.get("groups") or {}):
        raise ValueError("ไม่พบกลุ่มนี้ (อาจถูกลบไปแล้ว)")
    name = _CACHE["groups"][gid]["name"]
    members = [uid for uid, g in (_CACHE.get("user_groups") or {}).items() if g == gid]
    for uid in members:
        await _write_user_group(uid, None, actor_id)
    snap = _groups_snapshot()
    snap["groups"].pop(gid, None)
    await _save_groups(snap, actor_id, {"scope": "group_delete", "group": gid, "name": name,
                                        "moved_members": members})
    return members


async def assign_user_group(uid: int, gid: str | None, actor_id: int) -> None:
    await ensure_loaded(force=True)
    uid = int(uid)
    if gid is not None:
        gid = str(gid)
        if gid in ("", "none", "base"):
            gid = None
        elif gid not in (_CACHE.get("groups") or {}):
            raise ValueError("ไม่พบกลุ่มนี้ (อาจถูกลบไปแล้ว)")
    before = user_group_id(uid)
    await _write_user_group(uid, gid, actor_id)
    from app import db
    await db.write_audit(AUDIT_EVENT, int(actor_id), {"scope": "user_group", "target_user_id": uid,
                                                      "from": before, "to": gid})
    invalidate()
    await ensure_loaded(force=True)


def members_by_group() -> dict[str, list[int]]:
    out: dict[str, list[int]] = {gid: [] for gid in (_CACHE.get("groups") or {})}
    for uid, gid in (_CACHE.get("user_groups") or {}).items():
        if gid in out:
            out[gid].append(uid)
    return out


async def set_user_group_with_base(uid: int, gid: str | None, actor_id: int, role: str | None = None) -> None:
    """UO-40/UO-41: assign a custom group (without requiring a base role) or select a built-in group."""
    from app import db

    await ensure_loaded(force=True)
    if gid:
        resolved = resolve_group_ref(gid)
        if not resolved:
            raise ValueError("ไม่พบกลุ่มนี้ (อาจถูกลบไปแล้ว) กรุณาเลือกกลุ่มใหม่")
        gid = resolved
        # Keep the user's existing non-admin role (base-free custom groups do not depend on users.role).
        role = None
    else:
        gid = None
    await db.set_user_permission_group(int(uid), gid, int(actor_id), role)
    invalidate()
    await ensure_loaded(force=True)


def user_group_display(user: dict[str, Any]) -> str:
    if user.get("role") == "admin":
        return ROLE_LABELS["admin"]
    g = user_group(int(user["id"]))
    if g:
        return g["name"]
    return role_label(user.get("role"))


# ------------------------------------------------------------------ UO-41: per-group & per-user warehouse permissions
def user_wh_setting(uid: Any) -> dict[str, Any]:
    """Raw per-user warehouse override: {'mode': 'inherit'|'custom', 'warehouses': {...}}."""
    try:
        uid_i = int(uid)
    except Exception:
        return {"mode": "inherit", "warehouses": {}}
    cur = (_CACHE.get("user_warehouses") or {}).get(uid_i)
    if not cur or cur.get("mode") != "custom":
        return {"mode": "inherit", "warehouses": {}}
    return {"mode": "custom", "warehouses": {c: dict(a) for c, a in (cur.get("warehouses") or {}).items()}}


def has_custom_warehouse_scope(user: dict[str, Any] | None) -> bool:
    """True when warehouse visibility/actions are governed by custom group or per-user warehouse override."""
    if not user or user.get("role") == "admin":
        return False
    try:
        uid = int(user["id"])
    except Exception:
        return False
    if user_wh_setting(uid)["mode"] == "custom":
        return True
    return user_group(uid) is not None


def effective_warehouses(user: dict[str, Any] | None) -> dict[str, dict[str, bool]] | None:
    """Return {WH_CODE: {action: bool}} for users under custom warehouse scope, or None for legacy built-in roles."""
    if not user or user.get("role") == "admin":
        return None
    try:
        uid = int(user["id"])
    except Exception:
        return None
    uwh = user_wh_setting(uid)
    if uwh["mode"] == "custom":
        return uwh["warehouses"]
    g = user_group(uid)
    if g is not None:
        return {c: dict(a) for c, a in (g.get("warehouses") or {}).items()}
    return None


def visible_warehouse_codes(user: dict[str, Any] | None) -> set[str] | None:
    """Return set of uppercase warehouse codes where user has 'view', or None when using legacy built-in logic."""
    eff = effective_warehouses(user)
    if eff is None:
        return None
    return {code for code, acts in eff.items() if acts.get("view")}


def can_warehouse(user: dict[str, Any] | None, warehouse_code: str, action: str) -> bool | None:
    """Check per-warehouse action under custom scope. Returns None if user uses legacy built-in role logic."""
    eff = effective_warehouses(user)
    if eff is None:
        return None
    acts = eff.get(str(warehouse_code or "").strip().upper()) or {}
    if action == "adjust":
        return any(acts.values())
    return bool(acts.get(action, False))


async def save_user_warehouses(target_id: int, mode: str, warehouses: dict[str, Any] | None, actor_id: int) -> None:
    from app import db

    target_id = int(target_id)
    if mode not in ("inherit", "custom"):
        raise ValueError("โหมดสิทธิ์คลังต้องเป็น inherit หรือ custom")
    whs = normalize_warehouses(warehouses) if mode == "custom" else {}
    payload = json.dumps({"target_user_id": target_id, "mode": mode, "warehouses": whs, "by": int(actor_id)},
                         ensure_ascii=False)
    await db.execute("INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                     (int(actor_id), payload, USER_WH_EVENT))
    await db.write_audit(AUDIT_EVENT, int(actor_id),
                         {"scope": "user_warehouses", "target_user_id": target_id, "mode": mode, "warehouses": whs})
    invalidate()
    await ensure_loaded(force=True)
