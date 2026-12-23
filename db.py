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
