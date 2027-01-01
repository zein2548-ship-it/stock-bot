"""Database access layer (psycopg v3 async pool) for PostgreSQL / Supabase."""
from __future__ import annotations
from decimal import Decimal

import json
import logging
import re
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

_pool: AsyncConnectionPool | None = None


async def open_pool(database_url: str, min_size: int = 1, max_size: int = 5) -> None:
    global _pool
    if _pool is None:
        # prepare_threshold=None keeps it compatible with Supabase transaction pooler (PgBouncer)
        _pool = AsyncConnectionPool(
            conninfo=database_url,
            min_size=min_size,
            max_size=max_size,
            open=False,
            kwargs={"row_factory": dict_row, "prepare_threshold": None},
        )
        await _pool.open(wait=False)


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def _get_pool() -> AsyncConnectionPool:
    if _pool is None:
        raise RuntimeError("Database pool is not initialised")
    return _pool


async def fetch_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
    async with _get_pool().connection() as conn:
        cur = await conn.execute(sql, params)
        return list(await cur.fetchall())


async def fetch_one(sql: str, params: Any = None) -> dict[str, Any] | None:
    async with _get_pool().connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchone()


async def execute(sql: str, params: Any = None) -> int:
    async with _get_pool().connection() as conn:
        cur = await conn.execute(sql, params)
        return cur.rowcount


async def ping() -> bool:
    try:
        row = await fetch_one("SELECT 1 AS ok")
        return bool(row and row["ok"] == 1)
    except Exception:  # pragma: no cover
        log.exception("database ping failed")
        return False


# ------------------------------------------------------------------ products / stock
_PRODUCT_SELECT = """
SELECT p.id, p.sku, p.barcode, p.name, p.brand, p.unit, p.sale_price, p.min_stock_level,
       COALESCE(img.thumbnail_url, img.image_url) AS thumbnail_url,
       img.image_url AS image_url
FROM products p
LEFT JOIN LATERAL (
    SELECT pi.image_url, pi.thumbnail_url
    FROM product_images pi
    WHERE pi.product_id = p.id
    ORDER BY pi.is_primary DESC, pi.sort_order ASC, pi.id ASC
    LIMIT 1
) img ON TRUE
"""


async def find_product_exact(query: str) -> dict[str, Any] | None:
    """Exact match on SKU (case-insensitive) or barcode."""
    q = query.strip()
    # UO-17: an exact barcode match wins over an exact SKU match
    return await fetch_one(
        _PRODUCT_SELECT + " WHERE p.is_active AND (upper(p.sku) = upper(%s) OR p.barcode = %s) "
        "ORDER BY (p.barcode = %s) DESC NULLS LAST, p.id LIMIT 1",
        (q, q, q),
    )


async def search_products(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Fuzzy search by SKU / name / keywords using ILIKE + pg_trgm similarity."""
    q = query.strip()
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    sql = f"""
    SELECT * FROM (
        {_PRODUCT_SELECT}
        WHERE p.is_active AND (
            p.sku ILIKE %(like)s ESCAPE '\\'
            OR p.name ILIKE %(like)s ESCAPE '\\'
            OR p.search_keywords ILIKE %(like)s ESCAPE '\\'
            OR p.barcode = %(q)s
            OR similarity(p.name, %(q)s) > 0.2
            OR word_similarity(%(q)s, p.name) > 0.4
            OR word_similarity(%(q)s, COALESCE(p.search_keywords, '')) > 0.4
        )
    ) s
    ORDER BY (upper(s.sku) = upper(%(q)s)) DESC,
             GREATEST(similarity(s.name, %(q)s), word_similarity(%(q)s, s.name),
                      word_similarity(%(q)s, s.sku)) DESC,
             s.sku
    LIMIT %(limit)s
    """
    return await fetch_all(sql, {"q": q, "like": like, "limit": limit})


async def get_product_by_sku(sku: str) -> dict[str, Any] | None:
    return await fetch_one(
        _PRODUCT_SELECT + " WHERE p.is_active AND upper(p.sku) = upper(%s) LIMIT 1", (sku.strip(),)
    )


QUARANTINE_WAREHOUSE_CODE = "WH-RTN"
QUARANTINE_WAREHOUSE_NAME = "คลังพักสินค้า (รอตรวจสอบ)"
QUARANTINE_WAREHOUSE_LOCATION = "พื้นที่พักรับคืน/ตรวจเช็คสินค้า"


def is_quarantine_warehouse(code: str | None) -> bool:
    return (code or "").strip().upper() == QUARANTINE_WAREHOUSE_CODE


async def ensure_quarantine_warehouse(conn: Any | None = None) -> dict[str, Any]:
    """Idempotently ensure the dedicated return quarantine warehouse exists (zero DB migrations)."""
    sql = """
        INSERT INTO warehouses (code, name, location, is_active)
        VALUES (%s, %s, %s, TRUE)
        ON CONFLICT (code) DO UPDATE SET is_active = TRUE
        RETURNING id, code, name
    """
    params = (QUARANTINE_WAREHOUSE_CODE, QUARANTINE_WAREHOUSE_NAME, QUARANTINE_WAREHOUSE_LOCATION)
    if conn is not None:
        cur = await conn.execute(sql, params)
        return dict(await cur.fetchone())
    async with _get_pool().connection() as c:
        async with c.transaction():
            cur = await c.execute(sql, params)
            return dict(await cur.fetchone())


async def get_stock_by_warehouse(product_id: int, include_quarantine: bool = False) -> list[dict[str, Any]]:
    """Stock of one product in every active sellable warehouse (quarantine excluded by default)."""
    q_filter = "" if include_quarantine else " AND upper(w.code) <> 'WH-RTN'"
    return await fetch_all(
        f"""
        SELECT w.id AS warehouse_id, w.code, w.name,
               COALESCE(i.on_hand_qty, 0)   AS on_hand_qty,
               COALESCE(i.reserved_qty, 0)  AS reserved_qty,
               COALESCE(i.incoming_qty, 0)  AS incoming_qty,
               COALESCE(i.available_qty, 0) AS available_qty
        FROM warehouses w
        LEFT JOIN inventory i ON i.warehouse_id = w.id AND i.product_id = %s
        WHERE w.is_active{q_filter}
        ORDER BY w.code
        """,
        (product_id,),
    )


async def get_warehouse_by_code(code: str) -> dict[str, Any] | None:
    return await fetch_one(
        "SELECT id, code, name FROM warehouses WHERE upper(code) = upper(%s) AND is_active", (code.strip(),)
    )


async def list_warehouses(include_quarantine: bool = False) -> list[dict[str, Any]]:
    if include_quarantine:
        return await fetch_all("SELECT id, code, name FROM warehouses WHERE is_active ORDER BY code")
    return await fetch_all(
        "SELECT id, code, name FROM warehouses WHERE is_active AND upper(code) <> 'WH-RTN' ORDER BY code"
    )


# ------------------------------------------------------------------ users / sessions
_USER_COLS = "id, username, email, password_hash, full_name, role, line_user_id, is_active"


async def get_user_by_username(username: str) -> dict[str, Any] | None:
    return await fetch_one(f"SELECT {_USER_COLS} FROM users WHERE lower(username) = lower(%s)", (username.strip(),))


async def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    return await fetch_one(f"SELECT {_USER_COLS} FROM users WHERE id = %s", (user_id,))


async def get_user_by_line_id(line_user_id: str) -> dict[str, Any] | None:
    return await fetch_one(
        f"SELECT {_USER_COLS} FROM users WHERE line_user_id = %s AND is_active", (line_user_id,)
    )


async def link_line_user(user_id: int, line_user_id: str) -> None:
    """Bind a LINE account to a user; the LINE account is detached from any other user first."""
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE users SET line_user_id = NULL, updated_at = NOW() WHERE line_user_id = %s AND id <> %s",
                (line_user_id, user_id),
            )
            await conn.execute(
                "UPDATE users SET line_user_id = %s, last_login_at = NOW(), updated_at = NOW() WHERE id = %s",
                (line_user_id, user_id),
            )


async def touch_last_login(user_id: int) -> None:
    await execute("UPDATE users SET last_login_at = NOW() WHERE id = %s", (user_id,))


async def update_password_hash(user_id: int, password_hash: str) -> None:
    await execute("UPDATE users SET password_hash = %s, updated_at = NOW() WHERE id = %s", (password_hash, user_id))


async def unlink_line_user(user_id: int) -> None:
    await execute("UPDATE users SET line_user_id = NULL, updated_at = NOW() WHERE id = %s", (user_id,))


async def create_session(
    user_id: int, token_hash: str, ttl_hours: int, platform: str = "line_liff", device_info: str | None = None
) -> None:
    await execute(
        """
        INSERT INTO user_sessions (user_id, token_hash, platform, device_info, expires_at)
        VALUES (%s, %s, %s, %s, NOW() + make_interval(hours => %s))
        """,
        (user_id, token_hash, platform, device_info, ttl_hours),
    )


async def get_session_user(token_hash: str) -> dict[str, Any] | None:
    return await fetch_one(
        """
        SELECT u.id, u.username, u.full_name, u.role, u.line_user_id, u.is_active
        FROM user_sessions s JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = %s AND s.revoked_at IS NULL AND s.expires_at > NOW() AND u.is_active
        """,
        (token_hash,),
    )


async def revoke_session(token_hash: str) -> int:
    return await execute(
        "UPDATE user_sessions SET revoked_at = NOW() WHERE token_hash = %s AND revoked_at IS NULL", (token_hash,)
    )


async def revoke_user_sessions(user_id: int) -> int:
    return await execute(
        "UPDATE user_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL", (user_id,)
    )


async def get_user_warehouse_permissions(user_id: int) -> list[dict[str, Any]]:
    return await fetch_all(
        """
        SELECT w.code, uw.can_deduct, uw.can_receive, uw.can_transfer
        FROM user_warehouses uw JOIN warehouses w ON w.id = uw.warehouse_id
        WHERE uw.user_id = %s ORDER BY w.code
        """,
        (user_id,),
    )


# ------------------------------------------------------------------ stock deduction
async def deduct_stock(
    user_id: int,
    sku: str,
    warehouse_code: str,
    qty: int,
    ref_no: str | None = None,
    note: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Atomically deduct stock (OUT) with row locking, idempotency, and per-warehouse can_deduct check.

    Implemented in Python transaction so live databases do not require a PL/pgSQL migration when
    enabling sales stock-out.
    """
    from psycopg.errors import UniqueViolation

    def _fail(msg: str, on_hand: int | None = None, avail: int | None = None,
              already_done: bool = False) -> dict[str, Any]:
        return {"success": False, "message": msg, "on_hand_after": on_hand,
                "available_after": avail, "already_done": already_done}

    try:
        qty_i = int(qty)
    except (TypeError, ValueError):
        return _fail("จำนวนต้องมากกว่า 0")
    if qty_i <= 0:
        return _fail("จำนวนต้องมากกว่า 0")

    sku_clean = str(sku or "").strip()
    wh_clean = str(warehouse_code or "").strip()
    if is_quarantine_warehouse(wh_clean):
        return _fail("ไม่สามารถตัดสต็อกขายจากคลังพักสินค้า (WH-RTN) ได้ กรุณาตรวจเช็คและโอนไปสต๊อกขายก่อน")
    ref_clean = (str(ref_no).strip() if ref_no is not None else "") or None
    note_clean = (str(note).strip() if note is not None else "") or None
    key_clean = (str(idempotency_key).strip() if idempotency_key is not None else "") or None

    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "SELECT role FROM users WHERE id = %s AND is_active = TRUE", (user_id,)
                )
                u = await cur.fetchone()
                if not u:
                    return _fail("ไม่พบบัญชีผู้ใช้หรือบัญชีถูกระงับ")
                role = u["role"]
                from app import permissions as _perm

                await _perm.ensure_loaded(conn=conn)
                if not _perm.can({"id": int(user_id), "role": role, "is_active": True}, "stock.deduct"):
                    return _fail("บัญชีนี้ไม่มีสิทธิ์ตัดสต็อก")

                cur = await conn.execute(
                    "SELECT id FROM products WHERE upper(sku) = upper(%s) AND is_active = TRUE",
                    (sku_clean,),
                )
                prod = await cur.fetchone()
                if not prod:
                    return _fail(f"ไม่พบรหัสสินค้า {sku}")
                product_id = int(prod["id"])

                cur = await conn.execute(
                    "SELECT id FROM warehouses WHERE upper(code) = upper(%s) AND is_active = TRUE",
                    (wh_clean,),
                )
                wh = await cur.fetchone()
                if not wh:
                    return _fail(f"ไม่พบรหัสคลัง {warehouse_code}")
                warehouse_id = int(wh["id"])

                if role != "admin":
                    cw = _perm.can_warehouse({"id": int(user_id), "role": role, "is_active": True}, wh_clean, "deduct")
                    if cw is not None:
                        if not cw:
                            return _fail(f"คุณไม่มีสิทธิ์ตัดสต็อกคลัง {warehouse_code}")
                    else:
                        cur = await conn.execute(
                            "SELECT can_deduct FROM user_warehouses WHERE user_id = %s AND warehouse_id = %s",
                            (user_id, warehouse_id),
                        )
                        perm = await cur.fetchone()
                        extra = role not in ("admin", "warehouse", "sales")
                        if not perm or not (extra or perm["can_deduct"]):
                            return _fail(f"คุณไม่มีสิทธิ์ตัดสต็อกคลัง {warehouse_code}")

                cur = await conn.execute(
                    "SELECT on_hand_qty, reserved_qty FROM inventory "
                    "WHERE product_id = %s AND warehouse_id = %s FOR UPDATE",
                    (product_id, warehouse_id),
                )
                inv = await cur.fetchone()
                if not inv:
                    return _fail(f"ยังไม่มีรายการสต็อกสินค้านี้ในคลัง {warehouse_code}")
                on_hand = int(inv["on_hand_qty"])
                reserved = int(inv["reserved_qty"])

                if key_clean:
                    cur = await conn.execute(
                        "SELECT product_id, warehouse_id FROM stock_movements WHERE idempotency_key = %s",
                        (key_clean,),
                    )
                    prev = await cur.fetchone()
                    if prev:
                        if int(prev["product_id"]) == product_id and int(prev["warehouse_id"]) == warehouse_id:
                            return {"success": True, "message": "รายการนี้ถูกตัดสต็อกไปแล้วก่อนหน้านี้",
                                    "on_hand_after": on_hand, "available_after": on_hand - reserved,
                                    "already_done": True}
                        return _fail("รหัสกันซ้ำนี้ถูกใช้กับรายการอื่นแล้ว", already_done=True)

                avail = on_hand - reserved
                if avail < qty_i:
                    return _fail(f"สต็อกพร้อมขายไม่พอ (เหลือ {avail})", on_hand=on_hand, avail=avail)

                await conn.execute(
                    "UPDATE inventory SET on_hand_qty = on_hand_qty - %s, updated_at = NOW() "
                    "WHERE product_id = %s AND warehouse_id = %s",
                    (qty_i, product_id, warehouse_id),
                )
                await conn.execute(
                    """
                    INSERT INTO stock_movements (
                        product_id, warehouse_id, movement_type, qty_change,
                        ref_no, note, created_by, idempotency_key
                    ) VALUES (%s, %s, 'OUT', %s, %s, %s, %s, %s)
                    """,
                    (product_id, warehouse_id, -qty_i, ref_clean, note_clean, user_id, key_clean),
                )
                after = on_hand - qty_i
                return {"success": True, "message": "ตัดสต็อกเรียบร้อย",
                        "on_hand_after": after, "available_after": after - reserved,
                        "already_done": False}
    except UniqueViolation:
        return _fail("รายการนี้กำลังถูกประมวลผลหรือถูกตัดไปแล้ว", already_done=True)


# ------------------------------------------------------------------ logs
async def log_chat(
    raw_query: str,
    user_id: int | None = None,
    line_user_id: str | None = None,
    matched_product_id: int | None = None,
    response_type: str | None = None,
) -> None:
    try:
        await execute(
            """
            INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, matched_product_id, response_type)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (user_id, line_user_id, raw_query[:2000], matched_product_id, response_type),
        )
    except Exception:  # logging must never break the bot reply
        log.exception("failed to write chatbot_logs")


# ------------------------------------------------------------------ admin: user management
class AdminUserError(Exception):
    """Raised by admin user helpers for expected conflicts / invalid input.

    code is one of: duplicate_username, duplicate_email, unknown_warehouse, not_found
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


ALLOWED_ROLES = ("admin", "warehouse", "sales", "viewer")

# Never select password_hash / raw line_user_id here: only a boolean "line_linked".
_ADMIN_USER_SELECT = """
SELECT u.id, u.username, u.email, u.full_name, u.role, u.is_active,
       (u.line_user_id IS NOT NULL) AS line_linked,
       u.last_login_at, u.created_at, u.updated_at,
       COALESCE((
           SELECT array_agg(w.code ORDER BY w.code)
           FROM user_warehouses uw JOIN warehouses w ON w.id = uw.warehouse_id
           WHERE uw.user_id = u.id
       ), '{}') AS warehouse_codes
FROM users u
"""


async def list_users_with_warehouses() -> list[dict[str, Any]]:
    return await fetch_all(_ADMIN_USER_SELECT + " ORDER BY u.is_active DESC, lower(u.username)")


async def get_admin_user(user_id: int) -> dict[str, Any] | None:
    return await fetch_one(_ADMIN_USER_SELECT + " WHERE u.id = %s", (user_id,))


def _clean_codes(warehouse_codes: list[str] | None) -> list[str]:
    out: list[str] = []
    for c in warehouse_codes or []:
        c = str(c).strip().upper()
        if c and c not in out:
            out.append(c)
    return out


async def _warehouse_ids_for_codes(conn: Any, codes: list[str]) -> list[int]:
    """Resolve active warehouse codes to ids; raise AdminUserError for unknown codes."""
    if not codes:
        return []
    cur = await conn.execute(
        "SELECT id, code FROM warehouses WHERE is_active AND upper(code) = ANY(%s)", (codes,)
    )
    rows = await cur.fetchall()
    found = {str(r["code"]).upper(): int(r["id"]) for r in rows}
    missing = [c for c in codes if c not in found]
    if missing:
        raise AdminUserError("unknown_warehouse", "ไม่พบคลัง: " + ", ".join(missing))
    return [found[c] for c in codes]


async def _replace_user_warehouses(conn: Any, user_id: int, role: str, codes: list[str]) -> None:
    """Warehouse rows apply to 'warehouse' (deduct+receive) and 'sales' (deduct only); other roles get cleared."""
    await conn.execute("DELETE FROM user_warehouses WHERE user_id = %s", (user_id,))
    if role not in ("warehouse", "sales"):
        return
    can_receive = (role == "warehouse")
    for wid in await _warehouse_ids_for_codes(conn, codes):
        await conn.execute(
            """
            INSERT INTO user_warehouses (user_id, warehouse_id, can_deduct, can_receive, can_transfer)
            VALUES (%s, %s, TRUE, %s, FALSE)
            ON CONFLICT (user_id, warehouse_id)
            DO UPDATE SET can_deduct = TRUE, can_receive = EXCLUDED.can_receive, can_transfer = FALSE
            """,
            (user_id, wid, can_receive),
        )


def _duplicate_error(exc: Exception) -> AdminUserError:
    name = str(getattr(getattr(exc, "diag", None), "constraint_name", "") or "")
    if "email" in name:
        return AdminUserError("duplicate_email", "อีเมลนี้มีผู้ใช้อื่นใช้แล้ว")
    return AdminUserError("duplicate_username", "ชื่อผู้ใช้นี้มีอยู่แล้ว")


async def _store_permission_group(conn: Any, user_id: int, gid: str | None, actor_id: int, role: str) -> None:
    """Store a user's custom permission group inside the caller's transaction."""
    import json
    from app import permissions

    gid = gid or None
    if gid is not None:
        if role == "admin":
            raise AdminUserError("invalid_group", "ผู้ดูแลระบบ (admin) มีสิทธิ์เต็มเสมอ ไม่ต้องกำหนดกลุ่ม")
        cur = await conn.execute(
            "SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 1",
            (permissions.GROUPS_EVENT,))
        row = await cur.fetchone()
        data = (permissions._parse(row["raw_query"]) or {}) if row else {}
        if gid not in (data.get("groups") or {}):
            raise AdminUserError("invalid_group", "ไม่พบกลุ่มนี้ (อาจถูกลบไปแล้ว) กรุณาเลือกกลุ่มใหม่")
    cur = await conn.execute(
        "SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC",
        (permissions.USER_GROUP_EVENT,))
    before = None
    for row in await cur.fetchall():
        d = permissions._parse(row["raw_query"]) or {}
        try:
            if int(d.get("target_user_id")) == int(user_id):
                before = d.get("group") or None
                break
        except (TypeError, ValueError):
            continue
    if before == gid:
        return
    payload = json.dumps({"target_user_id": int(user_id), "group": gid, "by": int(actor_id)}, ensure_ascii=False)
    await conn.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (int(actor_id), payload, permissions.USER_GROUP_EVENT))
    audit = json.dumps({"scope": "user_group", "target_user_id": int(user_id), "from": before, "to": gid},
                       ensure_ascii=False)
    await conn.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (int(actor_id), audit, permissions.AUDIT_EVENT))


async def set_user_permission_group(user_id: int, gid: str | None, actor_id: int,
                                    new_role: str | None = None) -> None:
    """Assign a group and, when requested, change the base role atomically (non-admin users only)."""
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("SELECT role FROM users WHERE id = %s FOR UPDATE", (int(user_id),))
            row = await cur.fetchone()
            if not row:
                raise ValueError("ไม่พบผู้ใช้นี้")
            old_role = row["role"]
            if old_role == "admin":
                raise ValueError("ผู้ดูแลระบบ (admin) มีสิทธิ์เต็มเสมอ ไม่ต้องกำหนดกลุ่ม")
            role = new_role or old_role
            if role not in ("sales", "warehouse", "viewer"):
                raise ValueError("ตำแหน่งไม่ถูกต้อง")
            if gid:
                import json
                cur = await conn.execute(
                    "SELECT raw_query FROM chatbot_logs WHERE response_type = 'perm_groups_cfg' ORDER BY id DESC LIMIT 1")
                grow = await cur.fetchone()
                g = ((json.loads(grow["raw_query"]).get("groups") or {}).get(gid)) if grow else None
                if not g:
                    raise ValueError("ไม่พบกลุ่มนี้ (อาจถูกลบไปแล้ว) กรุณาเลือกกลุ่มใหม่")
            try:
                await _store_permission_group(conn, int(user_id), gid, int(actor_id), role)
            except AdminUserError as exc:
                raise ValueError(exc.message) from exc
            if role != old_role:
                await conn.execute("UPDATE users SET role = %s, updated_at = NOW() WHERE id = %s",
                                   (role, int(user_id)))
                if role in ("sales", "warehouse"):
                    await conn.execute("UPDATE user_warehouses SET can_receive = %s WHERE user_id = %s",
                                       (role == "warehouse", int(user_id)))
                else:
                    await conn.execute("DELETE FROM user_warehouses WHERE user_id = %s", (int(user_id),))


async def create_user(
    username: str,
    email: str | None,
    password_hash: str,
    full_name: str,
    role: str,
    warehouse_codes: list[str] | None = None,
    permission_change: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Insert a user (+ warehouse permissions for role 'warehouse') in one transaction."""
    from psycopg.errors import UniqueViolation

    username = username.strip()
    email = (email or "").strip() or None
    codes = _clean_codes(warehouse_codes) if role in ("warehouse", "sales") else []
    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "SELECT id FROM users WHERE lower(username) = lower(%s)", (username,)
                )
                if await cur.fetchone():
                    raise AdminUserError("duplicate_username", "ชื่อผู้ใช้นี้มีอยู่แล้ว")
                if email:
                    cur = await conn.execute(
                        "SELECT id FROM users WHERE lower(email) = lower(%s)", (email,)
                    )
                    if await cur.fetchone():
                        raise AdminUserError("duplicate_email", "อีเมลนี้มีผู้ใช้อื่นใช้แล้ว")
                if role in ("warehouse", "sales"):
                    await _warehouse_ids_for_codes(conn, codes)  # validate before insert
                cur = await conn.execute(
                    """
                    INSERT INTO users (username, email, password_hash, full_name, role)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (username, email, password_hash, full_name.strip(), role),
                )
                row = await cur.fetchone()
                user_id = int(row["id"])
                await _replace_user_warehouses(conn, user_id, role, codes)
                if permission_change is not None and permission_change.get("group"):
                    await _store_permission_group(conn, user_id, permission_change["group"],
                                                  int(permission_change["actor"]), role)
    except UniqueViolation as exc:
        raise _duplicate_error(exc) from exc
    return (await get_admin_user(user_id)) or {"id": user_id}


async def update_user(
    user_id: int,
    full_name: str,
    email: str | None,
    role: str,
    warehouse_codes: list[str] | None = None,
    permission_change: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Update profile fields/role and replace warehouse assignments in one transaction."""
    from psycopg.errors import UniqueViolation

    email = (email or "").strip() or None
    codes = _clean_codes(warehouse_codes) if role in ("warehouse", "sales") else []
    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("SELECT id, role FROM users WHERE id = %s FOR UPDATE", (user_id,))
                old_user = await cur.fetchone()
                if not old_user:
                    raise AdminUserError("not_found", "ไม่พบผู้ใช้นี้")
                if email:
                    cur = await conn.execute(
                        "SELECT id FROM users WHERE lower(email) = lower(%s) AND id <> %s", (email, user_id)
                    )
                    if await cur.fetchone():
                        raise AdminUserError("duplicate_email", "อีเมลนี้มีผู้ใช้อื่นใช้แล้ว")
                if role in ("warehouse", "sales"):
                    await _warehouse_ids_for_codes(conn, codes)
                await conn.execute(
                    "UPDATE users SET full_name = %s, email = %s, role = %s, updated_at = NOW() WHERE id = %s",
                    (full_name.strip(), email, role, user_id),
                )
                await _replace_user_warehouses(conn, user_id, role, codes)
                if permission_change is not None:
                    actor = int(permission_change["actor"])
                    if permission_change.get("specified"):
                        await _store_permission_group(conn, user_id, permission_change.get("group"), actor, role)
                    elif old_user["role"] != role or role == "admin":
                        await _store_permission_group(conn, user_id, None, actor, role)
    except UniqueViolation as exc:
        raise _duplicate_error(exc) from exc
    return (await get_admin_user(user_id)) or {"id": user_id}


async def set_user_active(user_id: int, is_active: bool) -> dict[str, Any] | None:
    """Enable/disable a user.

    Disabling revokes all active sessions immediately. line_user_id is kept so the audit
    trail shows which LINE account was linked; access is still blocked because
    get_user_by_line_id / get_session_user / get_web_session_user all require is_active.
    Re-enabling restores the previous LINE link (the user does not need to log in via LIFF again),
    but old sessions stay revoked.
    """
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                "UPDATE users SET is_active = %s, updated_at = NOW() WHERE id = %s RETURNING id",
                (bool(is_active), user_id),
            )
            if not await cur.fetchone():
                return None
            if not is_active:
                await conn.execute(
                    "UPDATE user_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL",
                    (user_id,),
                )
    return await get_admin_user(user_id)


async def reset_user_password(user_id: int, password_hash: str) -> dict[str, Any] | None:
    """Set a new password hash and revoke all of that user's active sessions."""
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                "UPDATE users SET password_hash = %s, updated_at = NOW() WHERE id = %s RETURNING id",
                (password_hash, user_id),
            )
            if not await cur.fetchone():
                return None
            await conn.execute(
                "UPDATE user_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL",
                (user_id,),
            )
    return await get_admin_user(user_id)


async def get_web_session_user(token_hash: str) -> dict[str, Any] | None:
    """Active user of a valid (non-revoked, non-expired) web-platform session."""
    return await fetch_one(
        """
        SELECT u.id, u.username, u.full_name, u.role, u.is_active
        FROM user_sessions s JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = %s AND s.platform = 'web'
          AND s.revoked_at IS NULL AND s.expires_at > NOW() AND u.is_active
        """,
        (token_hash,),
    )


# ------------------------------------------------------------------ stock receive (IN) / adjust (ADJUST) / history
MAX_STOCK_QTY = 1_000_000


def _stock_fail(message: str, **extra: Any) -> dict[str, Any]:
    base = {"success": False, "message": message, "on_hand_before": None, "on_hand_after": None,
            "available_after": None, "already_done": False, "movement_id": None}
    base.update(extra)
    return base


def _clean_idem_key(key: str | None) -> str | None:
    key = (key or "").strip()
    return key[:128] or None


async def _movement_by_key(conn: Any, key: str) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT m.id, m.movement_type, m.qty_change, m.ref_no, p.sku, w.code AS warehouse_code,
               COALESCE(i.on_hand_qty, 0) AS on_hand, COALESCE(i.available_qty, 0) AS available
        FROM stock_movements m
        JOIN products p ON p.id = m.product_id
        JOIN warehouses w ON w.id = m.warehouse_id
        LEFT JOIN inventory i ON i.product_id = m.product_id AND i.warehouse_id = m.warehouse_id
        WHERE m.idempotency_key = %s
        """,
        (key,),
    )
    return await cur.fetchone()


def _already_done_result(prev: dict[str, Any], movement_type: str) -> dict[str, Any]:
    if prev["movement_type"] != movement_type:
        return _stock_fail("รหัสกันทำซ้ำนี้ถูกใช้กับรายการประเภทอื่นแล้ว", qty_change=None)
    after = int(prev["on_hand"])
    change = int(prev["qty_change"])
    return {
        "success": True,
        "message": "รายการนี้ถูกบันทึกไปแล้วก่อนหน้านี้ (ไม่บันทึกซ้ำ)",
        "on_hand_before": after - change,
        "on_hand_after": after,
        "available_after": int(prev["available"]),
        "already_done": True,
        "movement_id": int(prev["id"]),
        "qty_change": change,
        "sku": prev["sku"],
        "warehouse_code": prev["warehouse_code"],
        "ref_no": prev["ref_no"],
    }


async def _lock_inventory(conn: Any, product_id: int, warehouse_id: int) -> tuple[int, int]:
    """Ensure the inventory row exists, then lock it (SELECT ... FOR UPDATE). Returns (on_hand, reserved)."""
    await conn.execute(
        """
        INSERT INTO inventory (product_id, warehouse_id, on_hand_qty, reserved_qty, incoming_qty)
        VALUES (%s, %s, 0, 0, 0)
        ON CONFLICT (product_id, warehouse_id) DO NOTHING
        """,
        (product_id, warehouse_id),
    )
    cur = await conn.execute(
        "SELECT on_hand_qty, reserved_qty FROM inventory WHERE product_id = %s AND warehouse_id = %s FOR UPDATE",
        (product_id, warehouse_id),
    )
    row = await cur.fetchone()
    return int(row["on_hand_qty"]), int(row["reserved_qty"])


async def _resolve_stock_target(
    conn: Any, user_id: int, sku: str, warehouse_code: str, movement_type: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Check user/permission/product/warehouse. Returns (error_result, target)."""
    cur = await conn.execute("SELECT role FROM users WHERE id = %s AND is_active = TRUE", (user_id,))
    u = await cur.fetchone()
    if not u:
        return _stock_fail("ไม่พบบัญชีผู้ใช้หรือบัญชีถูกปิดใช้งาน"), None
    role = u["role"]
    from app import permissions as _perm

    await _perm.ensure_loaded(conn=conn)
    _pu = {"id": int(user_id), "role": role, "is_active": True}
    if movement_type == "ADJUST":
        if not _perm.can(_pu, "stock.adjust"):
            return _stock_fail("การปรับยอดทำได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น"), None
    elif not _perm.can(_pu, "stock.receive"):
        return _stock_fail("บัญชีนี้ไม่มีสิทธิ์รับเข้าสต็อก"), None

    cur = await conn.execute(
        "SELECT id, sku, name, unit FROM products WHERE upper(sku) = upper(%s) AND is_active = TRUE",
        ((sku or "").strip(),),
    )
    product = await cur.fetchone()
    if not product:
        return _stock_fail(f"ไม่พบรหัสสินค้า {sku}"), None
    cur = await conn.execute(
        "SELECT id, code, name FROM warehouses WHERE upper(code) = upper(%s) AND is_active = TRUE",
        ((warehouse_code or "").strip(),),
    )
    wh = await cur.fetchone()
    if not wh:
        return _stock_fail(f"ไม่พบรหัสคลัง {warehouse_code}"), None

    if movement_type == "ADJUST" and role != "admin":
        cw = _perm.can_warehouse(_pu, wh["code"], "adjust")
        if cw is not None:
            if not cw:
                return _stock_fail(f"คุณไม่มีสิทธิ์ปรับยอดใน{wh['name']} ({wh['code']})"), None
        else:
            cur = await conn.execute(
                "SELECT 1 FROM user_warehouses WHERE user_id = %s AND warehouse_id = %s", (user_id, wh["id"]))
            if not await cur.fetchone():
                return _stock_fail(f"คุณไม่มีสิทธิ์ปรับยอดใน{wh['name']} ({wh['code']})"), None
    if movement_type == "IN" and role != "admin":
        cw = _perm.can_warehouse(_pu, wh["code"], "receive")
        if cw is not None:
            if not cw:
                return _stock_fail(f"คุณไม่มีสิทธิ์รับเข้าสต็อกใน{wh['name']} ({wh['code']})"), None
        else:
            cur = await conn.execute(
                "SELECT can_receive FROM user_warehouses WHERE user_id = %s AND warehouse_id = %s",
                (user_id, wh["id"]),
            )
            perm = await cur.fetchone()
            extra = role not in ("admin", "warehouse")
            if not perm or not (extra or perm["can_receive"]):
                return _stock_fail(f"คุณไม่มีสิทธิ์รับเข้าสต็อกใน{wh['name']} ({wh['code']})"), None
    return None, {"product": product, "warehouse": wh}


async def _apply_stock_change(
    *,
    movement_type: str,
    user_id: int,
    sku: str,
    warehouse_code: str,
    value: int,
    ref_no: str,
    note: str | None,
    idempotency_key: str | None,
) -> dict[str, Any]:
    from psycopg.errors import UniqueViolation

    ref_no = (ref_no or "").strip()
    if not ref_no:
        return _stock_fail("กรุณาระบุเลขที่เอกสาร (ref_no)", qty_change=None)
    if len(ref_no) > 64:
        return _stock_fail("เลขที่เอกสารยาวเกิน 64 ตัวอักษร", qty_change=None)
    note = (note or "").strip() or None
    if note and len(note) > 500:
        note = note[:500]
    key = _clean_idem_key(idempotency_key)

    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                err, target = await _resolve_stock_target(conn, user_id, sku, warehouse_code, movement_type)
                if err:
                    err["qty_change"] = None
                    return err
                product, wh = target["product"], target["warehouse"]

                if key:
                    prev = await _movement_by_key(conn, key)
                    if prev:
                        return _already_done_result(prev, movement_type)

                before, reserved = await _lock_inventory(conn, product["id"], wh["id"])

                # Re-check after acquiring the row lock: a concurrent request with the same key
                # may have committed while we were waiting for the lock.
                if key:
                    prev = await _movement_by_key(conn, key)
                    if prev:
                        return _already_done_result(prev, movement_type)

                if movement_type == "IN":
                    after = before + value
                    if after > MAX_STOCK_QTY * 10:
                        return _stock_fail("ยอดคงเหลือหลังรับเข้าสูงเกินกว่าที่ระบบรองรับ", qty_change=None)
                    change = value
                    message = "รับเข้าสต็อกเรียบร้อย"
                else:
                    after = value
                    if after < reserved:
                        return _stock_fail(
                            f"ปรับยอดไม่ได้: ยอดใหม่ {after} น้อยกว่ายอดที่ถูกจองไว้ {reserved} "
                            f"(คงเหลือปัจจุบัน {before}) กรุณายกเลิกการจองก่อน หรือระบุยอดใหม่อย่างน้อย {reserved}",
                            on_hand_before=before, qty_change=None,
                        )
                    change = after - before
                    if change == 0:
                        return {
                            "success": True,
                            "message": "ยอดคงเหลือตรงกับที่ระบุอยู่แล้ว ไม่มีการเปลี่ยนแปลง",
                            "on_hand_before": before,
                            "on_hand_after": before,
                            "available_after": before - reserved,
                            "already_done": False,
                            "movement_id": None,
                            "qty_change": 0,
                            "unchanged": True,
                            "sku": product["sku"],
                            "warehouse_code": wh["code"],
                            "ref_no": ref_no,
                        }
                    if note is None:
                        note = f"ปรับจาก {before} เป็น {after}"
                    message = "ปรับยอดสต็อกเรียบร้อย"

                await conn.execute(
                    "UPDATE inventory SET on_hand_qty = %s, updated_at = NOW() "
                    "WHERE product_id = %s AND warehouse_id = %s",
                    (after, product["id"], wh["id"]),
                )
                cur = await conn.execute(
                    """
                    INSERT INTO stock_movements (
                        product_id, warehouse_id, movement_type, qty_change,
                        ref_no, note, created_by, idempotency_key
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (product["id"], wh["id"], movement_type, change, ref_no, note, user_id, key),
                )
                mv = await cur.fetchone()
    except UniqueViolation:
        # concurrent request with the same idempotency key won the race; ours was rolled back
        if key:
            prev = await fetch_one_movement(key)
            if prev:
                return _already_done_result(prev, movement_type)
        return _stock_fail("รายการนี้กำลังถูกประมวลผล กรุณาลองใหม่อีกครั้ง", qty_change=None)

    return {
        "success": True,
        "message": message,
        "on_hand_before": before,
        "on_hand_after": after,
        "available_after": after - reserved,
        "already_done": False,
        "movement_id": int(mv["id"]),
        "qty_change": change,
        "unchanged": False,
        "sku": product["sku"],
        "warehouse_code": wh["code"],
        "ref_no": ref_no,
    }


async def fetch_one_movement(key: str) -> dict[str, Any] | None:
    async with _get_pool().connection() as conn:
        return await _movement_by_key(conn, key)


async def receive_stock(
    user_id: int,
    sku: str,
    warehouse_code: str,
    qty: int,
    ref_no: str,
    note: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Atomically add qty to on_hand and log an 'IN' movement (idempotent by idempotency_key)."""
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        return _stock_fail("จำนวนรับเข้าต้องเป็นจำนวนเต็ม", qty_change=None)
    if qty <= 0:
        return _stock_fail("จำนวนรับเข้าต้องมากกว่า 0", qty_change=None)
    if qty > MAX_STOCK_QTY:
        return _stock_fail("จำนวนมากเกินไป", qty_change=None)
    return await _apply_stock_change(movement_type="IN", user_id=user_id, sku=sku, warehouse_code=warehouse_code,
                                     value=qty, ref_no=ref_no, note=note, idempotency_key=idempotency_key)


async def adjust_stock(
    user_id: int,
    sku: str,
    warehouse_code: str,
    new_on_hand: int,
    ref_no: str,
    note: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Atomically set on_hand to the counted value and log an 'ADJUST' movement (admin only)."""
    try:
        new_on_hand = int(new_on_hand)
    except (TypeError, ValueError):
        return _stock_fail("ยอดใหม่ต้องเป็นจำนวนเต็ม", qty_change=None)
    if new_on_hand < 0:
        return _stock_fail("ยอดใหม่ต้องไม่ติดลบ", qty_change=None)
    if new_on_hand > MAX_STOCK_QTY:
        return _stock_fail("จำนวนมากเกินไป", qty_change=None)
    return await _apply_stock_change(movement_type="ADJUST", user_id=user_id, sku=sku, warehouse_code=warehouse_code,
                                     value=new_on_hand, ref_no=ref_no, note=note, idempotency_key=idempotency_key)


def _like_pattern(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _clamp_limit(limit: int, default: int = 100, maximum: int = 500) -> int:
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(limit, maximum))


async def list_products_for_stock(search: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"limit": _clamp_limit(limit, maximum=1000)}
    where = "p.is_active"
    if search and search.strip():
        where += " AND (p.sku ILIKE %(like)s ESCAPE '\\' OR p.name ILIKE %(like)s ESCAPE '\\' OR p.barcode = %(q)s)"
        params["like"] = _like_pattern(search.strip())
        params["q"] = search.strip()
    return await fetch_all(
        f"SELECT p.id, p.sku, p.name, p.unit FROM products p WHERE {where} ORDER BY p.sku LIMIT %(limit)s", params
    )


async def list_inventory_items(
    search: str | None = None, warehouse_code: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    """Every active product x active warehouse; missing inventory rows show 0."""
    params: dict[str, Any] = {"limit": _clamp_limit(limit, maximum=2000)}
    conds = ["p.is_active", "w.is_active"]
    if search and search.strip():
        conds.append("(p.sku ILIKE %(like)s ESCAPE '\\' OR p.name ILIKE %(like)s ESCAPE '\\' OR p.barcode = %(q)s)")
        params["like"] = _like_pattern(search.strip())
        params["q"] = search.strip()
    if warehouse_code and warehouse_code.strip():
        conds.append("upper(w.code) = upper(%(wh)s)")
        params["wh"] = warehouse_code.strip()
    return await fetch_all(
        f"""
        SELECT p.id AS product_id, p.sku, p.name, p.unit, p.min_stock_level,
               w.code AS warehouse_code, w.name AS warehouse_name,
               COALESCE(i.on_hand_qty, 0)   AS on_hand_qty,
               COALESCE(i.reserved_qty, 0)  AS reserved_qty,
               COALESCE(i.incoming_qty, 0)  AS incoming_qty,
               COALESCE(i.available_qty, 0) AS available_qty,
               (i.id IS NOT NULL) AS has_inventory_row,
               EXISTS (SELECT 1 FROM product_images pi WHERE pi.product_id = p.id) AS has_image,
               i.updated_at
        FROM products p
        CROSS JOIN warehouses w
        LEFT JOIN inventory i ON i.product_id = p.id AND i.warehouse_id = w.id
        WHERE {" AND ".join(conds)}
        ORDER BY p.sku, w.code
        LIMIT %(limit)s
        """,
        params,
    )


MOVEMENT_TYPES = ("IN", "OUT", "ADJUST", "RESERVE", "RELEASE", "TRANSFER")


async def list_stock_movements(
    search: str | None = None,
    warehouse_code: str | None = None,
    movement_type: str | None = None,
    ref_no: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"limit": _clamp_limit(limit, maximum=1000)}
    conds = ["TRUE"]
    if search and search.strip():
        conds.append("(p.sku ILIKE %(like)s ESCAPE '\\' OR p.name ILIKE %(like)s ESCAPE '\\' "
                     "OR m.ref_no ILIKE %(like)s ESCAPE '\\')")
        params["like"] = _like_pattern(search.strip())
    if warehouse_code and warehouse_code.strip():
        conds.append("upper(w.code) = upper(%(wh)s)")
        params["wh"] = warehouse_code.strip()
    if movement_type and movement_type.strip():
        conds.append("m.movement_type = %(mt)s")
        params["mt"] = movement_type.strip().upper()
    if ref_no and ref_no.strip():
        conds.append("m.ref_no ILIKE %(ref)s ESCAPE '\\'")
        params["ref"] = _like_pattern(ref_no.strip())
    return await fetch_all(
        f"""
        SELECT m.id, m.created_at, m.movement_type, m.qty_change, m.ref_no, m.note,
               p.sku, p.name AS product_name, p.unit,
               w.code AS warehouse_code, w.name AS warehouse_name,
               u.username, u.full_name
        FROM stock_movements m
        JOIN products p ON p.id = m.product_id
        JOIN warehouses w ON w.id = m.warehouse_id
        JOIN users u ON u.id = m.created_by
        WHERE {" AND ".join(conds)}
        ORDER BY m.created_at DESC, m.id DESC
        LIMIT %(limit)s
        """,
        params,
    )


# ------------------------------------------------------------------ admin: product master + images
class CatalogError(Exception):
    """Expected product/category/image errors. code: duplicate_sku, duplicate_barcode, not_found, bad_category, bad_url."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def list_categories() -> list[dict[str, Any]]:
    return await fetch_all(
        """
        SELECT c.id, c.name, c.parent_id,
               (SELECT count(*) FROM products p WHERE p.category_id = c.id) AS product_count
        FROM categories c ORDER BY lower(c.name), c.id
        """
    )


async def create_category(
    name: str,
    *,
    actor: dict[str, Any] | None = None,
    reject_duplicate: bool = False,
) -> dict[str, Any]:
    """Create a category, or return the existing one (or raise ValueError if reject_duplicate=True)."""
    name = " ".join((name or "").split())[:150]
    if not name:
        raise ValueError("กรุณาระบุชื่อหมวดหมู่")
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('categories:' || lower(%s)))", (name,))
            cur = await conn.execute(
                "SELECT id, name, parent_id FROM categories WHERE lower(name) = lower(%s) ORDER BY id LIMIT 1", (name,)
            )
            row = await cur.fetchone()
            if row:
                if reject_duplicate:
                    raise ValueError(f'มีหมวดหมู่ชื่อ "{row["name"]}" อยู่แล้ว')
                return {**row, "created": False}
            cur = await conn.execute(
                "INSERT INTO categories (name) VALUES (%s) RETURNING id, name, parent_id", (name,)
            )
            row = await cur.fetchone()
            if actor is not None:
                await conn.execute(
                    "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
                    (
                        actor.get("id"),
                        actor.get("line_user_id"),
                        json.dumps({"action": "category_create", "category_id": int(row["id"]), "name": row["name"]}, ensure_ascii=False),
                        "category_audit",
                    ),
                )
            return {**row, "created": True}


async def rename_category(category_id: int, new_name: str, actor: dict[str, Any] | None = None) -> dict[str, Any]:
    """Rename a product category (all products referencing category_id update automatically) and write an audit log."""
    name = " ".join((new_name or "").split())[:150]
    if not name:
        raise ValueError("กรุณาระบุชื่อหมวดหมู่ใหม่")
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('categories:manage'))")
            cur = await conn.execute("SELECT id, name, parent_id FROM categories WHERE id = %s", (int(category_id),))
            old = await cur.fetchone()
            if not old:
                raise LookupError("ไม่พบหมวดหมู่ที่ต้องการแก้ไข")
            dup = await (await conn.execute(
                "SELECT id FROM categories WHERE lower(name) = lower(%s) AND id <> %s LIMIT 1",
                (name, int(category_id)),
            )).fetchone()
            if dup:
                raise ValueError(f'มีหมวดหมู่ชื่อ "{name}" อยู่แล้ว')
            cnt_row = await (await conn.execute(
                "SELECT count(*) AS n FROM products WHERE category_id = %s", (int(category_id),)
            )).fetchone()
            affected = int(cnt_row["n"]) if cnt_row else 0
            cur = await conn.execute(
                "UPDATE categories SET name = %s WHERE id = %s RETURNING id, name, parent_id",
                (name, int(category_id)),
            )
            updated = await cur.fetchone()
            audit_payload = {
                "action": "rename_category",
                "category_id": int(category_id),
                "old_name": old["name"],
                "new_name": name,
                "affected_products": affected,
                "by": (actor or {}).get("username"),
            }
            await conn.execute(
                "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, 'audit_category_rename')",
                ((actor or {}).get("id"), json.dumps(audit_payload, ensure_ascii=False)[:4000]),
            )
            return {**updated, "old_name": old["name"], "affected_products": affected}


async def delete_category(
    category_id: int,
    move_to_category_id: int | None = None,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Delete a category, moving any products in it to move_to_category_id (or NULL = ไม่ระบุหมวด), and write audit log."""
    cid = int(category_id)
    target_id = int(move_to_category_id) if move_to_category_id is not None else None
    if target_id is not None and target_id == cid:
        raise ValueError("หมวดหมู่ปลายทางต้องไม่ใช่หมวดหมู่ที่กำลังจะลบ")
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('categories:manage'))")
            old = await (await conn.execute(
                "SELECT id, name FROM categories WHERE id = %s", (cid,)
            )).fetchone()
            if not old:
                raise LookupError("ไม่พบหมวดหมู่ที่ต้องการลบ")
            target_name = "ไม่ระบุหมวด"
            if target_id is not None:
                tgt = await (await conn.execute(
                    "SELECT id, name FROM categories WHERE id = %s", (target_id,)
                )).fetchone()
                if not tgt:
                    raise ValueError("ไม่พบหมวดหมู่ปลายทางที่เลือก")
                target_name = tgt["name"]
            cnt_row = await (await conn.execute(
                "SELECT count(*) AS n FROM products WHERE category_id = %s", (cid,)
            )).fetchone()
            moved = int(cnt_row["n"]) if cnt_row else 0
            if moved > 0:
                await conn.execute(
                    "UPDATE products SET category_id = %s, updated_at = NOW() WHERE category_id = %s",
                    (target_id, cid),
                )
            await conn.execute("DELETE FROM categories WHERE id = %s", (cid,))
            audit_payload = {
                "action": "delete_category",
                "category_id": cid,
                "deleted_name": old["name"],
                "moved_products": moved,
                "move_to_category_id": target_id,
                "move_to_category_name": target_name,
                "by": (actor or {}).get("username"),
            }
            await conn.execute(
                "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, 'audit_category_delete')",
                ((actor or {}).get("id"), json.dumps(audit_payload, ensure_ascii=False)[:4000]),
            )
            return {
                "id": cid,
                "name": old["name"],
                "moved_products": moved,
                "move_to_category_id": target_id,
                "move_to_category_name": target_name,
            }


async def list_active_line_users() -> list[dict[str, Any]]:
    """Return active users who have a linked LINE user ID (used for LINE push notifications)."""
    return await fetch_all(
        """
        SELECT id, username, full_name, role, line_user_id, is_active
        FROM users
        WHERE is_active AND line_user_id IS NOT NULL AND trim(line_user_id) <> ''
        ORDER BY id
        """
    )


_PRODUCT_ADMIN_SELECT = """
SELECT p.id, p.sku, p.barcode, p.name, p.brand, p.search_keywords, p.category_id, c.name AS category_name,
       p.unit, p.sale_price, p.min_stock_level, p.is_active, p.created_at, p.updated_at,
       (SELECT count(*) FROM product_images pi WHERE pi.product_id = p.id) AS image_count,
       (SELECT COALESCE(pi.thumbnail_url, pi.image_url) FROM product_images pi WHERE pi.product_id = p.id
        ORDER BY pi.is_primary DESC, pi.sort_order ASC, pi.id ASC LIMIT 1) AS primary_image_url,
       COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN'), 0) AS total_on_hand
FROM products p
LEFT JOIN categories c ON c.id = p.category_id
"""


def _product_admin_select(warehouse_ids: list[int] | None = None) -> str:
    if warehouse_ids is None:
        return _PRODUCT_ADMIN_SELECT
    if not warehouse_ids:
        return _PRODUCT_ADMIN_SELECT.replace(
            "COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN'), 0) AS total_on_hand",
            "0 AS total_on_hand",
        )
    return _PRODUCT_ADMIN_SELECT.replace(
        "COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN'), 0) AS total_on_hand",
        "COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN' AND i.warehouse_id = ANY(%(wh_ids)s)), 0) AS total_on_hand",
    )


async def list_products_admin(
    search: str | None = None,
    category_id: int | None = None,
    missing_image: bool = False,
    include_inactive: bool = True,
    limit: int = 200,
    warehouse_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"limit": _clamp_limit(limit, default=200, maximum=2000)}
    if warehouse_ids:
        params["wh_ids"] = list(warehouse_ids)
    conds = ["TRUE"]
    if not include_inactive:
        conds.append("p.is_active")
    if search and search.strip():
        conds.append("(p.sku ILIKE %(like)s ESCAPE '\\' OR p.name ILIKE %(like)s ESCAPE '\\' "
                     "OR p.barcode = %(q)s OR p.barcode ILIKE %(like)s ESCAPE '\\' "
                     "OR COALESCE(p.brand, '') ILIKE %(like)s ESCAPE '\\' "
                     "OR COALESCE(p.search_keywords, '') ILIKE %(like)s ESCAPE '\\')")
        params["like"] = _like_pattern(search.strip())
        params["q"] = search.strip()
    if category_id is not None:
        conds.append("p.category_id = %(cat)s")
        params["cat"] = int(category_id)
    if missing_image:
        conds.append("NOT EXISTS (SELECT 1 FROM product_images pi WHERE pi.product_id = p.id)")
    return await fetch_all(
        _product_admin_select(warehouse_ids) + f" WHERE {' AND '.join(conds)} ORDER BY p.updated_at DESC, p.sku ASC LIMIT %(limit)s",
        params,
    )


async def count_products_admin() -> dict[str, int]:
    row = await fetch_one(
        """
        SELECT count(*) AS total,
               count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM product_images pi WHERE pi.product_id = p.id))
                   AS missing_image,
               count(*) FILTER (WHERE NOT p.is_active) AS inactive
        FROM products p
        """
    )
    return {k: int(v or 0) for k, v in (row or {}).items()}


async def get_product_admin(product_id: int, warehouse_ids: list[int] | None = None) -> dict[str, Any] | None:
    if warehouse_ids is None:
        product = await fetch_one(_PRODUCT_ADMIN_SELECT + " WHERE p.id = %s", (product_id,))
    else:
        params: dict[str, Any] = {"pid": product_id}
        if warehouse_ids:
            params["wh_ids"] = list(warehouse_ids)
        product = await fetch_one(_product_admin_select(warehouse_ids) + " WHERE p.id = %(pid)s", params)
    if not product:
        return None
    product["images"] = await fetch_all(
        """
        SELECT id, image_url, thumbnail_url, alt_text, is_primary, sort_order, created_at
        FROM product_images WHERE product_id = %s
        ORDER BY is_primary DESC, sort_order ASC, id ASC
        """,
        (product_id,),
    )
    return product


async def _check_category(conn: Any, category_id: int | None) -> None:
    if category_id is None:
        return
    cur = await conn.execute("SELECT id FROM categories WHERE id = %s", (category_id,))
    if not await cur.fetchone():
        raise CatalogError("bad_category", "ไม่พบหมวดหมู่ที่เลือก")


def _catalog_dup_error(exc: Exception) -> CatalogError:
    name = str(getattr(getattr(exc, "diag", None), "constraint_name", "") or "")
    if "barcode" in name:
        return CatalogError("duplicate_barcode", "บาร์โค้ดนี้มีสินค้าอื่นใช้แล้ว")
    return CatalogError("duplicate_sku", "รหัสสินค้า (SKU) นี้มีอยู่แล้ว")


async def create_product(
    sku: str,
    name: str,
    barcode: str | None = None,
    brand: str | None = None,
    category_id: int | None = None,
    unit: str | None = None,
    sale_price: Any = 0,
    min_stock_level: int = 0,
    search_keywords: str | None = None,
    is_active: bool = True,
) -> dict[str, Any]:
    from psycopg.errors import UniqueViolation

    sku = sku.strip()
    barcode = (barcode or "").strip() or None
    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("SELECT id FROM products WHERE upper(sku) = upper(%s)", (sku,))
                if await cur.fetchone():
                    raise CatalogError("duplicate_sku", "รหัสสินค้า (SKU) นี้มีอยู่แล้ว")
                await _check_category(conn, category_id)
                cur = await conn.execute(
                    """
                    INSERT INTO products (sku, barcode, name, brand, search_keywords, category_id, unit,
                                          sale_price, min_stock_level, is_active)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (sku, barcode, name.strip(), (brand or "").strip() or None, (search_keywords or "").strip(),
                     category_id, (unit or "").strip() or "ชิ้น", sale_price or 0, int(min_stock_level or 0),
                     bool(is_active)),
                )
                product_id = int((await cur.fetchone())["id"])
    except UniqueViolation as exc:
        raise _catalog_dup_error(exc) from exc
    return (await get_product_admin(product_id)) or {"id": product_id}


async def update_product(
    product_id: int,
    sku: str,
    name: str,
    barcode: str | None = None,
    brand: str | None = None,
    category_id: int | None = None,
    unit: str | None = None,
    sale_price: Any = 0,
    min_stock_level: int = 0,
    search_keywords: str | None = None,
    is_active: bool = True,
) -> dict[str, Any]:
    from psycopg.errors import UniqueViolation

    sku = sku.strip()
    barcode = (barcode or "").strip() or None
    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("SELECT id FROM products WHERE id = %s FOR UPDATE", (product_id,))
                if not await cur.fetchone():
                    raise CatalogError("not_found", "ไม่พบสินค้านี้")
                cur = await conn.execute(
                    "SELECT id FROM products WHERE upper(sku) = upper(%s) AND id <> %s", (sku, product_id)
                )
                if await cur.fetchone():
                    raise CatalogError("duplicate_sku", "รหัสสินค้า (SKU) นี้มีสินค้าอื่นใช้อยู่แล้ว")
                await _check_category(conn, category_id)
                await conn.execute(
                    """
                    UPDATE products SET sku = %s, barcode = %s, name = %s, brand = %s, search_keywords = %s,
                           category_id = %s, unit = %s, sale_price = %s, min_stock_level = %s, is_active = %s,
                           updated_at = NOW()
                    WHERE id = %s
                    """,
                    (sku, barcode, name.strip(), (brand or "").strip() or None, (search_keywords or "").strip(),
                     category_id, (unit or "").strip() or "ชิ้น", sale_price or 0, int(min_stock_level or 0),
                     bool(is_active), product_id),
                )
    except UniqueViolation as exc:
        raise _catalog_dup_error(exc) from exc
    return (await get_product_admin(product_id)) or {"id": product_id}


async def _lock_product(conn: Any, product_id: int) -> None:
    cur = await conn.execute("SELECT id FROM products WHERE id = %s FOR UPDATE", (product_id,))
    if not await cur.fetchone():
        raise CatalogError("not_found", "ไม่พบสินค้านี้")


async def add_product_image(
    product_id: int, image_url: str, alt_text: str | None = None, is_primary: bool = False
) -> dict[str, Any]:
    """Insert an image. It becomes primary if requested or if the product had no images."""
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _lock_product(conn, product_id)
            cur = await conn.execute("SELECT count(*) AS n FROM product_images WHERE product_id = %s", (product_id,))
            count = int((await cur.fetchone())["n"])
            make_primary = bool(is_primary) or count == 0
            if make_primary:
                # unset the old primary FIRST to respect idx_product_images_one_primary
                await conn.execute(
                    "UPDATE product_images SET is_primary = FALSE WHERE product_id = %s AND is_primary = TRUE",
                    (product_id,),
                )
            cur = await conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM product_images WHERE product_id = %s",
                (product_id,),
            )
            sort_order = int((await cur.fetchone())["n"])
            cur = await conn.execute(
                """
                INSERT INTO product_images (product_id, image_url, alt_text, is_primary, sort_order)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id
                """,
                (product_id, image_url, (alt_text or "").strip() or None, make_primary, sort_order),
            )
            image_id = int((await cur.fetchone())["id"])
            await conn.execute("UPDATE products SET updated_at = NOW() WHERE id = %s", (product_id,))
    product = await get_product_admin(product_id)
    return {"image_id": image_id, "product": product}


async def set_primary_product_image(product_id: int, image_id: int) -> dict[str, Any] | None:
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _lock_product(conn, product_id)
            cur = await conn.execute(
                "SELECT id FROM product_images WHERE id = %s AND product_id = %s", (image_id, product_id)
            )
            if not await cur.fetchone():
                return None
            await conn.execute(
                "UPDATE product_images SET is_primary = FALSE WHERE product_id = %s AND is_primary = TRUE AND id <> %s",
                (product_id, image_id),
            )
            await conn.execute("UPDATE product_images SET is_primary = TRUE WHERE id = %s", (image_id,))
            await conn.execute("UPDATE products SET updated_at = NOW() WHERE id = %s", (product_id,))
    return await get_product_admin(product_id)


async def delete_product_image(product_id: int, image_id: int) -> dict[str, Any] | None:
    """Delete an image row; returns {'image_url', 'thumbnail_url', 'product'} or None if not found."""
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _lock_product(conn, product_id)
            cur = await conn.execute(
                "DELETE FROM product_images WHERE id = %s AND product_id = %s "
                "RETURNING image_url, thumbnail_url, is_primary",
                (image_id, product_id),
            )
            row = await cur.fetchone()
            if not row:
                return None
            if row["is_primary"]:
                await conn.execute(
                    """
                    UPDATE product_images SET is_primary = TRUE
                    WHERE id = (SELECT id FROM product_images WHERE product_id = %s
                                ORDER BY sort_order ASC, id ASC LIMIT 1)
                    """,
                    (product_id,),
                )
            await conn.execute("UPDATE products SET updated_at = NOW() WHERE id = %s", (product_id,))
    return {"image_url": row["image_url"], "thumbnail_url": row["thumbnail_url"],
            "product": await get_product_admin(product_id)}


# ------------------------------------------------------------------ LINE: pending product drafts / pending photo targets (chatbot_logs)
PENDING_DRAFT_TTL_MINUTES = 15
PENDING_PHOTO_TTL_MINUTES = 10


async def create_pending_product_draft(user_id: int, line_user_id: str, draft: dict[str, Any]) -> int:
    import json

    row = await fetch_one(
        """
        INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type)
        VALUES (%s, %s, %s, 'pending_prod_draft') RETURNING id
        """,
        (user_id, line_user_id, json.dumps(draft, ensure_ascii=False)[:4000]),
    )
    return int(row["id"])


async def get_product_by_sku_any(sku: str) -> dict[str, Any] | None:
    """Find a product by SKU (case-insensitive), including inactive products."""
    return await fetch_one(
        "SELECT id, sku, name, is_active FROM products WHERE upper(sku) = upper(%s) LIMIT 1", ((sku or "").strip(),)
    )


async def confirm_product_draft(log_id: int, line_user_id: str, user_id: int) -> dict[str, Any]:
    """Atomically create the drafted product (and its category) once.

    Returns {"status": ok|not_found|done|cancelled|expired|duplicate_sku|bad_draft, ...}.
    The draft row is locked FOR UPDATE so a double tap cannot create the product twice.
    """
    import json
    from decimal import Decimal, InvalidOperation

    from psycopg.errors import UniqueViolation

    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    """
                    SELECT id, user_id, line_user_id, raw_query, response_type, matched_product_id,
                           created_at >= NOW() - make_interval(mins => %s) AS fresh
                    FROM chatbot_logs WHERE id = %s FOR UPDATE
                    """,
                    (PENDING_DRAFT_TTL_MINUTES, log_id),
                )
                row = await cur.fetchone()
                if not row or row["line_user_id"] != line_user_id or row["user_id"] != user_id:
                    return {"status": "not_found"}
                if row["response_type"] == "prod_draft_done":
                    return {"status": "done", "product_id": row["matched_product_id"]}
                if row["response_type"] != "pending_prod_draft":
                    return {"status": "cancelled"}
                if not row["fresh"]:
                    return {"status": "expired"}
                try:
                    draft = json.loads(row["raw_query"])
                    sku = str(draft["sku"]).strip()
                    name = str(draft["name"]).strip()
                except Exception:
                    return {"status": "bad_draft"}
                cur = await conn.execute("SELECT id FROM products WHERE upper(sku) = upper(%s)", (sku,))
                if await cur.fetchone():
                    return {"status": "duplicate_sku", "sku": sku}

                category_id = None
                category_name = " ".join(str(draft.get("category") or "").split())
                category_created = False
                if category_name:
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('categories:' || lower(%s)))", (category_name,))
                    cur = await conn.execute(
                        "SELECT id FROM categories WHERE lower(name) = lower(%s) ORDER BY id LIMIT 1", (category_name,)
                    )
                    cat = await cur.fetchone()
                    if cat:
                        category_id = int(cat["id"])
                    else:
                        cur = await conn.execute("INSERT INTO categories (name) VALUES (%s) RETURNING id", (category_name,))
                        category_id = int((await cur.fetchone())["id"])
                        category_created = True
                try:
                    price = Decimal(str(draft.get("sale_price") or "0"))
                except InvalidOperation:
                    price = Decimal("0")
                cur = await conn.execute(
                    """
                    INSERT INTO products (sku, barcode, name, brand, search_keywords, category_id, unit,
                                          sale_price, min_stock_level, is_active)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE) RETURNING id
                    """,
                    (sku, (draft.get("barcode") or None), name, (draft.get("brand") or None),
                     str(draft.get("search_keywords") or ""), category_id, (draft.get("unit") or "ชิ้น"),
                     price, int(draft.get("min_stock_level") or 0)),
                )
                product_id = int((await cur.fetchone())["id"])
                await conn.execute(
                    "UPDATE chatbot_logs SET response_type = 'prod_draft_done', matched_product_id = %s WHERE id = %s",
                    (product_id, log_id),
                )
    except UniqueViolation:
        return {"status": "duplicate_sku"}
    product = await get_product_admin(product_id)
    return {"status": "ok", "product": product, "category_created": category_created}


async def cancel_product_draft(log_id: int, line_user_id: str, user_id: int) -> str:
    """Returns cancelled | done | already_cancelled | not_found."""
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                "SELECT user_id, line_user_id, response_type FROM chatbot_logs WHERE id = %s FOR UPDATE", (log_id,)
            )
            row = await cur.fetchone()
            if not row or row["line_user_id"] != line_user_id or row["user_id"] != user_id:
                return "not_found"
            if row["response_type"] == "prod_draft_done":
                return "done"
            if row["response_type"] != "pending_prod_draft":
                return "already_cancelled"
            await conn.execute("UPDATE chatbot_logs SET response_type = 'prod_draft_cancel' WHERE id = %s", (log_id,))
            return "cancelled"


async def start_pending_photo(user_id: int, line_user_id: str, product_id: int, sku: str) -> None:
    await execute(
        """
        INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, matched_product_id, response_type)
        VALUES (%s, %s, %s, %s, 'pending_photo')
        """,
        (user_id, line_user_id, sku[:64], product_id),
    )


async def get_pending_photo(line_user_id: str, user_id: int) -> dict[str, Any] | None:
    """Active photo target: latest pending_photo/photo_cleared row must be a fresh pending_photo."""
    row = await fetch_one(
        """
        SELECT l.id, l.matched_product_id, l.raw_query, l.response_type, l.user_id,
               l.created_at >= NOW() - make_interval(mins => %s) AS fresh,
               p.sku, p.name
        FROM chatbot_logs l LEFT JOIN products p ON p.id = l.matched_product_id
        WHERE l.line_user_id = %s AND l.response_type IN ('pending_photo', 'photo_cleared')
        ORDER BY l.id DESC LIMIT 1
        """,
        (PENDING_PHOTO_TTL_MINUTES, line_user_id),
    )
    if not row or row["response_type"] != "pending_photo" or row["matched_product_id"] is None:
        return None
    if not row["fresh"] or row["user_id"] != user_id or row["sku"] is None:
        return None
    return row


async def clear_pending_photo(user_id: int, line_user_id: str) -> None:
    await execute(
        """
        INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type)
        VALUES (%s, %s, '[photo] cleared', 'photo_cleared')
        """,
        (user_id, line_user_id),
    )


# ------------------------------------------------------------------ LINE: pending stock menu prompts (chatbot_logs)
PENDING_STOCK_TTL_MINUTES = 10
STOCK_PENDING_TYPES = ("pending_stock_in", "pending_stock_out", "pending_stock_adj")


async def get_product_by_id_active(product_id: int) -> dict[str, Any] | None:
    return await fetch_one(_PRODUCT_SELECT + " WHERE p.is_active AND p.id = %s LIMIT 1", (product_id,))


async def start_pending_stock(user_id: int, line_user_id: str, product_id: int, action: str,
                              warehouse_code: str) -> None:
    import json

    rtype = {"in": "pending_stock_in", "out": "pending_stock_out", "adjust": "pending_stock_adj"}[action]
    await execute(
        """
        INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, matched_product_id, response_type)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (user_id, line_user_id, json.dumps({"wh": warehouse_code}), product_id, rtype),
    )


async def get_pending_stock(line_user_id: str, user_id: int) -> dict[str, Any] | None:
    """Active stock prompt: latest pending_stock_*/stock_prompt_cleared row must be a fresh pending one."""
    import json

    row = await fetch_one(
        """
        SELECT l.id, l.user_id, l.matched_product_id, l.raw_query, l.response_type,
               l.created_at >= NOW() - make_interval(mins => %s) AS fresh
        FROM chatbot_logs l
        WHERE l.line_user_id = %s
          AND l.response_type IN ('pending_stock_in', 'pending_stock_out', 'pending_stock_adj', 'stock_prompt_cleared')
        ORDER BY l.id DESC LIMIT 1
        """,
        (PENDING_STOCK_TTL_MINUTES, line_user_id),
    )
    if not row or row["response_type"] not in STOCK_PENDING_TYPES or row["matched_product_id"] is None:
        return None
    if not row["fresh"] or row["user_id"] != user_id:
        return None
    try:
        wh = str(json.loads(row["raw_query"]).get("wh") or "")
    except Exception:
        return None
    if not wh:
        return None
    action = {"pending_stock_in": "in", "pending_stock_out": "out", "pending_stock_adj": "adjust"}[row["response_type"]]
    return {"id": row["id"], "product_id": int(row["matched_product_id"]), "action": action, "warehouse_code": wh}


async def clear_pending_stock(user_id: int, line_user_id: str) -> None:
    await execute(
        """
        INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type)
        VALUES (%s, %s, '[stock menu] cleared', 'stock_prompt_cleared')
        """,
        (user_id, line_user_id),
    )


# ------------------------------------------------------------------ LINE UX: product images + movement report
async def list_product_images(product_id: int) -> list[dict[str, Any]]:
    """All images of a product, primary first then sort_order, id."""
    return await fetch_all(
        """
        SELECT id, image_url, thumbnail_url, alt_text, is_primary, sort_order
        FROM product_images WHERE product_id = %s
        ORDER BY is_primary DESC, sort_order ASC, id ASC
        """,
        (product_id,),
    )


async def list_user_assigned_warehouses(user_id: int) -> list[dict[str, Any]]:
    """Active warehouses assigned to a user, with receive/deduct flags."""
    return await fetch_all(
        """
        SELECT w.id, w.code, w.name, uw.can_receive, uw.can_deduct
        FROM user_warehouses uw JOIN warehouses w ON w.id = uw.warehouse_id
        WHERE uw.user_id = %s AND w.is_active
        ORDER BY w.code
        """,
        (user_id,),
    )


async def list_stock_movements_line(
    product_id: int | None = None,
    warehouse_ids: list[int] | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Recent stock movements joined with product, warehouse and staff.

    warehouse_ids=None means all warehouses; an empty list means no warehouse is allowed.
    """
    limit = max(1, min(int(limit or 10), 20))
    where = ["TRUE"]
    params: list[Any] = []
    if product_id is not None:
        where.append("m.product_id = %s")
        params.append(product_id)
    if warehouse_ids is not None:
        if not warehouse_ids:
            return []
        where.append("m.warehouse_id = ANY(%s)")
        params.append(list(warehouse_ids))
    params.append(limit)
    return await fetch_all(
        f"""
        SELECT m.id, m.movement_type, m.qty_change, m.ref_no, m.note, m.created_at,
               p.sku, p.name AS product_name, p.unit,
               w.code AS warehouse_code, w.name AS warehouse_name,
               u.full_name AS staff_name, u.username AS staff_username
        FROM stock_movements m
        JOIN products p ON p.id = m.product_id
        JOIN warehouses w ON w.id = m.warehouse_id
        LEFT JOIN users u ON u.id = m.created_by
        WHERE {' AND '.join(where)}
        ORDER BY m.created_at DESC, m.id DESC
        LIMIT %s
        """,
        tuple(params),
    )


async def list_stock_movements_grouped_by_sku(
    warehouse_ids: list[int] | None = None,
    per_sku: int = 5,
    max_skus: int = 12,
) -> tuple[list[dict[str, Any]], int]:
    """Latest movements grouped per product for the overall LINE report.

    Each product keeps its own latest per_sku rows (ROW_NUMBER per product), so one busy
    product cannot crowd the others out. Products are ordered by their latest movement
    (created_at DESC, id DESC); only the max_skus most recently active products are returned.
    Returns (rows, total number of products that have movements in scope).
    warehouse_ids=None means all warehouses; an empty list means no warehouse is allowed.
    """
    per_sku = max(1, min(int(per_sku or 5), 10))
    max_skus = max(1, min(int(max_skus or 12), 12))
    where = ["TRUE"]
    params: list[Any] = []
    if warehouse_ids is not None:
        if not warehouse_ids:
            return [], 0
        where.append("m.warehouse_id = ANY(%s)")
        params.append(list(warehouse_ids))
    params.extend([per_sku, max_skus])
    where_sql = " AND ".join(where)
    rows = await fetch_all(
        f"""
        WITH scoped AS (
            SELECT m.id, m.product_id, m.movement_type, m.qty_change, m.ref_no, m.note, m.created_at,
                   p.sku, p.name AS product_name, p.unit,
                   w.code AS warehouse_code, w.name AS warehouse_name,
                   u.full_name AS staff_name, u.username AS staff_username
            FROM stock_movements m
            JOIN products p ON p.id = m.product_id
            JOIN warehouses w ON w.id = m.warehouse_id
            LEFT JOIN users u ON u.id = m.created_by
            WHERE {where_sql}
        ),
        ranked AS (
            SELECT s.*,
                   ROW_NUMBER() OVER (PARTITION BY s.product_id ORDER BY s.created_at DESC, s.id DESC) AS rn,
                   COUNT(*) OVER (PARTITION BY s.product_id) AS sku_total,
                   FIRST_VALUE(s.created_at) OVER (PARTITION BY s.product_id ORDER BY s.created_at DESC, s.id DESC) AS sku_latest_at,
                   FIRST_VALUE(s.id) OVER (PARTITION BY s.product_id ORDER BY s.created_at DESC, s.id DESC) AS sku_latest_id
            FROM scoped s
        ),
        sku_ranked AS (
            SELECT r.*,
                   DENSE_RANK() OVER (ORDER BY r.sku_latest_at DESC, r.sku_latest_id DESC) AS sku_rank,
                   COUNT(*) FILTER (WHERE r.rn = 1) OVER () AS total_skus
            FROM ranked r
        )
        SELECT * FROM sku_ranked
        WHERE rn <= %s AND sku_rank <= %s
        ORDER BY sku_rank, rn
        """,
        tuple(params),
    )
    total = int(rows[0]["total_skus"]) if rows else 0
    return rows, total


# ------------------------------------------------------------------ UO-15: per-user product permissions (stored in chatbot_logs, latest row wins)
PRODUCT_PERM_EVENT = "user_perm_product_manage"


def default_product_permissions(role: str | None) -> dict[str, bool]:
    if role == "admin":
        return {"can_edit_products": True, "can_delete_products": True}
    if role in ("warehouse", "sales"):
        return {"can_edit_products": True, "can_delete_products": False}
    return {"can_edit_products": False, "can_delete_products": False}


def effective_product_permissions(role: str | None, override: dict[str, Any] | None) -> dict[str, bool]:
    if role == "admin":
        return {"can_edit_products": True, "can_delete_products": True}
    perms = default_product_permissions(role)
    if override:
        for k in ("can_edit_products", "can_delete_products"):
            if isinstance(override.get(k), bool):
                perms[k] = override[k]
    return perms


async def list_product_permission_overrides() -> dict[int, dict[str, Any]]:
    """Latest permission override per target user id."""
    import json

    rows = await fetch_all(
        "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC",
        (PRODUCT_PERM_EVENT,),
    )
    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        try:
            data = json.loads(r["raw_query"] or "{}")
            target = int(data["target_user_id"])
        except Exception:
            continue
        out[target] = data
    return out


async def get_product_permissions(user_id: int, role: str | None) -> dict[str, bool]:
    """Live effective product permissions for a user (admin always full)."""
    import json

    from app import permissions as _perm

    await _perm.ensure_loaded()
    _u = {"id": int(user_id), "role": role, "is_active": True}
    return {"can_edit_products": _perm.can(_u, "products.edit"),
            "can_delete_products": _perm.can(_u, "products.delete")}

    if role == "admin":
        return {"can_edit_products": True, "can_delete_products": True}
    row = await fetch_one(
        """
        SELECT raw_query FROM chatbot_logs
        WHERE response_type = %s AND raw_query LIKE %s
          AND (raw_query::jsonb ->> 'target_user_id')::int = %s
        ORDER BY id DESC LIMIT 1
        """,
        (PRODUCT_PERM_EVENT, "{%", int(user_id)),
    )
    override = None
    if row:
        try:
            override = json.loads(row["raw_query"])
        except Exception:
            override = None
    return effective_product_permissions(role, override)


async def set_product_permissions(target_user_id: int, actor_user_id: int, can_edit: bool, can_delete: bool) -> None:
    import json

    payload = json.dumps({"target_user_id": int(target_user_id), "can_edit_products": bool(can_edit),
                          "can_delete_products": bool(can_delete), "by": int(actor_user_id)}, ensure_ascii=False)
    await execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (actor_user_id, payload, PRODUCT_PERM_EVENT),
    )


# ------------------------------------------------------------------ UO-15: delete product / archive & release SKU
async def get_product_delete_info(product_id: int) -> dict[str, Any] | None:
    product = await get_product_admin(product_id)
    if not product:
        return None
    row = await fetch_one(
        """
        SELECT (SELECT count(*) FROM stock_movements m WHERE m.product_id = p.id) AS movements_count,
               (SELECT count(*) FROM reservations r WHERE r.product_id = p.id) AS reservations_count,
               COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i WHERE i.product_id = p.id), 0) AS total_on_hand,
               COALESCE((SELECT SUM(i.reserved_qty) FROM inventory i WHERE i.product_id = p.id), 0) AS total_reserved,
               COALESCE((SELECT SUM(i.incoming_qty) FROM inventory i WHERE i.product_id = p.id), 0) AS total_incoming,
               (SELECT count(*) FROM product_images pi WHERE pi.product_id = p.id) AS image_count
        FROM products p WHERE p.id = %s
        """,
        (product_id,),
    ) or {}
    info = {k: int(row.get(k) or 0) for k in ("movements_count", "reservations_count", "total_on_hand",
                                               "total_reserved", "total_incoming", "image_count")}
    info["can_hard_delete"] = (info["movements_count"] == 0 and info["reservations_count"] == 0
                               and info["total_on_hand"] == 0 and info["total_reserved"] == 0
                               and info["total_incoming"] == 0)
    info["product"] = product
    return info


async def delete_product_if_safe(product_id: int) -> dict[str, Any]:
    """Hard-delete a product only when it has no stock history and zero stock.

    Returns {"status": "deleted", "sku", "image_urls": [...]} or
            {"status": "not_found"} or {"status": "blocked", ...counts}.
    """
    from psycopg.errors import ForeignKeyViolation

    image_urls: list[str] = []
    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("SELECT id, sku FROM products WHERE id = %s FOR UPDATE", (product_id,))
                prod = await cur.fetchone()
                if not prod:
                    return {"status": "not_found"}
                cur = await conn.execute(
                    """
                    SELECT (SELECT count(*) FROM stock_movements m WHERE m.product_id = %s) AS movements_count,
                           (SELECT count(*) FROM reservations r WHERE r.product_id = %s) AS reservations_count,
                           COALESCE((SELECT SUM(on_hand_qty + reserved_qty + incoming_qty) FROM inventory
                                     WHERE product_id = %s), 0) AS stock_total
                    """,
                    (product_id, product_id, product_id),
                )
                c = await cur.fetchone()
                if int(c["movements_count"]) or int(c["reservations_count"]) or int(c["stock_total"]):
                    return {"status": "blocked", "movements_count": int(c["movements_count"]),
                            "reservations_count": int(c["reservations_count"]),
                            "stock_total": int(c["stock_total"])}
                cur = await conn.execute(
                    "SELECT image_url, thumbnail_url FROM product_images WHERE product_id = %s", (product_id,))
                for r in await cur.fetchall():
                    for u in (r["image_url"], r["thumbnail_url"]):
                        if u and u not in image_urls:
                            image_urls.append(u)
                await conn.execute("DELETE FROM product_images WHERE product_id = %s", (product_id,))
                await conn.execute("DELETE FROM inventory WHERE product_id = %s", (product_id,))
                await conn.execute("DELETE FROM products WHERE id = %s", (product_id,))
                return {"status": "deleted", "sku": prod["sku"], "image_urls": image_urls}
    except ForeignKeyViolation:
        return {"status": "blocked", "movements_count": -1, "reservations_count": -1, "stock_total": -1}


async def archive_and_release_sku(product_id: int) -> dict[str, Any]:
    """Rename SKU to a unique archived SKU and deactivate, keeping stock history. Frees the original SKU."""
    from datetime import datetime, timedelta, timezone

    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("SELECT id, sku, is_active FROM products WHERE id = %s FOR UPDATE", (product_id,))
            prod = await cur.fetchone()
            if not prod:
                return {"status": "not_found"}
            old = str(prod["sku"])
            stamp = datetime.now(timezone(timedelta(hours=7))).strftime("%Y%m%d%H%M%S")
            base_suffix = "__DEL_" + stamp
            archived = None
            for n in range(0, 100):
                suffix = base_suffix + (f"_{n}" if n else "")
                candidate = old[: 64 - len(suffix)] + suffix
                cur = await conn.execute("SELECT 1 FROM products WHERE upper(sku) = upper(%s)", (candidate,))
                if not await cur.fetchone():
                    archived = candidate
                    break
            if archived is None:
                return {"status": "conflict"}
            await conn.execute(
                "UPDATE products SET sku = %s, is_active = FALSE, updated_at = NOW() WHERE id = %s",
                (archived, product_id),
            )
            return {"status": "archived", "sku": old, "archived_sku": archived}


# ------------------------------------------------------------------ UO-15: LINE product edit session (chatbot_logs)
PENDING_EDIT_TTL_MINUTES = 10


async def start_pending_edit(user_id: int, line_user_id: str, product_id: int, field: str | None = None) -> None:
    import json

    await execute(
        """
        INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, matched_product_id, response_type)
        VALUES (%s, %s, %s, %s, 'pending_prod_edit')
        """,
        (user_id, line_user_id, json.dumps({"field": field}, ensure_ascii=False), product_id),
    )


async def get_pending_edit(line_user_id: str, user_id: int) -> dict[str, Any] | None:
    import json

    row = await fetch_one(
        """
        SELECT l.id, l.matched_product_id, l.raw_query, l.response_type, l.user_id,
               l.created_at >= NOW() - make_interval(mins => %s) AS fresh
        FROM chatbot_logs l
        WHERE l.line_user_id = %s AND l.response_type IN ('pending_prod_edit', 'prod_edit_cleared')
        ORDER BY l.id DESC LIMIT 1
        """,
        (PENDING_EDIT_TTL_MINUTES, line_user_id),
    )
    if not row or row["response_type"] != "pending_prod_edit" or row["matched_product_id"] is None:
        return None
    if not row["fresh"] or row["user_id"] != user_id:
        return None
    try:
        row["field"] = (json.loads(row["raw_query"] or "{}") or {}).get("field")
    except Exception:
        row["field"] = None
    return row


async def clear_pending_edit(user_id: int, line_user_id: str) -> None:
    await execute(
        """
        INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type)
        VALUES (%s, %s, '[product edit] cleared', 'prod_edit_cleared')
        """,
        (user_id, line_user_id),
    )


# ================================================================== UO-16: audit log, warehouse edit, transfer, low-stock
AUDIT_WAREHOUSE_EVENT = "audit_wh_update"
AUDIT_PRODUCT_EVENT = "audit_product_update"
AUDIT_PHOTO_ADD_EVENT = "audit_photo_add"
AUDIT_PHOTO_DEL_EVENT = "audit_photo_del"
LOW_STOCK_ALERT_EVENT = "low_stock_alert"
LOW_STOCK_CLEAR_EVENT = "low_stock_clear"


async def write_audit(response_type: str, actor_user_id: int | None, payload: dict[str, Any],
                      product_id: int | None = None, line_user_id: str | None = None) -> None:
    """Structured audit row in chatbot_logs (JSON in raw_query). Never raises."""
    import json

    try:
        text = json.dumps(payload, ensure_ascii=False, default=str)
        await execute(
            """
            INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, matched_product_id, response_type)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (actor_user_id, line_user_id, text[:8000], product_id, response_type[:32]),
        )
    except Exception:
        log.exception("failed to write audit log")


def product_audit_snapshot(p: dict[str, Any] | None) -> dict[str, Any]:
    if not p:
        return {}
    out: dict[str, Any] = {}
    for k in ("sku", "name", "barcode", "brand", "unit", "sale_price", "min_stock_level", "is_active",
              "search_keywords", "category_id"):
        v = p.get(k)
        if isinstance(v, Decimal_):
            v = float(v)
        out[k] = v
    if p.get("category_name") is not None:
        out["category"] = p.get("category_name")
    return out


Decimal_ = Decimal


def product_audit_diff(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, list[Any]]:
    b, a = product_audit_snapshot(before), product_audit_snapshot(after)
    diff: dict[str, list[Any]] = {}
    for k in a:
        if k == "category_id":
            continue
        ov, nv = b.get(k), a.get(k)
        if k == "sale_price":
            try:
                if ov is not None and nv is not None and float(ov) == float(nv):
                    continue
            except (TypeError, ValueError):
                pass
        if ov != nv:
            diff[k] = [ov, nv]
    if b.get("category_id") != a.get("category_id") and "category" not in diff:
        diff["category"] = [b.get("category") or b.get("category_id"), a.get("category") or a.get("category_id")]
    return diff


# ------------------------------------------------------------------ warehouses (edit)
async def list_warehouses_admin(include_inactive: bool = True) -> list[dict[str, Any]]:
    sql = "SELECT id, code, name, location, is_active, created_at FROM warehouses"
    if not include_inactive:
        sql += " WHERE is_active"
    return await fetch_all(sql + " ORDER BY code")


async def get_warehouse_admin(warehouse_id: int) -> dict[str, Any] | None:
    return await fetch_one(
        "SELECT id, code, name, location, is_active, created_at FROM warehouses WHERE id = %s", (warehouse_id,))


async def resolve_warehouse_any(token: str) -> dict[str, Any] | None:
    """Active warehouse by code, or by exact display name (so renamed warehouses can be typed in LINE)."""
    t = (token or "").strip()
    if not t:
        return None
    row = await fetch_one(
        "SELECT id, code, name FROM warehouses WHERE upper(code) = upper(%s) AND is_active", (t,))
    if row:
        return row
    rows = await fetch_all(
        "SELECT id, code, name FROM warehouses WHERE lower(trim(name)) = lower(%s) AND is_active ORDER BY id LIMIT 2",
        (t,))
    return rows[0] if len(rows) == 1 else None


async def update_warehouse(warehouse_id: int, actor_user_id: int, *, name: str | None = None,
                           location: str | None = None, set_location: bool = False,
                           is_active: bool | None = None, source: str = "web") -> dict[str, Any]:
    """Rename / edit a warehouse. The code is never changed. Logs old -> new values.

    Returns {"status": "updated"|"unchanged"|"not_found", "warehouse": {...}, "changes": {...}}.
    """
    import json

    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                "SELECT id, code, name, location, is_active FROM warehouses WHERE id = %s FOR UPDATE", (warehouse_id,))
            old = await cur.fetchone()
            if not old:
                return {"status": "not_found"}
            new_name = old["name"] if name is None else name.strip()
            new_loc = (location.strip() or None) if set_location and location is not None else (
                None if set_location else old["location"])
            new_active = old["is_active"] if is_active is None else bool(is_active)
            changes: dict[str, list[Any]] = {}
            if new_name != old["name"]:
                changes["name"] = [old["name"], new_name]
            if (new_loc or None) != (old["location"] or None):
                changes["location"] = [old["location"], new_loc]
            if bool(new_active) != bool(old["is_active"]):
                changes["is_active"] = [bool(old["is_active"]), bool(new_active)]
            if changes:
                await conn.execute(
                    "UPDATE warehouses SET name = %s, location = %s, is_active = %s WHERE id = %s",
                    (new_name, new_loc, new_active, warehouse_id),
                )
                payload = {"warehouse_id": int(warehouse_id), "code": old["code"], "changes": changes,
                           "source": source}
                await conn.execute(
                    "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                    (actor_user_id, json.dumps(payload, ensure_ascii=False, default=str), AUDIT_WAREHOUSE_EVENT),
                )
    wh = await get_warehouse_admin(warehouse_id)
    return {"status": "updated" if changes else "unchanged", "warehouse": wh, "changes": changes}


# ------------------------------------------------------------------ transfer between warehouses
TRANSFER_ROLES = ("admin", "warehouse")


def _transfer_fail(message: str, **extra: Any) -> dict[str, Any]:
    base = {"success": False, "message": message, "already_done": False}
    base.update(extra)
    return base


async def _transfer_permission(conn: Any, user_id: int, src_id: int, dst_id: int,
                               src_label: str) -> str | None:
    cur = await conn.execute("SELECT role FROM users WHERE id = %s AND is_active = TRUE", (user_id,))
    u = await cur.fetchone()
    if not u:
        return "ไม่พบบัญชีผู้ใช้หรือบัญชีถูกปิดใช้งาน"
    from app import permissions as _perm

    await _perm.ensure_loaded(conn=conn)
    if not _perm.can({"id": int(user_id), "role": u["role"], "is_active": True}, "stock.transfer"):
        return "บัญชีนี้ไม่มีสิทธิ์โอนย้ายสินค้าระหว่างคลัง (สำหรับผู้ดูแลระบบและพนักงานคลังเท่านั้น)"
    if u["role"] != "admin":
        _pu = {"id": int(user_id), "role": u["role"], "is_active": True}
        if _perm.has_custom_warehouse_scope(_pu):
            cur = await conn.execute(
                "SELECT id, code, name FROM warehouses WHERE id IN (%s, %s)", (src_id, dst_id))
            wmap = {int(r["id"]): r for r in await cur.fetchall()}
            sw = wmap.get(int(src_id))
            dw = wmap.get(int(dst_id))
            if not sw or not _perm.can_warehouse(_pu, sw["code"], "transfer_out"):
                return f"คุณไม่มีสิทธิ์โอนสินค้าออกจาก{src_label}"
            if int(dst_id) != int(src_id) and (not dw or not _perm.can_warehouse(_pu, dw["code"], "transfer_in")):
                dlabel = f"{dw['name']} ({dw['code']})" if dw else str(dst_id)
                return f"คุณไม่มีสิทธิ์โอนสินค้าเข้า{dlabel}"
        else:
            cur = await conn.execute(
                "SELECT warehouse_id, can_deduct, can_receive, can_transfer FROM user_warehouses "
                "WHERE user_id = %s AND warehouse_id IN (%s, %s)",
                (user_id, src_id, dst_id),
            )
            rows = {int(r["warehouse_id"]): r for r in await cur.fetchall()}
            src = rows.get(int(src_id))
            # Source: must be an assigned warehouse where the user may move stock out (can_deduct),
            # or explicitly granted can_transfer.
            if not src or not (src["can_deduct"] or src["can_transfer"]):
                return f"คุณไม่มีสิทธิ์โอนสินค้าออกจาก{src_label}"
    return None


async def transfer_permission_error(user_id: int, src_code: str, dst_code: str | None = None) -> str | None:
    """Live permission check used by LINE before showing the confirmation card."""
    async with _get_pool().connection() as conn:
        cur = await conn.execute("SELECT id, name, code FROM warehouses WHERE upper(code) = upper(%s)", (src_code,))
        src = await cur.fetchone()
        if not src:
            return f"ไม่พบคลัง {src_code}"
        dst_id = src["id"]
        if dst_code:
            cur = await conn.execute("SELECT id FROM warehouses WHERE upper(code) = upper(%s)", (dst_code,))
            d = await cur.fetchone()
            if d:
                dst_id = d["id"]
        return await _transfer_permission(conn, user_id, int(src["id"]), int(dst_id),
                                          f"{src['name']} ({src['code']})")


async def _transfer_prev(conn: Any, key: str) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT m.id, m.movement_type, m.qty_change, m.ref_no, m.product_id, p.sku, p.unit,
               m.warehouse_id, w.code AS warehouse_code
        FROM stock_movements m JOIN products p ON p.id = m.product_id JOIN warehouses w ON w.id = m.warehouse_id
        WHERE m.idempotency_key = %s
        """,
        (key,),
    )
    return await cur.fetchone()


async def _transfer_done_result(conn_or_none: Any, prev: dict[str, Any], key: str) -> dict[str, Any]:
    if prev["movement_type"] != "TRANSFER":
        return _transfer_fail("รหัสกันทำซ้ำนี้ถูกใช้กับรายการประเภทอื่นแล้ว")
    rows = await fetch_all(
        """
        SELECT m.qty_change, w.code, w.name, COALESCE(i.on_hand_qty, 0) AS on_hand
        FROM stock_movements m JOIN warehouses w ON w.id = m.warehouse_id
        LEFT JOIN inventory i ON i.product_id = m.product_id AND i.warehouse_id = m.warehouse_id
        WHERE m.idempotency_key IN (%s, %s)
        """,
        (key, key + ":in"),
    )
    out = next((r for r in rows if int(r["qty_change"]) < 0), None)
    inn = next((r for r in rows if int(r["qty_change"]) > 0), None)
    return {
        "success": True, "already_done": True,
        "message": "รายการโอนย้ายนี้ถูกบันทึกไปแล้วก่อนหน้านี้ (ไม่บันทึกซ้ำ)",
        "sku": prev["sku"], "ref_no": prev["ref_no"], "qty": abs(int(prev["qty_change"])),
        "from_code": out["code"] if out else None, "from_name": out["name"] if out else None,
        "to_code": inn["code"] if inn else None, "to_name": inn["name"] if inn else None,
        "from_after": int(out["on_hand"]) if out else None, "to_after": int(inn["on_hand"]) if inn else None,
        "product_id": int(prev["product_id"]),
    }


async def transfer_stock(
    user_id: int,
    sku: str,
    from_code: str,
    to_code: str,
    qty: int,
    ref_no: str,
    note: str | None = None,
    idempotency_key: str | None = None,
    source: str = "web",
) -> dict[str, Any]:
    """Atomically move qty of a product from one warehouse to another.

    Stored as a pair of stock_movements rows with movement_type 'TRANSFER' (allowed by the existing
    CHECK constraint): -qty at the source warehouse and +qty at the destination, sharing ref_no.
    """
    import json
    from psycopg.errors import UniqueViolation

    try:
        qty = int(qty)
    except (TypeError, ValueError):
        return _transfer_fail("จำนวนโอนย้ายต้องเป็นจำนวนเต็ม")
    if qty <= 0:
        return _transfer_fail("จำนวนโอนย้ายต้องมากกว่า 0")
    if qty > MAX_STOCK_QTY:
        return _transfer_fail("จำนวนมากเกินไป")
    ref_no = (ref_no or "").strip()
    if not ref_no:
        return _transfer_fail("กรุณาระบุเลขที่เอกสาร (ref_no) สำหรับการโอนย้าย")
    if len(ref_no) > 64:
        return _transfer_fail("เลขที่เอกสารยาวเกิน 64 ตัวอักษร")
    note = (note or "").strip()[:500] or None
    key = _clean_idem_key(idempotency_key)
    if key and len(key) > 120:
        key = key[:120]

    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "SELECT id, sku, name, unit, min_stock_level FROM products "
                    "WHERE upper(sku) = upper(%s) AND is_active = TRUE", ((sku or "").strip(),))
                product = await cur.fetchone()
                if not product:
                    return _transfer_fail(f"ไม่พบรหัสสินค้า {sku}")
                whs = {}
                for side, code in (("from", from_code), ("to", to_code)):
                    cur = await conn.execute(
                        "SELECT id, code, name, is_active FROM warehouses WHERE upper(code) = upper(%s)",
                        ((code or "").strip(),))
                    w = await cur.fetchone()
                    if not w or not w["is_active"]:
                        return _transfer_fail(f"ไม่พบคลัง {code} หรือคลังถูกปิดใช้งาน")
                    whs[side] = w
                src, dst = whs["from"], whs["to"]
                if int(src["id"]) == int(dst["id"]):
                    return _transfer_fail("คลังต้นทางและคลังปลายทางต้องไม่ใช่คลังเดียวกัน")

                denied = await _transfer_permission(conn, user_id, int(src["id"]), int(dst["id"]),
                                                    f"{src['name']} ({src['code']})")
                if denied:
                    return _transfer_fail(denied, forbidden=True)

                if key:
                    prev = await _transfer_prev(conn, key)
                    if prev:
                        return await _transfer_done_result(None, prev, key)

                # Ensure both inventory rows exist, then lock in ascending warehouse-id order (deadlock-safe).
                for wid in sorted([int(src["id"]), int(dst["id"])]):
                    await conn.execute(
                        """
                        INSERT INTO inventory (product_id, warehouse_id, on_hand_qty, reserved_qty, incoming_qty)
                        VALUES (%s, %s, 0, 0, 0) ON CONFLICT (product_id, warehouse_id) DO NOTHING
                        """,
                        (product["id"], wid),
                    )
                cur = await conn.execute(
                    """
                    SELECT warehouse_id, on_hand_qty, reserved_qty FROM inventory
                    WHERE product_id = %s AND warehouse_id IN (%s, %s)
                    ORDER BY warehouse_id FOR UPDATE
                    """,
                    (product["id"], src["id"], dst["id"]),
                )
                locked = {int(r["warehouse_id"]): r for r in await cur.fetchall()}
                if key:
                    prev = await _transfer_prev(conn, key)
                    if prev:
                        return await _transfer_done_result(None, prev, key)

                s_row, d_row = locked[int(src["id"])], locked[int(dst["id"])]
                s_before, s_res = int(s_row["on_hand_qty"]), int(s_row["reserved_qty"])
                d_before, d_res = int(d_row["on_hand_qty"]), int(d_row["reserved_qty"])
                s_avail = s_before - s_res
                if s_avail < qty:
                    return _transfer_fail(
                        f"สต็อกพร้อมขายใน{src['name']} ({src['code']}) ไม่พอโอน: ต้องการ {qty} "
                        f"แต่พร้อมขาย {s_avail} (มีจริง {s_before}, ติดจอง {s_res})",
                        available=s_avail)
                if d_before + qty > MAX_STOCK_QTY * 10:
                    return _transfer_fail("ยอดคงเหลือปลายทางหลังโอนสูงเกินกว่าที่ระบบรองรับ")
                s_after, d_after = s_before - qty, d_before + qty

                await conn.execute(
                    "UPDATE inventory SET on_hand_qty = %s, updated_at = NOW() WHERE product_id = %s AND warehouse_id = %s",
                    (s_after, product["id"], src["id"]))
                await conn.execute(
                    "UPDATE inventory SET on_hand_qty = %s, updated_at = NOW() WHERE product_id = %s AND warehouse_id = %s",
                    (d_after, product["id"], dst["id"]))
                route = f"{src['code']}→{dst['code']}"
                out_note = f"[โอนย้ายออก {route}]" + (f" {note}" if note else "")
                in_note = f"[โอนย้ายเข้า {route}]" + (f" {note}" if note else "")
                cur = await conn.execute(
                    """
                    INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note,
                                                 created_by, idempotency_key)
                    VALUES (%s, %s, 'TRANSFER', %s, %s, %s, %s, %s) RETURNING id
                    """,
                    (product["id"], src["id"], -qty, ref_no, out_note, user_id, key))
                out_id = int((await cur.fetchone())["id"])
                cur = await conn.execute(
                    """
                    INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note,
                                                 created_by, idempotency_key)
                    VALUES (%s, %s, 'TRANSFER', %s, %s, %s, %s, %s) RETURNING id
                    """,
                    (product["id"], dst["id"], qty, ref_no, in_note, user_id, (key + ":in") if key else None))
                in_id = int((await cur.fetchone())["id"])
                await conn.execute(
                    "INSERT INTO chatbot_logs (user_id, raw_query, matched_product_id, response_type) "
                    "VALUES (%s, %s, %s, 'stock_transfer')",
                    (user_id, json.dumps({
                        "sku": product["sku"], "from": src["code"], "to": dst["code"], "qty": qty, "ref_no": ref_no,
                        "note": note, "from_before": s_before, "from_after": s_after, "to_before": d_before,
                        "to_after": d_after, "source": source}, ensure_ascii=False), product["id"]),
                )
    except UniqueViolation:
        if key:
            prev = await fetch_one(
                "SELECT m.id, m.movement_type, m.qty_change, m.ref_no, m.product_id, p.sku FROM stock_movements m "
                "JOIN products p ON p.id = m.product_id WHERE m.idempotency_key = %s", (key,))
            if prev:
                return await _transfer_done_result(None, prev, key)
        return _transfer_fail("รายการนี้กำลังถูกประมวลผล กรุณาลองใหม่อีกครั้ง")

    return {
        "success": True, "already_done": False, "message": "โอนย้ายสินค้าระหว่างคลังเรียบร้อย",
        "sku": product["sku"], "product_id": int(product["id"]), "product_name": product["name"],
        "unit": product["unit"], "qty": qty, "ref_no": ref_no, "note": note,
        "from_code": src["code"], "from_name": src["name"], "to_code": dst["code"], "to_name": dst["name"],
        "from_before": s_before, "from_after": s_after, "from_available_after": s_after - s_res,
        "to_before": d_before, "to_after": d_after, "to_available_after": d_after - d_res,
        "movement_out_id": out_id, "movement_in_id": in_id,
    }


# ------------------------------------------------------------------ low stock
async def product_stock_totals(product_id: int, warehouse_ids: list[int] | None = None) -> dict[str, Any] | None:
    if warehouse_ids is not None and not warehouse_ids:
        return await fetch_one(
            "SELECT p.id, p.sku, p.name, p.unit, p.min_stock_level, "
            "0 AS total_available, 0 AS total_on_hand FROM products p WHERE p.id = %s",
            (product_id,),
        )
    if warehouse_ids is not None:
        wh_list = list(warehouse_ids)
        return await fetch_one(
            """
            SELECT p.id, p.sku, p.name, p.unit, p.min_stock_level,
                   COALESCE((SELECT SUM(i.available_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id
                             WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN' AND i.warehouse_id = ANY(%s)), 0) AS total_available,
                   COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id
                             WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN' AND i.warehouse_id = ANY(%s)), 0) AS total_on_hand
            FROM products p WHERE p.id = %s
            """,
            (wh_list, wh_list, product_id),
        )
    row = await fetch_one(
        """
        SELECT p.id, p.sku, p.name, p.unit, p.min_stock_level,
               COALESCE((SELECT SUM(i.available_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id
                         WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN'), 0) AS total_available,
               COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i JOIN warehouses w ON w.id = i.warehouse_id
                         WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN'), 0) AS total_on_hand
        FROM products p WHERE p.id = %s
        """,
        (product_id,),
    )
    return row


async def list_low_stock(search: str | None = None, limit: int = 200,
                         warehouse_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """Active products with min_stock_level > 0 whose total available (in scope) <= min_stock_level."""
    if warehouse_ids is not None and not warehouse_ids:
        return []
    params: dict[str, Any] = {"limit": _clamp_limit(limit, default=200, maximum=1000)}
    cond = ""
    if search and search.strip():
        cond = " AND (p.sku ILIKE %(like)s ESCAPE '\\' OR p.name ILIKE %(like)s ESCAPE '\\')"
        params["like"] = _like_pattern(search.strip())
    wh_cond = "w.is_active AND upper(w.code) <> 'WH-RTN'"
    if warehouse_ids is not None:
        wh_cond = "w.is_active AND upper(w.code) <> 'WH-RTN' AND i.warehouse_id = ANY(%(wh_ids)s)"
        params["wh_ids"] = list(warehouse_ids)
    rows = await fetch_all(
        f"""
        SELECT p.id, p.sku, p.name, p.unit, p.min_stock_level,
               COALESCE(SUM(CASE WHEN {wh_cond} THEN i.available_qty ELSE 0 END), 0) AS total_available,
               COALESCE(SUM(CASE WHEN {wh_cond} THEN i.on_hand_qty ELSE 0 END), 0) AS total_on_hand
        FROM products p
        LEFT JOIN inventory i ON i.product_id = p.id
        LEFT JOIN warehouses w ON w.id = i.warehouse_id
        WHERE p.is_active AND p.min_stock_level > 0 {cond}
        GROUP BY p.id
        HAVING COALESCE(SUM(CASE WHEN {wh_cond} THEN i.available_qty ELSE 0 END), 0) <= p.min_stock_level
        ORDER BY (COALESCE(SUM(CASE WHEN {wh_cond} THEN i.available_qty ELSE 0 END), 0)::numeric
                  / p.min_stock_level), p.sku
        LIMIT %(limit)s
        """,
        params,
    )
    if not rows:
        return []
    ids = [int(r["id"]) for r in rows]
    if warehouse_ids is not None:
        br = await fetch_all(
            """
            SELECT i.product_id, w.code, w.name, COALESCE(i.on_hand_qty, 0) AS on_hand_qty,
                   COALESCE(i.available_qty, 0) AS available_qty
            FROM warehouses w LEFT JOIN inventory i ON i.warehouse_id = w.id AND i.product_id = ANY(%s)
            WHERE w.is_active AND upper(w.code) <> 'WH-RTN' AND i.product_id IS NOT NULL AND w.id = ANY(%s)
            ORDER BY w.code
            """,
            (ids, list(warehouse_ids)),
        )
    else:
        br = await fetch_all(
            """
            SELECT i.product_id, w.code, w.name, COALESCE(i.on_hand_qty, 0) AS on_hand_qty,
                   COALESCE(i.available_qty, 0) AS available_qty
            FROM warehouses w LEFT JOIN inventory i ON i.warehouse_id = w.id AND i.product_id = ANY(%s)
            WHERE w.is_active AND upper(w.code) <> 'WH-RTN' AND i.product_id IS NOT NULL
            ORDER BY w.code
            """,
            (ids,),
        )
    by_p: dict[int, list[dict[str, Any]]] = {}
    for b in br:
        by_p.setdefault(int(b["product_id"]), []).append(
            {"code": b["code"], "name": b["name"], "on_hand_qty": int(b["on_hand_qty"]),
             "available_qty": int(b["available_qty"])})
    out = []
    for r in rows:
        out.append({
            "product_id": int(r["id"]), "sku": r["sku"], "name": r["name"], "unit": r["unit"],
            "min_stock_level": int(r["min_stock_level"]), "total_available": int(r["total_available"]),
            "total_on_hand": int(r["total_on_hand"]), "warehouses": by_p.get(int(r["id"]), []),
        })
    return out


async def low_stock_alert_recipients() -> list[dict[str, Any]]:
    return await fetch_all(
        "SELECT id, line_user_id FROM users WHERE is_active AND role IN ('admin', 'warehouse') "
        "AND line_user_id IS NOT NULL ORDER BY id")


async def claim_low_stock_alert(product_id: int, cooldown_hours: int, total_available: int,
                                min_level: int) -> bool:
    """Per-product dedup: returns True (and records the alert) only if no alert was sent within the cooldown
    and the product has not been restocked above the threshold since the last alert."""
    import json

    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(16016, %s)", (int(product_id),))
            cur = await conn.execute(
                """
                SELECT response_type, created_at >= NOW() - make_interval(hours => %s) AS recent
                FROM chatbot_logs
                WHERE matched_product_id = %s AND response_type IN (%s, %s)
                ORDER BY id DESC LIMIT 1
                """,
                (int(cooldown_hours), int(product_id), LOW_STOCK_ALERT_EVENT, LOW_STOCK_CLEAR_EVENT),
            )
            last = await cur.fetchone()
            if last and last["response_type"] == LOW_STOCK_ALERT_EVENT and last["recent"]:
                return False
            await conn.execute(
                "INSERT INTO chatbot_logs (raw_query, matched_product_id, response_type) VALUES (%s, %s, %s)",
                (json.dumps({"total_available": total_available, "min_stock_level": min_level}),
                 int(product_id), LOW_STOCK_ALERT_EVENT),
            )
            return True


async def release_low_stock_alert(product_id: int) -> None:
    """Undo a claim when every push failed, so the next movement can retry."""
    await execute(
        "DELETE FROM chatbot_logs WHERE id = (SELECT id FROM chatbot_logs WHERE matched_product_id = %s "
        "AND response_type = %s ORDER BY id DESC LIMIT 1)",
        (int(product_id), LOW_STOCK_ALERT_EVENT))


async def clear_low_stock_alert(product_id: int) -> None:
    row = await fetch_one(
        "SELECT response_type FROM chatbot_logs WHERE matched_product_id = %s AND response_type IN (%s, %s) "
        "ORDER BY id DESC LIMIT 1",
        (int(product_id), LOW_STOCK_ALERT_EVENT, LOW_STOCK_CLEAR_EVENT))
    if row and row["response_type"] == LOW_STOCK_ALERT_EVENT:
        await execute(
            "INSERT INTO chatbot_logs (raw_query, matched_product_id, response_type) VALUES ('restocked', %s, %s)",
            (int(product_id), LOW_STOCK_CLEAR_EVENT))


# ------------------------------------------------------------------ LINE: pending transfer flow (chatbot_logs)
PENDING_TRANSFER_TTL_MINUTES = 10
TRANSFER_PENDING_TYPES = ("pending_xfer_sku", "pending_xfer_src", "pending_xfer_dst", "pending_xfer_qty",
                          "pending_xfer_ref")


async def start_pending_transfer(user_id: int, line_user_id: str, step: str, product_id: int | None,
                                 data: dict[str, Any]) -> None:
    import json

    await execute(
        """
        INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, matched_product_id, response_type)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (user_id, line_user_id, json.dumps(data, ensure_ascii=False), product_id, "pending_xfer_" + step),
    )


async def get_pending_transfer(line_user_id: str, user_id: int) -> dict[str, Any] | None:
    import json

    row = await fetch_one(
        """
        SELECT l.id, l.user_id, l.matched_product_id, l.raw_query, l.response_type,
               l.created_at >= NOW() - make_interval(mins => %s) AS fresh
        FROM chatbot_logs l
        WHERE l.line_user_id = %s
          AND l.response_type IN ('pending_xfer_sku', 'pending_xfer_src', 'pending_xfer_dst', 'pending_xfer_qty',
                                  'pending_xfer_ref', 'xfer_cleared')
        ORDER BY l.id DESC LIMIT 1
        """,
        (PENDING_TRANSFER_TTL_MINUTES, line_user_id),
    )
    if not row or row["response_type"] not in TRANSFER_PENDING_TYPES:
        return None
    if not row["fresh"] or row["user_id"] != user_id:
        return None
    try:
        data = json.loads(row["raw_query"] or "{}")
    except Exception:
        data = {}
    return {"id": row["id"], "step": row["response_type"].replace("pending_xfer_", ""),
            "product_id": row["matched_product_id"], "data": data if isinstance(data, dict) else {}}


async def clear_pending_transfer(user_id: int, line_user_id: str) -> None:
    await execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, '[transfer] cleared', 'xfer_cleared')",
        (user_id, line_user_id),
    )


# ------------------------------------------------------------------ audit log viewer
AUDIT_LOG_TYPES = (
    "prod_edited", "product_deleted", "prod_sku_released", "photo_deleted", "prod_created",
    AUDIT_WAREHOUSE_EVENT, AUDIT_PRODUCT_EVENT, AUDIT_PHOTO_ADD_EVENT, AUDIT_PHOTO_DEL_EVENT,
    PRODUCT_PERM_EVENT, LOW_STOCK_ALERT_EVENT,
    "user_perm_logistics", "shipment_event",  # UO-19
    "user_perm_ocr", "ocr_scan", "accounting_entry",  # UO-20
    "rma_event", "stocktake_event",  # UO-21
    "user_perm_cost", "supplier_event", "po_event", "product_cost_event",  # UO-22
    "customer_event", "ar_invoice_event", "ar_payment_event", "bulk_import_event", "backup_export_event",  # UO-23
    "quote_event", "quote_profile",  # UO-24
    "perm_role_cfg", "perm_user_cfg", "audit_perm_change",  # UO-37
    "perm_groups_cfg", "perm_user_group", "perm_user_wh",  # UO-38/UO-41
    "audit_category_rename", "audit_category_delete", "trip_plan_event", "promo_event", "promo_push_log", "sales_push_cfg", "sales_push_log",
)


async def audit_movements(date_from: Any = None, date_to: Any = None, limit: int = 3000) -> list[dict[str, Any]]:
    conds = ["TRUE"]
    params: dict[str, Any] = {"limit": limit}
    if date_from is not None:
        conds.append("m.created_at >= %(df)s")
        params["df"] = date_from
    if date_to is not None:
        conds.append("m.created_at < %(dt)s")
        params["dt"] = date_to
    return await fetch_all(
        f"""
        SELECT m.id, m.created_at, m.movement_type, m.qty_change, m.ref_no, m.note, m.created_by,
               p.id AS product_id, p.sku, p.name AS product_name, p.unit,
               w.code AS warehouse_code, w.name AS warehouse_name,
               u.username, u.full_name
        FROM stock_movements m
        JOIN products p ON p.id = m.product_id
        JOIN warehouses w ON w.id = m.warehouse_id
        JOIN users u ON u.id = m.created_by
        WHERE {" AND ".join(conds)}
        ORDER BY m.created_at DESC, m.id DESC
        LIMIT %(limit)s
        """,
        params,
    )


async def audit_logs(date_from: Any = None, date_to: Any = None, limit: int = 3000) -> list[dict[str, Any]]:
    conds = ["l.response_type = ANY(%(types)s)"]
    params: dict[str, Any] = {"limit": limit, "types": list(AUDIT_LOG_TYPES)}
    if date_from is not None:
        conds.append("l.created_at >= %(df)s")
        params["df"] = date_from
    if date_to is not None:
        conds.append("l.created_at < %(dt)s")
        params["dt"] = date_to
    return await fetch_all(
        f"""
        SELECT l.id, l.created_at, l.user_id, l.raw_query, l.response_type, l.matched_product_id,
               p.sku, p.name AS product_name,
               u.username, u.full_name
        FROM chatbot_logs l
        LEFT JOIN products p ON p.id = l.matched_product_id
        LEFT JOIN users u ON u.id = l.user_id
        WHERE {" AND ".join(conds)}
        ORDER BY l.created_at DESC, l.id DESC
        LIMIT %(limit)s
        """,
        params,
    )


async def users_brief() -> dict[int, dict[str, Any]]:
    rows = await fetch_all("SELECT id, username, full_name, role FROM users")
    return {int(r["id"]): r for r in rows}


async def warehouses_brief() -> dict[int, dict[str, Any]]:
    rows = await fetch_all("SELECT id, code, name FROM warehouses")
    return {int(r["id"]): r for r in rows}


async def create_transfer_confirm(user_id: int, line_user_id: str, product_id: int, payload: dict[str, Any]) -> int:
    import json

    row = await fetch_one(
        """
        INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, matched_product_id, response_type)
        VALUES (%s, %s, %s, %s, 'xfer_confirm') RETURNING id
        """,
        (user_id, line_user_id, json.dumps(payload, ensure_ascii=False), product_id),
    )
    return int(row["id"])


async def get_transfer_confirm(log_id: int) -> dict[str, Any] | None:
    import json

    row = await fetch_one(
        """
        SELECT id, user_id, line_user_id, raw_query, response_type, matched_product_id,
               created_at >= NOW() - make_interval(mins => 10) AS fresh
        FROM chatbot_logs WHERE id = %s AND response_type IN ('xfer_confirm', 'xfer_done', 'xfer_cancelled')
        """,
        (int(log_id),),
    )
    if not row:
        return None
    try:
        row["data"] = json.loads(row["raw_query"] or "{}")
    except Exception:
        row["data"] = {}
    row["user_id"] = int(row["user_id"]) if row["user_id"] is not None else None
    return row


async def mark_transfer_confirm(log_id: int, response_type: str) -> None:
    await execute("UPDATE chatbot_logs SET response_type = %s WHERE id = %s AND response_type = 'xfer_confirm'",
                  (response_type, int(log_id)))


# ------------------------------------------------------------------ UO-17: LIFF barcode / QR scanner lookup
async def find_product_for_scan(code: str) -> tuple[dict[str, Any] | None, str | None]:
    """Active product by exact barcode first, then case-insensitive exact SKU. Returns (product, matched_by)."""
    q = (code or "").strip()
    if not q:
        return None, None
    row = await fetch_one(_PRODUCT_SELECT + " WHERE p.is_active AND p.barcode = %s ORDER BY p.id LIMIT 1", (q,))
    if row:
        return row, "barcode"
    row = await fetch_one(_PRODUCT_SELECT + " WHERE p.is_active AND upper(p.sku) = upper(%s) LIMIT 1", (q,))
    if row:
        return row, "sku"
    return None, None


async def scan_user_warehouse_flags(user_id: int) -> dict[str, dict[str, bool]]:
    rows = await fetch_all(
        "SELECT w.code, uw.can_deduct, uw.can_receive, uw.can_transfer FROM user_warehouses uw "
        "JOIN warehouses w ON w.id = uw.warehouse_id WHERE uw.user_id = %s",
        (int(user_id),),
    )
    return {r["code"]: {"can_receive": bool(r["can_receive"]), "can_deduct": bool(r["can_deduct"]),
                        "can_transfer": bool(r["can_transfer"])} for r in rows}


# ------------------------------------------------------------------ UO-18: B2B project stock reservation (RESERVE / RELEASE)
# Uses the existing tables only: inventory.reserved_qty, stock_movements (RESERVE/RELEASE are allowed by the
# existing CHECK constraint), reservations (one row per reservation) and chatbot_logs (optional project/customer/
# note metadata per reservation, keyed by reservation id). No schema change.
RESERVE_ROLES = ("admin", "warehouse", "sales")
RESERVATION_META_EVENT = "rsv_meta"
RESERVE_FORBIDDEN_MSG = "บัญชีของคุณไม่มีสิทธิ์จอง/ปลดจองสต็อก (สำหรับผู้ดูแลระบบ พนักงานคลัง และฝ่ายขายเท่านั้น)"


def _rsv_fail(message: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"success": False, "message": message, "already_done": False}
    base.update(extra)
    return base


def encode_reservation_label(project_name: str | None, customer_name: str | None, ref_no: str) -> str:
    project = " ".join(str(project_name or "").split())
    customer = " ".join(str(customer_name or "").split())
    if project and customer:
        label = f"{project} / {customer}"
    else:
        label = project or customer or f"เอกสาร {ref_no}"
    return label[:255]


def decode_reservation_label(label: Any, ref_no: Any = None) -> tuple[str, str]:
    text = str(label or "")
    if ref_no and text == f"เอกสาร {ref_no}":
        return "", ""
    if " / " in text:
        a, b = text.split(" / ", 1)
        return a, b
    return text, ""


async def _reserve_permission(conn: Any, user_id: int, warehouse_id: int, wh_label: str) -> str | None:
    """admin: always. warehouse/sales: must be assigned to the warehouse. viewer: never."""
    cur = await conn.execute("SELECT role FROM users WHERE id = %s AND is_active = TRUE", (user_id,))
    u = await cur.fetchone()
    if not u:
        return "ไม่พบบัญชีผู้ใช้หรือบัญชีถูกปิดใช้งาน"
    role = u["role"]
    from app import permissions as _perm

    await _perm.ensure_loaded(conn=conn)
    if not _perm.can({"id": int(user_id), "role": role, "is_active": True}, "stock.reserve"):
        return RESERVE_FORBIDDEN_MSG
    if role != "admin":
        _pu = {"id": int(user_id), "role": role, "is_active": True}
        if _perm.has_custom_warehouse_scope(_pu):
            cur = await conn.execute("SELECT code FROM warehouses WHERE id = %s", (warehouse_id,))
            wr = await cur.fetchone()
            if not wr or not _perm.can_warehouse(_pu, wr["code"], "reserve"):
                return f"คุณไม่ได้รับมอบหมายให้ดูแล{wh_label} จึงจอง/ปลดจองสต็อกในคลังนี้ไม่ได้"
        else:
            cur = await conn.execute(
                "SELECT can_deduct, can_receive, can_transfer FROM user_warehouses "
                "WHERE user_id = %s AND warehouse_id = %s", (user_id, warehouse_id))
            p = await cur.fetchone()
            if not p or not (p["can_deduct"] or p["can_transfer"] or p["can_receive"]):
                return f"คุณไม่ได้รับมอบหมายให้ดูแล{wh_label} จึงจอง/ปลดจองสต็อกในคลังนี้ไม่ได้"
    return None


async def reserve_permission_error(user_id: int, warehouse_code: str | None = None) -> str | None:
    """Live permission check. Without a warehouse: role-level check only (plus 'assigned to any warehouse')."""
    async with _get_pool().connection() as conn:
        if warehouse_code:
            cur = await conn.execute("SELECT id, code, name FROM warehouses WHERE upper(code) = upper(%s)",
                                     (warehouse_code,))
            w = await cur.fetchone()
            if not w:
                return f"ไม่พบคลัง {warehouse_code}"
            return await _reserve_permission(conn, user_id, int(w["id"]), f"{w['name']} ({w['code']})")
        cur = await conn.execute("SELECT role FROM users WHERE id = %s AND is_active = TRUE", (user_id,))
        u = await cur.fetchone()
        if not u:
            return "ไม่พบบัญชีผู้ใช้หรือบัญชีถูกปิดใช้งาน"
        from app import permissions as _perm

        await _perm.ensure_loaded(conn=conn)
        if not _perm.can({"id": int(user_id), "role": u["role"], "is_active": True}, "stock.reserve"):
            return RESERVE_FORBIDDEN_MSG
        if u["role"] != "admin":
            _pu = {"id": int(user_id), "role": u["role"], "is_active": True}
            eff = _perm.effective_warehouses(_pu)
            if eff is not None:
                if not any(acts.get("reserve") for acts in eff.values()):
                    return "คุณยังไม่ได้รับสิทธิ์จองสต็อกในคลังใด"
            else:
                cur = await conn.execute("SELECT 1 FROM user_warehouses WHERE user_id = %s AND "
                                         "(can_deduct OR can_transfer OR can_receive) LIMIT 1", (user_id,))
                if not await cur.fetchone():
                    return "คุณยังไม่ได้รับมอบหมายคลังใด จึงจอง/ปลดจองสต็อกไม่ได้"
        return None


async def reservable_warehouse_codes(user_id: int, role: str) -> list[str] | None:
    """None = all warehouses; otherwise the list of assigned warehouse codes."""
    if role == "admin":
        return None
    rows = await fetch_all(
        "SELECT w.code FROM user_warehouses uw JOIN warehouses w ON w.id = uw.warehouse_id "
        "WHERE uw.user_id = %s AND (uw.can_deduct OR uw.can_transfer OR uw.can_receive)", (int(user_id),))
    return [r["code"] for r in rows]


async def _rsv_prev(conn: Any, key: str) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT m.id, m.movement_type, m.qty_change, m.ref_no, m.note, m.product_id, m.warehouse_id,
               p.sku, p.name AS product_name, p.unit, w.code AS warehouse_code, w.name AS warehouse_name,
               COALESCE(i.on_hand_qty, 0) AS on_hand, COALESCE(i.reserved_qty, 0) AS reserved
        FROM stock_movements m JOIN products p ON p.id = m.product_id JOIN warehouses w ON w.id = m.warehouse_id
        LEFT JOIN inventory i ON i.product_id = m.product_id AND i.warehouse_id = m.warehouse_id
        WHERE m.idempotency_key = %s
        """,
        (key,),
    )
    return await cur.fetchone()


def _rsv_done(prev: dict[str, Any], movement_type: str) -> dict[str, Any]:
    if prev["movement_type"] != movement_type:
        return _rsv_fail("รหัสกันทำซ้ำนี้ถูกใช้กับรายการประเภทอื่นแล้ว")
    on_hand, reserved = int(prev["on_hand"]), int(prev["reserved"])
    return {
        "success": True, "already_done": True,
        "message": "รายการนี้ถูกบันทึกไปแล้วก่อนหน้านี้ (ไม่บันทึกซ้ำ)",
        "movement_id": int(prev["id"]), "sku": prev["sku"], "product_name": prev["product_name"],
        "unit": prev["unit"], "warehouse_code": prev["warehouse_code"], "warehouse_name": prev["warehouse_name"],
        "qty": abs(int(prev["qty_change"])), "ref_no": prev["ref_no"],
        "on_hand": on_hand, "reserved_qty": reserved, "available": on_hand - reserved,
        "on_hand_after": on_hand, "reserved_after": reserved, "available_after": on_hand - reserved,
    }


async def _rsv_target(conn: Any, sku: str, warehouse_code: str) -> tuple[dict[str, Any] | None, str | None]:
    cur = await conn.execute(
        "SELECT id, sku, name, unit FROM products WHERE upper(sku) = upper(%s) AND is_active = TRUE",
        ((sku or "").strip(),))
    product = await cur.fetchone()
    if not product:
        return None, f"ไม่พบรหัสสินค้า {sku} หรือสินค้าถูกปิดใช้งาน"
    cur = await conn.execute(
        "SELECT id, code, name, is_active FROM warehouses WHERE upper(code) = upper(%s)",
        ((warehouse_code or "").strip(),))
    wh = await cur.fetchone()
    if not wh or not wh["is_active"]:
        return None, f"ไม่พบคลัง {warehouse_code} หรือคลังถูกปิดใช้งาน"
    if is_quarantine_warehouse(wh["code"]):
        return None, "ไม่สามารถจองสินค้าจากคลังพักสินค้า (WH-RTN) ได้ กรุณาตรวจเช็คและโอนไปสต๊อกขายก่อน"
    return {"product": product, "warehouse": wh}, None


def _rsv_validate(qty: Any, ref_no: Any, verb: str) -> tuple[int, str, str | None]:
    try:
        q = int(str(qty).replace(",", "").strip())
    except (TypeError, ValueError):
        return 0, "", f"จำนวน{verb}ต้องเป็นจำนวนเต็ม"
    if q <= 0:
        return 0, "", f"จำนวน{verb}ต้องมากกว่า 0"
    if q > MAX_STOCK_QTY:
        return 0, "", "จำนวนมากเกินไป"
    ref = str(ref_no or "").strip()
    if not ref:
        return q, "", "กรุณาระบุเลขที่เอกสาร (PO/QT/เลขที่โครงการ) ซึ่งเป็นข้อมูลบังคับ"
    if len(ref) > 64:
        return q, "", "เลขที่เอกสารยาวเกิน 64 ตัวอักษร"
    return q, ref, None


async def reserve_stock(
    user_id: int,
    sku: str,
    warehouse_code: str,
    qty: Any,
    ref_no: str,
    project_name: str | None = None,
    customer_name: str | None = None,
    note: str | None = None,
    idempotency_key: str | None = None,
    source: str = "web",
) -> dict[str, Any]:
    """Atomically reserve qty for a project: lock inventory FOR UPDATE, require available >= qty,
    increase reserved_qty, insert a reservations row, a RESERVE movement and metadata (one transaction)."""
    import json
    from psycopg.errors import UniqueViolation

    qty_i, ref, err = _rsv_validate(qty, ref_no, "จอง")
    if err:
        return _rsv_fail(err)
    project_name = " ".join(str(project_name or "").split())[:200] or None
    customer_name = " ".join(str(customer_name or "").split())[:200] or None
    note = " ".join(str(note or "").split())[:400] or None
    key = _clean_idem_key(idempotency_key)
    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                target, terr = await _rsv_target(conn, sku, warehouse_code)
                if terr or not target:
                    return _rsv_fail(terr or "ไม่พบสินค้า")
                product, wh = target["product"], target["warehouse"]
                denied = await _reserve_permission(conn, user_id, int(wh["id"]), f"{wh['name']} ({wh['code']})")
                if denied:
                    return _rsv_fail(denied, forbidden=True)
                if key:
                    prev = await _rsv_prev(conn, key)
                    if prev:
                        return _rsv_done(prev, "RESERVE")
                on_hand, reserved = await _lock_inventory(conn, int(product["id"]), int(wh["id"]))
                if key:
                    prev = await _rsv_prev(conn, key)
                    if prev:
                        return _rsv_done(prev, "RESERVE")
                available = on_hand - reserved
                unit = product["unit"] or "ชิ้น"
                if available < qty_i:
                    return _rsv_fail(
                        f"จองไม่ได้: สต็อกที่ขายได้จริงใน{wh['name']} ({wh['code']}) ไม่พอ "
                        f"ต้องการจอง {qty_i} {unit} แต่ขายได้จริง {available} {unit} "
                        f"(คงเหลือจริง {on_hand}, ติดจอง {reserved})",
                        available=available, conflict=True)
                new_reserved = reserved + qty_i
                await conn.execute(
                    "UPDATE inventory SET reserved_qty = %s, updated_at = NOW() "
                    "WHERE product_id = %s AND warehouse_id = %s",
                    (new_reserved, product["id"], wh["id"]))
                cur = await conn.execute(
                    """
                    INSERT INTO reservations (product_id, warehouse_id, qty, customer_or_project, ref_no, status,
                                              created_by)
                    VALUES (%s, %s, %s, %s, %s, 'ACTIVE', %s) RETURNING id
                    """,
                    (product["id"], wh["id"], qty_i,
                     encode_reservation_label(project_name, customer_name, ref), ref, user_id))
                rid = int((await cur.fetchone())["id"])
                label = encode_reservation_label(project_name, customer_name, ref)
                mv_note = f"[จอง #{rid}] {label}" + (f" · {note}" if note else "")
                cur = await conn.execute(
                    """
                    INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note,
                                                 created_by, idempotency_key)
                    VALUES (%s, %s, 'RESERVE', %s, %s, %s, %s, %s) RETURNING id
                    """,
                    (product["id"], wh["id"], qty_i, ref, mv_note[:500], user_id, key))
                mid = int((await cur.fetchone())["id"])
                await conn.execute(
                    "INSERT INTO chatbot_logs (user_id, raw_query, matched_product_id, response_type) "
                    "VALUES (%s, %s, %s, %s)",
                    (user_id, json.dumps({"reservation_id": rid, "movement_id": mid, "project_name": project_name,
                                          "customer_name": customer_name, "note": note, "source": source,
                                          "original_qty": qty_i}, ensure_ascii=False),
                     product["id"], RESERVATION_META_EVENT))
    except UniqueViolation:
        if key:
            async with _get_pool().connection() as conn:
                prev = await _rsv_prev(conn, key)
            if prev:
                return _rsv_done(prev, "RESERVE")
        return _rsv_fail("รายการนี้กำลังถูกประมวลผล กรุณาลองใหม่อีกครั้ง")
    return {
        "success": True, "already_done": False, "message": "จองสต็อกเรียบร้อย",
        "reservation_id": rid, "movement_id": mid, "product_id": int(product["id"]),
        "sku": product["sku"], "product_name": product["name"], "unit": unit, "qty": qty_i, "ref_no": ref,
        "project_name": project_name, "customer_name": customer_name, "note": note,
        "warehouse_code": wh["code"], "warehouse_name": wh["name"],
        "on_hand": on_hand, "on_hand_after": on_hand,
        "reserved_before": reserved, "reserved_qty": new_reserved, "reserved_after": new_reserved,
        "available_before": available, "available": available - qty_i, "available_after": available - qty_i,
    }


async def _reservation_meta(conn: Any, ids: list[int]) -> dict[int, dict[str, Any]]:
    import json

    if not ids:
        return {}
    cur = await conn.execute(
        "SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC", (RESERVATION_META_EVENT,))
    out: dict[int, dict[str, Any]] = {}
    wanted = set(ids)
    for r in await cur.fetchall():
        try:
            d = json.loads(r["raw_query"] or "{}")
            rid = int(d.get("reservation_id"))
        except Exception:
            continue
        if rid in wanted:
            out[rid] = d
    return out


async def release_stock(
    user_id: int,
    sku: str | None = None,
    warehouse_code: str | None = None,
    qty: Any = None,
    ref_no: str | None = None,
    reservation_id: int | None = None,
    note: str | None = None,
    idempotency_key: str | None = None,
    source: str = "web",
) -> dict[str, Any]:
    """Atomically release reserved qty. Either reservation_id (release that reservation row, fully or partially)
    or sku + warehouse (+ optional ref_no: reservations with that ref are released first, oldest first)."""
    from psycopg.errors import UniqueViolation

    note = " ".join(str(note or "").split())[:400] or None
    key = _clean_idem_key(idempotency_key)
    rid_in = int(reservation_id) if reservation_id else None
    ref_in = str(ref_no or "").strip()
    if len(ref_in) > 64:
        return _rsv_fail("เลขที่เอกสารยาวเกิน 64 ตัวอักษร")
    if rid_in is None:
        if not (sku or "").strip() or not (warehouse_code or "").strip():
            return _rsv_fail("กรุณาระบุรหัสสินค้าและคลัง หรือระบุรายการจองที่ต้องการปลด")
        if not ref_in:
            return _rsv_fail("กรุณาระบุเลขที่เอกสาร (PO/QT ของรายการจอง หรือเลขที่เอกสารปลดจอง)")
    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                row = None
                if rid_in is not None:
                    cur = await conn.execute(
                        "SELECT r.*, p.sku, w.code AS warehouse_code FROM reservations r "
                        "JOIN products p ON p.id = r.product_id JOIN warehouses w ON w.id = r.warehouse_id "
                        "WHERE r.id = %s", (rid_in,))
                    row = await cur.fetchone()
                    if not row:
                        return _rsv_fail(f"ไม่พบรายการจอง #{rid_in}")
                    sku, warehouse_code = row["sku"], row["warehouse_code"]
                target, terr = await _rsv_target(conn, sku or "", warehouse_code or "")
                if terr or not target:
                    # archived product: still allow releasing its reservation by id
                    if rid_in is None:
                        return _rsv_fail(terr or "ไม่พบสินค้า")
                    cur = await conn.execute("SELECT id, sku, name, unit FROM products WHERE id = %s",
                                             (row["product_id"],))
                    product = await cur.fetchone()
                    cur = await conn.execute("SELECT id, code, name FROM warehouses WHERE id = %s",
                                             (row["warehouse_id"],))
                    wh = await cur.fetchone()
                else:
                    product, wh = target["product"], target["warehouse"]
                denied = await _reserve_permission(conn, user_id, int(wh["id"]), f"{wh['name']} ({wh['code']})")
                if denied:
                    return _rsv_fail(denied, forbidden=True)
                if key:
                    prev = await _rsv_prev(conn, key)
                    if prev:
                        return _rsv_done(prev, "RELEASE")
                on_hand, reserved = await _lock_inventory(conn, int(product["id"]), int(wh["id"]))
                if key:
                    prev = await _rsv_prev(conn, key)
                    if prev:
                        return _rsv_done(prev, "RELEASE")
                unit = product["unit"] or "ชิ้น"

                if rid_in is not None:
                    cur = await conn.execute("SELECT * FROM reservations WHERE id = %s FOR UPDATE", (rid_in,))
                    row = await cur.fetchone()
                    if row["status"] != "ACTIVE":
                        return _rsv_fail(f"รายการจอง #{rid_in} ถูกปลดจอง/ปิดไปแล้ว", conflict=True)
                    if qty in (None, ""):
                        qty_i = int(row["qty"])
                    else:
                        qty_i, _, err = _rsv_validate(qty, "x", "ปลดจอง")
                        if err:
                            return _rsv_fail(err)
                    if qty_i > int(row["qty"]):
                        return _rsv_fail(
                            f"ปลดจองไม่ได้: รายการจอง #{rid_in} คงเหลือจองอยู่ {int(row['qty'])} {unit} "
                            f"แต่ระบุปลด {qty_i} {unit}", conflict=True)
                    ref = ref_in or (row["ref_no"] or f"RSV-{rid_in}")
                    targets = [row]
                else:
                    qty_i, ref, err = _rsv_validate(qty, ref_in, "ปลดจอง")
                    if err:
                        return _rsv_fail(err)
                    cur = await conn.execute(
                        "SELECT * FROM reservations WHERE product_id = %s AND warehouse_id = %s AND status = 'ACTIVE' "
                        "ORDER BY (upper(COALESCE(ref_no, '')) = upper(%s)) DESC, id ASC FOR UPDATE",
                        (product["id"], wh["id"], ref))
                    targets = await cur.fetchall()
                    matching = [t for t in targets if (t["ref_no"] or "").upper() == ref.upper()]
                    if matching:
                        # the ref names existing reservations: only those may be released
                        targets = matching
                        match_total = sum(int(t["qty"]) for t in matching)
                        if qty_i > match_total:
                            return _rsv_fail(
                                f"ปลดจองไม่ได้: รายการจองเอกสาร {ref} ของ {product['sku']} ใน{wh['name']} "
                                f"({wh['code']}) คงเหลือจองอยู่ {match_total} {unit} แต่ระบุปลด {qty_i} {unit}",
                                conflict=True)
                    rows_total = sum(int(t["qty"]) for t in targets)
                    releasable = max(reserved, 0)
                    if qty_i > releasable:
                        return _rsv_fail(
                            f"ปลดจองไม่ได้: {product['sku']} ใน{wh['name']} ({wh['code']}) ติดจองอยู่ {reserved} {unit} "
                            f"แต่ระบุปลด {qty_i} {unit}", conflict=True)
                    del rows_total
                if qty_i > reserved:
                    return _rsv_fail(
                        f"ปลดจองไม่ได้: {product['sku']} ใน{wh['name']} ({wh['code']}) ติดจองอยู่ {reserved} {unit} "
                        f"แต่ระบุปลด {qty_i} {unit}", conflict=True)

                remaining = qty_i
                released_rows: list[dict[str, Any]] = []
                for t in targets:
                    if remaining <= 0:
                        break
                    take = min(remaining, int(t["qty"]))
                    left = int(t["qty"]) - take
                    if left == 0:
                        await conn.execute(
                            "UPDATE reservations SET status = 'CANCELLED', updated_at = NOW() WHERE id = %s",
                            (t["id"],))
                    else:
                        await conn.execute(
                            "UPDATE reservations SET qty = %s, updated_at = NOW() WHERE id = %s", (left, t["id"]))
                    released_rows.append({"reservation_id": int(t["id"]), "qty": take, "ref_no": t["ref_no"],
                                          "closed": left == 0})
                    remaining -= take
                new_reserved = reserved - qty_i
                await conn.execute(
                    "UPDATE inventory SET reserved_qty = %s, updated_at = NOW() "
                    "WHERE product_id = %s AND warehouse_id = %s",
                    (new_reserved, product["id"], wh["id"]))
                ids_txt = ",".join(f"#{x['reservation_id']}" for x in released_rows)
                mv_note = (f"[ปลดจอง {ids_txt}]" if ids_txt else "[ปลดจอง]") + (f" {note}" if note else "")
                cur = await conn.execute(
                    """
                    INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note,
                                                 created_by, idempotency_key)
                    VALUES (%s, %s, 'RELEASE', %s, %s, %s, %s, %s) RETURNING id
                    """,
                    (product["id"], wh["id"], -qty_i, ref, mv_note[:500], user_id, key))
                mid = int((await cur.fetchone())["id"])
    except UniqueViolation:
        if key:
            async with _get_pool().connection() as conn:
                prev = await _rsv_prev(conn, key)
            if prev:
                return _rsv_done(prev, "RELEASE")
        return _rsv_fail("รายการนี้กำลังถูกประมวลผล กรุณาลองใหม่อีกครั้ง")
    return {
        "success": True, "already_done": False, "message": "ปลดจองสต็อกเรียบร้อย",
        "movement_id": mid, "product_id": int(product["id"]), "sku": product["sku"],
        "product_name": product["name"], "unit": unit, "qty": qty_i, "ref_no": ref, "note": note,
        "reservation_id": rid_in, "released": released_rows,
        "warehouse_code": wh["code"], "warehouse_name": wh["name"],
        "on_hand": on_hand, "on_hand_after": on_hand,
        "reserved_before": reserved, "reserved_qty": new_reserved, "reserved_after": new_reserved,
        "available_before": on_hand - reserved, "available": on_hand - new_reserved,
        "available_after": on_hand - new_reserved,
    }


async def list_active_reservations(sku: str | None = None, warehouse_code: str | None = None,
                                   ref_no: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
    import json

    conds = ["r.status = 'ACTIVE'"]
    params: dict[str, Any] = {"limit": max(1, min(int(limit or 1000), 5000))}
    if sku and sku.strip():
        conds.append("upper(p.sku) = upper(%(sku)s)")
        params["sku"] = sku.strip()
    if warehouse_code and warehouse_code.strip():
        conds.append("upper(w.code) = upper(%(wh)s)")
        params["wh"] = warehouse_code.strip()
    if ref_no and ref_no.strip():
        conds.append("upper(COALESCE(r.ref_no, '')) = upper(%(ref)s)")
        params["ref"] = ref_no.strip()
    rows = await fetch_all(
        f"""
        SELECT r.id, r.qty, r.ref_no, r.customer_or_project, r.status, r.expires_at, r.created_at, r.updated_at,
               p.id AS product_id, p.sku, p.name AS product_name, p.unit,
               w.code AS warehouse_code, w.name AS warehouse_name,
               u.username, u.full_name,
               COALESCE(i.on_hand_qty, 0) AS on_hand_qty, COALESCE(i.reserved_qty, 0) AS reserved_qty
        FROM reservations r
        JOIN products p ON p.id = r.product_id
        JOIN warehouses w ON w.id = r.warehouse_id
        LEFT JOIN users u ON u.id = r.created_by
        LEFT JOIN inventory i ON i.product_id = r.product_id AND i.warehouse_id = r.warehouse_id
        WHERE {" AND ".join(conds)}
        ORDER BY r.created_at DESC, r.id DESC
        LIMIT %(limit)s
        """,
        params,
    )
    meta: dict[int, dict[str, Any]] = {}
    if rows:
        for m in await fetch_all("SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC",
                                 (RESERVATION_META_EVENT,)):
            try:
                d = json.loads(m["raw_query"] or "{}")
                meta[int(d.get("reservation_id"))] = d
            except Exception:
                continue
    out = []
    for r in rows:
        d = meta.get(int(r["id"])) or {}
        project, customer = decode_reservation_label(r["customer_or_project"], r["ref_no"])
        if d:
            project = d.get("project_name") or ""
            customer = d.get("customer_name") or ""
        item = dict(r)
        item["project_name"] = project
        item["customer_name"] = customer
        item["note"] = d.get("note")
        item["original_qty"] = d.get("original_qty") or int(r["qty"])
        item["source"] = d.get("source")
        out.append(item)
    return out


# ------------------------------------------------------------------ UO-18: export data + daily summary
async def export_inventory_rows() -> list[dict[str, Any]]:
    return await fetch_all(
        """
        SELECT p.id AS product_id, p.sku, p.barcode, p.name, p.brand, c.name AS category_name, p.unit, p.sale_price,
               p.min_stock_level, p.is_active,
               w.code AS warehouse_code, w.name AS warehouse_name, w.is_active AS warehouse_active,
               COALESCE(i.on_hand_qty, 0) AS on_hand_qty, COALESCE(i.reserved_qty, 0) AS reserved_qty,
               COALESCE(i.available_qty, 0) AS available_qty, COALESCE(i.incoming_qty, 0) AS incoming_qty
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        CROSS JOIN warehouses w
        LEFT JOIN inventory i ON i.product_id = p.id AND i.warehouse_id = w.id
        WHERE p.is_active
        ORDER BY p.sku, w.code
        """
    )


async def export_movement_rows(date_from: Any = None, date_to: Any = None, sku: str | None = None,
                               movement_type: str | None = None, limit: int = 50000) -> list[dict[str, Any]]:
    conds = ["TRUE"]
    params: dict[str, Any] = {"limit": limit}
    if date_from is not None:
        conds.append("m.created_at >= %(df)s")
        params["df"] = date_from
    if date_to is not None:
        conds.append("m.created_at < %(dt)s")
        params["dt"] = date_to
    if sku and sku.strip():
        conds.append("(upper(p.sku) = upper(%(sku)s) OR p.sku ILIKE %(like)s ESCAPE '\\' OR p.name ILIKE %(like)s ESCAPE '\\')")
        params["sku"] = sku.strip()
        params["like"] = _like_pattern(sku.strip())
    if movement_type and movement_type.strip():
        conds.append("m.movement_type = %(mt)s")
        params["mt"] = movement_type.strip().upper()
    return await fetch_all(
        f"""
        SELECT m.id, m.created_at, m.movement_type, m.qty_change, m.ref_no, m.note,
               p.sku, p.name AS product_name, p.unit, w.code AS warehouse_code, w.name AS warehouse_name,
               u.username, u.full_name
        FROM stock_movements m
        JOIN products p ON p.id = m.product_id
        JOIN warehouses w ON w.id = m.warehouse_id
        JOIN users u ON u.id = m.created_by
        WHERE {" AND ".join(conds)}
        ORDER BY m.created_at DESC, m.id DESC
        LIMIT %(limit)s
        """,
        params,
    )


async def daily_summary_data(start: Any, end: Any,
                             warehouse_ids: list[int] | None = None) -> dict[str, Any]:
    """Raw figures for the daily summary between start (inclusive) and end (exclusive)."""
    if warehouse_ids is not None and not warehouse_ids:
        return {"totals": {"total_skus": 0, "on_hand": 0, "reserved": 0, "available": 0},
                "moves": [], "top": [], "low": [], "active_reservations": {"n": 0, "qty": 0}}
    if warehouse_ids is None:
        totals = await fetch_one(
            """
            SELECT (SELECT count(*) FROM products WHERE is_active) AS total_skus,
                   COALESCE(SUM(i.on_hand_qty), 0) AS on_hand, COALESCE(SUM(i.reserved_qty), 0) AS reserved,
                   COALESCE(SUM(i.available_qty), 0) AS available
            FROM inventory i JOIN products p ON p.id = i.product_id AND p.is_active
            JOIN warehouses w ON w.id = i.warehouse_id AND w.is_active AND upper(w.code) <> 'WH-RTN'
            """
        ) or {}
        moves = await fetch_all(
            """
            SELECT m.movement_type, count(*) AS n, COALESCE(SUM(abs(m.qty_change)), 0) AS qty
            FROM stock_movements m WHERE m.created_at >= %s AND m.created_at < %s
            GROUP BY m.movement_type
            """,
            (start, end),
        )
        top = await fetch_all(
            """
            SELECT p.sku, p.name, p.unit, count(*) AS n, COALESCE(SUM(abs(m.qty_change)), 0) AS qty
            FROM stock_movements m JOIN products p ON p.id = m.product_id
            WHERE m.created_at >= %s AND m.created_at < %s
            GROUP BY p.id, p.sku, p.name, p.unit
            ORDER BY qty DESC, n DESC, p.sku LIMIT 5
            """,
            (start, end),
        )
        low = await list_low_stock(limit=1000)
        active = await fetch_one(
            "SELECT count(*) AS n, COALESCE(SUM(qty), 0) AS qty FROM reservations WHERE status = 'ACTIVE'") or {}
    else:
        wh_list = list(warehouse_ids)
        totals = await fetch_one(
            """
            SELECT (SELECT count(*) FROM products WHERE is_active) AS total_skus,
                   COALESCE(SUM(i.on_hand_qty), 0) AS on_hand, COALESCE(SUM(i.reserved_qty), 0) AS reserved,
                   COALESCE(SUM(i.available_qty), 0) AS available
            FROM inventory i JOIN products p ON p.id = i.product_id AND p.is_active
            JOIN warehouses w ON w.id = i.warehouse_id AND w.is_active AND upper(w.code) <> 'WH-RTN'
            WHERE i.warehouse_id = ANY(%s)
            """,
            (wh_list,),
        ) or {}
        moves = await fetch_all(
            """
            SELECT m.movement_type, count(*) AS n, COALESCE(SUM(abs(m.qty_change)), 0) AS qty
            FROM stock_movements m WHERE m.created_at >= %s AND m.created_at < %s AND m.warehouse_id = ANY(%s)
            GROUP BY m.movement_type
            """,
            (start, end, wh_list),
        )
        top = await fetch_all(
            """
            SELECT p.sku, p.name, p.unit, count(*) AS n, COALESCE(SUM(abs(m.qty_change)), 0) AS qty
            FROM stock_movements m JOIN products p ON p.id = m.product_id
            WHERE m.created_at >= %s AND m.created_at < %s AND m.warehouse_id = ANY(%s)
            GROUP BY p.id, p.sku, p.name, p.unit
            ORDER BY qty DESC, n DESC, p.sku LIMIT 5
            """,
            (start, end, wh_list),
        )
        low = await list_low_stock(limit=1000, warehouse_ids=wh_list)
        active = await fetch_one(
            "SELECT count(*) AS n, COALESCE(SUM(qty), 0) AS qty FROM reservations "
            "WHERE status = 'ACTIVE' AND warehouse_id = ANY(%s)",
            (wh_list,),
        ) or {}
    return {"totals": totals, "moves": moves, "top": top, "low": low, "active_reservations": active}



# ------------------------------------------------------------------ UO-19: logistics permission (per user, stored in chatbot_logs, latest row wins)
LOGISTICS_PERM_EVENT = "user_perm_logistics"


def default_logistics_permission(role: str | None) -> bool:
    return role in ("admin", "warehouse")


async def get_logistics_permission(user_id: int, role: str | None) -> dict[str, bool]:
    """Live effective can_manage_logistics (admin always True)."""
    import json

    if role == "admin":
        return {"can_manage_logistics": True, "logistics_overridden": False}
    try:
        row = await fetch_one(
        """
        SELECT raw_query FROM chatbot_logs
        WHERE response_type = %s AND raw_query LIKE %s
          AND (raw_query::jsonb ->> 'target_user_id')::int = %s
        ORDER BY id DESC LIMIT 1
        """,
            (LOGISTICS_PERM_EVENT, "{%", int(user_id)),
        )
    except RuntimeError:
        row = None  # pool not initialised (unit tests with fake DB)
    if row:
        try:
            v = json.loads(row["raw_query"]).get("can_manage_logistics")
        except Exception:
            v = None
        if isinstance(v, bool):
            return {"can_manage_logistics": v, "logistics_overridden": True}
    return {"can_manage_logistics": default_logistics_permission(role), "logistics_overridden": False}


async def can_manage_logistics(user: dict[str, Any] | None) -> bool:
    if not user or not user.get("is_active", True):
        return False
    from app import permissions as _perm

    await _perm.ensure_loaded()
    return _perm.can(user, "logistics.manage")


async def list_logistics_permission_overrides() -> dict[int, bool]:
    import json

    try:
        rows = await fetch_all("SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC",
                               (LOGISTICS_PERM_EVENT,))
    except RuntimeError:
        rows = []
    out: dict[int, bool] = {}
    for r in rows:
        try:
            d = json.loads(r["raw_query"] or "{}")
            if isinstance(d.get("can_manage_logistics"), bool):
                out[int(d["target_user_id"])] = d["can_manage_logistics"]
        except Exception:
            continue
    return out


async def set_logistics_permission(target_user_id: int, actor_user_id: int, value: bool) -> None:
    import json

    payload = json.dumps({"target_user_id": int(target_user_id), "can_manage_logistics": bool(value),
                          "by": int(actor_user_id)}, ensure_ascii=False)
    await execute("INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                  (actor_user_id, payload, LOGISTICS_PERM_EVENT))


# ------------------------------------------------------------------ UO-19: shipments (append-only event store in chatbot_logs)
# Every change to a shipment appends one row (response_type = 'shipment_event') holding the FULL new state as JSON.
# The latest row per shipment_id is the current state. No schema change.
SHIPMENT_EVENT = "shipment_event"
SHIPMENT_STATUSES = ("pending_pack", "packing", "ready_to_ship", "in_transit", "delivered", "issue")
SHIPMENT_STATUS_TH = {
    "pending_pack": "รอแพ็ก", "packing": "กำลังแพ็ก", "ready_to_ship": "พร้อมส่ง",
    "in_transit": "กำลังจัดส่ง", "delivered": "ส่งสำเร็จ", "issue": "ติดปัญหา/เลื่อนส่ง",
}
SHIPMENT_NEXT_STATUS = {"pending_pack": "packing", "packing": "ready_to_ship", "ready_to_ship": "in_transit",
                        "in_transit": "delivered", "issue": "in_transit"}
SHIPMENT_TEXT_FIELDS = ("ref_no", "project_name", "customer_name", "recipient_name", "recipient_phone",
                        "delivery_address", "items_summary", "carrier_or_driver", "tracking_no", "note")
MAX_SHIPMENT_PHOTOS = 20
MAX_BILL_PHOTOS = 3
SHIPMENT_PHOTO_KINDS = ("packing", "pod", "bill")
MAX_BOX_COUNT = 999
_SHIPMENT_ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class ShipmentError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _shp_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _shp_actor(actor: dict[str, Any] | None) -> dict[str, Any]:
    actor = actor or {}
    return {"by_id": actor.get("id"), "by": actor.get("username"), "by_name": actor.get("full_name")}


def _new_track_token() -> str:
    import secrets

    return secrets.token_urlsafe(24)


def _shp_token_hash(token: str) -> str:
    import hashlib

    return hashlib.sha256(("shp-track:" + token).encode("utf-8")).hexdigest()


async def _shp_append(conn: Any, state: dict[str, Any], actor: dict[str, Any] | None,
                      line_user_id: str | None = None) -> None:
    import json

    await conn.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        ((actor or {}).get("id"), line_user_id, json.dumps(state, ensure_ascii=False, default=str), SHIPMENT_EVENT),
    )


async def _shp_lock(conn: Any, key: str) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("uo19:" + key,))


async def _shp_latest_rows(conn: Any | None = None) -> list[dict[str, Any]]:
    import json

    sql = ("SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC")
    if conn is None:
        rows = await fetch_all(sql, (SHIPMENT_EVENT,))
    else:
        cur = await conn.execute(sql, (SHIPMENT_EVENT,))
        rows = await cur.fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for r in rows:
        try:
            d = json.loads(r["raw_query"] or "{}")
            sid = str(d["shipment_id"])
        except Exception:
            continue
        d["_log_id"] = int(r["id"])
        latest[sid] = d
    return list(latest.values())


async def list_shipments(status: str | None = None, q: str | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rows = await _shp_latest_rows()
    term = (q or "").strip().lower()
    if term:
        def hit(d: dict[str, Any]) -> bool:
            hay = " ".join(str(d.get(k) or "") for k in ("shipment_id", "ref_no", "customer_name", "project_name",
                                                         "recipient_name", "tracking_no", "carrier_or_driver"))
            return term in hay.lower()
        rows = [d for d in rows if hit(d)]
    counts = {s: 0 for s in SHIPMENT_STATUSES}
    for d in rows:
        if d.get("status") in counts:
            counts[d["status"]] += 1
    counts["all"] = len(rows)
    if status and status != "all":
        rows = [d for d in rows if d.get("status") == status]
    rows.sort(key=lambda d: (str(d.get("updated_at") or ""), d.get("_log_id", 0)), reverse=True)
    return rows, counts


async def get_shipment(shipment_id: str) -> dict[str, Any] | None:
    sid = (shipment_id or "").strip().upper()
    for d in await _shp_latest_rows():
        if str(d.get("shipment_id", "")).upper() == sid:
            return d
    return None


async def find_shipments_by_ref(key: str) -> list[dict[str, Any]]:
    """Shipments whose shipment_id or ref_no equals key (case-insensitive), newest first."""
    k = (key or "").strip().upper()
    if not k:
        return []
    rows = [d for d in await _shp_latest_rows()
            if str(d.get("shipment_id", "")).upper() == k or str(d.get("ref_no") or "").strip().upper() == k]
    rows.sort(key=lambda d: d.get("_log_id", 0), reverse=True)
    return rows


async def find_shipment_by_track_token(token: str) -> dict[str, Any] | None:
    import hmac

    t = (token or "").strip()
    if not t or len(t) > 128 or not re.fullmatch(r"[A-Za-z0-9_-]+", t):
        return None
    h = _shp_token_hash(t)
    for d in await _shp_latest_rows():
        stored_hash = str(d.get("track_token_hash") or "")
        if stored_hash and hmac.compare_digest(stored_hash, h):
            return d
        stored = str(d.get("track_token") or "")
        if stored and hmac.compare_digest(stored, t):
            return d
    return None


async def create_shipment(fields: dict[str, Any], actor: dict[str, Any], source: str = "web",
                          line_user_id: str | None = None, dedupe_ref: bool = False) -> tuple[dict[str, Any], bool]:
    """Create a shipment in status pending_pack. Returns (state, created). With dedupe_ref, an existing
    non-delivered shipment with the same ref_no is returned instead (created=False)."""
    import secrets
    from datetime import datetime, timedelta, timezone

    now = _shp_now_iso()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _shp_lock(conn, "create")
            existing = await _shp_latest_rows(conn)
            ref = str(fields.get("ref_no") or "").strip()
            if dedupe_ref and ref:
                same = [d for d in existing if str(d.get("ref_no") or "").strip().upper() == ref.upper()
                        and d.get("status") != "delivered"]
                if same:
                    same.sort(key=lambda d: d.get("_log_id", 0), reverse=True)
                    return same[0], False
            ids = {str(d.get("shipment_id")) for d in existing}
            day = datetime.now(timezone(timedelta(hours=7))).strftime("%y%m%d")
            for _ in range(50):
                sid = f"SHP-{day}-" + "".join(secrets.choice(_SHIPMENT_ID_ALPHABET) for _ in range(4))
                if sid not in ids:
                    break
            else:
                raise ShipmentError("สร้างรหัสการจัดส่งไม่สำเร็จ กรุณาลองใหม่", 500)
            token = _new_track_token()
            state: dict[str, Any] = {"shipment_id": sid}
            for k in SHIPMENT_TEXT_FIELDS:
                v = fields.get(k)
                state[k] = (str(v).strip() or None) if v is not None else None
            state.update({
                "status": "pending_pack", "packing_photos": [], "pod_photos": [], "bill_photos": [],
                "box_count": _shp_box_count(fields.get("box_count"), default=1), "boxes_received": None,
                "bill_amount": _shp_bill_amount(fields.get("bill_amount")),
                "warehouse_code": (str(fields.get("warehouse_code") or "").strip().upper()[:32] or None),
                "expected_date": _shp_expected_date(fields.get("expected_date")),
                "show_pod_public": False,
                "track_token": token, "track_token_hash": _shp_token_hash(token),
                "created_at": now, "updated_at": now, "created_by": actor.get("username"), "source": source,
                "history": [{"at": now, "event": "create", "status": "pending_pack", "from_status": None,
                             "note": None, "source": source, **_shp_actor(actor)}],
                "last_event": "create",
            })
            await _shp_append(conn, state, actor, line_user_id)
    return state, True


async def _shp_mutate(shipment_id: str, actor: dict[str, Any], fn: Any, line_user_id: str | None = None) -> dict[str, Any]:
    sid = (shipment_id or "").strip().upper()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _shp_lock(conn, "ship:" + sid)
            cur_state = None
            for d in await _shp_latest_rows(conn):
                if str(d.get("shipment_id", "")).upper() == sid:
                    cur_state = d
            if cur_state is None:
                raise ShipmentError("ไม่พบรายการจัดส่งนี้", 404)
            cur_state.pop("_log_id", None)
            new_state = fn(dict(cur_state))
            if new_state is None:  # no change (idempotent)
                return cur_state
            new_state["updated_at"] = _shp_now_iso()
            await _shp_append(conn, new_state, actor, line_user_id)
            return new_state


def _shp_bill_amount(v: Any) -> float | None:
    if v is None or v == "":
        return None
    s = str(v).replace(",", "").strip()
    if not s:
        return None
    try:
        n = float(s)
    except (TypeError, ValueError):
        raise ShipmentError("ยอดเงินรวมบิลต้องเป็นตัวเลข (บาท)") from None
    if n < 0 or n > 999_999_999.99:
        raise ShipmentError("ยอดเงินรวมบิลต้องอยู่ระหว่าง 0 ถึง 999,999,999.99 บาท")
    return round(n, 2)


def _shp_expected_date(v: Any) -> str | None:
    if v is None or v == "":
        return None
    s = str(v).strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise ShipmentError("วันที่กำหนดส่งต้องอยู่ในรูปแบบ YYYY-MM-DD")
    return s


def _shp_box_count(v: Any, default: int | None = None) -> int | None:
    if v is None or v == "":
        return default
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        raise ShipmentError("จำนวนกล่องต้องเป็นจำนวนเต็ม") from None
    if n < 1 or n > MAX_BOX_COUNT:
        raise ShipmentError(f"จำนวนกล่องต้องอยู่ระหว่าง 1 ถึง {MAX_BOX_COUNT}")
    return n


def shipment_box_count(state: dict[str, Any]) -> int:
    try:
        n = int(state.get("box_count") or 1)
    except (TypeError, ValueError):
        n = 1
    return max(1, n)


def shipment_box_mismatch(state: dict[str, Any]) -> bool:
    rec = state.get("boxes_received")
    if rec is None or rec == "":
        return False
    try:
        return int(rec) != shipment_box_count(state)
    except (TypeError, ValueError):
        return False


def _shp_hist(state: dict[str, Any], entry: dict[str, Any]) -> None:
    hist = list(state.get("history") or [])
    hist.append(entry)
    state["history"] = hist[-200:]


async def update_shipment(shipment_id: str, changes: dict[str, Any], actor: dict[str, Any], source: str = "web",
                          line_user_id: str | None = None, expected_status: str | None = None) -> dict[str, Any]:
    """Apply field/status changes. expected_status (LINE buttons): only apply when current status matches."""
    def fn(state: dict[str, Any]) -> dict[str, Any] | None:
        now = _shp_now_iso()
        old_status = state.get("status")
        if expected_status is not None and old_status != expected_status:
            raise ShipmentError(
                f"สถานะปัจจุบันคือ \"{SHIPMENT_STATUS_TH.get(old_status, old_status)}\" "
                f"(อาจถูกเปลี่ยนไปแล้ว หรือกดปุ่มซ้ำ) กรุณาพิมพ์  สถานะส่ง {state.get('shipment_id')}  เพื่อดูสถานะล่าสุด", 409)
        diff: dict[str, list[Any]] = {}
        for k in SHIPMENT_TEXT_FIELDS:
            if k in changes:
                v = changes[k]
                v = (str(v).strip() or None) if v is not None else None
                if v != state.get(k):
                    diff[k] = [state.get(k), v]
                    state[k] = v
        if "show_pod_public" in changes and changes["show_pod_public"] is not None:
            v = bool(changes["show_pod_public"])
            if v != bool(state.get("show_pod_public")):
                diff["show_pod_public"] = [bool(state.get("show_pod_public")), v]
                state["show_pod_public"] = v
        if "box_count" in changes and changes["box_count"] is not None:
            v = _shp_box_count(changes["box_count"], default=1)
            if v != shipment_box_count(state):
                diff["box_count"] = [shipment_box_count(state), v]
                state["box_count"] = v
        if "boxes_received" in changes:
            raw = changes["boxes_received"]
            v = None if raw in (None, "") else _shp_box_count(raw)
            if v != state.get("boxes_received"):
                diff["boxes_received"] = [state.get("boxes_received"), v]
                state["boxes_received"] = v
        if "bill_amount" in changes:
            v = _shp_bill_amount(changes["bill_amount"])
            if v != state.get("bill_amount"):
                diff["bill_amount"] = [state.get("bill_amount"), v]
                state["bill_amount"] = v
        if "branch_code" in changes:
            nbc = _norm_branch_code(changes.get("branch_code"))
            if state.get("branch_code") != nbc:
                state["branch_code"] = nbc
                changed.append("สาขา")
        if "warehouse_code" in changes:
            raw_wh = changes["warehouse_code"]
            v = (str(raw_wh).strip().upper()[:32] or None) if raw_wh not in (None, "") else None
            if v != state.get("warehouse_code"):
                diff["warehouse_code"] = [state.get("warehouse_code"), v]
                state["warehouse_code"] = v
        if "expected_date" in changes:
            v = _shp_expected_date(changes["expected_date"])
            if v != state.get("expected_date"):
                diff["expected_date"] = [state.get("expected_date"), v]
                state["expected_date"] = v
        new_status = changes.get("status")
        status_changed = bool(new_status) and new_status != old_status
        if new_status and new_status not in SHIPMENT_STATUSES:
            raise ShipmentError("สถานะไม่ถูกต้อง")
        if not status_changed and not diff:
            if expected_status is not None:
                raise ShipmentError("สถานะนี้ถูกบันทึกไว้แล้ว", 409)
            return None
        if status_changed:
            state["status"] = new_status
        note = changes.get("status_note")
        _shp_hist(state, {"at": now, "event": "status" if status_changed else "update",
                          "status": state.get("status"), "from_status": old_status,
                          "note": (str(note).strip() or None) if note else None,
                          "changed": sorted(diff.keys()), "source": source, **_shp_actor(actor)})
        state["last_event"] = "status" if status_changed else "update"
        return state

    return await _shp_mutate(shipment_id, actor, fn, line_user_id)


async def add_shipment_photo(shipment_id: str, kind: str, photo: dict[str, Any], actor: dict[str, Any],
                             source: str = "web", line_user_id: str | None = None) -> dict[str, Any]:
    if kind not in SHIPMENT_PHOTO_KINDS:
        raise ShipmentError("ประเภทรูปไม่ถูกต้อง (packing = รูปแพ็ก, pod = รูปส่งของ, bill = รูปบิลจัดของ)")
    key = f"{kind}_photos"

    def fn(state: dict[str, Any]) -> dict[str, Any]:
        photos = list(state.get(key) or [])
        limit = MAX_BILL_PHOTOS if kind == "bill" else MAX_SHIPMENT_PHOTOS
        if len(photos) >= limit:
            raise ShipmentError(f"แนบรูปได้ไม่เกิน {limit} รูปต่อประเภท")
        entry = {"url": photo["url"], "path": photo.get("path"), "uploaded_at": _shp_now_iso(),
                 "uploaded_by": actor.get("username")}
        if kind == "packing" and photo.get("box_no") not in (None, ""):
            box_no = _shp_box_count(photo.get("box_no"))
            if box_no and box_no > shipment_box_count(state):
                raise ShipmentError(f"กล่องที่ {box_no} เกินจำนวนกล่องของบิลนี้ ({shipment_box_count(state)} กล่อง)")
            entry["box_no"] = box_no
        photos.append(entry)
        state[key] = photos
        _shp_hist(state, {"at": _shp_now_iso(), "event": "photo_add", "kind": kind, "status": state.get("status"),
                          "from_status": state.get("status"), "source": source, **_shp_actor(actor)})
        state["last_event"] = "photo_add"
        state["last_photo_kind"] = kind
        return state

    return await _shp_mutate(shipment_id, actor, fn, line_user_id)


async def delete_shipment_photo(shipment_id: str, kind: str, index: int | None, path: str | None,
                                actor: dict[str, Any], source: str = "web") -> tuple[dict[str, Any], dict[str, Any]]:
    if kind not in SHIPMENT_PHOTO_KINDS:
        raise ShipmentError("ประเภทรูปไม่ถูกต้อง (packing, pod หรือ bill)")
    key = f"{kind}_photos"
    removed: dict[str, Any] = {}

    def fn(state: dict[str, Any]) -> dict[str, Any]:
        photos = list(state.get(key) or [])
        idx = None
        if path:
            idx = next((i for i, p in enumerate(photos) if p.get("path") == path or p.get("url") == path), None)
        elif index is not None and 0 <= int(index) < len(photos):
            idx = int(index)
        if idx is None:
            raise ShipmentError("ไม่พบรูปนี้", 404)
        removed.update(photos.pop(idx))
        state[key] = photos
        _shp_hist(state, {"at": _shp_now_iso(), "event": "photo_del", "kind": kind, "status": state.get("status"),
                          "from_status": state.get("status"), "source": source, **_shp_actor(actor)})
        state["last_event"] = "photo_del"
        state["last_photo_kind"] = kind
        return state

    st = await _shp_mutate(shipment_id, actor, fn)
    return st, removed


async def rotate_shipment_token(shipment_id: str, actor: dict[str, Any], source: str = "web") -> dict[str, Any]:
    def fn(state: dict[str, Any]) -> dict[str, Any]:
        token = _new_track_token()
        state["track_token"] = token
        state["track_token_hash"] = _shp_token_hash(token)
        _shp_hist(state, {"at": _shp_now_iso(), "event": "token_rotate", "status": state.get("status"),
                          "from_status": state.get("status"), "source": source, **_shp_actor(actor)})
        state["last_event"] = "token_rotate"
        return state

    return await _shp_mutate(shipment_id, actor, fn)


async def lookup_ref_for_shipment(ref_no: str) -> dict[str, Any]:
    """Pre-fill data for a shipment from stock_movements / reservations with this ref_no."""
    import json

    ref = (ref_no or "").strip()
    if not ref:
        return {"found": False, "ref_no": ref}
    moves = await fetch_all(
        """
        SELECT m.movement_type, m.qty_change, m.note, m.created_at, p.sku, p.name AS product_name, p.unit,
               COALESCE(p.sale_price, 0) AS sale_price, w.code AS warehouse_code
        FROM stock_movements m JOIN products p ON p.id = m.product_id JOIN warehouses w ON w.id = m.warehouse_id
        WHERE upper(COALESCE(m.ref_no, '')) = upper(%s)
        ORDER BY m.id ASC
        """,
        (ref,),
    )
    rsv = await fetch_all(
        """
        SELECT r.id, r.qty, r.customer_or_project, r.ref_no, r.status, p.sku, p.name AS product_name, p.unit
        FROM reservations r JOIN products p ON p.id = r.product_id
        WHERE upper(COALESCE(r.ref_no, '')) = upper(%s)
        ORDER BY r.id ASC
        """,
        (ref,),
    )
    project, customer = "", ""
    if rsv:
        meta: dict[int, dict[str, Any]] = {}
        for m in await fetch_all("SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC",
                                 (RESERVATION_META_EVENT,)):
            try:
                d = json.loads(m["raw_query"] or "{}")
                meta[int(d.get("reservation_id"))] = d
            except Exception:
                continue
        for r in rsv:
            d = meta.get(int(r["id"]))
            p_, c_ = (d.get("project_name") or "", d.get("customer_name") or "") if d \
                else decode_reservation_label(r["customer_or_project"], r["ref_no"])
            project = project or p_
            customer = customer or c_
    lines: dict[str, dict[str, Any]] = {}
    active_rsv = [r for r in rsv if r["status"] == "ACTIVE"]
    if active_rsv:
        for r in active_rsv:
            ln = lines.setdefault(r["sku"], {"sku": r["sku"], "name": r["product_name"], "unit": r["unit"], "qty": 0})
            ln["qty"] += int(r["qty"])
        source = "reservation"
    else:
        outs = [m for m in moves if m["movement_type"] == "OUT"]
        pick = outs or [m for m in moves if m["movement_type"] in ("IN", "TRANSFER", "RESERVE")] or moves
        for m in pick:
            ln = lines.setdefault(m["sku"], {"sku": m["sku"], "name": m["product_name"], "unit": m["unit"], "qty": 0})
            ln["qty"] += abs(int(m["qty_change"]))
        source = "movement" if moves else ("reservation" if rsv else None)
    items = list(lines.values())
    summary = ", ".join(f"{i['sku']} {i['name']} x{i['qty']} {i['unit'] or ''}".strip() for i in items)
    prefill_amount: float | None = None
    prefill_wh: str | None = None
    outs_all = [m for m in moves if m["movement_type"] == "OUT"]
    if outs_all:
        prefill_wh = outs_all[0].get("warehouse_code")
        calc = round(sum(abs(int(m["qty_change"])) * float(m.get("sale_price") or 0) for m in outs_all), 2)
        if calc > 0:
            prefill_amount = calc
    elif moves:
        prefill_wh = moves[0].get("warehouse_code")
    # Also check AR invoices / quotations matching ref_no for bill_amount prefill
    try:
        for inv in (await _ar_latest(AR_INVOICE_EVENT, "invoice_id")).values():
            if str(inv.get("invoice_no") or "").strip().upper() == ref.upper() and inv.get("status") != "cancelled":
                amt = float(inv.get("amount") or 0)
                if amt > 0:
                    prefill_amount = round(amt, 2)
                customer = customer or str(inv.get("customer_name") or "")
                break
    except Exception:
        pass
    if prefill_amount is None:
        try:
            qrows = await fetch_all(
                "SELECT raw_query FROM chatbot_logs WHERE response_type = 'quote_event' ORDER BY id DESC LIMIT 500"
            )
            for qr in qrows:
                qd = json.loads(qr["raw_query"] or "{}")
                if str(qd.get("quote_no") or "").strip().upper() == ref.upper():
                    gt = float(qd.get("grand_total") or qd.get("total") or 0)
                    if gt > 0:
                        prefill_amount = round(gt, 2)
                    customer = customer or str(qd.get("customer_name") or "")
                    break
        except Exception:
            pass
    existing = await find_shipments_by_ref(ref)
    return {"found": bool(moves or rsv or prefill_amount is not None), "ref_no": ref, "project_name": project or None,
            "customer_name": customer or None, "items": items, "items_summary": summary or None,
            "bill_amount": prefill_amount, "warehouse_code": prefill_wh,
            "source": source, "movement_count": len(moves), "reservation_count": len(rsv),
            "existing_shipments": [d.get("shipment_id") for d in existing]}


# ------------------------------------------------------------------ UO-19: LINE pending logistics photo target
PENDING_LOGI_PHOTO = "pending_logi_photo"
LOGI_PHOTO_CLEARED = "logi_photo_cleared"


async def start_pending_logistics_photo(user_id: int, line_user_id: str, shipment_id: str, kind: str,
                                       box_no: int | None = None) -> int:
    import json

    payload: dict[str, Any] = {"shipment_id": shipment_id, "kind": kind}
    if box_no:
        payload["box_no"] = int(box_no)
    row = await fetch_one(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, line_user_id, json.dumps(payload), PENDING_LOGI_PHOTO),
    )
    return int(row["id"]) if row else 0


async def get_pending_logistics_photo(line_user_id: str, user_id: int) -> dict[str, Any] | None:
    import json

    row = await fetch_one(
        """
        SELECT id, user_id, raw_query, response_type,
               created_at >= NOW() - make_interval(mins => %s) AS fresh
        FROM chatbot_logs
        WHERE line_user_id = %s AND response_type IN (%s, %s)
        ORDER BY id DESC LIMIT 1
        """,
        (PENDING_PHOTO_TTL_MINUTES, line_user_id, PENDING_LOGI_PHOTO, LOGI_PHOTO_CLEARED),
    )
    if not row or row["response_type"] != PENDING_LOGI_PHOTO or not row["fresh"] or row["user_id"] != user_id:
        return None
    # superseded by a newer product-photo request from the same chat?
    newer = await fetch_one(
        "SELECT 1 AS x FROM chatbot_logs WHERE line_user_id = %s AND response_type = 'pending_photo' AND id > %s LIMIT 1",
        (line_user_id, int(row["id"])),
    )
    if newer:
        return None
    try:
        d = json.loads(row["raw_query"] or "{}")
    except Exception:
        return None
    if not d.get("shipment_id") or d.get("kind") not in SHIPMENT_PHOTO_KINDS:
        return None
    return {"id": int(row["id"]), "shipment_id": d["shipment_id"], "kind": d["kind"], "box_no": d.get("box_no")}


async def clear_pending_logistics_photo(user_id: int, line_user_id: str) -> None:
    await execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (user_id, line_user_id, "[logistics photo] cleared", LOGI_PHOTO_CLEARED),
    )


LOGI_SETTINGS_EVENT = "logistics_settings"


async def get_logistics_settings() -> dict[str, Any]:
    import json

    row = await fetch_one(
        "SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 1",
        (LOGI_SETTINGS_EVENT,),
    )
    out = {"bill_photo_required": True}
    if row:
        try:
            d = json.loads(row["raw_query"] or "{}")
            if isinstance(d, dict) and "bill_photo_required" in d:
                out["bill_photo_required"] = bool(d["bill_photo_required"])
        except Exception:
            pass
    return out


async def save_logistics_settings(bill_photo_required: bool, actor: dict[str, Any]) -> dict[str, Any]:
    import json

    data = {"bill_photo_required": bool(bill_photo_required), "by": actor.get("username"), "at": _shp_now_iso()}
    await execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (actor.get("id"), json.dumps(data, ensure_ascii=False), LOGI_SETTINGS_EVENT),
    )
    return {"bill_photo_required": bool(bill_photo_required)}


# ------------------------------------------------------------------ UO-20: OCR / accounting permission (per user, chatbot_logs, latest row wins)
OCR_PERM_EVENT = "user_perm_ocr"


def default_ocr_permission(role: str | None) -> bool:
    return role in ("admin", "warehouse", "sales")


async def get_ocr_permission(user_id: int, role: str | None) -> dict[str, bool]:
    """Live effective can_manage_ocr (admin always True)."""
    import json

    if role == "admin":
        return {"can_manage_ocr": True, "ocr_overridden": False}
    try:
        row = await fetch_one(
            """
            SELECT raw_query FROM chatbot_logs
            WHERE response_type = %s AND raw_query LIKE %s
              AND (raw_query::jsonb ->> 'target_user_id')::int = %s
            ORDER BY id DESC LIMIT 1
            """,
            (OCR_PERM_EVENT, "{%", int(user_id)),
        )
    except RuntimeError:
        row = None  # pool not initialised (unit tests with fake DB)
    if row:
        try:
            v = json.loads(row["raw_query"]).get("can_manage_ocr")
        except Exception:
            v = None
        if isinstance(v, bool):
            return {"can_manage_ocr": v, "ocr_overridden": True}
    return {"can_manage_ocr": default_ocr_permission(role), "ocr_overridden": False}


async def can_manage_ocr(user: dict[str, Any] | None) -> bool:
    if not user or not user.get("is_active", True):
        return False
    from app import permissions as _perm

    await _perm.ensure_loaded()
    return _perm.can(user, "ocr.manage")


async def list_ocr_permission_overrides() -> dict[int, bool]:
    import json

    try:
        rows = await fetch_all("SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC",
                               (OCR_PERM_EVENT,))
    except RuntimeError:
        rows = []
    out: dict[int, bool] = {}
    for r in rows:
        try:
            d = json.loads(r["raw_query"] or "{}")
            if isinstance(d.get("can_manage_ocr"), bool):
                out[int(d["target_user_id"])] = d["can_manage_ocr"]
        except Exception:
            continue
    return out


async def set_ocr_permission(target_user_id: int, actor_user_id: int, value: bool) -> None:
    import json

    payload = json.dumps({"target_user_id": int(target_user_id), "can_manage_ocr": bool(value),
                          "by": int(actor_user_id)}, ensure_ascii=False)
    await execute("INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                  (actor_user_id, payload, OCR_PERM_EVENT))


# ------------------------------------------------------------------ UO-20: OCR scans + accounting entries (append-only in chatbot_logs)
# ocr_scan rows hold the FULL state of one scan; latest row per scan_id = current state.
# accounting_entry rows are written ONLY after explicit human confirmation.
OCR_SCAN_EVENT = "ocr_scan"
ACCOUNTING_EVENT = "accounting_entry"
OCR_STATUSES = ("pending_review", "confirmed_accounting", "confirmed_stock_in", "confirmed_stock_out",
                "confirmed_shipment", "cancelled")
OCR_STATUS_TH = {
    "pending_review": "รอตรวจสอบ", "confirmed_accounting": "บันทึกบัญชีแล้ว", "confirmed_stock_in": "รับเข้าสต็อกแล้ว",
    "confirmed_stock_out": "ตัดสต็อกแล้ว", "confirmed_shipment": "สร้างงานจัดส่งแล้ว", "cancelled": "ยกเลิกแล้ว",
}
_OCR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class OcrScanError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _bkk_today():
    from datetime import datetime, timedelta, timezone

    return datetime.now(timezone(timedelta(hours=7))).date()


async def _ocr_lock(conn: Any, key: str) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("uo20:" + key,))


async def _ocr_append(conn: Any, state: dict[str, Any], actor: dict[str, Any] | None,
                      line_user_id: str | None = None) -> None:
    import json

    clean = {k: v for k, v in state.items() if not k.startswith("_")}
    await conn.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        ((actor or {}).get("id"), line_user_id, json.dumps(clean, ensure_ascii=False, default=str), OCR_SCAN_EVENT),
    )


async def _rows_of_type(response_type: str, conn: Any | None = None) -> list[dict[str, Any]]:
    import json

    sql = "SELECT id, created_at, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC"
    if conn is None:
        rows = await fetch_all(sql, (response_type,))
    else:
        cur = await conn.execute(sql, (response_type,))
        rows = await cur.fetchall()
    out = []
    for r in rows:
        try:
            d = json.loads(r["raw_query"] or "{}")
        except Exception:
            continue
        if isinstance(d, dict):
            d["_log_id"] = int(r["id"])
            out.append(d)
    return out


async def _ocr_latest(conn: Any | None = None) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for d in await _rows_of_type(OCR_SCAN_EVENT, conn):
        sid = str(d.get("scan_id") or "")
        if sid:
            latest[sid] = d
    return latest


def new_scan_id() -> str:
    import secrets

    return "OCR-" + _bkk_today().strftime("%y%m%d") + "-" + "".join(secrets.choice(_OCR_ALPHABET) for _ in range(4))


def new_entry_id() -> str:
    import secrets

    return "ACC-" + _bkk_today().strftime("%y%m%d") + "-" + "".join(secrets.choice(_OCR_ALPHABET) for _ in range(4))


async def create_ocr_scan(extracted: dict[str, Any], actor: dict[str, Any], source: str, provider: str | None,
                          image_url: str | None = None, image_path: str | None = None,
                          line_user_id: str | None = None, scan_id: str | None = None,
                          ai_configured: bool = True, ai_error: str | None = None) -> dict[str, Any]:
    now = _shp_now_iso()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _ocr_lock(conn, "scan-create")
            existing = await _ocr_latest(conn)
            sid = scan_id or new_scan_id()
            while sid in existing:
                sid = new_scan_id()
            state: dict[str, Any] = {
                "scan_id": sid, "image_url": image_url, "image_path": image_path, "source": source,
                "status": "pending_review", "provider": provider, "ai_configured": bool(ai_configured),
                "ai_error": ai_error, "extracted": extracted, "warehouse_code": None,
                "created_by": actor.get("username"), "created_by_id": actor.get("id"), "created_at": now,
                "updated_at": now, "confirmations": {}, "last_event": "scan",
                "history": [{"at": now, "event": "scan", "by": actor.get("username"), "source": source}],
            }
            await _ocr_append(conn, state, actor, line_user_id)
    return state


async def allocate_scan_id() -> str:
    existing = await _ocr_latest()
    sid = new_scan_id()
    while sid in existing:
        sid = new_scan_id()
    return sid


async def get_ocr_scan(scan_id: str) -> dict[str, Any] | None:
    return (await _ocr_latest()).get((scan_id or "").strip().upper())


async def list_ocr_scans(status: str | None = None, doc_type: str | None = None, direction: str | None = None,
                         date_from: str | None = None, date_to: str | None = None,
                         q: str | None = None) -> list[dict[str, Any]]:
    from datetime import datetime, timedelta, timezone

    bkk = timezone(timedelta(hours=7))
    rows = list((await _ocr_latest()).values())

    def day(d: dict[str, Any]) -> str:
        try:
            return datetime.fromisoformat(str(d.get("created_at"))).astimezone(bkk).date().isoformat()
        except Exception:
            return ""

    if status and status != "all":
        rows = [d for d in rows if d.get("status") == status]
    if doc_type and doc_type != "all":
        rows = [d for d in rows if (d.get("extracted") or {}).get("doc_type") == doc_type]
    if direction and direction != "all":
        rows = [d for d in rows if (d.get("extracted") or {}).get("direction") == direction]
    if date_from:
        rows = [d for d in rows if day(d) >= date_from]
    if date_to:
        rows = [d for d in rows if day(d) and day(d) <= date_to]
    term = (q or "").strip().lower()
    if term:
        rows = [d for d in rows if term in " ".join([
            str(d.get("scan_id") or ""), str((d.get("extracted") or {}).get("ref_no") or ""),
            str((d.get("extracted") or {}).get("party_name") or ""), str(d.get("created_by") or "")]).lower()]
    rows.sort(key=lambda d: d.get("_log_id", 0), reverse=True)
    return rows


async def _ocr_mutate_locked(conn: Any, scan_id: str) -> dict[str, Any]:
    sid = (scan_id or "").strip().upper()
    await _ocr_lock(conn, "scan:" + sid)
    cur = (await _ocr_latest(conn)).get(sid)
    if cur is None:
        raise OcrScanError("ไม่พบรายการสแกนนี้", 404)
    return cur


async def update_ocr_scan(scan_id: str, changes: dict[str, Any], actor: dict[str, Any], source: str = "web",
                          line_user_id: str | None = None) -> dict[str, Any]:
    """Edit extracted fields / warehouse while pending review (append new state)."""
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _ocr_mutate_locked(conn, scan_id)
            if cur.get("status") == "cancelled":
                raise OcrScanError("รายการสแกนนี้ถูกยกเลิกแล้ว แก้ไขไม่ได้", 409)
            new = dict(cur)
            ex = dict(cur.get("extracted") or {})
            ex.update(changes.get("extracted") or {})
            new["extracted"] = ex
            if "warehouse_code" in changes:
                new["warehouse_code"] = changes["warehouse_code"]
            now = _shp_now_iso()
            new["updated_at"] = now
            new["last_event"] = "edit"
            new["history"] = list(cur.get("history") or []) + [
                {"at": now, "event": "edit", "by": actor.get("username"), "source": source}]
            await _ocr_append(conn, new, actor, line_user_id)
            return new


async def cancel_ocr_scan(scan_id: str, actor: dict[str, Any], source: str = "web",
                          line_user_id: str | None = None) -> tuple[dict[str, Any], bool]:
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _ocr_mutate_locked(conn, scan_id)
            if cur.get("status") == "cancelled":
                return cur, False
            if cur.get("confirmations"):
                raise OcrScanError("รายการนี้มีการยืนยันบันทึกไปแล้ว ยกเลิกไม่ได้", 409)
            new = dict(cur)
            now = _shp_now_iso()
            new.update({"status": "cancelled", "updated_at": now, "last_event": "cancel",
                        "cancelled_by": actor.get("username")})
            new["history"] = list(cur.get("history") or []) + [
                {"at": now, "event": "cancel", "by": actor.get("username"), "source": source}]
            await _ocr_append(conn, new, actor, line_user_id)
            return new, True


async def claim_ocr_action(scan_id: str, action: str) -> dict[str, Any]:
    """Lock-free pre-check: returns current scan if the action may proceed, else raises (409/404)."""
    cur = await get_ocr_scan(scan_id)
    if cur is None:
        raise OcrScanError("ไม่พบรายการสแกนนี้", 404)
    if cur.get("status") == "cancelled":
        raise OcrScanError("รายการสแกนนี้ถูกยกเลิกแล้ว ยืนยันไม่ได้", 409)
    if action in (cur.get("confirmations") or {}):
        raise OcrScanError("ALREADY", 409)
    if action in ("stock_in", "stock_out") and ({"stock_in", "stock_out"} & set(cur.get("confirmations") or {})):
        raise OcrScanError("ALREADY_STOCK", 409)
    return cur


async def record_ocr_confirmation(scan_id: str, action: str, status: str, detail: dict[str, Any],
                                  actor: dict[str, Any], source: str = "web",
                                  line_user_id: str | None = None) -> tuple[dict[str, Any], bool]:
    """Append confirmation. Returns (state, recorded). recorded=False when already confirmed (dedupe)."""
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _ocr_mutate_locked(conn, scan_id)
            if cur.get("status") == "cancelled":
                raise OcrScanError("รายการสแกนนี้ถูกยกเลิกแล้ว ยืนยันไม่ได้", 409)
            confs = dict(cur.get("confirmations") or {})
            if action in confs:
                return cur, False
            now = _shp_now_iso()
            confs[action] = {**detail, "by": actor.get("username"), "at": now, "source": source}
            new = dict(cur)
            new.update({"confirmations": confs, "status": status, "updated_at": now, "last_event": "confirm_" + action})
            new["history"] = list(cur.get("history") or []) + [
                {"at": now, "event": "confirm_" + action, "by": actor.get("username"), "source": source}]
            await _ocr_append(conn, new, actor, line_user_id)
            return new, True


async def list_accounting_entries() -> list[dict[str, Any]]:
    return await _rows_of_type(ACCOUNTING_EVENT)


async def create_accounting_entry(scan_id: str, fields: dict[str, Any], actor: dict[str, Any], source: str = "web",
                                  line_user_id: str | None = None) -> tuple[dict[str, Any], bool]:
    """Create an accounting entry for a scan exactly once. Returns (entry, created)."""
    import json

    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _ocr_lock(conn, "acct:" + scan_id)
            for e in await _rows_of_type(ACCOUNTING_EVENT, conn):
                if str(e.get("scan_id")) == scan_id:
                    return e, False
            existing = {str(e.get("entry_id")) for e in await _rows_of_type(ACCOUNTING_EVENT, conn)}
            eid = new_entry_id()
            while eid in existing:
                eid = new_entry_id()
            entry = {"entry_id": eid, "scan_id": scan_id, **fields, "confirmed_by": actor.get("username"),
                     "confirmed_by_id": actor.get("id"), "confirmed_at": _shp_now_iso(), "source": source}
            await conn.execute(
                "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
                (actor.get("id"), line_user_id, json.dumps(entry, ensure_ascii=False, default=str), ACCOUNTING_EVENT),
            )
            return entry, True


def entry_bkk_date(e: dict[str, Any]) -> str:
    """Accounting date: doc_date if present, else confirmation date in Bangkok."""
    from datetime import datetime, timedelta, timezone

    if e.get("doc_date"):
        return str(e["doc_date"])[:10]
    try:
        return datetime.fromisoformat(str(e.get("confirmed_at"))).astimezone(timezone(timedelta(hours=7))).date().isoformat()
    except Exception:
        return ""


def summarize_entries(entries: list[dict[str, Any]]) -> dict[str, Any]:
    income = expense = 0.0
    n_in = n_out = 0
    by_type: dict[str, int] = {}
    by_ref: dict[str, dict[str, Any]] = {}
    for e in entries:
        amt = float(e.get("total") or 0)
        if e.get("direction") == "income":
            income += amt
            n_in += 1
        else:
            expense += amt
            n_out += 1
        dt = str(e.get("doc_type") or "other")
        by_type[dt] = by_type.get(dt, 0) + 1
        ref = str(e.get("ref_no") or "-")
        g = by_ref.setdefault(ref, {"ref_no": ref, "income": 0.0, "expense": 0.0, "count": 0})
        g["income" if e.get("direction") == "income" else "expense"] += amt
        g["count"] += 1
    return {"income": round(income, 2), "expense": round(expense, 2), "net": round(income - expense, 2),
            "count": len(entries), "income_count": n_in, "expense_count": n_out, "by_doc_type": by_type,
            "by_ref": sorted(by_ref.values(), key=lambda g: g["ref_no"])}


async def accounting_summary(period: str = "today", day: str | None = None) -> dict[str, Any]:
    """period: today | month | all | day (with day=YYYY-MM-DD) | month_of (with day=YYYY-MM). Bangkok dates."""
    from datetime import date

    today = _bkk_today()
    entries = await list_accounting_entries()
    if period == "today":
        start = end = today.isoformat()
        label = "วันนี้"
    elif period == "day" and day:
        start = end = day
        label = day
    elif period == "month_of" and day:
        start, label = day[:7] + "-01", day[:7]
        y, m = int(day[:4]), int(day[5:7])
        end = (date(y + (m == 12), m % 12 + 1, 1)).isoformat()
        entries = [e for e in entries if start <= entry_bkk_date(e) < end]
        out = summarize_entries(entries)
        out.update({"period": period, "label": label, "from": start})
        return out
    elif period == "month":
        start = today.replace(day=1).isoformat()
        end = today.isoformat()
        label = "เดือนนี้"
        sel = [e for e in entries if entry_bkk_date(e)[:7] == today.isoformat()[:7]]
        out = summarize_entries(sel)
        out.update({"period": period, "label": label, "from": start, "to": end})
        return out
    else:
        out = summarize_entries(entries)
        out.update({"period": "all", "label": "ทั้งหมด"})
        return out
    sel = [e for e in entries if start <= entry_bkk_date(e) <= end]
    out = summarize_entries(sel)
    out.update({"period": period, "label": label, "from": start, "to": end})
    return out


async def list_products_for_matching() -> list[dict[str, Any]]:
    return await fetch_all("SELECT id, sku, barcode, name, unit, is_active FROM products")


# ------------------------------------------------------------------ UO-20: pending OCR photo mode on LINE (10 min)
PENDING_OCR = "ocr_pending"
OCR_PENDING_CLEARED = "ocr_pending_cleared"


async def start_pending_ocr(user_id: int, line_user_id: str, doc_type_hint: str | None = None) -> int:
    import json

    row = await fetch_one(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, line_user_id, json.dumps({"doc_type_hint": doc_type_hint}), PENDING_OCR),
    )
    return int(row["id"]) if row else 0


async def get_pending_ocr(line_user_id: str, user_id: int) -> dict[str, Any] | None:
    import json

    row = await fetch_one(
        """
        SELECT id, user_id, raw_query, response_type,
               created_at >= NOW() - make_interval(mins => %s) AS fresh
        FROM chatbot_logs
        WHERE line_user_id = %s AND response_type IN (%s, %s)
        ORDER BY id DESC LIMIT 1
        """,
        (PENDING_PHOTO_TTL_MINUTES, line_user_id, PENDING_OCR, OCR_PENDING_CLEARED),
    )
    if not row or row["response_type"] != PENDING_OCR or not row["fresh"] or row["user_id"] != user_id:
        return None
    # superseded by a newer photo request of another kind from the same chat?
    newer = await fetch_one(
        "SELECT 1 AS x FROM chatbot_logs WHERE line_user_id = %s AND id > %s AND response_type IN "
        "('pending_photo', %s) LIMIT 1",
        (line_user_id, int(row["id"]), PENDING_LOGI_PHOTO),
    )
    if newer:
        return None
    try:
        d = json.loads(row["raw_query"] or "{}")
    except Exception:
        d = {}
    return {"id": int(row["id"]), "doc_type_hint": d.get("doc_type_hint")}


async def clear_pending_ocr(user_id: int, line_user_id: str) -> None:
    await execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (user_id, line_user_id, "[ocr] cleared", OCR_PENDING_CLEARED),
    )


# ------------------------------------------------------------------ UO-21: RMA / damaged returns + stock take (append-only JSON events in chatbot_logs)
RMA_EVENT = "rma_event"
STOCKTAKE_EVENT = "stocktake_event"
RMA_STATUSES = ("open", "inspecting", "resolved", "cancelled")
RMA_STATUS_TH = {"open": "รอตรวจสอบ", "inspecting": "กำลังตรวจ", "resolved": "ปิดเคส", "cancelled": "ยกเลิก"}
RMA_RESOLUTIONS = ("restock", "damaged_claim", "supplier_return", "scrap")
RMA_RESOLUTION_TH = {"restock": "คืนเข้าสต็อกขายได้", "damaged_claim": "พักรอเคลม",
                     "supplier_return": "ส่งคืนซัพพลายเออร์", "scrap": "ตัดชำรุด/จำหน่ายออก"}
RMA_REASONS = ("damaged_transit", "defective", "wrong_size", "wrong_item", "project_surplus", "other")
RMA_REASON_TH = {"damaged_transit": "เสียหายระหว่างขนส่ง", "defective": "สินค้าชำรุด/บกพร่อง",
                 "wrong_size": "ผิดขนาด", "wrong_item": "ผิดรุ่น/ผิดรายการ", "project_surplus": "เหลือจากโครงการ",
                 "other": "อื่น ๆ"}
RMA_REASON_WORDS = {
    "เสียหาย": "damaged_transit", "ขนส่ง": "damaged_transit", "แตก": "damaged_transit", "ร้าว": "damaged_transit",
    "ชำรุด": "defective", "เสีย": "defective", "บกพร่อง": "defective", "รั่ว": "defective",
    "ผิดขนาด": "wrong_size", "ขนาด": "wrong_size", "ผิดรุ่น": "wrong_item", "ผิดรายการ": "wrong_item",
    "ผิดสินค้า": "wrong_item", "เหลือ": "project_surplus", "เหลือจากโครงการ": "project_surplus", "อื่น": "other",
    "อื่นๆ": "other", "อื่น ๆ": "other",
}
STOCKTAKE_STATUSES = ("draft", "submitted", "approved", "cancelled")
STOCKTAKE_STATUS_TH = {"draft": "กำลังนับ", "submitted": "รออนุมัติ", "approved": "อนุมัติและปรับยอดแล้ว",
                       "cancelled": "ยกเลิก"}
_UO21_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class RmaError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class StockTakeError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def normalize_rma_reason(value: Any) -> str:
    v = str(value or "").strip()
    if not v:
        return "other"
    low = v.lower()
    if low in RMA_REASONS:
        return low
    if v in RMA_REASON_WORDS:
        return RMA_REASON_WORDS[v]
    for th, key in RMA_REASON_TH.items():
        if v == key:
            return th
    for word, key in RMA_REASON_WORDS.items():
        if word in v:
            return key
    return "other"


def _uo21_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _uo21_actor(actor: dict[str, Any] | None) -> dict[str, Any]:
    actor = actor or {}
    return {"by_id": actor.get("id"), "by": actor.get("username"), "by_name": actor.get("full_name")}


async def _uo21_lock(conn: Any, key: str) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("uo21:" + key,))


async def _uo21_append(conn: Any, event: str, state: dict[str, Any], actor: dict[str, Any] | None,
                       line_user_id: str | None = None) -> None:
    import json

    clean = {k: v for k, v in state.items() if not k.startswith("_")}
    await conn.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        ((actor or {}).get("id"), line_user_id, json.dumps(clean, ensure_ascii=False, default=str), event),
    )


async def _uo21_latest(event: str, id_key: str, conn: Any | None = None) -> dict[str, dict[str, Any]]:
    try:
        rows = await _rows_of_type(event, conn)
    except RuntimeError:
        return {}  # pool not initialised (unit tests with fake DB)
    except Exception:
        log.exception("uo21 event read failed")
        return {}
    latest: dict[str, dict[str, Any]] = {}
    for d in rows:
        k = str(d.get(id_key) or "")
        if k:
            latest[k] = d
    return latest


def _uo21_hist(state: dict[str, Any], entry: dict[str, Any]) -> None:
    hist = list(state.get("history") or [])
    hist.append(entry)
    state["history"] = hist[-200:]


def _uo21_new_id(prefix: str, used: set[str]) -> str:
    import secrets

    day = _bkk_today().strftime("%y%m%d")
    for _ in range(80):
        rid = f"{prefix}-{day}-" + "".join(secrets.choice(_UO21_ALPHABET) for _ in range(4))
        if rid not in used:
            return rid
    raise RmaError("สร้างรหัสไม่สำเร็จ กรุณาลองใหม่", 500)


# ---------------------------------------------------------------- stock posting on a caller-owned connection
async def _uo21_post_in(conn: Any, product_id: int, warehouse_id: int, qty: int, ref_no: str, note: str,
                        user_id: int, idem_key: str) -> dict[str, Any]:
    """Add qty to on_hand and log an IN movement, inside the caller's transaction (same rules as receive_stock:
    row lock, idempotency key, upper bound). Permission is checked by the RMA layer before calling."""
    cur = await conn.execute("SELECT id FROM stock_movements WHERE idempotency_key = %s", (idem_key,))
    if await cur.fetchone():
        return {"posted": False, "already": True}
    before, reserved = await _lock_inventory(conn, product_id, warehouse_id)
    cur = await conn.execute("SELECT id FROM stock_movements WHERE idempotency_key = %s", (idem_key,))
    if await cur.fetchone():
        return {"posted": False, "already": True}
    after = before + qty
    if after > MAX_STOCK_QTY * 10:
        raise RmaError("ยอดคงเหลือหลังคืนเข้าสต็อกสูงเกินกว่าที่ระบบรองรับ", 400)
    await conn.execute("UPDATE inventory SET on_hand_qty = %s, updated_at = NOW() "
                       "WHERE product_id = %s AND warehouse_id = %s", (after, product_id, warehouse_id))
    cur = await conn.execute(
        """
        INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note,
                                     created_by, idempotency_key)
        VALUES (%s, %s, 'IN', %s, %s, %s, %s, %s) RETURNING id
        """,
        (product_id, warehouse_id, qty, ref_no, note[:500], user_id, idem_key),
    )
    mv = await cur.fetchone()
    return {"posted": True, "movement_id": int(mv["id"]), "on_hand_before": before, "on_hand_after": after,
            "available_after": after - reserved}


async def _uo21_post_adjust(conn: Any, product_id: int, warehouse_id: int, new_on_hand: int, ref_no: str,
                            note: str, user_id: int, idem_key: str) -> dict[str, Any]:
    """Set on_hand to the counted value and log an ADJUST movement inside the caller's transaction (same rules as
    adjust_stock: row lock, never below reserved_qty, never negative). Inventory row must already be locked."""
    if new_on_hand < 0:
        raise StockTakeError("ยอดนับต้องไม่ติดลบ", 400)
    cur = await conn.execute(
        "SELECT on_hand_qty, reserved_qty FROM inventory WHERE product_id = %s AND warehouse_id = %s",
        (product_id, warehouse_id))
    row = await cur.fetchone()
    before = int(row["on_hand_qty"]) if row else 0
    reserved = int(row["reserved_qty"]) if row else 0
    if new_on_hand < reserved:
        raise StockTakeError(f"ยอดนับ {new_on_hand} น้อยกว่ายอดที่ถูกจองไว้ {reserved}", 409)
    change = new_on_hand - before
    if change == 0:
        return {"posted": False, "on_hand_before": before, "on_hand_after": before, "reserved": reserved,
                "qty_change": 0}
    await conn.execute("UPDATE inventory SET on_hand_qty = %s, updated_at = NOW() "
                       "WHERE product_id = %s AND warehouse_id = %s", (new_on_hand, product_id, warehouse_id))
    cur = await conn.execute(
        """
        INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note,
                                     created_by, idempotency_key)
        VALUES (%s, %s, 'ADJUST', %s, %s, %s, %s, %s) RETURNING id
        """,
        (product_id, warehouse_id, change, ref_no, note[:500], user_id, idem_key),
    )
    mv = await cur.fetchone()
    return {"posted": True, "movement_id": int(mv["id"]), "on_hand_before": before, "on_hand_after": new_on_hand,
            "reserved": reserved, "qty_change": change}


# ---------------------------------------------------------------- RMA
async def _uo21_product(conn: Any, sku: str) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT id, sku, name, unit FROM products WHERE upper(sku) = upper(%s) AND is_active = TRUE",
        ((sku or "").strip(),))
    return await cur.fetchone()


async def _uo21_post_out(conn: Any, product_id: int, warehouse_id: int, qty: int, ref_no: str, note: str,
                         user_id: int, idem_key: str, movement_type: str = "OUT") -> dict[str, Any]:
    """Deduct qty from on_hand (used for quarantine outbound/transfer/scrap/cancel) inside caller's transaction."""
    cur = await conn.execute("SELECT id FROM stock_movements WHERE idempotency_key = %s", (idem_key,))
    if await cur.fetchone():
        return {"posted": False, "already": True}
    before, reserved = await _lock_inventory(conn, product_id, warehouse_id)
    cur = await conn.execute("SELECT id FROM stock_movements WHERE idempotency_key = %s", (idem_key,))
    if await cur.fetchone():
        return {"posted": False, "already": True}
    if before < qty:
        raise RmaError(f"ยอดในคลังพักสินค้าไม่เพียงพอ (มี {before} ต้องการ {qty})", 409)
    after = before - qty
    if after < reserved:
        raise RmaError(f"ยอดคงเหลือในคลังพัก ({after}) น้อยกว่ายอดจอง ({reserved})", 409)
    await conn.execute("UPDATE inventory SET on_hand_qty = %s, updated_at = NOW() "
                       "WHERE product_id = %s AND warehouse_id = %s", (after, product_id, warehouse_id))
    mtype = movement_type if movement_type in ("OUT", "TRANSFER") else "OUT"
    cur = await conn.execute(
        """
        INSERT INTO stock_movements (product_id, warehouse_id, movement_type, qty_change, ref_no, note,
                                     created_by, idempotency_key)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """,
        (product_id, warehouse_id, mtype, -qty, ref_no, note[:500], user_id, idem_key),
    )
    mv = await cur.fetchone()
    return {"posted": True, "movement_id": int(mv["id"]), "on_hand_before": before, "on_hand_after": after,
            "available_after": after - reserved}


async def _uo21_warehouse(conn: Any, code: str) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT id, code, name FROM warehouses WHERE upper(code) = upper(%s) AND is_active = TRUE",
        ((code or "").strip(),))
    return await cur.fetchone()


async def list_quarantine_stock(sku: str | None = None) -> dict[str, Any]:
    """Return current inventory sitting in WH-RTN (คลังพักสินค้า) plus active/pending RMA cases."""
    qwh = await fetch_one(
        "SELECT id, code, name FROM warehouses WHERE upper(code) = %s AND is_active",
        (QUARANTINE_WAREHOUSE_CODE,),
    )
    items: list[dict[str, Any]] = []
    if qwh:
        params: list[Any] = [int(qwh["id"])]
        cond = ""
        if sku and sku.strip():
            cond = " AND (p.sku ILIKE %s OR p.name ILIKE %s)"
            pat = f"%{sku.strip()}%"
            params.extend([pat, pat])
        rows = await fetch_all(
            f"""
            SELECT p.id AS product_id, p.sku, p.name AS product_name, p.unit,
                   i.on_hand_qty, i.reserved_qty, i.available_qty, i.updated_at
            FROM inventory i
            JOIN products p ON p.id = i.product_id
            WHERE i.warehouse_id = %s AND i.on_hand_qty > 0{cond}
            ORDER BY i.on_hand_qty DESC, p.sku ASC
            """,
            tuple(params),
        )
        for r in rows:
            items.append({
                "product_id": int(r["product_id"]),
                "sku": r["sku"],
                "product_name": r["product_name"],
                "unit": r.get("unit") or "ชิ้น",
                "on_hand_qty": int(r["on_hand_qty"]),
                "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
            })
    rmas, meta = await list_rmas(q=sku)
    pending_rmas = [r for r in rmas if r.get("status") in ("open", "inspecting")]
    claim_rmas = [r for r in rmas if r.get("status") == "resolved" and r.get("resolution") == "damaged_claim"]
    return {
        "warehouse": dict(qwh) if qwh else {
            "id": None, "code": QUARANTINE_WAREHOUSE_CODE, "name": QUARANTINE_WAREHOUSE_NAME,
        },
        "items": items,
        "total_skus": len(items),
        "total_qty": sum(i["on_hand_qty"] for i in items),
        "pending_cases": pending_rmas,
        "pending_count": len(pending_rmas),
        "claim_cases": claim_rmas,
        "claim_count": len(claim_rmas),
        "summary": meta["summary"],
    }


async def create_rma(fields: dict[str, Any], actor: dict[str, Any], source: str = "web",
                     line_user_id: str | None = None) -> dict[str, Any]:
    ref = str(fields.get("ref_no") or "").strip()
    if not ref:
        raise RmaError("กรุณาระบุเลขที่เอกสารอ้างอิง (ใบกำกับ/ใบสั่งซื้อ/ใบส่งของ)")
    if len(ref) > 64:
        raise RmaError("เลขที่เอกสารยาวเกิน 64 ตัวอักษร")
    try:
        qty = int(fields.get("qty"))
    except (TypeError, ValueError):
        raise RmaError("จำนวนต้องเป็นจำนวนเต็ม") from None
    if qty <= 0:
        raise RmaError("จำนวนต้องมากกว่า 0")
    if qty > MAX_STOCK_QTY:
        raise RmaError("จำนวนมากเกินไป")
    sku = str(fields.get("sku") or "").strip()
    if not sku:
        raise RmaError("กรุณาระบุรหัสสินค้า (SKU)")
    wh_code = str(fields.get("warehouse_code") or "WH-01").strip() or "WH-01"
    reason_raw = str(fields.get("reason") or "").strip()
    reason = normalize_rma_reason(reason_raw)
    note = str(fields.get("note") or "").strip() or None
    if reason == "other" and reason_raw and reason_raw.lower() not in ("other", "อื่น", "อื่นๆ", "อื่น ๆ") \
            and reason_raw != RMA_REASON_TH["other"] and not note:
        note = reason_raw[:500]
    if note:
        note = note[:500]
    party = str(fields.get("party_name") or "").strip()[:200] or None
    now = _uo21_now()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _uo21_lock(conn, "rma:create")
            product = await _uo21_product(conn, sku)
            if not product:
                raise RmaError(f"ไม่พบรหัสสินค้า {sku}", 404)
            if is_quarantine_warehouse(wh_code):
                raise RmaError("กรุณาระบุคลังขายปลายทาง (ไม่ใช่คลังพักสินค้า WH-RTN)")
            wh = await _uo21_warehouse(conn, wh_code)
            if not wh:
                raise RmaError(f"ไม่พบรหัสคลัง {wh_code}", 404)
            qwh = await ensure_quarantine_warehouse(conn)
            existing = await _uo21_latest(RMA_EVENT, "rma_id", conn)
            rid = _uo21_new_id("RMA", set(existing))
            qin = await _uo21_post_in(
                conn, int(product["id"]), int(qwh["id"]), qty, f"QTN-{rid}",
                f"รับคืนเข้าคลังพักสินค้ารอตรวจสอบ ({rid}, เอกสาร {ref})", int(actor["id"]),
                f"rma-qtn-in:{rid}",
            )
            state = {
                "rma_id": rid, "ref_no": ref, "sku": product["sku"], "product_id": int(product["id"]),
                "product_name": product["name"], "unit": product.get("unit") or "ชิ้น",
                "warehouse_id": int(wh["id"]), "warehouse_code": wh["code"], "warehouse_name": wh["name"],
                "quarantine_warehouse_id": int(qwh["id"]), "quarantine_warehouse_code": qwh["code"],
                "quarantine_warehouse_name": qwh["name"], "quarantine_qty": qty, "disposed_qty": 0,
                "quarantine_in_movement_id": qin.get("movement_id"), "dispositions": [],
                "qty": qty, "reason": reason, "reason_text": reason_raw[:200] or None, "note": note,
                "party_name": party, "photos": [], "status": "open", "resolution": None, "stock_posted": False,
                "created_at": now, "updated_at": now, "created_by": actor.get("username"), "source": source,
                "history": [{"at": now, "event": "create", "status": "open", "from_status": None,
                             "note": f"รับเข้า{qwh['name']} ({qwh['code']}) {qty} {product.get('unit') or 'ชิ้น'}",
                             "source": source, **_uo21_actor(actor)}],
                "last_event": "create",
            }
            await _uo21_append(conn, RMA_EVENT, state, actor, line_user_id)
    return state


def rma_summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    out = {"open_cases": 0, "claim_qty": 0, "restocked_qty": 0, "returned_scrap_qty": 0}
    for d in rows:
        st = d.get("status")
        q = int(d.get("qty") or 0)
        if st in ("open", "inspecting"):
            out["open_cases"] += 1
            out["claim_qty"] += q
        elif st == "resolved":
            res = d.get("resolution")
            if res == "damaged_claim":
                out["claim_qty"] += q
            elif res == "restock":
                out["restocked_qty"] += q
            elif res in ("supplier_return", "scrap"):
                out["returned_scrap_qty"] += q
    return out


async def list_rmas(status: str | None = None, q: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows = list((await _uo21_latest(RMA_EVENT, "rma_id")).values())
    term = (q or "").strip().lower()
    if term:
        rows = [d for d in rows if term in " ".join(str(d.get(k) or "") for k in (
            "rma_id", "ref_no", "sku", "product_name", "party_name", "note", "warehouse_code")).lower()]
    counts = {s: 0 for s in RMA_STATUSES}
    for d in rows:
        if d.get("status") in counts:
            counts[d["status"]] += 1
    counts["all"] = len(rows)
    summary = rma_summary(rows)
    if status and status != "all":
        rows = [d for d in rows if d.get("status") == status]
    rows.sort(key=lambda d: (str(d.get("updated_at") or ""), d.get("_log_id", 0)), reverse=True)
    return rows, {"counts": counts, "summary": summary}


async def get_rma(rma_id: str) -> dict[str, Any] | None:
    rid = (rma_id or "").strip().upper()
    return (await _uo21_latest(RMA_EVENT, "rma_id")).get(rid)


async def _rma_mutate_locked(conn: Any, rma_id: str) -> dict[str, Any]:
    rid = (rma_id or "").strip().upper()
    await _uo21_lock(conn, "rma:" + rid)
    cur = (await _uo21_latest(RMA_EVENT, "rma_id", conn)).get(rid)
    if cur is None:
        raise RmaError("ไม่พบเคสรับคืนนี้", 404)
    cur = dict(cur)
    cur.pop("_log_id", None)
    return cur


async def set_rma_status(rma_id: str, new_status: str, actor: dict[str, Any], source: str = "web",
                         line_user_id: str | None = None, note: str | None = None,
                         expected_status: str | None = None) -> dict[str, Any]:
    """open -> inspecting, or cancel (open/inspecting)."""
    if new_status not in ("inspecting", "cancelled"):
        raise RmaError("สถานะไม่ถูกต้อง")
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _rma_mutate_locked(conn, rma_id)
            old = cur.get("status")
            if expected_status is not None and old != expected_status:
                raise RmaError(f"สถานะเปลี่ยนไปแล้ว (ปัจจุบัน: {RMA_STATUS_TH.get(old, old)}) ไม่ทำรายการซ้ำ", 409)
            if old in ("resolved", "cancelled"):
                raise RmaError(f"เคสนี้{RMA_STATUS_TH.get(old, old)}แล้ว เปลี่ยนสถานะไม่ได้", 409)
            if new_status == "inspecting" and old == "inspecting":
                raise RmaError("เคสนี้อยู่ระหว่างตรวจสอบอยู่แล้ว", 409)
            if new_status == "cancelled":
                if int(cur.get("disposed_qty") or 0) > 0:
                    raise RmaError("เคสนี้มีการจัดการสินค้าบางส่วนไปแล้ว ยกเลิกไม่ได้ กรุณาจัดการส่วนที่เหลือให้ครบ", 409)
                qrem = int(cur.get("quarantine_qty") or 0)
                qwh_id = cur.get("quarantine_warehouse_id")
                if qrem > 0 and qwh_id:
                    await _uo21_post_out(
                        conn, int(cur["product_id"]), int(qwh_id), qrem, f"QTN-{cur['rma_id']}",
                        f"ยกเลิกเคสรับคืน ({cur['rma_id']}) นำออกจากคลังพักสินค้า", int(actor["id"]),
                        f"rma-qtn-cancel:{cur['rma_id']}", movement_type="OUT",
                    )
                    cur["quarantine_qty"] = 0
            now = _uo21_now()
            cur["status"] = new_status
            cur["updated_at"] = now
            cur["last_event"] = "cancel" if new_status == "cancelled" else "status"
            _uo21_hist(cur, {"at": now, "event": cur["last_event"], "status": new_status, "from_status": old,
                             "note": (note or None), "source": source, **_uo21_actor(actor)})
            await _uo21_append(conn, RMA_EVENT, cur, actor, line_user_id)
            return cur


async def resolve_rma(rma_id: str, resolution: str, actor: dict[str, Any], source: str = "web",
                      line_user_id: str | None = None, note: str | None = None,
                      expected_status: str | None = None, target_warehouse_code: str | None = None,
                      dispose_qty: int | None = None) -> dict[str, Any]:
    """Dispose quarantined RMA items (full or partial):
    - restock: TRANSFER out of WH-RTN + IN to target sellable warehouse (sets stock_posted=True)
    - supplier_return: OUT from WH-RTN (sellable stock unchanged)
    - scrap: OUT from WH-RTN (sellable stock unchanged)
    - damaged_claim: held in WH-RTN awaiting claim (sellable stock unchanged)
    """
    resolution = (resolution or "").strip().lower()
    if resolution not in RMA_RESOLUTIONS:
        raise RmaError("ผลการปิดเคสไม่ถูกต้อง (restock / damaged_claim / supplier_return / scrap)")
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _rma_mutate_locked(conn, rma_id)
            old = cur.get("status")
            if old == "resolved":
                raise RmaError("เคสนี้ปิดไปแล้ว (" + RMA_RESOLUTION_TH.get(cur.get("resolution"), "") + ") ไม่ทำรายการซ้ำ",
                               409)
            if old == "cancelled":
                raise RmaError("เคสนี้ถูกยกเลิกแล้ว ปิดเคสไม่ได้", 409)
            if expected_status is not None and old != expected_status:
                raise RmaError(f"สถานะเปลี่ยนไปแล้ว (ปัจจุบัน: {RMA_STATUS_TH.get(old, old)}) ไม่ทำรายการซ้ำ", 409)

            has_qtn = cur.get("quarantine_warehouse_id") is not None
            total_qty = int(cur.get("qty") or 0)
            disposed_before = int(cur.get("disposed_qty") or 0)
            remaining = int(cur.get("quarantine_qty")) if "quarantine_qty" in cur else max(0, total_qty - disposed_before)
            if remaining <= 0:
                remaining = total_qty

            if dispose_qty is not None:
                try:
                    qty_now = int(dispose_qty)
                except (TypeError, ValueError):
                    raise RmaError("จำนวนที่ดำเนินการต้องเป็นจำนวนเต็ม") from None
                if qty_now <= 0:
                    raise RmaError("จำนวนที่ดำเนินการต้องมากกว่า 0")
                if qty_now > remaining:
                    raise RmaError(f"จำนวน ({qty_now}) มากกว่ายอดคงเหลือในคลังพัก ({remaining})", 409)
            else:
                qty_now = remaining

            is_partial = qty_now < remaining
            disp_list = list(cur.get("dispositions") or [])
            seq = len(disp_list) + 1
            now = _uo21_now()
            posted = None
            qtn_out = None
            dst_wh_code = str(cur.get("warehouse_code") or "WH-01")
            dst_wh_id = int(cur["warehouse_id"])
            dst_wh_name = str(cur.get("warehouse_name") or dst_wh_code)

            if resolution == "restock":
                if target_warehouse_code and target_warehouse_code.strip():
                    if is_quarantine_warehouse(target_warehouse_code):
                        raise RmaError("คลังปลายทางสำหรับโอนไปสต๊อกขายต้องไม่ใช่คลังพักสินค้า (WH-RTN)")
                    twh = await _uo21_warehouse(conn, target_warehouse_code.strip())
                    if not twh:
                        raise RmaError(f"ไม่พบรหัสคลังปลายทาง {target_warehouse_code}", 404)
                    dst_wh_id, dst_wh_code, dst_wh_name = int(twh["id"]), twh["code"], twh["name"]
                if not is_partial and cur.get("stock_posted") and not disp_list:
                    raise RmaError("เคสนี้คืนเข้าสต็อกไปแล้ว ไม่บันทึกซ้ำ", 409)
                cur2 = await conn.execute("SELECT id FROM products WHERE id = %s AND is_active = TRUE",
                                          (int(cur["product_id"]),))
                if not await cur2.fetchone():
                    raise RmaError("สินค้านี้ถูกปิดใช้งานแล้ว คืนเข้าสต็อกไม่ได้", 409)
                if has_qtn:
                    qtn_out = await _uo21_post_out(
                        conn, int(cur["product_id"]), int(cur["quarantine_warehouse_id"]), qty_now,
                        f"QTN-{cur['rma_id']}",
                        f"โอนจากคลังพักสินค้าไป {dst_wh_code} (เคสรับคืน {cur['rma_id']}, เอกสาร {cur.get('ref_no')})",
                        int(actor["id"]), f"rma-qtn-out:{cur['rma_id']}:{seq}", movement_type="TRANSFER",
                    )
                in_idem = f"rma-restock:{cur['rma_id']}" if seq == 1 else f"rma-restock:{cur['rma_id']}:{seq}"
                posted = await _uo21_post_in(
                    conn, int(cur["product_id"]), dst_wh_id, qty_now, str(cur["rma_id"]),
                    f"รับโอนจากคลังพักสินค้า (เคสรับคืน {cur['rma_id']}, เอกสาร {cur.get('ref_no')})",
                    int(actor["id"]), in_idem,
                )
                if posted.get("already"):
                    raise RmaError("เคสนี้คืนเข้าสต็อกไปแล้ว ไม่บันทึกซ้ำ", 409)
                cur["stock_posted"] = True
                cur["stock_movement_id"] = posted.get("movement_id")
                cur["on_hand_after"] = posted.get("on_hand_after")
                cur["target_warehouse_code"] = dst_wh_code
                cur["target_warehouse_name"] = dst_wh_name
            elif resolution == "supplier_return":
                if has_qtn:
                    qtn_out = await _uo21_post_out(
                        conn, int(cur["product_id"]), int(cur["quarantine_warehouse_id"]), qty_now,
                        f"QTN-{cur['rma_id']}",
                        f"ส่งคืนซัพพลายเออร์จากคลังพักสินค้า ({cur['rma_id']}, เอกสาร {cur.get('ref_no')})",
                        int(actor["id"]), f"rma-qtn-sup:{cur['rma_id']}:{seq}", movement_type="OUT",
                    )
            elif resolution == "scrap":
                if has_qtn:
                    qtn_out = await _uo21_post_out(
                        conn, int(cur["product_id"]), int(cur["quarantine_warehouse_id"]), qty_now,
                        f"QTN-{cur['rma_id']}",
                        f"ทำลายทิ้ง/ตัดชำรุดจากคลังพักสินค้า ({cur['rma_id']}, เอกสาร {cur.get('ref_no')})",
                        int(actor["id"]), f"rma-qtn-scrap:{cur['rma_id']}:{seq}", movement_type="OUT",
                    )
            # damaged_claim keeps items physically held in WH-RTN awaiting claim settlement

            clean_note = (note or "").strip()[:500] or None
            disp_entry = {
                "seq": seq, "at": now, "resolution": resolution, "qty": qty_now,
                "target_warehouse_code": dst_wh_code if resolution == "restock" else None,
                "note": clean_note, "qtn_movement_id": (qtn_out or {}).get("movement_id"),
                "stock_movement_id": (posted or {}).get("movement_id"),
                **_uo21_actor(actor),
            }
            disp_list.append(disp_entry)
            cur["dispositions"] = disp_list
            cur["disposed_qty"] = disposed_before + qty_now
            if resolution == "damaged_claim":
                # Remains physically in WH-RTN for claim tracking; remaining un-disposed qty decreases
                cur["quarantine_qty"] = max(0, remaining - qty_now)
                cur["claim_held_qty"] = int(cur.get("claim_held_qty") or 0) + qty_now
            else:
                cur["quarantine_qty"] = max(0, remaining - qty_now)

            cur["updated_at"] = now
            if is_partial:
                cur["status"] = "inspecting"
                cur["last_event"] = "dispose_partial"
                _uo21_hist(cur, {"at": now, "event": "dispose_partial", "status": "inspecting", "from_status": old,
                                 "resolution": resolution, "qty": qty_now, "note": clean_note, "source": source,
                                 **_uo21_actor(actor)})
            else:
                cur["status"] = "resolved"
                cur["resolution"] = resolution
                cur["resolved_at"] = now
                cur["resolved_by"] = actor.get("username")
                cur["resolution_note"] = clean_note
                cur["last_event"] = "resolve"
                _uo21_hist(cur, {"at": now, "event": "resolve", "status": "resolved", "from_status": old,
                                 "resolution": resolution, "qty": qty_now, "note": clean_note, "source": source,
                                 **_uo21_actor(actor)})
            await _uo21_append(conn, RMA_EVENT, cur, actor, line_user_id)
            if posted:
                cur["_posted"] = posted
            if qtn_out:
                cur["_qtn_out"] = qtn_out
            return cur


async def add_rma_photo(rma_id: str, photo: dict[str, Any], actor: dict[str, Any], source: str = "web",
                        line_user_id: str | None = None) -> dict[str, Any]:
    url = str(photo.get("url") or "")
    if not url.startswith("https://"):
        raise RmaError("ลิงก์รูปต้องขึ้นต้นด้วย https://")
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _rma_mutate_locked(conn, rma_id)
            photos = list(cur.get("photos") or [])
            if len(photos) >= 10:
                raise RmaError("แนบรูปได้สูงสุด 10 รูปต่อเคส", 409)
            now = _uo21_now()
            photos.append({"url": url, "path": photo.get("path"), "at": now, "by": actor.get("username")})
            cur["photos"] = photos
            cur["updated_at"] = now
            cur["last_event"] = "photo"
            _uo21_hist(cur, {"at": now, "event": "photo", "status": cur.get("status"), "from_status": cur.get("status"),
                             "note": None, "source": source, **_uo21_actor(actor)})
            await _uo21_append(conn, RMA_EVENT, cur, actor, line_user_id)
            return cur


# ---------------------------------------------------------------- stock take
async def _st_snapshot(conn: Any, product_id: int, warehouse_id: int) -> tuple[int, int]:
    cur = await conn.execute(
        "SELECT on_hand_qty, reserved_qty FROM inventory WHERE product_id = %s AND warehouse_id = %s",
        (product_id, warehouse_id))
    row = await cur.fetchone()
    return (int(row["on_hand_qty"]), int(row["reserved_qty"])) if row else (0, 0)


def _st_item(product: dict[str, Any], on_hand: int, reserved: int, counted: int | None, note: str | None,
             actor: dict[str, Any], now: str) -> dict[str, Any]:
    return {"product_id": int(product["id"]), "sku": product["sku"], "name": product["name"],
            "unit": product.get("unit") or "ชิ้น", "system_on_hand": on_hand, "reserved_qty": reserved,
            "counted_qty": counted, "variance": (counted - on_hand) if counted is not None else None,
            "note": note, "counted_by": actor.get("username") if counted is not None else None,
            "counted_at": now if counted is not None else None}


async def create_stocktake(warehouse_code: str, actor: dict[str, Any], title: str | None = None,
                           ref_no: str | None = None, preload: bool = False, source: str = "web",
                           line_user_id: str | None = None) -> dict[str, Any]:
    now = _uo21_now()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _uo21_lock(conn, "st:create")
            wh = await _uo21_warehouse(conn, warehouse_code)
            if not wh:
                raise StockTakeError(f"ไม่พบรหัสคลัง {warehouse_code}", 404)
            existing = await _uo21_latest(STOCKTAKE_EVENT, "count_id", conn)
            cid = _uo21_new_id("ST", set(existing))
            items: list[dict[str, Any]] = []
            if preload:
                cur = await conn.execute(
                    """
                    SELECT p.id, p.sku, p.name, p.unit, i.on_hand_qty, i.reserved_qty
                    FROM inventory i JOIN products p ON p.id = i.product_id
                    WHERE i.warehouse_id = %s AND p.is_active = TRUE
                      AND (i.on_hand_qty <> 0 OR i.reserved_qty <> 0)
                    ORDER BY p.sku
                    """, (wh["id"],))
                for r in await cur.fetchall():
                    items.append(_st_item(r, int(r["on_hand_qty"]), int(r["reserved_qty"]), None, None, actor, now))
            ref = (ref_no or "").strip()[:64] or cid
            state = {"count_id": cid, "warehouse_id": int(wh["id"]), "warehouse_code": wh["code"],
                     "warehouse_name": wh["name"], "ref_no": ref, "title": (title or "").strip()[:200] or None,
                     "note": None, "status": "draft", "items": items, "created_at": now, "updated_at": now,
                     "created_by": actor.get("username"), "source": source,
                     "history": [{"at": now, "event": "create", "status": "draft", "source": source,
                                  **_uo21_actor(actor)}],
                     "last_event": "create"}
            await _uo21_append(conn, STOCKTAKE_EVENT, state, actor, line_user_id)
    return state


async def list_stocktakes(status: str | None = None, warehouse_code: str | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rows = list((await _uo21_latest(STOCKTAKE_EVENT, "count_id")).values())
    if warehouse_code:
        rows = [d for d in rows if str(d.get("warehouse_code", "")).upper() == warehouse_code.strip().upper()]
    counts = {s: 0 for s in STOCKTAKE_STATUSES}
    for d in rows:
        if d.get("status") in counts:
            counts[d["status"]] += 1
    counts["all"] = len(rows)
    if status and status != "all":
        rows = [d for d in rows if d.get("status") == status]
    rows.sort(key=lambda d: (str(d.get("updated_at") or ""), d.get("_log_id", 0)), reverse=True)
    return rows, counts


async def get_stocktake(count_id: str) -> dict[str, Any] | None:
    return (await _uo21_latest(STOCKTAKE_EVENT, "count_id")).get((count_id or "").strip().upper())


async def find_open_stocktake_for_warehouse(warehouse_code: str) -> dict[str, Any] | None:
    rows, _ = await list_stocktakes("draft", warehouse_code)
    return rows[0] if rows else None


async def refresh_stocktake_view(state: dict[str, Any]) -> dict[str, Any]:
    """Attach live on_hand/reserved per item for display (does not write anything)."""
    out = dict(state)
    items = []
    for it in state.get("items") or []:
        it = dict(it)
        try:
            row = await fetch_one(
                "SELECT on_hand_qty, reserved_qty FROM inventory WHERE product_id = %s AND warehouse_id = %s",
                (int(it["product_id"]), int(state["warehouse_id"])))
        except RuntimeError:
            row = None
        it["live_on_hand"] = int(row["on_hand_qty"]) if row else 0
        it["live_reserved"] = int(row["reserved_qty"]) if row else 0
        items.append(it)
    out["items"] = items
    return out


async def _st_mutate_locked(conn: Any, count_id: str) -> dict[str, Any]:
    cid = (count_id or "").strip().upper()
    await _uo21_lock(conn, "st:" + cid)
    cur = (await _uo21_latest(STOCKTAKE_EVENT, "count_id", conn)).get(cid)
    if cur is None:
        raise StockTakeError("ไม่พบรอบนับสต็อกนี้", 404)
    cur = dict(cur)
    cur.pop("_log_id", None)
    return cur


async def count_stocktake_item(count_id: str, product: dict[str, Any], counted_qty: int | None,
                               actor: dict[str, Any], note: str | None = None, source: str = "web",
                               line_user_id: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Record / update a counted qty (or add an uncounted line when counted_qty is None). Never touches inventory."""
    if counted_qty is not None:
        counted_qty = int(counted_qty)
        if counted_qty < 0:
            raise StockTakeError("จำนวนที่นับต้องไม่ติดลบ")
        if counted_qty > MAX_STOCK_QTY * 10:
            raise StockTakeError("จำนวนมากเกินไป")
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _st_mutate_locked(conn, count_id)
            if cur.get("status") != "draft":
                raise StockTakeError(
                    f"รอบนับนี้อยู่ในสถานะ '{STOCKTAKE_STATUS_TH.get(cur.get('status'), cur.get('status'))}' "
                    "บันทึกยอดนับไม่ได้", 409)
            now = _uo21_now()
            on_hand, reserved = await _st_snapshot(conn, int(product["id"]), int(cur["warehouse_id"]))
            items = [dict(i) for i in (cur.get("items") or [])]
            found = None
            for it in items:
                if int(it["product_id"]) == int(product["id"]):
                    found = it
            if found is None:
                found = _st_item(product, on_hand, reserved, None, None, actor, now)
                items.append(found)
            else:
                # refresh snapshot to the system qty at the moment of counting
                found["system_on_hand"] = on_hand
                found["reserved_qty"] = reserved
            if counted_qty is not None:
                found["counted_qty"] = counted_qty
                found["counted_by"] = actor.get("username")
                found["counted_at"] = now
            if note is not None:
                found["note"] = (note or "").strip()[:300] or None
            if found.get("counted_qty") is not None:
                found["variance"] = int(found["counted_qty"]) - int(found["system_on_hand"])
            cur["items"] = items
            cur["updated_at"] = now
            cur["last_event"] = "count"
            _uo21_hist(cur, {"at": now, "event": "count", "sku": product["sku"], "counted_qty": counted_qty,
                             "source": source, **_uo21_actor(actor)})
            await _uo21_append(conn, STOCKTAKE_EVENT, cur, actor, line_user_id)
            return cur, found


async def remove_stocktake_item(count_id: str, product_id: int, actor: dict[str, Any],
                                source: str = "web") -> dict[str, Any]:
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _st_mutate_locked(conn, count_id)
            if cur.get("status") != "draft":
                raise StockTakeError("ลบรายการได้เฉพาะรอบที่กำลังนับ", 409)
            items = [i for i in (cur.get("items") or []) if int(i["product_id"]) != int(product_id)]
            if len(items) == len(cur.get("items") or []):
                raise StockTakeError("ไม่พบรายการนี้ในรอบนับ", 404)
            now = _uo21_now()
            cur["items"] = items
            cur["updated_at"] = now
            cur["last_event"] = "remove_item"
            _uo21_hist(cur, {"at": now, "event": "remove_item", "source": source, **_uo21_actor(actor)})
            await _uo21_append(conn, STOCKTAKE_EVENT, cur, actor, line_user_id)
            return cur


async def submit_stocktake(count_id: str, actor: dict[str, Any], source: str = "web",
                           line_user_id: str | None = None) -> dict[str, Any]:
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _st_mutate_locked(conn, count_id)
            st = cur.get("status")
            if st != "draft":
                raise StockTakeError(f"ส่งขออนุมัติไม่ได้: รอบนับอยู่ในสถานะ '{STOCKTAKE_STATUS_TH.get(st, st)}'", 409)
            items = cur.get("items") or []
            counted = [i for i in items if i.get("counted_qty") is not None]
            if not counted:
                raise StockTakeError("ยังไม่มีรายการที่นับแล้ว กรุณาบันทึกยอดนับอย่างน้อย 1 รายการ", 400)
            missing = [i["sku"] for i in items if i.get("counted_qty") is None]
            if missing:
                raise StockTakeError("ยังมีรายการที่ยังไม่ได้นับ: " + ", ".join(missing[:10])
                                     + " (กรุณานับให้ครบ หรือลบรายการที่ไม่ได้นับออก)", 400)
            now = _uo21_now()
            cur["status"] = "submitted"
            cur["submitted_at"] = now
            cur["submitted_by"] = actor.get("username")
            cur["updated_at"] = now
            cur["last_event"] = "submit"
            _uo21_hist(cur, {"at": now, "event": "submit", "status": "submitted", "source": source,
                             **_uo21_actor(actor)})
            await _uo21_append(conn, STOCKTAKE_EVENT, cur, actor, line_user_id)
            return cur


async def cancel_stocktake(count_id: str, actor: dict[str, Any], source: str = "web",
                           line_user_id: str | None = None) -> dict[str, Any]:
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _st_mutate_locked(conn, count_id)
            st = cur.get("status")
            if st in ("approved", "cancelled"):
                raise StockTakeError(f"รอบนับนี้{STOCKTAKE_STATUS_TH.get(st, st)}แล้ว ยกเลิกไม่ได้", 409)
            now = _uo21_now()
            cur["status"] = "cancelled"
            cur["updated_at"] = now
            cur["last_event"] = "cancel"
            _uo21_hist(cur, {"at": now, "event": "cancel", "status": "cancelled", "from_status": st, "source": source,
                             **_uo21_actor(actor)})
            await _uo21_append(conn, STOCKTAKE_EVENT, cur, actor, line_user_id)
            return cur


async def approve_stocktake(count_id: str, actor: dict[str, Any], source: str = "web",
                            line_user_id: str | None = None) -> dict[str, Any]:
    """Admin approval: ONE transaction. Locks the session + inventory rows (ordered by product_id), re-reads live
    on_hand/reserved, blocks if any counted_qty < reserved_qty, posts ADJUST movements (ref_no = count_id)."""
    if (actor or {}).get("role") != "admin":
        raise StockTakeError("อนุมัติและปรับยอดได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น", 403)
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _st_mutate_locked(conn, count_id)
            st = cur.get("status")
            if st == "approved":
                raise StockTakeError("รอบนับนี้อนุมัติและปรับยอดไปแล้ว ไม่ปรับซ้ำ", 409)
            if st != "submitted":
                raise StockTakeError(f"อนุมัติได้เฉพาะรอบที่ส่งขออนุมัติแล้ว (สถานะปัจจุบัน: "
                                     f"{STOCKTAKE_STATUS_TH.get(st, st)})", 409)
            cur2 = await conn.execute("SELECT role FROM users WHERE id = %s AND is_active = TRUE", (int(actor["id"]),))
            u = await cur2.fetchone()
            if not u or u["role"] != "admin":
                raise StockTakeError("อนุมัติและปรับยอดได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น", 403)
            items = sorted([dict(i) for i in (cur.get("items") or []) if i.get("counted_qty") is not None],
                           key=lambda i: int(i["product_id"]))
            wid = int(cur["warehouse_id"])
            problems: list[str] = []
            locked: dict[int, tuple[int, int]] = {}
            for it in items:
                pid = int(it["product_id"])
                locked[pid] = await _lock_inventory(conn, pid, wid)
            for it in items:
                pid = int(it["product_id"])
                on_hand, reserved = locked[pid]
                if int(it["counted_qty"]) < reserved:
                    problems.append(f"{it['sku']} (นับได้ {it['counted_qty']} แต่ถูกจองไว้ {reserved})")
            if problems:
                raise StockTakeError("ปรับยอดไม่ได้ เพราะยอดนับน้อยกว่ายอดที่ถูกจองไว้: " + "; ".join(problems)
                                     + " — กรุณายกเลิกการจองก่อน หรือยกเลิกรอบนับนี้", 409)
            now = _uo21_now()
            adjustments = []
            for it in items:
                pid = int(it["product_id"])
                res = await _uo21_post_adjust(
                    conn, pid, wid, int(it["counted_qty"]), str(cur["count_id"]),
                    f"ปรับยอดจากการนับสต็อก {cur['count_id']}", int(actor["id"]),
                    f"stocktake:{cur['count_id']}:{pid}")
                it["approved_system_on_hand"] = res["on_hand_before"]
                it["approved_reserved"] = res["reserved"]
                it["posted_change"] = res["qty_change"]
                if res.get("movement_id"):
                    it["movement_id"] = res["movement_id"]
                adjustments.append({"sku": it["sku"], "before": res["on_hand_before"], "after": res["on_hand_after"],
                                    "change": res["qty_change"]})
            by_pid = {int(i["product_id"]): i for i in items}
            cur["items"] = [by_pid.get(int(i["product_id"]), i) for i in (cur.get("items") or [])]
            cur["status"] = "approved"
            cur["approved_at"] = now
            cur["approved_by"] = actor.get("username")
            cur["adjustments"] = adjustments
            cur["updated_at"] = now
            cur["last_event"] = "approve"
            _uo21_hist(cur, {"at": now, "event": "approve", "status": "approved", "source": source,
                             "adjusted": sum(1 for a in adjustments if a["change"]), **_uo21_actor(actor)})
            await _uo21_append(conn, STOCKTAKE_EVENT, cur, actor, line_user_id)
            return cur


# ---------------------------------------------------------------- LINE pending RMA photo mode (10 min)
PENDING_RMA_PHOTO = "rma_photo_pending"
RMA_PHOTO_CLEARED = "rma_photo_cleared"


async def start_pending_rma_photo(user_id: int, line_user_id: str, rma_id: str) -> int:
    import json

    row = await fetch_one(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, line_user_id, json.dumps({"rma_id": rma_id}), PENDING_RMA_PHOTO),
    )
    return int(row["id"]) if row else 0


async def get_pending_rma_photo(line_user_id: str, user_id: int) -> dict[str, Any] | None:
    import json

    try:
        row = await fetch_one(
            """
            SELECT id, user_id, raw_query, response_type,
                   created_at >= NOW() - make_interval(mins => %s) AS fresh
            FROM chatbot_logs
            WHERE line_user_id = %s AND response_type IN (%s, %s)
            ORDER BY id DESC LIMIT 1
            """,
            (PENDING_PHOTO_TTL_MINUTES, line_user_id, PENDING_RMA_PHOTO, RMA_PHOTO_CLEARED),
        )
    except RuntimeError:
        return None
    if not row or row["response_type"] != PENDING_RMA_PHOTO or not row["fresh"] or row["user_id"] != user_id:
        return None
    newer = await fetch_one(
        "SELECT 1 AS x FROM chatbot_logs WHERE line_user_id = %s AND id > %s AND response_type IN "
        "('pending_photo', %s, %s) LIMIT 1",
        (line_user_id, int(row["id"]), PENDING_LOGI_PHOTO, PENDING_OCR),
    )
    if newer:
        return None
    try:
        d = json.loads(row["raw_query"] or "{}")
    except Exception:
        return None
    if not d.get("rma_id"):
        return None
    return {"id": int(row["id"]), "rma_id": d["rma_id"]}


async def clear_pending_rma_photo(user_id: int, line_user_id: str) -> None:
    await execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        (user_id, line_user_id, "[rma photo] cleared", RMA_PHOTO_CLEARED),
    )


# ------------------------------------------------------------------ UO-22: suppliers, purchase orders (PO), incoming stock, cost / margin
# All stored as append-only JSON events in chatbot_logs (no schema change):
#   supplier_event      latest row per supplier_id = current supplier
#   po_event            latest row per po_id = current PO state (full snapshot each time)
#   product_cost_event  latest row per product_id = current cost price
#   user_perm_cost      latest row per target_user_id = can_view_cost override
COST_PERM_EVENT = "user_perm_cost"
SUPPLIER_EVENT = "supplier_event"
PO_EVENT = "po_event"
COST_EVENT = "product_cost_event"
PO_STATUSES = ("draft", "ordered", "partial_received", "received", "cancelled")
PO_STATUS_TH = {"draft": "ร่าง", "ordered": "สั่งซื้อแล้ว", "partial_received": "รับบางส่วน",
                "received": "รับครบแล้ว", "cancelled": "ยกเลิก"}
PO_ACTIVE_STATUSES = ("ordered", "partial_received")
_UO22_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class PoError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def default_cost_permission(role: str | None) -> bool:
    return role == "admin"


async def get_cost_permission(user_id: int, role: str | None) -> dict[str, bool]:
    """Live effective can_view_cost (admin always True; others default False)."""
    import json

    if role == "admin":
        return {"can_view_cost": True, "cost_overridden": False}
    try:
        row = await fetch_one(
            """
            SELECT raw_query FROM chatbot_logs
            WHERE response_type = %s AND raw_query LIKE %s
              AND (raw_query::jsonb ->> 'target_user_id')::int = %s
            ORDER BY id DESC LIMIT 1
            """,
            (COST_PERM_EVENT, "{%", int(user_id)),
        )
    except RuntimeError:
        row = None  # pool not initialised (unit tests with fake DB)
    except Exception:
        log.exception("cost permission read failed")
        row = None
    if row:
        try:
            v = json.loads(row["raw_query"]).get("can_view_cost")
        except Exception:
            v = None
        if isinstance(v, bool):
            return {"can_view_cost": v, "cost_overridden": True}
    return {"can_view_cost": default_cost_permission(role), "cost_overridden": False}


async def can_view_cost(user: dict[str, Any] | None) -> bool:
    if not user or not user.get("is_active", True):
        return False
    if user.get("role") == "admin":
        return True
    from app import permissions as _perm

    try:
        await _perm.ensure_loaded()
        return _perm.can(user, "cost.view")
    except Exception:
        return False


async def list_cost_permission_overrides() -> dict[int, bool]:
    import json

    try:
        rows = await fetch_all("SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC",
                               (COST_PERM_EVENT,))
    except RuntimeError:
        rows = []
    except Exception:
        log.exception("cost permission list failed")
        rows = []
    out: dict[int, bool] = {}
    for r in rows:
        try:
            d = json.loads(r["raw_query"] or "{}")
            if isinstance(d.get("can_view_cost"), bool):
                out[int(d["target_user_id"])] = d["can_view_cost"]
        except Exception:
            continue
    return out


async def set_cost_permission(target_user_id: int, actor_user_id: int, value: bool) -> None:
    import json

    payload = json.dumps({"target_user_id": int(target_user_id), "can_view_cost": bool(value),
                          "by": int(actor_user_id)}, ensure_ascii=False)
    await execute("INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                  (actor_user_id, payload, COST_PERM_EVENT))


def _uo22_now() -> str:
    return _uo21_now()


async def _uo22_lock(conn: Any, key: str) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("uo22:" + key,))


def _uo22_num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _uo22_round(v: float | None, nd: int = 4) -> float | None:
    if v is None:
        return None
    from decimal import ROUND_HALF_UP

    q = Decimal(1).scaleb(-nd)
    return float(Decimal(str(v)).quantize(q, rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------- cost price (per SKU)
async def latest_costs() -> dict[int, dict[str, Any]]:
    try:
        rows = await _rows_of_type(COST_EVENT)
    except RuntimeError:
        return {}
    except Exception:
        log.exception("cost read failed")
        return {}
    out: dict[int, dict[str, Any]] = {}
    for d in rows:
        try:
            out[int(d["product_id"])] = d
        except Exception:
            continue
    return out


async def _cost_on_conn(conn: Any, product_id: int) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT raw_query FROM chatbot_logs WHERE response_type = %s AND raw_query LIKE %s "
        "AND (raw_query::jsonb ->> 'product_id')::int = %s ORDER BY id DESC LIMIT 1",
        (COST_EVENT, "{%", int(product_id)))
    row = await cur.fetchone()
    if not row:
        return None
    import json

    try:
        return json.loads(row["raw_query"])
    except Exception:
        return None


async def _append_cost(conn: Any, product_id: int, sku: str, cost: float, method: str, source_ref: str | None,
                       actor: dict[str, Any], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    import json

    state = {"product_id": int(product_id), "sku": sku, "cost_price": _uo22_round(cost), "method": method,
             "source_ref": source_ref, "updated_by": actor.get("username"), "updated_by_id": actor.get("id"),
             "updated_at": _uo22_now()}
    if extra:
        state.update(extra)
    await conn.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type, matched_product_id) VALUES (%s, %s, %s, %s)",
        (actor.get("id"), json.dumps(state, ensure_ascii=False, default=str), COST_EVENT, int(product_id)))
    return state


def moving_average_cost(prior_on_hand: int, prior_cost: float | None, qty: int, unit_cost: float) -> float:
    """Weighted moving average. If there is no prior stock (<= 0) or no prior cost, the PO unit cost is used."""
    if prior_cost is None or int(prior_on_hand) <= 0:
        return float(unit_cost)
    total = int(prior_on_hand) + int(qty)
    if total <= 0:
        return float(unit_cost)
    return (int(prior_on_hand) * float(prior_cost) + int(qty) * float(unit_cost)) / total


async def set_manual_cost(product_id: int, cost_price: float, actor: dict[str, Any]) -> dict[str, Any]:
    c = _uo22_num(cost_price)
    if c is None or c < 0:
        raise PoError("ต้นทุนต้องเป็นตัวเลขไม่ติดลบ")
    if c > 100_000_000:
        raise PoError("ต้นทุนสูงเกินไป")
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("SELECT id, sku FROM products WHERE id = %s", (int(product_id),))
            p = await cur.fetchone()
            if not p:
                raise PoError("ไม่พบสินค้านี้", 404)
            await _uo22_lock(conn, f"cost:{int(product_id)}")
            return await _append_cost(conn, int(p["id"]), p["sku"], c, "manual", None, actor)


def cost_margin(price: Any, cost: Any) -> tuple[float | None, float | None]:
    p = _uo22_num(price)
    c = _uo22_num(cost)
    if p is None or c is None or p <= 0:
        return None, None
    m = p - c
    return _uo22_round(m, 2), _uo22_round(m / p * 100, 2)


async def cost_overview() -> dict[str, Any]:
    """Inventory valuation (on_hand x cost) and average gross margin over SKUs that have a cost."""
    costs = await latest_costs()
    try:
        rows = await fetch_all(
            "SELECT p.id, p.sku, p.sale_price, COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i "
            "WHERE i.product_id = p.id), 0) AS on_hand FROM products p WHERE p.is_active = TRUE")
    except RuntimeError:
        rows = []
    value = 0.0
    with_cost = 0
    margins: list[float] = []
    units_valued = 0
    for r in rows:
        c = costs.get(int(r["id"]))
        if not c:
            continue
        cp = _uo22_num(c.get("cost_price"))
        if cp is None:
            continue
        with_cost += 1
        oh = int(r["on_hand"] or 0)
        value += oh * cp
        units_valued += oh
        _m, pct = cost_margin(r["sale_price"], cp)
        if pct is not None:
            margins.append(pct)
    return {"inventory_cost_value": _uo22_round(value, 2), "skus_with_cost": with_cost,
            "skus_total": len(rows), "units_valued": units_valued,
            "avg_margin_pct": _uo22_round(sum(margins) / len(margins), 2) if margins else None}


# ---------------------------------------------------------------- suppliers
async def list_suppliers(include_inactive: bool = True) -> list[dict[str, Any]]:
    latest = await _uo21_latest(SUPPLIER_EVENT, "supplier_id")
    out = [dict(v) for v in latest.values()]
    if not include_inactive:
        out = [s for s in out if s.get("is_active", True)]
    out.sort(key=lambda s: str(s.get("supplier_id") or ""))
    return out


async def get_supplier(supplier_id: str) -> dict[str, Any] | None:
    latest = await _uo21_latest(SUPPLIER_EVENT, "supplier_id")
    s = latest.get(str(supplier_id or "").strip().upper())
    return dict(s) if s else None


def _supplier_fields(fields: dict[str, Any], partial: bool) -> dict[str, Any]:
    limits = {"name": 200, "contact_name": 200, "phone": 50, "email": 200, "payment_terms": 200, "note": 500}
    out: dict[str, Any] = {}
    for k, lim in limits.items():
        if partial and k not in fields:
            continue
        v = str(fields.get(k) or "").strip()
        if len(v) > lim:
            raise PoError(f"ข้อมูลยาวเกิน {lim} ตัวอักษร")
        out[k] = v or None
    if "lead_time_days" in fields or not partial:
        v = fields.get("lead_time_days")
        if v is None or v == "":
            out["lead_time_days"] = None
        else:
            try:
                n = int(v)
            except (TypeError, ValueError):
                raise PoError("ระยะเวลาส่ง (วัน) ต้องเป็นจำนวนเต็ม") from None
            if n < 0 or n > 3650:
                raise PoError("ระยะเวลาส่ง (วัน) ไม่ถูกต้อง")
            out["lead_time_days"] = n
    if "is_active" in fields and fields.get("is_active") is not None:
        out["is_active"] = bool(fields.get("is_active"))
    if not partial and not out.get("name"):
        raise PoError("กรุณาระบุชื่อซัพพลายเออร์")
    if partial and "name" in out and not out["name"]:
        raise PoError("กรุณาระบุชื่อซัพพลายเออร์")
    return out


async def save_supplier(fields: dict[str, Any], actor: dict[str, Any], supplier_id: str | None = None) -> dict[str, Any]:
    clean = _supplier_fields(fields, partial=bool(supplier_id))
    now = _uo22_now()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _uo22_lock(conn, "supplier")
            latest = await _uo21_latest(SUPPLIER_EVENT, "supplier_id", conn)
            if supplier_id:
                sid = supplier_id.strip().upper()
                if sid not in latest:
                    raise PoError("ไม่พบซัพพลายเออร์นี้", 404)
                state = dict(latest[sid])
                state.update(clean)
                state["last_event"] = "update"
            else:
                nums = [int(k[4:]) for k in latest if k.startswith("SUP-") and k[4:].isdigit()]
                sid = f"SUP-{(max(nums) + 1 if nums else 1):03d}"
                state = {"supplier_id": sid, "name": None, "contact_name": None, "phone": None, "email": None,
                         "lead_time_days": None, "payment_terms": None, "note": None, "is_active": True,
                         "created_at": now, "created_by": actor.get("username")}
                state.update(clean)
                state["last_event"] = "create"
            if not supplier_id or "is_active" not in clean:
                pass
            elif not clean["is_active"]:
                state["last_event"] = "deactivate"
            state["updated_at"] = now
            state["updated_by"] = actor.get("username")
            await _uo21_append(conn, SUPPLIER_EVENT, state, actor, None)
    return state


# ---------------------------------------------------------------- purchase orders
async def _po_latest(conn: Any | None = None) -> dict[str, dict[str, Any]]:
    return await _uo21_latest(PO_EVENT, "po_id", conn)


async def get_po(po_id: str) -> dict[str, Any] | None:
    latest = await _po_latest()
    p = latest.get(str(po_id or "").strip().upper())
    return dict(p) if p else None


def po_item_remaining(it: dict[str, Any]) -> int:
    return max(0, int(it.get("ordered_qty") or 0) - int(it.get("received_qty") or 0))


def po_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    c = {s: 0 for s in PO_STATUSES}
    for r in rows:
        if r.get("status") in c:
            c[r["status"]] += 1
    c["open"] = c["draft"] + c["ordered"] + c["partial_received"]
    c["incoming"] = c["ordered"] + c["partial_received"]
    return c


async def list_pos(status: str | None = None, q: str | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rows = [dict(v) for v in (await _po_latest()).values()]
    counts = po_counts(rows)
    if status and status != "all":
        if status == "incoming":
            rows = [r for r in rows if r.get("status") in PO_ACTIVE_STATUSES]
        else:
            rows = [r for r in rows if r.get("status") == status]
    if q:
        ql = q.strip().lower()
        rows = [r for r in rows if ql in " ".join(
            [str(r.get("po_id") or ""), str(r.get("supplier_name") or ""), str(r.get("supplier_id") or ""),
             str(r.get("warehouse_code") or ""), str(r.get("note") or "")]
            + [str(i.get("sku") or "") + " " + str(i.get("name") or "") for i in r.get("items") or []]).lower()]
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows, counts


async def _po_build_items(conn: Any, items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list) or not items:
        raise PoError("กรุณาเพิ่มรายการสินค้าอย่างน้อย 1 รายการ")
    if len(items) > 100:
        raise PoError("รายการสินค้ามากเกินไป (สูงสุด 100 รายการ)")
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for raw in items:
        if not isinstance(raw, dict):
            raise PoError("รูปแบบรายการสินค้าไม่ถูกต้อง")
        prod = None
        if raw.get("product_id"):
            cur = await conn.execute("SELECT id, sku, name, unit FROM products WHERE id = %s AND is_active = TRUE",
                                     (int(raw["product_id"]),))
            prod = await cur.fetchone()
        if prod is None:
            sku = str(raw.get("sku") or "").strip()
            if not sku:
                raise PoError("กรุณาระบุรหัสสินค้า (SKU) ในทุกรายการ")
            prod = await _uo21_product(conn, sku)
            if not prod:
                raise PoError(f"ไม่พบรหัสสินค้า {sku}", 404)
        if int(prod["id"]) in seen:
            raise PoError(f"สินค้า {prod['sku']} ซ้ำในใบสั่งซื้อเดียวกัน")
        seen.add(int(prod["id"]))
        try:
            qty = int(raw.get("ordered_qty"))
        except (TypeError, ValueError):
            raise PoError(f"จำนวนสั่งซื้อของ {prod['sku']} ต้องเป็นจำนวนเต็ม") from None
        if qty <= 0:
            raise PoError(f"จำนวนสั่งซื้อของ {prod['sku']} ต้องมากกว่า 0")
        if qty > MAX_STOCK_QTY:
            raise PoError("จำนวนมากเกินไป")
        uc = None
        if raw.get("unit_cost") not in (None, ""):
            uc = _uo22_num(raw.get("unit_cost"))
            if uc is None or uc < 0:
                raise PoError(f"ต้นทุนต่อหน่วยของ {prod['sku']} ต้องเป็นตัวเลขไม่ติดลบ")
            if uc > 100_000_000:
                raise PoError("ต้นทุนต่อหน่วยสูงเกินไป")
            uc = _uo22_round(uc)
        note = str(raw.get("note") or "").strip()[:300] or None
        out.append({"product_id": int(prod["id"]), "sku": prod["sku"], "name": prod["name"],
                    "unit": prod.get("unit") or "ชิ้น", "ordered_qty": qty, "received_qty": 0,
                    "unit_cost": uc, "note": note})
    return out


def _po_eta(v: Any) -> str | None:
    from datetime import date

    s = str(v or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        raise PoError("วันที่คาดว่าจะได้รับต้องเป็นรูปแบบ YYYY-MM-DD") from None


async def _po_supplier(conn: Any, fields: dict[str, Any]) -> tuple[str | None, str | None]:
    sid = str(fields.get("supplier_id") or "").strip().upper()
    if sid:
        latest = await _uo21_latest(SUPPLIER_EVENT, "supplier_id", conn)
        s = latest.get(sid)
        if not s:
            raise PoError("ไม่พบซัพพลายเออร์นี้", 404)
        if not s.get("is_active", True):
            raise PoError("ซัพพลายเออร์นี้ถูกปิดใช้งานแล้ว", 409)
        return sid, s.get("name")
    name = str(fields.get("supplier_name") or "").strip()[:200]
    return None, (name or None)


async def create_po(fields: dict[str, Any], actor: dict[str, Any], source: str = "web") -> dict[str, Any]:
    wh_code = str(fields.get("warehouse_code") or "WH-01").strip() or "WH-01"
    eta = _po_eta(fields.get("eta_date"))
    note = str(fields.get("note") or "").strip()[:500] or None
    now = _uo22_now()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _uo22_lock(conn, "po:create")
            wh = await _uo21_warehouse(conn, wh_code)
            if not wh:
                raise PoError(f"ไม่พบรหัสคลัง {wh_code}", 404)
            sid, sname = await _po_supplier(conn, fields)
            items = await _po_build_items(conn, fields.get("items"))
            existing = await _po_latest(conn)
            import secrets

            day = _bkk_today().strftime("%y%m%d")
            pid = None
            for _ in range(80):
                cand = f"PO-{day}-" + "".join(secrets.choice(_UO22_ALPHABET) for _ in range(4))
                if cand not in existing:
                    pid = cand
                    break
            if not pid:
                raise PoError("สร้างเลขที่ใบสั่งซื้อไม่สำเร็จ กรุณาลองใหม่", 500)
            state = {"po_id": pid, "supplier_id": sid, "supplier_name": sname,
                     "warehouse_id": int(wh["id"]), "warehouse_code": wh["code"], "warehouse_name": wh["name"],
                     "eta_date": eta, "status": "draft", "items": items, "note": note,
                     "incoming_applied": False, "created_at": now, "updated_at": now,
                     "created_by": actor.get("username"), "source": source, "last_event": "create",
                     "history": [{"at": now, "event": "create", "status": "draft", "from_status": None,
                                  "source": source, **_uo21_actor(actor)}]}
            await _uo21_append(conn, PO_EVENT, state, actor, None)
    return state


async def update_draft_po(po_id: str, fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _po_locked(conn, po_id)
            if cur.get("status") != "draft":
                raise PoError("แก้ไขได้เฉพาะใบสั่งซื้อสถานะร่างเท่านั้น", 409)
            if "warehouse_code" in fields and fields.get("warehouse_code"):
                wh = await _uo21_warehouse(conn, str(fields["warehouse_code"]))
                if not wh:
                    raise PoError(f"ไม่พบรหัสคลัง {fields['warehouse_code']}", 404)
                cur.update({"warehouse_id": int(wh["id"]), "warehouse_code": wh["code"], "warehouse_name": wh["name"]})
            if "supplier_id" in fields or "supplier_name" in fields:
                sid, sname = await _po_supplier(conn, fields)
                cur["supplier_id"], cur["supplier_name"] = sid, sname
            if "eta_date" in fields:
                cur["eta_date"] = _po_eta(fields.get("eta_date"))
            if "note" in fields:
                cur["note"] = str(fields.get("note") or "").strip()[:500] or None
            if "items" in fields and fields.get("items") is not None:
                old_costs = {int(i["product_id"]): i.get("unit_cost") for i in cur.get("items") or []}
                items = await _po_build_items(conn, fields.get("items"))
                if fields.get("_keep_costs"):
                    for i in items:
                        if i.get("unit_cost") is None:
                            i["unit_cost"] = old_costs.get(int(i["product_id"]))
                cur["items"] = items
            now = _uo22_now()
            cur["updated_at"] = now
            cur["last_event"] = "edit"
            _uo21_hist(cur, {"at": now, "event": "edit", "status": "draft", "from_status": "draft",
                             "source": "web", **_uo21_actor(actor)})
            await _uo21_append(conn, PO_EVENT, cur, actor, None)
            return cur


async def _po_locked(conn: Any, po_id: str) -> dict[str, Any]:
    pid = str(po_id or "").strip().upper()
    await _uo22_lock(conn, "po:" + pid)
    latest = await _po_latest(conn)
    if pid not in latest:
        raise PoError(f"ไม่พบใบสั่งซื้อ {pid}", 404)
    return dict(latest[pid])


async def _incoming_add(conn: Any, product_id: int, warehouse_id: int, delta: int) -> int:
    await _lock_inventory(conn, product_id, warehouse_id)
    cur = await conn.execute("SELECT incoming_qty FROM inventory WHERE product_id = %s AND warehouse_id = %s",
                             (product_id, warehouse_id))
    row = await cur.fetchone()
    cur_in = int(row["incoming_qty"]) if row else 0
    new_in = max(0, cur_in + int(delta))
    await conn.execute("UPDATE inventory SET incoming_qty = %s, updated_at = NOW() "
                       "WHERE product_id = %s AND warehouse_id = %s", (new_in, product_id, warehouse_id))
    return new_in


async def order_po(po_id: str, actor: dict[str, Any], source: str = "web") -> dict[str, Any]:
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _po_locked(conn, po_id)
            if cur.get("status") != "draft":
                raise PoError(f"สั่งซื้อได้เฉพาะใบสถานะร่าง (ปัจจุบัน: {PO_STATUS_TH.get(cur.get('status'))})", 409)
            items = sorted(cur.get("items") or [], key=lambda i: int(i["product_id"]))
            if not items:
                raise PoError("ใบสั่งซื้อไม่มีรายการสินค้า")
            for it in items:
                c2 = await conn.execute("SELECT id FROM products WHERE id = %s AND is_active = TRUE",
                                        (int(it["product_id"]),))
                if not await c2.fetchone():
                    raise PoError(f"สินค้า {it.get('sku')} ถูกปิดใช้งานแล้ว สั่งซื้อไม่ได้", 409)
                await _incoming_add(conn, int(it["product_id"]), int(cur["warehouse_id"]), int(it["ordered_qty"]))
            now = _uo22_now()
            cur["status"] = "ordered"
            cur["incoming_applied"] = True
            cur["ordered_at"] = now
            cur["ordered_by"] = actor.get("username")
            cur["updated_at"] = now
            cur["last_event"] = "order"
            _uo21_hist(cur, {"at": now, "event": "order", "status": "ordered", "from_status": "draft",
                             "source": source, **_uo21_actor(actor)})
            await _uo21_append(conn, PO_EVENT, cur, actor, None)
            return cur


async def receive_po(po_id: str, lines: list[dict[str, Any]] | None, actor: dict[str, Any], source: str = "web",
                     line_user_id: str | None = None, expected: dict[str, int] | None = None,
                     note: str | None = None) -> dict[str, Any]:
    """Receive goods for a PO (partial or full) in ONE transaction: IN movement (ref_no = po_id), incoming_qty
    decrement, moving-average cost update and PO state. 'expected' = {sku: received_qty_at_preview} guards
    against double taps of the same confirmation."""
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _po_locked(conn, po_id)
            st = cur.get("status")
            if st == "received":
                raise PoError("ใบสั่งซื้อนี้รับครบแล้ว ไม่บันทึกรับซ้ำ", 409)
            if st == "cancelled":
                raise PoError("ใบสั่งซื้อนี้ถูกยกเลิกแล้ว รับสินค้าไม่ได้", 409)
            if st == "draft":
                raise PoError("ใบสั่งซื้อยังเป็นร่าง ต้องกดสั่งซื้อก่อนจึงจะรับสินค้าได้", 409)
            items = [dict(i) for i in cur.get("items") or []]
            by_sku = {str(i["sku"]).upper(): i for i in items}
            if expected:
                for sku, rq in expected.items():
                    it = by_sku.get(str(sku).upper())
                    if it is None or int(it.get("received_qty") or 0) != int(rq):
                        raise PoError("รายการนี้ถูกรับไปแล้ว หรือยอดรับเปลี่ยนไปแล้ว ไม่บันทึกซ้ำ", 409)
            wanted: list[tuple[dict[str, Any], int]] = []
            if not lines:
                wanted = [(i, po_item_remaining(i)) for i in items if po_item_remaining(i) > 0]
            else:
                agg: dict[str, int] = {}
                for ln in lines:
                    key = str(ln.get("sku") or "").strip().upper()
                    if not key and ln.get("product_id"):
                        m = next((i for i in items if int(i["product_id"]) == int(ln["product_id"])), None)
                        key = str(m["sku"]).upper() if m else ""
                    if key not in by_sku:
                        raise PoError(f"ไม่พบสินค้า {ln.get('sku') or ''} ในใบสั่งซื้อนี้", 404)
                    try:
                        q = int(ln.get("qty"))
                    except (TypeError, ValueError):
                        raise PoError("จำนวนรับต้องเป็นจำนวนเต็ม") from None
                    if q < 0:
                        raise PoError("จำนวนรับต้องไม่ติดลบ")
                    agg[key] = agg.get(key, 0) + q
                for key, q in agg.items():
                    if q > 0:
                        wanted.append((by_sku[key], q))
            if not wanted:
                raise PoError("กรุณาระบุจำนวนรับอย่างน้อย 1 รายการ (มากกว่า 0)")
            for it, q in wanted:
                rem = po_item_remaining(it)
                if q > rem:
                    raise PoError(f"รับเกินจำนวนที่สั่งไม่ได้: {it['sku']} เหลือรับได้อีก {rem} แต่ระบุ {q}", 409)
            now = _uo22_now()
            seq = len(cur.get("receipts") or []) + 1
            received_detail = []
            wh_id = int(cur["warehouse_id"])
            for it, q in sorted(wanted, key=lambda x: int(x[0]["product_id"])):
                pid = int(it["product_id"])
                # lock every inventory row of this product (deterministic) and compute total on-hand BEFORE receipt
                await _lock_inventory(conn, pid, wh_id)
                c3 = await conn.execute("SELECT COALESCE(SUM(on_hand_qty), 0) AS t FROM inventory WHERE product_id = %s",
                                        (pid,))
                prior_total = int((await c3.fetchone())["t"])
                posted = await _uo21_post_in(conn, pid, wh_id, q, str(cur["po_id"]),
                                             f"รับสินค้าจากใบสั่งซื้อ {cur['po_id']}", int(actor["id"]),
                                             f"po-receive:{cur['po_id']}:{seq}:{pid}")
                if posted.get("already"):
                    raise PoError("รายการรับนี้ถูกบันทึกไปแล้ว ไม่บันทึกซ้ำ", 409)
                c4 = await conn.execute("SELECT incoming_qty FROM inventory WHERE product_id = %s AND warehouse_id = %s",
                                        (pid, wh_id))
                inc_before = int((await c4.fetchone())["incoming_qty"])
                dec = min(q, inc_before)
                await conn.execute("UPDATE inventory SET incoming_qty = GREATEST(incoming_qty - %s, 0), "
                                   "updated_at = NOW() WHERE product_id = %s AND warehouse_id = %s", (dec, pid, wh_id))
                it["received_qty"] = int(it.get("received_qty") or 0) + q
                d = {"sku": it["sku"], "qty": q, "movement_id": posted.get("movement_id"),
                     "on_hand_after": posted.get("on_hand_after")}
                uc = _uo22_num(it.get("unit_cost"))
                if uc is not None:
                    await _uo22_lock(conn, f"cost:{pid}")
                    pc = await _cost_on_conn(conn, pid)
                    prior_cost = _uo22_num((pc or {}).get("cost_price"))
                    new_cost = moving_average_cost(prior_total, prior_cost, q, uc)
                    await _append_cost(conn, pid, it["sku"], new_cost, "po_moving_avg", str(cur["po_id"]), actor,
                                       {"qty_received": q, "po_unit_cost": uc, "prior_on_hand": prior_total,
                                        "prior_cost": prior_cost})
                    d["cost_updated"] = True
                received_detail.append(d)
            cur["items"] = items
            done = all(po_item_remaining(i) == 0 for i in items)
            old = st
            cur["status"] = "received" if done else "partial_received"
            if done:
                cur["incoming_applied"] = False
                cur["received_at"] = now
            receipts = list(cur.get("receipts") or [])
            receipts.append({"seq": seq, "at": now, "by": actor.get("username"), "source": source,
                             "lines": received_detail, "note": (note or "").strip()[:300] or None})
            cur["receipts"] = receipts[-100:]
            cur["updated_at"] = now
            cur["last_event"] = "receive"
            _uo21_hist(cur, {"at": now, "event": "receive", "status": cur["status"], "from_status": old,
                             "lines": [{"sku": d["sku"], "qty": d["qty"]} for d in received_detail],
                             "source": source, **_uo21_actor(actor)})
            await _uo21_append(conn, PO_EVENT, cur, actor, line_user_id)
            cur["_received"] = received_detail
            return cur


async def cancel_po(po_id: str, actor: dict[str, Any], source: str = "web", note: str | None = None) -> dict[str, Any]:
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            cur = await _po_locked(conn, po_id)
            st = cur.get("status")
            if st in ("received", "cancelled"):
                raise PoError(f"ใบสั่งซื้อนี้{PO_STATUS_TH.get(st)}แล้ว ยกเลิกไม่ได้", 409)
            if st in PO_ACTIVE_STATUSES and cur.get("incoming_applied"):
                for it in sorted(cur.get("items") or [], key=lambda i: int(i["product_id"])):
                    rem = po_item_remaining(it)
                    if rem > 0:
                        await _incoming_add(conn, int(it["product_id"]), int(cur["warehouse_id"]), -rem)
            now = _uo22_now()
            cur["status"] = "cancelled"
            cur["incoming_applied"] = False
            cur["cancelled_at"] = now
            cur["cancel_note"] = (note or "").strip()[:300] or None
            cur["updated_at"] = now
            cur["last_event"] = "cancel"
            _uo21_hist(cur, {"at": now, "event": "cancel", "status": "cancelled", "from_status": st,
                             "source": source, **_uo21_actor(actor)})
            await _uo21_append(conn, PO_EVENT, cur, actor, None)
            return cur


async def incoming_eta_map() -> dict[tuple[int, int], str]:
    """(product_id, warehouse_id) -> nearest ETA (YYYY-MM-DD) among open ordered/partial POs with remaining qty."""
    out: dict[tuple[int, int], str] = {}
    for po in (await _po_latest()).values():
        if po.get("status") not in PO_ACTIVE_STATUSES or not po.get("eta_date"):
            continue
        for it in po.get("items") or []:
            if po_item_remaining(it) <= 0:
                continue
            try:
                k = (int(it["product_id"]), int(po["warehouse_id"]))
            except Exception:
                continue
            if k not in out or str(po["eta_date"]) < out[k]:
                out[k] = str(po["eta_date"])
    return out


async def incoming_eta_for_product(product_id: int) -> dict[int, str]:
    m = await incoming_eta_map()
    return {wh: eta for (pid, wh), eta in m.items() if pid == int(product_id)}


# ================================================================== UO-23: B2B project customers (CRM), AR invoices / payments
CUSTOMER_EVENT = "customer_event"
AR_INVOICE_EVENT = "ar_invoice_event"
AR_PAYMENT_EVENT = "ar_payment_event"
IMPORT_EVENT = "bulk_import_event"
BACKUP_EVENT = "backup_export_event"

AR_STATUSES = ("unpaid", "partial", "paid", "cancelled")
AR_STATUS_TH = {"unpaid": "ยังไม่ชำระ", "partial": "ชำระบางส่วน", "paid": "ชำระครบ", "cancelled": "ยกเลิก"}
AR_BUCKETS = ("not_due", "due_soon", "overdue_1_30", "overdue_31_60", "overdue_61_plus")
AR_BUCKET_TH = {"not_due": "ยังไม่ครบกำหนด", "due_soon": "ใกล้ครบกำหนด (ภายใน 7 วัน)",
                "overdue_1_30": "เกินกำหนด 1–30 วัน", "overdue_31_60": "เกินกำหนด 31–60 วัน",
                "overdue_61_plus": "เกินกำหนด > 60 วัน"}
AR_REPORT_BUCKETS = ("current", "overdue_1_30", "overdue_31_60", "overdue_61_90", "overdue_91_plus")
AR_REPORT_BUCKET_TH = {
    "current": "ยังไม่ครบกำหนด",
    "overdue_1_30": "เกินกำหนด 1–30 วัน",
    "overdue_31_60": "เกินกำหนด 31–60 วัน",
    "overdue_61_90": "เกินกำหนด 61–90 วัน",
    "overdue_91_plus": "เกินกำหนด > 90 วัน",
}
AR_METHODS = ("bank_transfer", "cheque", "cash", "other")
AR_METHOD_TH = {"bank_transfer": "โอนเงิน", "cheque": "เช็ค", "cash": "เงินสด", "other": "อื่น ๆ"}


class ArError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _ar_money(v: Any, label: str, allow_zero: bool = False) -> float:
    from decimal import Decimal, InvalidOperation

    if v is None or (isinstance(v, str) and not v.strip()):
        raise ArError(f"กรุณาระบุ{label}")
    try:
        d = Decimal(str(v).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        raise ArError(f"{label}ต้องเป็นตัวเลข") from None
    if not d.is_finite():
        raise ArError(f"{label}ต้องเป็นตัวเลข")
    if d < 0 or (d == 0 and not allow_zero):
        raise ArError(f"{label}ต้องมากกว่า 0")
    if d > Decimal("9999999999"):
        raise ArError(f"{label}สูงเกินกว่าที่ระบบรองรับ")
    return float(d.quantize(Decimal("0.01")))


def parse_ar_date(v: Any, label: str = "วันที่") -> str | None:
    """Accept YYYY-MM-DD or DD/MM/YYYY (Buddhist year >= 2400 converted). Returns ISO date or None if empty."""
    from datetime import date

    if v is None:
        return None
    t = str(v).strip()
    if not t:
        return None
    t = t[:10] if "T" in t else t
    try:
        if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", t):
            y, m, d = (int(x) for x in t.split("-"))
        elif re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", t):
            d, m, y = (int(x) for x in t.split("/"))
        else:
            raise ValueError
        if y >= 2400:
            y -= 543
        return date(y, m, d).isoformat()
    except ValueError:
        raise ArError(f"{label}ไม่ถูกต้อง (ใช้รูปแบบ ปปปป-ดด-วว)") from None


def ar_aging(due_date: str | None, today: Any = None) -> tuple[str, int]:
    """Return (bucket, days_overdue) using Bangkok calendar dates. days_overdue < 0 means days remaining."""
    from datetime import date

    today = today or _bkk_today()
    if isinstance(today, str):
        today = date.fromisoformat(today)
    if not due_date:
        return "not_due", 0
    due = date.fromisoformat(str(due_date)[:10])
    over = (today - due).days
    if over <= 0:
        return ("due_soon" if -over <= 7 else "not_due"), over
    if over <= 30:
        return "overdue_1_30", over
    if over <= 60:
        return "overdue_31_60", over
    return "overdue_61_plus", over


def _r2(v: Any) -> float:
    return round(float(v or 0) + 0.0, 2)


async def _ar_rows(event: str, conn: Any | None = None) -> list[dict[str, Any]]:
    try:
        return await _rows_of_type(event, conn)
    except RuntimeError:
        return []
    except Exception:
        log.exception("uo23 event read failed")
        return []


async def _ar_latest(event: str, key: str, conn: Any | None = None) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for d in await _ar_rows(event, conn):
        k = str(d.get(key) or "")
        if k:
            latest[k] = d
    return latest


async def _ar_lock(conn: Any) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("uo23:ar",))



def _norm_branch_code(raw: Any) -> str:
    s = re.sub(r"[^A-Za-z0-9_-]", "", str(raw or "").strip().upper())[:24]
    return s or "HQ"

def _customer_fields(fields: dict[str, Any], partial: bool) -> dict[str, Any]:
    limits = {"company_name": 200, "project_name": 200, "contact_name": 200, "phone": 50, "email": 200,
              "tax_id": 30, "address": 500, "note": 500}
    if "branch_code" in fields:
        fields = dict(fields)
        fields["branch_code"] = _norm_branch_code(fields.get("branch_code"))
    elif not partial:
        fields = dict(fields)
        fields["branch_code"] = "HQ"
    out: dict[str, Any] = {}
    if "branch_code" in fields:
        out["branch_code"] = fields["branch_code"]
    for k, lim in limits.items():
        if partial and k not in fields:
            continue
        v = " ".join(str(fields.get(k) or "").split()) if k != "address" else str(fields.get(k) or "").strip()
        if len(v) > lim:
            raise ArError(f"ข้อมูลยาวเกิน {lim} ตัวอักษร")
        out[k] = v or None
    if not partial or "credit_limit" in fields:
        v = fields.get("credit_limit")
        out["credit_limit"] = 0.0 if v in (None, "") else _ar_money(v, "วงเงินเครดิต", allow_zero=True)
    if not partial or "payment_terms_days" in fields:
        v = fields.get("payment_terms_days")
        if v in (None, ""):
            out["payment_terms_days"] = 30
        else:
            try:
                n = int(str(v).strip())
            except ValueError:
                raise ArError("เงื่อนไขชำระเงิน (วัน) ต้องเป็นจำนวนเต็ม") from None
            if n < 0 or n > 365:
                raise ArError("เงื่อนไขชำระเงิน (วัน) ต้องอยู่ระหว่าง 0–365")
            out["payment_terms_days"] = n
    if "is_active" in fields and fields.get("is_active") is not None:
        out["is_active"] = bool(fields.get("is_active"))
    if (not partial or "company_name" in out) and not out.get("company_name"):
        raise ArError("กรุณาระบุชื่อบริษัท/ลูกค้าโครงการ")
    return out


async def save_customer(fields: dict[str, Any], actor: dict[str, Any], customer_id: str | None = None) -> dict[str, Any]:
    clean = _customer_fields(fields, partial=bool(customer_id))
    now = _uo21_now()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _ar_lock(conn)
            latest = await _ar_latest(CUSTOMER_EVENT, "customer_id", conn)
            if customer_id:
                cid = customer_id.strip().upper()
                if cid not in latest:
                    raise ArError("ไม่พบลูกค้าโครงการนี้", 404)
                state = dict(latest[cid])
                state.update(clean)
                state["last_event"] = "deactivate" if clean.get("is_active") is False else "update"
            else:
                nums = [int(k[5:]) for k in latest if k.startswith("CUST-") and k[5:].isdigit()]
                cid = f"CUST-{(max(nums) + 1 if nums else 1):04d}"
                state = {"customer_id": cid, "company_name": None, "project_name": None, "contact_name": None,
                         "phone": None, "email": None, "tax_id": None, "address": None, "credit_limit": 0.0,
                         "payment_terms_days": 30, "note": None, "is_active": True,
                         "created_at": now, "created_by": actor.get("username")}
                state.update(clean)
                state["last_event"] = "create"
            state["updated_at"] = now
            state["updated_by"] = actor.get("username")
            await _uo21_append(conn, CUSTOMER_EVENT, state, actor, None)
    return state


async def _ar_payments_by_invoice(conn: Any | None = None) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    by_inv: dict[str, list[dict[str, Any]]] = {}
    ocr_used: set[str] = set()
    for p in await _ar_rows(AR_PAYMENT_EVENT, conn):
        by_inv.setdefault(str(p.get("invoice_id") or ""), []).append(p)
        if p.get("ocr_scan_id"):
            ocr_used.add(str(p["ocr_scan_id"]).upper())
    return by_inv, ocr_used


def _ar_invoice_view(inv: dict[str, Any], payments: list[dict[str, Any]], customers: dict[str, dict[str, Any]],
                     today: Any = None) -> dict[str, Any]:
    out = {k: v for k, v in inv.items() if not k.startswith("_")}
    amount = _r2(inv.get("amount"))
    paid = _r2(sum(float(p.get("amount") or 0) for p in payments))
    status = inv.get("status") or "unpaid"
    if status != "cancelled":
        status = "paid" if paid >= amount - 0.004 else ("partial" if paid > 0 else "unpaid")
    remaining = 0.0 if status in ("paid", "cancelled") else _r2(max(0.0, amount - paid))
    cust = customers.get(str(inv.get("customer_id") or "")) or {}
    out.update({
        "amount": amount, "paid_amount": paid, "remaining": remaining, "status": status,
        "status_label": AR_STATUS_TH.get(status, status),
        "company_name": cust.get("company_name"), "project_name": cust.get("project_name"),
        "payments": [{k: p.get(k) for k in ("payment_id", "amount", "payment_date", "method", "bank_ref",
                                            "ocr_scan_id", "note", "recorded_by", "recorded_at")}
                     for p in payments],
    })
    for p in out["payments"]:
        p["method_label"] = AR_METHOD_TH.get(p.get("method"), p.get("method"))
    if status in ("unpaid", "partial"):
        bucket, over = ar_aging(inv.get("due_date"), today)
        out["aging_bucket"] = bucket
        out["aging_label"] = AR_BUCKET_TH[bucket]
        out["days_overdue"] = over
    else:
        out["aging_bucket"] = None
        out["aging_label"] = None
        out["days_overdue"] = None
    return out


async def ar_snapshot(today: Any = None) -> dict[str, Any]:
    customers = await _ar_latest(CUSTOMER_EVENT, "customer_id")
    invoices = await _ar_latest(AR_INVOICE_EVENT, "invoice_id")
    by_inv, ocr_used = await _ar_payments_by_invoice()
    today = today or _bkk_today()
    views = [_ar_invoice_view(inv, by_inv.get(k, []), customers, today) for k, inv in invoices.items()]
    views.sort(key=lambda v: (str(v.get("due_date") or "9999"), str(v.get("invoice_id"))), reverse=False)
    outstanding: dict[str, float] = {}
    for v in views:
        if v["status"] in ("unpaid", "partial"):
            outstanding[v["customer_id"]] = outstanding.get(v["customer_id"], 0.0) + v["remaining"]
    cust_views = []
    for cid, c in customers.items():
        cv = {k: v for k, v in c.items() if not k.startswith("_")}
        ob = _r2(outstanding.get(cid, 0.0))
        limit = _r2(c.get("credit_limit"))
        cv.update({"credit_limit": limit, "outstanding_balance": ob, "credit_available": _r2(limit - ob),
                   "over_credit": ob > limit + 0.004,
                   "invoice_count": sum(1 for v in views if v["customer_id"] == cid)})
        cust_views.append(cv)
    cust_views.sort(key=lambda c: str(c.get("customer_id")))
    buckets = {b: {"count": 0, "amount": 0.0} for b in AR_BUCKETS}
    for v in views:
        b = v.get("aging_bucket")
        if b:
            buckets[b]["count"] += 1
            buckets[b]["amount"] = _r2(buckets[b]["amount"] + v["remaining"])
    open_total = _r2(sum(v["remaining"] for v in views if v["status"] in ("unpaid", "partial")))
    overdue = _r2(sum(buckets[b]["amount"] for b in ("overdue_1_30", "overdue_31_60", "overdue_61_plus")))
    summary = {
        "outstanding_total": open_total, "overdue_total": overdue, "due_soon_total": buckets["due_soon"]["amount"],
        "over_credit_customers": sum(1 for c in cust_views if c["over_credit"] and c.get("is_active", True)),
        "open_invoices": sum(1 for v in views if v["status"] in ("unpaid", "partial")),
        "overdue_invoices": sum(buckets[b]["count"] for b in ("overdue_1_30", "overdue_31_60", "overdue_61_plus")),
        "buckets": buckets, "today": today.isoformat() if hasattr(today, "isoformat") else str(today),
    }
    return {"customers": cust_views, "invoices": views, "summary": summary, "ocr_used": sorted(ocr_used)}


def ar_report_aging(due_date: str | None, today: Any = None) -> tuple[str, int]:
    """UO-32: 5-bucket AR aging using Asia/Bangkok calendar date (current, 1-30, 31-60, 61-90, >90)."""
    from datetime import date

    ref = today or _bkk_today()
    if isinstance(ref, str):
        ref = date.fromisoformat(ref[:10])
    if not due_date:
        return "current", 0
    due = date.fromisoformat(str(due_date)[:10])
    over = (ref - due).days
    if over <= 0:
        return "current", over
    if over <= 30:
        return "overdue_1_30", over
    if over <= 60:
        return "overdue_31_60", over
    if over <= 90:
        return "overdue_61_90", over
    return "overdue_91_plus", over


def build_ar_outstanding_report(
    snap: dict[str, Any],
    *,
    overdue_only: bool = False,
    q: str | None = None,
    today: Any = None,
) -> dict[str, Any]:
    """UO-32: Build structured AR Outstanding Balance Report from ar_snapshot()."""
    from datetime import date

    ref = today or (snap.get("summary") or {}).get("today") or _bkk_today()
    if isinstance(ref, str):
        ref_date = date.fromisoformat(ref[:10])
    else:
        ref_date = ref
    today_iso = ref_date.isoformat()

    cust_map = {str(c.get("customer_id") or ""): c for c in (snap.get("customers") or [])}
    needle = (q or "").strip().lower()

    open_invoices: list[dict[str, Any]] = []
    for inv in snap.get("invoices") or []:
        if inv.get("status") not in ("unpaid", "partial"):
            continue
        rem = _r2(inv.get("remaining"))
        if rem <= 0.004:
            continue
        bucket, over = ar_report_aging(inv.get("due_date"), ref_date)
        if overdue_only and over <= 0:
            continue
        cid = str(inv.get("customer_id") or "")
        cust = cust_map.get(cid) or {}
        if needle:
            hay = " ".join(str(x or "") for x in (
                cid,
                inv.get("company_name") or cust.get("company_name"),
                inv.get("project_name") or cust.get("project_name"),
                inv.get("invoice_id"),
                inv.get("invoice_no"),
                inv.get("ref_no"),
                inv.get("label"),
            )).lower()
            if needle not in hay:
                continue
        row = dict(inv)
        row["remaining"] = rem
        row["report_bucket"] = bucket
        row["report_bucket_label"] = AR_REPORT_BUCKET_TH[bucket]
        row["days_overdue"] = over
        open_invoices.append(row)

    open_invoices.sort(
        key=lambda v: (-int(v.get("days_overdue") or 0), str(v.get("due_date") or "9999"), str(v.get("invoice_id") or ""))
    )

    buckets: dict[str, dict[str, Any]] = {
        b: {"key": b, "label": AR_REPORT_BUCKET_TH[b], "count": 0, "amount": 0.0}
        for b in AR_REPORT_BUCKETS
    }
    by_cust: dict[str, dict[str, Any]] = {}

    for inv in open_invoices:
        rem = inv["remaining"]
        b = inv["report_bucket"]
        over = int(inv.get("days_overdue") or 0)
        buckets[b]["count"] += 1
        buckets[b]["amount"] = _r2(buckets[b]["amount"] + rem)

        cid = str(inv.get("customer_id") or "")
        cust = cust_map.get(cid) or {}
        entry = by_cust.get(cid)
        if entry is None:
            entry = {
                "customer_id": cid,
                "company_name": inv.get("company_name") or cust.get("company_name") or cid or "-",
                "project_name": inv.get("project_name") or cust.get("project_name"),
                "contact_name": cust.get("contact_name"),
                "phone": cust.get("phone"),
                "credit_limit": _r2(cust.get("credit_limit")),
                "over_credit": bool(cust.get("over_credit")),
                "invoice_count": 0,
                "overdue_invoice_count": 0,
                "outstanding_total": 0.0,
                "current_total": 0.0,
                "overdue_total": 0.0,
                "buckets": {bk: 0.0 for bk in AR_REPORT_BUCKETS},
                "oldest_due_date": None,
                "max_days_overdue": 0,
                "top_invoice_id": None,
                "_top_sort": None,
            }
            by_cust[cid] = entry

        entry["invoice_count"] += 1
        entry["outstanding_total"] = _r2(entry["outstanding_total"] + rem)
        entry["buckets"][b] = _r2(entry["buckets"][b] + rem)
        if over > 0:
            entry["overdue_invoice_count"] += 1
            entry["overdue_total"] = _r2(entry["overdue_total"] + rem)
            if over > entry["max_days_overdue"]:
                entry["max_days_overdue"] = over
        else:
            entry["current_total"] = _r2(entry["current_total"] + rem)

        due = str(inv.get("due_date") or "")[:10] or None
        if due and (entry["oldest_due_date"] is None or due < entry["oldest_due_date"]):
            entry["oldest_due_date"] = due

        sort_key = (-over, due or "9999-99-99", str(inv.get("invoice_id") or ""))
        if entry["_top_sort"] is None or sort_key < entry["_top_sort"]:
            entry["_top_sort"] = sort_key
            entry["top_invoice_id"] = inv.get("invoice_id")

    customer_rows: list[dict[str, Any]] = []
    for entry in by_cust.values():
        entry.pop("_top_sort", None)
        customer_rows.append(entry)
    customer_rows.sort(
        key=lambda c: (-float(c["outstanding_total"]), -int(c["max_days_overdue"]), str(c["customer_id"]))
    )

    outstanding_total = _r2(sum(c["outstanding_total"] for c in customer_rows))
    overdue_total = _r2(sum(c["overdue_total"] for c in customer_rows))
    current_total = _r2(sum(c["current_total"] for c in customer_rows))
    overdue_invoice_count = sum(buckets[b]["count"] for b in ("overdue_1_30", "overdue_31_60", "overdue_61_90", "overdue_91_plus"))

    return {
        "today": today_iso,
        "filters": {"overdue_only": bool(overdue_only), "q": (q or "").strip() or None},
        "summary": {
            "today": today_iso,
            "outstanding_total": outstanding_total,
            "overdue_total": overdue_total,
            "current_total": current_total,
            "invoice_count": len(open_invoices),
            "overdue_invoice_count": overdue_invoice_count,
            "customer_count": len(customer_rows),
            "over_credit_customers": sum(1 for c in customer_rows if c.get("over_credit")),
            "buckets": buckets,
        },
        "customers": customer_rows,
        "invoices": open_invoices,
    }


async def ar_outstanding_report(
    *,
    overdue_only: bool = False,
    q: str | None = None,
    today: Any = None,
) -> dict[str, Any]:
    """UO-32: Fetch current AR snapshot and build the AR Outstanding Balance Report."""
    snap = await ar_snapshot(today=today)
    return build_ar_outstanding_report(snap, overdue_only=overdue_only, q=q, today=today or (snap.get("summary") or {}).get("today"))


def _invoice_fields(fields: dict[str, Any], customer: dict[str, Any]) -> dict[str, Any]:
    from datetime import date, timedelta

    out: dict[str, Any] = {"branch_code": _norm_branch_code(fields.get("branch_code") or customer.get("branch_code"))}
    for k, lim in (("ref_no", 100), ("invoice_no", 100), ("installment_label", 200), ("note", 500)):
        v = " ".join(str(fields.get(k) or "").split())
        if len(v) > lim:
            raise ArError(f"ข้อมูลยาวเกิน {lim} ตัวอักษร")
        out[k] = v or None
    out["amount"] = _ar_money(fields.get("amount"), "ยอดบิล")
    issue = parse_ar_date(fields.get("issue_date"), "วันที่ออกบิล") or _bkk_today().isoformat()
    due = parse_ar_date(fields.get("due_date"), "วันครบกำหนด")
    if not due:
        due = (date.fromisoformat(issue) + timedelta(days=int(customer.get("payment_terms_days") or 0))).isoformat()
    out["issue_date"], out["due_date"] = issue, due
    return out


async def create_ar_invoice(fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    cid = str(fields.get("customer_id") or "").strip().upper()
    if not cid:
        raise ArError("กรุณาเลือกลูกค้าโครงการ")
    now = _uo21_now()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _ar_lock(conn)
            customers = await _ar_latest(CUSTOMER_EVENT, "customer_id", conn)
            cust = customers.get(cid)
            if not cust:
                raise ArError("ไม่พบลูกค้าโครงการนี้", 404)
            if not cust.get("is_active", True):
                raise ArError("ลูกค้าโครงการนี้ถูกปิดใช้งาน")
            clean = _invoice_fields(fields, cust)
            invoices = await _ar_latest(AR_INVOICE_EVENT, "invoice_id", conn)
            iid = _uo21_new_id("INV", set(invoices))
            state = {"invoice_id": iid, "customer_id": cid, **clean, "status": "unpaid",
                     "created_at": now, "created_by": actor.get("username"), "updated_at": now,
                     "last_event": "create",
                     "history": [{"at": now, "event": "create", "by": actor.get("username")}]}
            await _uo21_append(conn, AR_INVOICE_EVENT, state, actor, None)
    snap = await ar_snapshot()
    inv = next(v for v in snap["invoices"] if v["invoice_id"] == iid)
    cv = next(c for c in snap["customers"] if c["customer_id"] == cid)
    inv["_credit"] = {k: cv[k] for k in ("credit_limit", "outstanding_balance", "credit_available", "over_credit")}
    return inv


async def cancel_ar_invoice(invoice_id: str, actor: dict[str, Any], note: str | None = None) -> dict[str, Any]:
    iid = str(invoice_id or "").strip().upper()
    now = _uo21_now()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _ar_lock(conn)
            invoices = await _ar_latest(AR_INVOICE_EVENT, "invoice_id", conn)
            if iid not in invoices:
                raise ArError("ไม่พบบิลนี้", 404)
            by_inv, _u = await _ar_payments_by_invoice(conn)
            cur = _ar_invoice_view(invoices[iid], by_inv.get(iid, []), {})
            if cur["status"] == "cancelled":
                raise ArError("บิลนี้ถูกยกเลิกไปแล้ว", 409)
            if cur["paid_amount"] > 0:
                raise ArError("บิลนี้มีการรับชำระแล้ว ยกเลิกไม่ได้", 409)
            state = dict(invoices[iid])
            state["status"] = "cancelled"
            state["cancel_note"] = (" ".join(str(note).split())[:300] or None) if note else None
            state["cancelled_at"] = now
            state["cancelled_by"] = actor.get("username")
            state["updated_at"] = now
            state["last_event"] = "cancel"
            _uo21_hist(state, {"at": now, "event": "cancel", "by": actor.get("username")})
            await _uo21_append(conn, AR_INVOICE_EVENT, state, actor, None)
    snap = await ar_snapshot()
    return next(v for v in snap["invoices"] if v["invoice_id"] == iid)


def _ocr_income_amount(scan: dict[str, Any]) -> float | None:
    ex = scan.get("extracted") or {}
    v = _uo22_num(ex.get("total"))
    return _r2(v) if v is not None else None


async def ar_ocr_candidates() -> list[dict[str, Any]]:
    """Confirmed income OCR scans (UO-20) not yet applied to any AR payment."""
    _by, used = await _ar_payments_by_invoice()
    out = []
    for sid, s in (await _ocr_latest()).items():
        ex = s.get("extracted") or {}
        if ex.get("direction") != "income" or not str(s.get("status") or "").startswith("confirmed_"):
            continue
        out.append({"scan_id": sid, "doc_type": ex.get("doc_type"), "total": _ocr_income_amount(s),
                    "bank_ref": ex.get("bank_ref"), "bank_name": ex.get("bank_name"),
                    "doc_date": ex.get("doc_date"), "party_name": ex.get("party_name"),
                    "ref_no": ex.get("ref_no"), "applied": sid in used})
    out.sort(key=lambda x: str(x["scan_id"]), reverse=True)
    return out


async def record_ar_payment(invoice_id: str, fields: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
    iid = str(invoice_id or "").strip().upper()
    scan_id = str(fields.get("ocr_scan_id") or "").strip().upper() or None
    method = str(fields.get("method") or ("bank_transfer" if scan_id else "bank_transfer")).strip()
    if method not in AR_METHODS:
        raise ArError("วิธีชำระเงินไม่ถูกต้อง")
    pdate = parse_ar_date(fields.get("payment_date"), "วันที่ชำระ") or _bkk_today().isoformat()
    note = " ".join(str(fields.get("note") or "").split())[:500] or None
    bank_ref = " ".join(str(fields.get("bank_ref") or "").split())[:100] or None
    now = _uo21_now()
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await _ar_lock(conn)
            invoices = await _ar_latest(AR_INVOICE_EVENT, "invoice_id", conn)
            if iid not in invoices:
                raise ArError("ไม่พบบิลนี้", 404)
            by_inv, used = await _ar_payments_by_invoice(conn)
            cur = _ar_invoice_view(invoices[iid], by_inv.get(iid, []), {})
            if cur["status"] == "cancelled":
                raise ArError("บิลนี้ถูกยกเลิกแล้ว บันทึกรับชำระไม่ได้", 409)
            if cur["status"] == "paid":
                raise ArError("บิลนี้ชำระครบแล้ว", 409)
            amount_raw = fields.get("amount")
            if scan_id:
                if scan_id in used:
                    raise ArError(f"สลิป {scan_id} ถูกนำไปตัดชำระบิลลูกหนี้แล้ว (ใช้ซ้ำไม่ได้)", 409)
                scans = await _ocr_latest(conn)
                scan = scans.get(scan_id)
                if not scan:
                    raise ArError("ไม่พบรายการสแกนนี้", 404)
                ex = scan.get("extracted") or {}
                if ex.get("direction") != "income":
                    raise ArError("ใช้ได้เฉพาะสลิป/เอกสารที่เป็นรายรับ")
                if not str(scan.get("status") or "").startswith("confirmed_"):
                    raise ArError("ต้องยืนยันรายการสแกนก่อน จึงจะนำไปตัดชำระบิลได้")
                if amount_raw in (None, ""):
                    amount_raw = _ocr_income_amount(scan)
                bank_ref = bank_ref or (" ".join(str(ex.get("bank_ref") or "").split())[:100] or None)
            amount = _ar_money(amount_raw, "ยอดรับชำระ")
            if amount > cur["remaining"] + 0.004:
                raise ArError(f"รับชำระเกินยอดคงค้างไม่ได้ (คงค้าง {cur['remaining']:,.2f} บาท)")
            existing = {str(p.get("payment_id")) for ps in by_inv.values() for p in ps}
            pid = _uo21_new_id("PAY", existing)
            pay = {"payment_id": pid, "invoice_id": iid, "customer_id": invoices[iid].get("customer_id"),
                   "amount": amount, "payment_date": pdate, "method": method, "bank_ref": bank_ref,
                   "ocr_scan_id": scan_id, "note": note, "recorded_by": actor.get("username"),
                   "recorded_by_id": actor.get("id"), "recorded_at": now}
            await _uo21_append(conn, AR_PAYMENT_EVENT, pay, actor, None)
            new_paid = _r2(cur["paid_amount"] + amount)
            st = dict(invoices[iid])
            st["status"] = "paid" if new_paid >= cur["amount"] - 0.004 else "partial"
            st["last_event"] = "payment"
            st["updated_at"] = now
            _uo21_hist(st, {"at": now, "event": "payment", "payment_id": pid, "amount": amount,
                            "by": actor.get("username")})
            await _uo21_append(conn, AR_INVOICE_EVENT, st, actor, None)
    snap = await ar_snapshot()
    inv = next(v for v in snap["invoices"] if v["invoice_id"] == iid)
    inv["_payment"] = pay
    return inv


# ------------------------------------------------------------------ UO-23: bulk product import (dry-run preview + atomic commit)
IMPORT_FIELDS = ("name", "category", "brand", "unit", "sale_price", "min_stock_level", "barcode", "description")
IMPORT_FIELD_TH = {"name": "ชื่อสินค้า", "category": "หมวดหมู่", "brand": "แบรนด์", "unit": "หน่วย",
                   "sale_price": "ราคาขาย", "min_stock_level": "สต็อกขั้นต่ำ", "barcode": "บาร์โค้ด",
                   "description": "คำอธิบาย/คำค้นหา", "cost_price": "ต้นทุน", "sku": "SKU"}


class ImportError_(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _imp_num(text: str) -> float | None:
    t = str(text or "").replace(",", "").replace("฿", "").strip()
    if not t:
        return None
    try:
        f = float(t)
    except ValueError:
        raise ValueError("nan") from None
    if f != f or f in (float("inf"), float("-inf")):
        raise ValueError("nan")
    return f


async def _import_live_products(conn: Any | None = None) -> dict[str, dict[str, Any]]:
    sql = """SELECT p.id, p.sku, p.barcode, p.name, p.brand, p.search_keywords, p.category_id,
                    c.name AS category_name, p.unit, p.sale_price, p.min_stock_level, p.is_active
             FROM products p LEFT JOIN categories c ON c.id = p.category_id"""
    if conn is None:
        rows = await fetch_all(sql)
    else:
        cur = await conn.execute(sql)
        rows = await cur.fetchall()
    return {str(r["sku"]).strip().upper(): dict(r) for r in rows}


async def import_preview_rows(parsed_rows: list[dict[str, Any]], include_cost: bool = True) -> dict[str, Any]:
    """Validate parsed rows and diff against live products. Writes nothing."""
    live = await _import_live_products()
    costs = await latest_costs()
    barcodes: dict[str, set[str]] = {}
    for k, p in live.items():
        if p.get("barcode"):
            barcodes.setdefault(str(p["barcode"]).strip(), set()).add(k)
    seen: dict[str, int] = {}
    seen_barcodes: dict[str, int] = {}
    out = []
    for item in parsed_rows:
        v = item["values"]
        row_no = item["row"]
        errors: list[str] = []
        sku = " ".join(str(v.get("sku") or "").split())
        if not sku:
            errors.append("ไม่มีรหัสสินค้า (SKU)")
        elif len(sku) > 64:
            errors.append("รหัสสินค้า (SKU) ยาวเกิน 64 ตัวอักษร")
        key = sku.upper()
        if sku:
            if key in seen:
                errors.append(f"SKU ซ้ำในไฟล์ (ซ้ำกับแถว {seen[key]})")
            else:
                seen[key] = row_no
        cur = live.get(key)
        action_new = cur is None
        name = " ".join(str(v.get("name") or "").split())
        if action_new and not name:
            errors.append("ไม่มีชื่อสินค้า")
        if len(name) > 255:
            errors.append("ชื่อสินค้ายาวเกิน 255 ตัวอักษร")
        limits = {"category": 150, "brand": 120, "unit": 32, "barcode": 64, "description": 2000}
        clean: dict[str, Any] = {}
        if name:
            clean["name"] = name
        for f, lim in limits.items():
            if f in v and str(v.get(f) or "").strip():
                val = str(v[f]).strip() if f in ("barcode", "description") else " ".join(str(v[f]).split())
                if len(val) > lim:
                    errors.append(f"{IMPORT_FIELD_TH[f]}ยาวเกิน {lim} ตัวอักษร")
                clean[f] = val
        if "sale_price" in v and str(v.get("sale_price") or "").strip():
            try:
                n = _imp_num(v["sale_price"])
                if n is not None and n < 0:
                    errors.append("ราคาขายต้องไม่ติดลบ")
                elif n is not None and n >= 10**10:
                    errors.append("ราคาขายสูงเกินไป")
                elif n is not None:
                    clean["sale_price"] = round(n, 2)
            except ValueError:
                errors.append("ราคาขายต้องเป็นตัวเลข")
        if "min_stock_level" in v and str(v.get("min_stock_level") or "").strip():
            try:
                n = _imp_num(v["min_stock_level"])
                if n is not None and (n != int(n)):
                    errors.append("สต็อกขั้นต่ำต้องเป็นจำนวนเต็ม")
                elif n is not None and n < 0:
                    errors.append("สต็อกขั้นต่ำต้องไม่ติดลบ")
                elif n is not None and n > 10**9:
                    errors.append("สต็อกขั้นต่ำสูงเกินไป")
                elif n is not None:
                    clean["min_stock_level"] = int(n)
            except ValueError:
                errors.append("สต็อกขั้นต่ำต้องเป็นตัวเลข")
        cost = None
        if "cost_price" in v and str(v.get("cost_price") or "").strip():
            try:
                n = _imp_num(v["cost_price"])
                if n is not None and n < 0:
                    errors.append("ต้นทุนต้องไม่ติดลบ")
                elif n is not None and n >= 10**10:
                    errors.append("ต้นทุนสูงเกินไป")
                else:
                    cost = round(n, 4) if n is not None else None
            except ValueError:
                errors.append("ต้นทุนต้องเป็นตัวเลข")
        bc = clean.get("barcode")
        if bc:
            if bc in seen_barcodes:
                errors.append(f"บาร์โค้ดซ้ำในไฟล์ (ซ้ำกับแถว {seen_barcodes[bc]})")
            else:
                seen_barcodes[bc] = row_no
            owners = barcodes.get(bc, set()) - {key}
            if owners:
                errors.append("บาร์โค้ดนี้มีสินค้าอื่นใช้อยู่แล้ว")
        changes: dict[str, list[Any]] = {}
        apply: dict[str, Any] = {}
        if action_new:
            apply = {"sku": sku, "name": clean.get("name"), "category": clean.get("category"),
                     "brand": clean.get("brand"), "unit": clean.get("unit") or "ชิ้น",
                     "sale_price": clean.get("sale_price", 0.0), "min_stock_level": clean.get("min_stock_level", 0),
                     "barcode": clean.get("barcode"), "description": clean.get("description") or ""}
            for f in IMPORT_FIELDS:
                if apply.get(f) not in (None, ""):
                    changes[f] = [None, apply.get(f)]
        elif cur is not None:
            current = {"name": cur.get("name"), "category": cur.get("category_name"), "brand": cur.get("brand"),
                       "unit": cur.get("unit"), "sale_price": float(cur.get("sale_price") or 0),
                       "min_stock_level": int(cur.get("min_stock_level") or 0), "barcode": cur.get("barcode"),
                       "description": cur.get("search_keywords") or ""}
            for f in IMPORT_FIELDS:
                if f not in clean:
                    continue
                old, new = current.get(f), clean[f]
                same = (abs(float(old or 0) - float(new)) < 0.004) if f == "sale_price" else (
                    int(old or 0) == int(new) if f == "min_stock_level" else (str(old or "") == str(new or "")))
                if not same:
                    changes[f] = [old, new]
                    apply[f] = new
        cost_old = None
        if cur is not None:
            c = costs.get(int(cur["id"]))
            cost_old = c.get("cost_price") if c else None
        if cost is not None and (cost_old is None or abs(float(cost_old) - cost) > 0.00005):
            changes["cost_price"] = [cost_old, cost]
        if errors:
            action = "error"
        elif action_new:
            action = "create"
        elif changes:
            action = "update"
        else:
            action = "unchanged"
        row_out = {"row": row_no, "sku": sku, "name": name or (cur.get("name") if cur else None), "action": action,
                   "errors": errors, "product_id": int(cur["id"]) if cur else None,
                   "changes": {k: v2 for k, v2 in changes.items()},
                   "apply": apply, "cost_price": cost if "cost_price" in changes else None}
        if not include_cost and "cost_price" in row_out["changes"]:
            row_out["changes"]["cost_price"] = ["(ซ่อน)", "(ซ่อน)"]
        out.append(row_out)
    counts = {a: sum(1 for r in out if r["action"] == a) for a in ("create", "update", "unchanged", "error")}
    return {"rows": out, "counts": counts, "total": len(out)}


async def import_commit_rows(rows: list[dict[str, Any]], actor: dict[str, Any], filename: str | None,
                             counts: dict[str, int]) -> dict[str, Any]:
    """Apply staged create/update rows in ONE transaction. Raises ImportError_ on conflicts."""
    import json

    created = updated = cost_updates = 0
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("uo23:import",))
            live = await _import_live_products(conn)
            cur = await conn.execute("SELECT id, name FROM categories ORDER BY id")
            cats = {str(r["name"]).strip().lower(): int(r["id"]) for r in await cur.fetchall()}
            costs = await latest_costs()

            async def cat_id(name: str | None) -> int | None:
                if not name:
                    return None
                k = name.strip().lower()
                if k not in cats:
                    c2 = await conn.execute("INSERT INTO categories (name) VALUES (%s) RETURNING id", (name.strip(),))
                    cats[k] = int((await c2.fetchone())["id"])
                return cats[k]

            for r in rows:
                if r["action"] not in ("create", "update"):
                    continue
                key = str(r["sku"]).strip().upper()
                a = r.get("apply") or {}
                if r["action"] == "create":
                    if key in live:
                        raise ImportError_(f"ข้อมูลเปลี่ยนไปหลังจากตรวจสอบ: SKU {r['sku']} ถูกสร้างไปแล้ว "
                                           "กรุณาอัปโหลดและตรวจสอบใหม่", 409)
                    bc = a.get("barcode")
                    if bc:
                        c3 = await conn.execute("SELECT sku FROM products WHERE barcode = %s LIMIT 1", (bc,))
                        if await c3.fetchone():
                            raise ImportError_(f"บาร์โค้ด {bc} มีสินค้าอื่นใช้แล้ว กรุณาตรวจสอบใหม่", 409)
                    pid_row = await conn.execute(
                        """INSERT INTO products (sku, barcode, name, brand, search_keywords, category_id, unit,
                                                 sale_price, min_stock_level, is_active)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE) RETURNING id""",
                        (str(r["sku"]).strip(), bc, a.get("name"), a.get("brand"), a.get("description") or "",
                         await cat_id(a.get("category")), a.get("unit") or "ชิ้น", a.get("sale_price") or 0,
                         int(a.get("min_stock_level") or 0)))
                    pid = int((await pid_row.fetchone())["id"])
                    live[key] = {"id": pid, "sku": r["sku"]}
                    created += 1
                    await conn.execute(
                        "INSERT INTO chatbot_logs (user_id, raw_query, matched_product_id, response_type) "
                        "VALUES (%s, %s, %s, %s)",
                        (actor.get("id"), f"[bulk import] created {r['sku']}", pid, "prod_created"))
                else:
                    p = live.get(key)
                    if not p or int(p["id"]) != int(r.get("product_id") or -1):
                        raise ImportError_(f"ข้อมูลเปลี่ยนไปหลังจากตรวจสอบ: ไม่พบ SKU {r['sku']} "
                                           "กรุณาอัปโหลดและตรวจสอบใหม่", 409)
                    pid = int(p["id"])
                    sets, vals = [], []
                    colmap = {"name": "name", "brand": "brand", "unit": "unit", "sale_price": "sale_price",
                              "min_stock_level": "min_stock_level", "barcode": "barcode",
                              "description": "search_keywords"}
                    for f, col in colmap.items():
                        if f in a:
                            sets.append(f"{col} = %s")
                            vals.append(a[f])
                    if "category" in a:
                        sets.append("category_id = %s")
                        vals.append(await cat_id(a["category"]))
                    if "barcode" in a and a["barcode"]:
                        c3 = await conn.execute("SELECT sku FROM products WHERE barcode = %s AND id <> %s LIMIT 1",
                                                (a["barcode"], pid))
                        if await c3.fetchone():
                            raise ImportError_(f"บาร์โค้ด {a['barcode']} มีสินค้าอื่นใช้แล้ว กรุณาตรวจสอบใหม่", 409)
                    if sets:
                        await conn.execute(f"UPDATE products SET {', '.join(sets)}, updated_at = NOW() WHERE id = %s",
                                           (*vals, pid))
                    updated += 1
                    diff = {k: v for k, v in (r.get("changes") or {}).items() if k != "cost_price"}
                    await conn.execute(
                        "INSERT INTO chatbot_logs (user_id, raw_query, matched_product_id, response_type) "
                        "VALUES (%s, %s, %s, %s)",
                        (actor.get("id"), json.dumps({"sku": r["sku"], "changes": diff, "source": "bulk_import"},
                                                     ensure_ascii=False, default=str)[:8000], pid,
                         AUDIT_PRODUCT_EVENT))
                if r.get("cost_price") is not None:
                    await _append_cost(conn, pid, str(r["sku"]), float(r["cost_price"]), "manual", "bulk_import", actor)
                    cost_updates += 1
            payload = {"filename": (filename or "")[:200], "created": created, "updated": updated,
                       "unchanged": int(counts.get("unchanged") or 0), "errors": int(counts.get("error") or 0),
                       "cost_updates": cost_updates, "by": actor.get("username"), "at": _uo21_now()}
            await conn.execute(
                "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
                (actor.get("id"), json.dumps(payload, ensure_ascii=False), IMPORT_EVENT))
    return {"created": created, "updated": updated, "cost_updates": cost_updates}


# ------------------------------------------------------------------ UO-23: one-click backup export (secrets excluded)
BACKUP_BUSINESS_TYPES = (
    "user_perm_product_manage", "user_perm_logistics", "user_perm_ocr", "user_perm_cost",
    "supplier_event", "po_event", "product_cost_event", "shipment_event", "ocr_scan", "accounting_entry",
    "rma_event", "stocktake_event", "customer_event", "ar_invoice_event", "ar_payment_event",
    "bulk_import_event", "backup_export_event", "rsv_meta",
    "quote_event", "quote_profile",  # UO-24
    "perm_role_cfg", "perm_user_cfg", "audit_perm_change",  # UO-37
    "perm_groups_cfg", "perm_user_group", "perm_user_wh",  # UO-38/UO-41
    "audit_wh_update", "audit_product_update", "audit_photo_add", "audit_photo_del",
)
BACKUP_EXCLUDED_FIELDS = [
    "users.password_hash", "users.email", "users.line_user_id", "user_sessions (ทั้งตาราง: session token hash)",
    "chatbot_logs.line_user_id", "track_token / track_token_hash / tracking_token (ลิงก์ติดตามพัสดุของลูกค้า)",
    "pending_* (สถานะคำสั่ง LINE ที่ค้างอยู่)", "คีย์ใด ๆ ที่มีคำว่า password, token, secret, cookie, hash, "
    "api_key, apikey, authorization, credential, signature, csrf, session", "chat logs การสนทนาทั่วไป",
    "Environment variables / API keys ทั้งหมด (ไม่ได้เก็บในฐานข้อมูล)",
]
_BACKUP_SENSITIVE_KEY = re.compile(
    r"(password|passwd|token|secret|cookie|hash|api_?key|authorization|credential|signature|csrf|session|line_user_id)",
    re.IGNORECASE)


def _backup_scrub(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _backup_scrub(x) for k, x in v.items() if not _BACKUP_SENSITIVE_KEY.search(str(k))}
    if isinstance(v, list):
        return [_backup_scrub(x) for x in v]
    return v


def _backup_jsonable(v: Any) -> Any:
    from datetime import date, datetime
    from decimal import Decimal

    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _backup_jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_backup_jsonable(x) for x in v]
    if isinstance(v, (bytes, memoryview)):
        return None
    return v


async def backup_collect() -> dict[str, Any]:
    import json

    tables = {
        "products": "SELECT p.*, c.name AS category_name FROM products p LEFT JOIN categories c ON c.id = p.category_id ORDER BY p.id",
        "categories": "SELECT * FROM categories ORDER BY id",
        "warehouses": "SELECT * FROM warehouses ORDER BY id",
        "inventory": "SELECT i.*, p.sku, w.code AS warehouse_code FROM inventory i JOIN products p ON p.id = i.product_id "
                     "JOIN warehouses w ON w.id = i.warehouse_id ORDER BY i.product_id, i.warehouse_id",
        "stock_movements": "SELECT m.*, p.sku, w.code AS warehouse_code, u.username AS created_by_username "
                           "FROM stock_movements m LEFT JOIN products p ON p.id = m.product_id "
                           "LEFT JOIN warehouses w ON w.id = m.warehouse_id LEFT JOIN users u ON u.id = m.created_by "
                           "ORDER BY m.id",
        "reservations": "SELECT r.*, p.sku, w.code AS warehouse_code FROM reservations r "
                        "LEFT JOIN products p ON p.id = r.product_id LEFT JOIN warehouses w ON w.id = r.warehouse_id "
                        "ORDER BY r.id",
        "users_public": "SELECT id, username, full_name, role, is_active FROM users ORDER BY id",
        "product_images": "SELECT id, product_id, image_url, thumbnail_url, alt_text, is_primary, sort_order, created_at "
                          "FROM product_images ORDER BY id",
        "user_warehouses": "SELECT user_id, warehouse_id, can_deduct, can_receive FROM user_warehouses "
                           "ORDER BY user_id, warehouse_id",
    }
    data: dict[str, Any] = {}
    for name, sql in tables.items():
        try:
            rows = await fetch_all(sql)
        except Exception:
            if name in ("product_images", "user_warehouses"):
                rows = []
            else:
                raise
        data[name] = _backup_scrub(_backup_jsonable([dict(r) for r in rows]))
    events = []
    rows = await fetch_all(
        "SELECT id, created_at, user_id, raw_query, response_type FROM chatbot_logs "
        "WHERE response_type = ANY(%s) ORDER BY id ASC", (list(BACKUP_BUSINESS_TYPES),))
    for r in rows:
        raw = r["raw_query"] or ""
        try:
            parsed = json.loads(raw) if raw.startswith("{") else raw
        except Exception:
            parsed = raw
        events.append({"id": int(r["id"]), "created_at": _backup_jsonable(r["created_at"]),
                       "user_id": r["user_id"], "response_type": r["response_type"],
                       "data": _backup_scrub(_backup_jsonable(parsed))})
    data["business_events"] = events
    return data


# ------------------------------------------------------------------ UO-26: Per-user personal expense claims
# Stored strictly as append-only JSON snapshots in chatbot_logs (response_type = 'expense_claim'),
# completely separate from company accounting_entry, stock, and sales. Zero SQL migration needed.
EXPENSE_CLAIM_EVENT = "expense_claim"
EXPENSE_CATEGORIES = ("fuel", "toll", "parking", "food", "lodging", "travel", "supplies", "other")
EXPENSE_CATEGORY_TH = {
    "fuel": "ค่าน้ำมัน",
    "toll": "ค่าทางด่วน",
    "parking": "ค่าจอดรถ",
    "food": "ค่าอาหารและเครื่องดื่ม",
    "lodging": "ค่าที่พัก",
    "travel": "ค่าเดินทางอื่น ๆ",
    "supplies": "ค่าอุปกรณ์/สำนักงาน",
    "other": "ค่าใช้จ่ายอื่น ๆ",
}
EXPENSE_STATUSES = ("draft", "pending", "approved", "reimbursed", "rejected", "cancelled")
EXPENSE_ACTIVE_STATUSES = ("pending", "approved", "reimbursed")
EXPENSE_STATUS_TH = {
    "draft": "ฉบับร่าง",
    "pending": "รออนุมัติ",
    "approved": "อนุมัติแล้ว",
    "reimbursed": "จ่ายคืนแล้ว",
    "rejected": "ไม่อนุมัติ",
    "cancelled": "ยกเลิก",
}


class ExpenseClaimError(Exception):
    def __init__(self, message: str, status: int = 400, existing_claim_id: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.existing_claim_id = existing_claim_id


def _bkk_now_iso() -> str:
    from datetime import datetime, timedelta, timezone

    return datetime.now(timezone(timedelta(hours=7))).isoformat(timespec="seconds")


def format_thai_date(iso_date: str | None) -> str:
    """Format YYYY-MM-DD as short Thai Buddhist date e.g. '24 ธ.ค. 2569'."""
    from datetime import date as _date

    months_th = ("", "ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.",
                 "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.")
    try:
        d = _date.fromisoformat(str(iso_date or "")[:10])
        return f"{d.day} {months_th[d.month]} {d.year + 543}"
    except Exception:
        return str(iso_date or "-")


def _exp_decimal(v: Any, *, field: str = "ยอดรวม", required: bool = False, positive: bool = False) -> float | None:
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise ExpenseClaimError(f"กรุณาระบุ{field}")
        return None
    s = str(v).strip().replace(",", "").replace("฿", "").replace("บาท", "").strip()
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        raise ExpenseClaimError(f"{field}ไม่ถูกต้อง")
    if not d.is_finite():
        raise ExpenseClaimError(f"{field}ไม่ถูกต้อง")
    if positive and d <= 0:
        raise ExpenseClaimError(f"{field}ต้องมากกว่า 0")
    if not positive and d < 0:
        raise ExpenseClaimError(f"{field}ต้องไม่ติดลบ")
    if d > Decimal("100000000"):
        raise ExpenseClaimError(f"{field}สูงเกินกำหนด")
    return float(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _exp_date(v: Any) -> str:
    from datetime import date as _date

    if v is None or (isinstance(v, str) and not v.strip()):
        return _bkk_today().isoformat()
    s = str(v).strip()[:10]
    try:
        return _date.fromisoformat(s).isoformat()
    except ValueError:
        raise ExpenseClaimError("รูปแบบวันที่ใบเสร็จไม่ถูกต้อง (ต้องเป็น YYYY-MM-DD)")


def _exp_category(v: Any) -> str:
    c = str(v or "other").strip().lower()
    if c not in EXPENSE_CATEGORIES:
        raise ExpenseClaimError("หมวดหมู่ค่าใช้จ่ายไม่ถูกต้อง")
    return c


def _exp_txt(v: Any, n: int = 200) -> str | None:
    if v is None:
        return None
    s = " ".join(str(v).split()).strip()
    return s[:n] if s else None


def new_expense_claim_id() -> str:
    import secrets

    ymd = _bkk_today().strftime("%y%m%d")
    code = "".join(secrets.choice(_OCR_ALPHABET) for _ in range(4))
    return f"EXP-{ymd}-{code}"


async def _expense_lock(conn: Any, key: str) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("uo26-exp:" + key,))


async def _expense_append(conn: Any, state: dict[str, Any], actor: dict[str, Any] | None,
                          line_user_id: str | None = None) -> None:
    import json

    clean = {k: v for k, v in state.items() if not k.startswith("_")}
    await conn.execute(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) VALUES (%s, %s, %s, %s)",
        ((actor or {}).get("id"), line_user_id, json.dumps(clean, ensure_ascii=False, default=str), EXPENSE_CLAIM_EVENT),
    )


async def _expense_latest(conn: Any | None = None) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for d in await _rows_of_type(EXPENSE_CLAIM_EVENT, conn):
        cid = str(d.get("claim_id") or "")
        if cid:
            latest[cid] = d
    return latest


async def get_expense_claim(claim_id: str) -> dict[str, Any] | None:
    return (await _expense_latest()).get(str(claim_id or "").strip())


async def find_active_expense_by_scan(scan_id: str) -> dict[str, Any] | None:
    sid = str(scan_id or "").strip()
    if not sid:
        return None
    for c in (await _expense_latest()).values():
        if c.get("scan_id") == sid and c.get("status") not in ("cancelled", "rejected"):
            return c
    return None


async def create_expense_claim(data: dict[str, Any], actor: dict[str, Any],
                               *, target_user: dict[str, Any] | None = None,
                               line_user_id: str | None = None) -> dict[str, Any]:
    """Create a personal expense claim. Non-admin can only create for themselves."""
    if not actor or not actor.get("is_active", True):
        raise ExpenseClaimError("บัญชีของคุณไม่มีสิทธิ์ใช้งาน", 403)
    owner = actor
    if target_user is not None and int(target_user["id"]) != int(actor["id"]):
        if actor.get("role") != "admin":
            raise ExpenseClaimError("ไม่สามารถบันทึกรายการเบิกแทนผู้อื่นได้", 403)
        owner = target_user

    # A draft from a receipt photo may have an unreadable amount; the owner fixes it before submitting.
    as_draft = bool(data.get("as_draft"))
    total = _exp_decimal(data.get("total"), field="ยอดรวม", required=not as_draft, positive=not as_draft)
    if total is None:
        total = 0.0
    subtotal = _exp_decimal(data.get("subtotal"), field="ยอดก่อน VAT", required=False, positive=False)
    vat = _exp_decimal(data.get("vat"), field="VAT", required=False, positive=False)
    expense_date = _exp_date(data.get("expense_date"))
    category = _exp_category(data.get("category") or "other")
    merchant = _exp_txt(data.get("merchant"), 200)
    description = _exp_txt(data.get("description"), 240)
    ref_no = _exp_txt(data.get("ref_no"), 100)
    payment_ref = _exp_txt(data.get("payment_ref"), 120)
    note = _exp_txt(data.get("note"), 400)
    scan_id = _exp_txt(data.get("scan_id"), 64)
    image_url = _exp_txt(data.get("image_url"), 600)
    branch_code = _exp_txt(data.get("branch_code"), 24)
    legacy_receipt_id = _exp_txt(data.get("legacy_receipt_id"), 40)
    now = _bkk_now_iso()

    async with _get_pool().connection() as conn, conn.transaction():
        await _expense_lock(conn, f"scan:{scan_id}" if scan_id else f"user:{owner['id']}")
        latest = await _expense_latest(conn)
        if scan_id:
            for existing in latest.values():
                if existing.get("scan_id") == scan_id and existing.get("status") not in ("cancelled", "rejected"):
                    raise ExpenseClaimError(
                        f"ใบเสร็จ {scan_id} ถูกส่งเบิกไปแล้วในรายการ {existing['claim_id']}",
                        status=409,
                        existing_claim_id=existing["claim_id"],
                    )
        cid = new_expense_claim_id()
        while cid in latest:
            cid = new_expense_claim_id()
        state: dict[str, Any] = {
            "claim_id": cid,
            "user_id": int(owner["id"]),
            "username": str(owner.get("username") or ""),
            "full_name": str(owner.get("full_name") or owner.get("username") or ""),
            "line_user_id": line_user_id or owner.get("line_user_id"),
            "scan_id": scan_id,
            "image_url": image_url,
            "expense_date": expense_date,
            "category": category,
            "merchant": merchant,
            "description": description,
            "ref_no": ref_no,
            "subtotal": subtotal,
            "vat": vat,
            "total": total,
            "payment_ref": payment_ref,
            "note": note,
            "status": "draft" if as_draft else "pending",
            "created_at": now,
            "updated_at": now,
            "reviewed_by_id": None,
            "reviewed_by_name": None,
            "reviewed_at": None,
            "reject_reason": None,
            "reimbursed_at": None,
            "reimbursement_ref": None,
        }
        if branch_code:
            state["branch_code"] = branch_code.upper()
        if legacy_receipt_id:
            state["legacy_receipt_id"] = legacy_receipt_id
        if data.get("source"):
            state["source"] = _exp_txt(data.get("source"), 40)
        await _expense_append(conn, state, actor, line_user_id)
        return state


async def submit_expense_claim(claim_id: str, actor: dict[str, Any],
                               *, line_user_id: str | None = None) -> dict[str, Any]:
    """Move a draft claim to pending (submitted for approval). Owner or admin only."""
    if not actor or not actor.get("is_active", True):
        raise ExpenseClaimError("บัญชีของคุณไม่มีสิทธิ์ใช้งาน", 403)
    cid = str(claim_id or "").strip()
    async with _get_pool().connection() as conn, conn.transaction():
        await _expense_lock(conn, cid)
        cur = (await _expense_latest(conn)).get(cid)
        if not cur:
            raise ExpenseClaimError(f"ไม่พบรายการเบิก {cid}", 404)
        if actor.get("role") != "admin" and int(cur.get("user_id") or 0) != int(actor["id"]):
            raise ExpenseClaimError("คุณไม่มีสิทธิ์ส่งรายการเบิกของผู้อื่น", 403)
        if cur.get("status") == "pending":
            return cur
        if cur.get("status") != "draft":
            raise ExpenseClaimError("ส่งอนุมัติได้เฉพาะรายการฉบับร่างเท่านั้น", 400)
        if float(cur.get("total") or 0) <= 0:
            raise ExpenseClaimError("กรุณาระบุยอดรวมก่อนส่งอนุมัติ", 400)
        new = dict(cur)
        new["status"] = "pending"
        new["submitted_at"] = _bkk_now_iso()
        new["updated_at"] = new["submitted_at"]
        await _expense_append(conn, new, actor, line_user_id)
        return new


async def update_expense_claim(claim_id: str, changes: dict[str, Any], actor: dict[str, Any],
                               *, line_user_id: str | None = None) -> dict[str, Any]:
    """Owner may edit only their own pending claim; admin may edit any non-cancelled claim."""
    if not actor or not actor.get("is_active", True):
        raise ExpenseClaimError("บัญชีของคุณไม่มีสิทธิ์ใช้งาน", 403)
    cid = str(claim_id or "").strip()
    is_admin = actor.get("role") == "admin"
    async with _get_pool().connection() as conn, conn.transaction():
        await _expense_lock(conn, cid)
        cur = (await _expense_latest(conn)).get(cid)
        if not cur:
            raise ExpenseClaimError(f"ไม่พบรายการเบิก {cid}", 404)
        is_owner = int(cur.get("user_id") or 0) == int(actor["id"])
        if not is_admin:
            if not is_owner:
                raise ExpenseClaimError("คุณไม่มีสิทธิ์แก้ไขรายการเบิกของผู้อื่น", 403)
            if cur.get("status") not in ("pending", "draft"):
                raise ExpenseClaimError("แก้ไขได้เฉพาะรายการฉบับร่างหรือรายการที่สถานะ รออนุมัติ เท่านั้น", 400)
        elif cur.get("status") == "cancelled":
            raise ExpenseClaimError("ไม่สามารถแก้ไขรายการที่ยกเลิกแล้วได้", 400)

        new = dict(cur)
        if "expense_date" in changes and changes["expense_date"] is not None:
            new["expense_date"] = _exp_date(changes["expense_date"])
        if "category" in changes and changes["category"] is not None:
            new["category"] = _exp_category(changes["category"])
        if "merchant" in changes:
            new["merchant"] = _exp_txt(changes["merchant"], 200)
        if "description" in changes:
            new["description"] = _exp_txt(changes["description"], 240)
        if "ref_no" in changes:
            new["ref_no"] = _exp_txt(changes["ref_no"], 100)
        if "payment_ref" in changes:
            new["payment_ref"] = _exp_txt(changes["payment_ref"], 120)
        if "note" in changes:
            new["note"] = _exp_txt(changes["note"], 400)
        if "subtotal" in changes:
            new["subtotal"] = _exp_decimal(changes["subtotal"], field="ยอดก่อน VAT", required=False, positive=False)
        if "vat" in changes:
            new["vat"] = _exp_decimal(changes["vat"], field="VAT", required=False, positive=False)
        if "total" in changes and changes["total"] is not None:
            new["total"] = _exp_decimal(changes["total"], field="ยอดรวม", required=True, positive=True)
        new["updated_at"] = _bkk_now_iso()
        await _expense_append(conn, new, actor, line_user_id)
        return new


async def cancel_expense_claim(claim_id: str, actor: dict[str, Any],
                               *, line_user_id: str | None = None) -> tuple[dict[str, Any], bool]:
    """Owner may cancel only their own pending claim; admin may cancel pending/approved/rejected."""
    if not actor or not actor.get("is_active", True):
        raise ExpenseClaimError("บัญชีของคุณไม่มีสิทธิ์ใช้งาน", 403)
    cid = str(claim_id or "").strip()
    is_admin = actor.get("role") == "admin"
    async with _get_pool().connection() as conn, conn.transaction():
        await _expense_lock(conn, cid)
        cur = (await _expense_latest(conn)).get(cid)
        if not cur:
            raise ExpenseClaimError(f"ไม่พบรายการเบิก {cid}", 404)
        is_owner = int(cur.get("user_id") or 0) == int(actor["id"])
        if not is_admin and not is_owner:
            raise ExpenseClaimError("คุณไม่มีสิทธิ์ยกเลิกรายการเบิกของผู้อื่น", 403)
        if cur.get("status") == "cancelled":
            return cur, False
        if not is_admin and cur.get("status") not in ("pending", "draft"):
            raise ExpenseClaimError("ยกเลิกได้เฉพาะรายการฉบับร่างหรือรายการที่สถานะ รออนุมัติ เท่านั้น", 400)
        if is_admin and cur.get("status") == "reimbursed":
            raise ExpenseClaimError("รายการที่จ่ายคืนแล้วไม่สามารถยกเลิกได้", 400)
        new = dict(cur)
        new["status"] = "cancelled"
        new["updated_at"] = _bkk_now_iso()
        await _expense_append(conn, new, actor, line_user_id)
        return new, True


async def review_expense_claim(claim_id: str, action: str, actor: dict[str, Any],
                               *, reason: str | None = None, reimbursement_ref: str | None = None,
                               line_user_id: str | None = None) -> dict[str, Any]:
    """Admin-only state transitions: approve (pending->approved), reject (pending->rejected),
    reimburse (pending|approved->reimbursed)."""
    if not actor or not actor.get("is_active", True) or actor.get("role") != "admin":
        raise ExpenseClaimError("เฉพาะผู้ดูแลระบบ (admin) เท่านั้นที่อนุมัติ/ไม่อนุมัติ/จ่ายคืนได้", 403)
    act = str(action or "").strip().lower()
    if act not in ("approve", "reject", "reimburse"):
        raise ExpenseClaimError("การดำเนินการไม่ถูกต้อง", 400)
    cid = str(claim_id or "").strip()
    now = _bkk_now_iso()
    reviewer_name = str(actor.get("full_name") or actor.get("username") or "admin")

    async with _get_pool().connection() as conn, conn.transaction():
        await _expense_lock(conn, cid)
        cur = (await _expense_latest(conn)).get(cid)
        if not cur:
            raise ExpenseClaimError(f"ไม่พบรายการเบิก {cid}", 404)
        st = cur.get("status")
        if act == "approve":
            if st != "pending":
                raise ExpenseClaimError(f"อนุมัติได้เฉพาะรายการรออนุมัติ (สถานะปัจจุบัน: {EXPENSE_STATUS_TH.get(st, st)})", 400)
            new = dict(cur)
            new["status"] = "approved"
            new["reviewed_by_id"] = int(actor["id"])
            new["reviewed_by_name"] = reviewer_name
            new["reviewed_at"] = now
            new["reject_reason"] = None
            new["updated_at"] = now
        elif act == "reject":
            if st != "pending":
                raise ExpenseClaimError(f"ปฏิเสธได้เฉพาะรายการรออนุมัติ (สถานะปัจจุบัน: {EXPENSE_STATUS_TH.get(st, st)})", 400)
            new = dict(cur)
            new["status"] = "rejected"
            new["reviewed_by_id"] = int(actor["id"])
            new["reviewed_by_name"] = reviewer_name
            new["reviewed_at"] = now
            new["reject_reason"] = _exp_txt(reason, 300)
            new["updated_at"] = now
        else:  # reimburse
            if st not in ("pending", "approved"):
                raise ExpenseClaimError(f"บันทึกจ่ายคืนได้เฉพาะรายการรออนุมัติหรืออนุมัติแล้ว (สถานะปัจจุบัน: {EXPENSE_STATUS_TH.get(st, st)})", 400)
            new = dict(cur)
            new["status"] = "reimbursed"
            if not new.get("reviewed_by_id"):
                new["reviewed_by_id"] = int(actor["id"])
                new["reviewed_by_name"] = reviewer_name
                new["reviewed_at"] = now
            new["reimbursed_at"] = now
            new["reimbursement_ref"] = _exp_txt(reimbursement_ref, 120)
            new["updated_at"] = now
        await _expense_append(conn, new, actor, line_user_id)
        return new


def filter_expense_claims(
    claims: list[dict[str, Any]],
    *,
    user_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    year: int | str | None = None,
    month: str | None = None,
    category: str | None = None,
    status: str | None = None,
    min_date: str | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    """Filter personal expense claims in memory (exact YYYY-MM-DD comparisons in Bangkok TZ)."""
    out: list[dict[str, Any]] = []
    yr_prefix = f"{int(year):04d}-" if year is not None and str(year).strip() else None
    mo_prefix = f"{str(month).strip()}-" if month and str(month).strip() else None
    q = (search or "").strip().lower()
    for c in claims:
        if user_id is not None and int(c.get("user_id") or 0) != int(user_id):
            continue
        ed = str(c.get("expense_date") or "")[:10]
        if min_date and ed and ed < min_date:
            continue
        if date_from and ed and ed < date_from:
            continue
        if date_to and ed and ed > date_to:
            continue
        if yr_prefix and not ed.startswith(yr_prefix):
            continue
        if mo_prefix and not ed.startswith(mo_prefix):
            continue
        if category and c.get("category") != category:
            continue
        if status and c.get("status") != status:
            continue
        if q:
            hay = " ".join(str(c.get(k) or "") for k in (
                "claim_id", "merchant", "description", "ref_no", "note", "full_name", "username", "payment_ref"
            )).lower()
            if q not in hay:
                continue
        out.append(c)
    out.sort(key=lambda c: (str(c.get("expense_date") or ""), str(c.get("created_at") or ""), int(c.get("_log_id") or 0)), reverse=True)
    return out


def summarize_expenses(
    claims: list[dict[str, Any]],
    *,
    user_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    year: int | str | None = None,
    month: str | None = None,
    category: str | None = None,
    status: str | None = None,
    min_date: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """Aggregate personal expense claims with exact Decimal arithmetic.
    Excludes rejected and cancelled claims from active reimbursable totals and breakdowns,
    while counting them separately."""
    from decimal import Decimal, ROUND_HALF_UP

    def _d(v: Any) -> Decimal:
        try:
            return Decimal(str(v or 0))
        except Exception:
            return Decimal("0")

    def _f(d: Decimal) -> float:
        return float(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    selected = filter_expense_claims(
        claims, user_id=user_id, date_from=date_from, date_to=date_to,
        year=year, month=month, category=category, status=status,
        min_date=min_date, search=search,
    )
    if status != "draft":
        selected = [c for c in selected if c.get("status") != "draft"]

    total_active = Decimal("0")
    pending_total = Decimal("0")
    approved_total = Decimal("0")
    reimbursed_total = Decimal("0")
    rejected_total = Decimal("0")
    cancelled_total = Decimal("0")
    claim_count = 0
    pending_count = 0
    approved_count = 0
    reimbursed_count = 0
    rejected_count = 0
    cancelled_count = 0

    day_map: dict[str, dict[str, Any]] = {}
    month_map: dict[str, dict[str, Any]] = {}
    year_map: dict[str, dict[str, Any]] = {}
    user_map: dict[int, dict[str, Any]] = {}
    cat_map: dict[str, dict[str, Any]] = {}

    for c in selected:
        amt = _d(c.get("total"))
        st = str(c.get("status") or "pending")
        if st == "rejected":
            rejected_total += amt
            rejected_count += 1
            continue
        if st == "cancelled":
            cancelled_total += amt
            cancelled_count += 1
            continue

        claim_count += 1
        total_active += amt
        if st == "pending":
            pending_total += amt
            pending_count += 1
        elif st == "approved":
            approved_total += amt
            approved_count += 1
        elif st == "reimbursed":
            reimbursed_total += amt
            reimbursed_count += 1

        ed = str(c.get("expense_date") or "")[:10]
        ym = ed[:7] if len(ed) >= 7 else ""
        yr = ed[:4] if len(ed) >= 4 else ""
        cat = str(c.get("category") or "other")
        uid = int(c.get("user_id") or 0)

        if ed:
            dm = day_map.setdefault(ed, {"date": ed, "count": 0, "total": Decimal("0")})
            dm["count"] += 1
            dm["total"] += amt
        if ym:
            mm = month_map.setdefault(ym, {"month": ym, "count": 0, "total": Decimal("0")})
            mm["count"] += 1
            mm["total"] += amt
        if yr:
            yy = year_map.setdefault(yr, {"year": yr, "count": 0, "total": Decimal("0")})
            yy["count"] += 1
            yy["total"] += amt

        um = user_map.setdefault(uid, {
            "user_id": uid,
            "full_name": str(c.get("full_name") or c.get("username") or f"User #{uid}"),
            "username": str(c.get("username") or ""),
            "count": 0,
            "total": Decimal("0"),
            "pending_total": Decimal("0"),
            "approved_total": Decimal("0"),
            "reimbursed_total": Decimal("0"),
            "pending_count": 0,
            "_cats": {},
        })
        um["count"] += 1
        um["total"] += amt
        if st == "pending":
            um["pending_total"] += amt
            um["pending_count"] += 1
        elif st == "approved":
            um["approved_total"] += amt
        elif st == "reimbursed":
            um["reimbursed_total"] += amt
        um["_cats"][cat] = um["_cats"].get(cat, Decimal("0")) + amt

        cm = cat_map.setdefault(cat, {
            "category": cat,
            "label": EXPENSE_CATEGORY_TH.get(cat, cat),
            "count": 0,
            "total": Decimal("0"),
            "items": [],
        })
        cm["count"] += 1
        cm["total"] += amt
        cm["items"].append({
            "claim_id": c.get("claim_id"),
            "expense_date": ed,
            "merchant": c.get("merchant") or "",
            "description": c.get("description") or c.get("note") or "",
            "total": _f(amt),
            "status": st,
            "full_name": c.get("full_name") or c.get("username") or "",
        })

    by_day = [{"date": k, "count": v["count"], "total": _f(v["total"])}
              for k, v in sorted(day_map.items(), reverse=True)]
    by_month = [{"month": k, "count": v["count"], "total": _f(v["total"])}
                for k, v in sorted(month_map.items(), reverse=True)]
    by_year = [{"year": k, "count": v["count"], "total": _f(v["total"])}
               for k, v in sorted(year_map.items(), reverse=True)]
    by_user = []
    for v in sorted(user_map.values(), key=lambda x: (-x["total"], x["full_name"])):
        ucats = [
            {"category": ck, "label": EXPENSE_CATEGORY_TH.get(ck, ck), "total": _f(cv)}
            for ck, cv in sorted(v["_cats"].items(), key=lambda kv: -kv[1])
        ]
        by_user.append({
            "user_id": v["user_id"],
            "full_name": v["full_name"],
            "username": v["username"],
            "count": v["count"],
            "total": _f(v["total"]),
            "pending_total": _f(v["pending_total"]),
            "approved_total": _f(v["approved_total"]),
            "reimbursed_total": _f(v["reimbursed_total"]),
            "pending_count": v["pending_count"],
            "categories": ucats,
        })
    by_category = []
    for v in sorted(cat_map.values(), key=lambda x: (-x["total"], x["category"])):
        by_category.append({
            "category": v["category"],
            "label": v["label"],
            "count": v["count"],
            "total": _f(v["total"]),
            "items": v["items"],
        })

    return {
        "total_active": _f(total_active),
        "pending_total": _f(pending_total),
        "approved_total": _f(approved_total),
        "reimbursed_total": _f(reimbursed_total),
        "rejected_total": _f(rejected_total),
        "cancelled_total": _f(cancelled_total),
        "claim_count": claim_count,
        "pending_count": pending_count,
        "approved_count": approved_count,
        "reimbursed_count": reimbursed_count,
        "rejected_count": rejected_count,
        "cancelled_count": cancelled_count,
        "total_all_count": len(selected),
        "by_day": by_day,
        "by_month": by_month,
        "by_year": by_year,
        "by_user": by_user,
        "by_category": by_category,
    }


async def list_expense_claims(
    *,
    user_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    year: int | str | None = None,
    month: str | None = None,
    category: str | None = None,
    status: str | None = None,
    min_date: str | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    claims = list((await _expense_latest()).values())
    return filter_expense_claims(
        claims, user_id=user_id, date_from=date_from, date_to=date_to,
        year=year, month=month, category=category, status=status,
        min_date=min_date, search=search,
    )


# ================================================================== UO-33: Full Product Report Grouped by Category
UNCATEGORIZED_LABEL = "ไม่มีหมวดหมู่"
_UNCATEGORIZED_TOKENS = {"ไม่มีหมวดหมู่", "uncategorized", "none", "0", "-"}


async def product_category_report(
    *,
    category: str | None = None,
    q: str | None = None,
    low_stock_only: bool = False,
    include_inactive: bool = False,
    include_cost: bool = False,
    include_quarantine: bool = True,
    warehouse_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Build full product inventory report grouped by category.

    - Sellable stock (sellable_qty) strictly excludes WH-RTN (quarantine warehouse).
    - Quarantine stock (quarantine_qty) is reported separately and NEVER added into sellable_qty.
    - When warehouse_ids is provided (UO-25 sales restriction), sellable_qty is scoped to those
      warehouses and quarantine_qty is omitted (0).
    - Cost fields (avg_cost, cost_value, total_cost_value) are included ONLY when include_cost=True.
    """
    params: dict[str, Any] = {}
    if warehouse_ids is None:
        sellable_expr = (
            "COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i "
            "JOIN warehouses w ON w.id = i.warehouse_id "
            "WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN'), 0)"
        )
    elif not warehouse_ids:
        sellable_expr = "0"
    else:
        params["wh_ids"] = [int(x) for x in warehouse_ids]
        sellable_expr = (
            "COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i "
            "JOIN warehouses w ON w.id = i.warehouse_id "
            "WHERE i.product_id = p.id AND w.is_active AND upper(w.code) <> 'WH-RTN' "
            "AND i.warehouse_id = ANY(%(wh_ids)s)), 0)"
        )

    conds = ["TRUE"]
    if not include_inactive:
        conds.append("p.is_active")

    q_clean = (q or "").strip()[:100]
    if q_clean:
        conds.append(
            "(p.sku ILIKE %(q_like)s ESCAPE '\\' OR p.name ILIKE %(q_like)s ESCAPE '\\' "
            "OR COALESCE(p.brand, '') ILIKE %(q_like)s ESCAPE '\\' "
            "OR COALESCE(p.barcode, '') ILIKE %(q_like)s ESCAPE '\\' "
            "OR COALESCE(p.search_keywords, '') ILIKE %(q_like)s ESCAPE '\\')"
        )
        params["q_like"] = _like_pattern(q_clean)

    cat_clean = (category or "").strip()[:100]
    if cat_clean:
        cat_low = cat_clean.lower()
        if cat_low in _UNCATEGORIZED_TOKENS:
            conds.append("p.category_id IS NULL")
        elif cat_clean.isdigit():
            conds.append("p.category_id = %(cat_id)s")
            params["cat_id"] = int(cat_clean)
        else:
            conds.append("COALESCE(c.name, '') ILIKE %(cat_like)s ESCAPE '\\'")
            params["cat_like"] = _like_pattern(cat_clean)

    rows = await fetch_all(
        f"""
        SELECT p.id, p.sku, p.barcode, p.name, p.brand, p.category_id,
               c.name AS category_name, p.unit, p.sale_price, p.min_stock_level,
               p.is_active, {sellable_expr} AS sellable_qty
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        WHERE {' AND '.join(conds)}
        ORDER BY (p.category_id IS NULL) ASC, lower(COALESCE(c.name, '')) ASC, lower(p.sku) ASC, p.id ASC
        """,
        params,
    )

    quarantine_map: dict[int, int] = {}
    if include_quarantine and warehouse_ids is None:
        q_rows = await fetch_all(
            """
            SELECT i.product_id, COALESCE(SUM(i.on_hand_qty), 0) AS q_qty
            FROM inventory i
            JOIN warehouses w ON w.id = i.warehouse_id
            WHERE w.is_active AND upper(w.code) = %s AND i.on_hand_qty > 0
            GROUP BY i.product_id
            """,
            (QUARANTINE_WAREHOUSE_CODE,),
        )
        quarantine_map = {int(r["product_id"]): int(r["q_qty"] or 0) for r in q_rows}

    costs_map: dict[int, dict[str, Any]] = await latest_costs() if include_cost else {}

    groups: dict[tuple[int | None, str], list[dict[str, Any]]] = {}
    for r in rows:
        pid = int(r["id"])
        sellable_qty = int(r.get("sellable_qty") or 0)
        min_lvl = int(r.get("min_stock_level") or 0)
        is_low = min_lvl > 0 and sellable_qty <= min_lvl
        if low_stock_only and not is_low:
            continue

        cid = int(r["category_id"]) if r.get("category_id") is not None else None
        cname = (r.get("category_name") or "").strip() if cid is not None else UNCATEGORIZED_LABEL
        if not cname:
            cname = UNCATEGORIZED_LABEL
        sale_price = round(float(r.get("sale_price") or 0), 2)
        sale_value = round(sale_price * sellable_qty, 2)
        q_qty = int(quarantine_map.get(pid, 0)) if (include_quarantine and warehouse_ids is None) else 0

        item: dict[str, Any] = {
            "id": pid,
            "sku": r["sku"],
            "barcode": r.get("barcode") or "",
            "name": r["name"],
            "brand": r.get("brand") or "",
            "category_id": cid,
            "category_name": cname,
            "unit": r.get("unit") or "ชิ้น",
            "sale_price": sale_price,
            "min_stock_level": min_lvl,
            "sellable_qty": sellable_qty,
            "quarantine_qty": q_qty,
            "sale_value": sale_value,
            "is_low_stock": is_low,
            "is_active": bool(r.get("is_active", True)),
        }
        if include_cost:
            c_info = costs_map.get(pid)
            cp = _uo22_num((c_info or {}).get("cost_price"))
            item["avg_cost"] = cp
            item["cost_value"] = round(cp * sellable_qty, 2) if cp is not None else None

        groups.setdefault((cid, cname), []).append(item)

    sorted_keys = sorted(
        groups.keys(),
        key=lambda k: (1 if k[0] is None else 0, k[1].lower(), k[0] or 0),
    )

    categories_out: list[dict[str, Any]] = []
    grand_skus = 0
    grand_sellable = 0
    grand_quarantine = 0
    grand_low = 0
    grand_sale_value = 0.0
    grand_cost_value = 0.0

    for cid, cname in sorted_keys:
        items = groups[(cid, cname)]
        sku_cnt = len(items)
        cat_sellable = sum(x["sellable_qty"] for x in items)
        cat_quarantine = sum(x["quarantine_qty"] for x in items)
        cat_low = sum(1 for x in items if x["is_low_stock"])
        cat_sale_val = round(sum(x["sale_value"] for x in items), 2)

        cat_obj: dict[str, Any] = {
            "category_id": cid,
            "category_name": cname,
            "sku_count": sku_cnt,
            "total_sellable_qty": cat_sellable,
            "total_quarantine_qty": cat_quarantine,
            "low_stock_count": cat_low,
            "total_sale_value": cat_sale_val,
            "products": items,
        }
        if include_cost:
            cat_cost_val = round(sum(float(x["cost_value"]) for x in items if x.get("cost_value") is not None), 2)
            cat_obj["total_cost_value"] = cat_cost_val
            grand_cost_value += cat_cost_val

        categories_out.append(cat_obj)
        grand_skus += sku_cnt
        grand_sellable += cat_sellable
        grand_quarantine += cat_quarantine
        grand_low += cat_low
        grand_sale_value += cat_sale_val

    summary: dict[str, Any] = {
        "today": _bkk_today().isoformat(),
        "category_count": len(categories_out),
        "sku_count": grand_skus,
        "total_sellable_qty": grand_sellable,
        "total_quarantine_qty": grand_quarantine,
        "low_stock_count": grand_low,
        "total_sale_value": round(grand_sale_value, 2),
        "can_view_cost": bool(include_cost),
        "warehouse_scoped": warehouse_ids is not None,
    }
    if include_cost:
        summary["total_cost_value"] = round(grand_cost_value, 2)

    return {
        "summary": summary,
        "categories": categories_out,
        "filters": {
            "category": cat_clean,
            "q": q_clean,
            "low_stock_only": bool(low_stock_only),
            "include_inactive": bool(include_inactive),
        },
    }
