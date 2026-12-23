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
