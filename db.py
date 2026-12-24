"""Database access layer (psycopg v3 async pool) for PostgreSQL / Supabase."""
from __future__ import annotations

import logging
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
    return await fetch_one(
        _PRODUCT_SELECT + " WHERE p.is_active AND (upper(p.sku) = upper(%s) OR p.barcode = %s) LIMIT 1",
        (q, q),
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


async def get_stock_by_warehouse(product_id: int) -> list[dict[str, Any]]:
    """Stock of one product in every active warehouse (warehouses without a row show 0)."""
    return await fetch_all(
        """
        SELECT w.id AS warehouse_id, w.code, w.name,
               COALESCE(i.on_hand_qty, 0)   AS on_hand_qty,
               COALESCE(i.reserved_qty, 0)  AS reserved_qty,
               COALESCE(i.incoming_qty, 0)  AS incoming_qty,
               COALESCE(i.available_qty, 0) AS available_qty
        FROM warehouses w
        LEFT JOIN inventory i ON i.warehouse_id = w.id AND i.product_id = %s
        WHERE w.is_active
        ORDER BY w.code
        """,
        (product_id,),
    )


async def get_warehouse_by_code(code: str) -> dict[str, Any] | None:
    return await fetch_one(
        "SELECT id, code, name FROM warehouses WHERE upper(code) = upper(%s) AND is_active", (code.strip(),)
    )


async def list_warehouses() -> list[dict[str, Any]]:
    return await fetch_all("SELECT id, code, name FROM warehouses WHERE is_active ORDER BY code")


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
    """Call the atomic PL/pgSQL function deduct_stock(...)."""
    row = await fetch_one(
        "SELECT * FROM deduct_stock(%s, %s, %s, %s, %s, %s, %s)",
        (user_id, sku, warehouse_code, qty, ref_no, note, idempotency_key),
    )
    return row or {"success": False, "message": "ไม่สามารถตัดสต็อกได้", "on_hand_after": None,
                   "available_after": None, "already_done": False}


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
    """Warehouse rows apply only to the 'warehouse' role; other roles get all rows cleared."""
    await conn.execute("DELETE FROM user_warehouses WHERE user_id = %s", (user_id,))
    if role != "warehouse":
        return
    for wid in await _warehouse_ids_for_codes(conn, codes):
        await conn.execute(
            """
            INSERT INTO user_warehouses (user_id, warehouse_id, can_deduct, can_receive)
            VALUES (%s, %s, TRUE, TRUE)
            ON CONFLICT (user_id, warehouse_id) DO UPDATE SET can_deduct = TRUE, can_receive = TRUE
            """,
            (user_id, wid),
        )


def _duplicate_error(exc: Exception) -> AdminUserError:
    name = str(getattr(getattr(exc, "diag", None), "constraint_name", "") or "")
    if "email" in name:
        return AdminUserError("duplicate_email", "อีเมลนี้มีผู้ใช้อื่นใช้แล้ว")
    return AdminUserError("duplicate_username", "ชื่อผู้ใช้นี้มีอยู่แล้ว")


async def create_user(
    username: str,
    email: str | None,
    password_hash: str,
    full_name: str,
    role: str,
    warehouse_codes: list[str] | None = None,
) -> dict[str, Any]:
    """Insert a user (+ warehouse permissions for role 'warehouse') in one transaction."""
    from psycopg.errors import UniqueViolation

    username = username.strip()
    email = (email or "").strip() or None
    codes = _clean_codes(warehouse_codes) if role == "warehouse" else []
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
                if role == "warehouse":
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
    except UniqueViolation as exc:
        raise _duplicate_error(exc) from exc
    return (await get_admin_user(user_id)) or {"id": user_id}


async def update_user(
    user_id: int,
    full_name: str,
    email: str | None,
    role: str,
    warehouse_codes: list[str] | None = None,
) -> dict[str, Any]:
    """Update profile fields/role and replace warehouse assignments in one transaction."""
    from psycopg.errors import UniqueViolation

    email = (email or "").strip() or None
    codes = _clean_codes(warehouse_codes) if role == "warehouse" else []
    try:
        async with _get_pool().connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,))
                if not await cur.fetchone():
                    raise AdminUserError("not_found", "ไม่พบผู้ใช้นี้")
                if email:
                    cur = await conn.execute(
                        "SELECT id FROM users WHERE lower(email) = lower(%s) AND id <> %s", (email, user_id)
                    )
                    if await cur.fetchone():
                        raise AdminUserError("duplicate_email", "อีเมลนี้มีผู้ใช้อื่นใช้แล้ว")
                if role == "warehouse":
                    await _warehouse_ids_for_codes(conn, codes)
                await conn.execute(
                    "UPDATE users SET full_name = %s, email = %s, role = %s, updated_at = NOW() WHERE id = %s",
                    (full_name.strip(), email, role, user_id),
                )
                await _replace_user_warehouses(conn, user_id, role, codes)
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
    if movement_type == "ADJUST":
        if role != "admin":
            return _stock_fail("การปรับยอดทำได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น"), None
    elif role not in ("admin", "warehouse"):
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

    if movement_type == "IN" and role != "admin":
        cur = await conn.execute(
            "SELECT can_receive FROM user_warehouses WHERE user_id = %s AND warehouse_id = %s",
            (user_id, wh["id"]),
        )
        perm = await cur.fetchone()
        if not perm or not perm["can_receive"]:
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


async def create_category(name: str) -> dict[str, Any]:
    """Create a category, or return the existing one with the same name (case-insensitive)."""
    name = " ".join((name or "").split())
    async with _get_pool().connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('categories:' || lower(%s)))", (name,))
            cur = await conn.execute(
                "SELECT id, name, parent_id FROM categories WHERE lower(name) = lower(%s) ORDER BY id LIMIT 1", (name,)
            )
            row = await cur.fetchone()
            if row:
                return {**row, "created": False}
            cur = await conn.execute(
                "INSERT INTO categories (name) VALUES (%s) RETURNING id, name, parent_id", (name,)
            )
            row = await cur.fetchone()
            return {**row, "created": True}


_PRODUCT_ADMIN_SELECT = """
SELECT p.id, p.sku, p.barcode, p.name, p.brand, p.search_keywords, p.category_id, c.name AS category_name,
       p.unit, p.sale_price, p.min_stock_level, p.is_active, p.created_at, p.updated_at,
       (SELECT count(*) FROM product_images pi WHERE pi.product_id = p.id) AS image_count,
       (SELECT COALESCE(pi.thumbnail_url, pi.image_url) FROM product_images pi WHERE pi.product_id = p.id
        ORDER BY pi.is_primary DESC, pi.sort_order ASC, pi.id ASC LIMIT 1) AS primary_image_url,
       COALESCE((SELECT SUM(i.on_hand_qty) FROM inventory i WHERE i.product_id = p.id), 0) AS total_on_hand
FROM products p
LEFT JOIN categories c ON c.id = p.category_id
"""


async def list_products_admin(
    search: str | None = None,
    category_id: int | None = None,
    missing_image: bool = False,
    include_inactive: bool = True,
    limit: int = 200,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"limit": _clamp_limit(limit, default=200, maximum=2000)}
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
        _PRODUCT_ADMIN_SELECT + f" WHERE {' AND '.join(conds)} ORDER BY p.updated_at DESC, p.sku ASC LIMIT %(limit)s",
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


async def get_product_admin(product_id: int) -> dict[str, Any] | None:
    product = await fetch_one(_PRODUCT_ADMIN_SELECT + " WHERE p.id = %s", (product_id,))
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
