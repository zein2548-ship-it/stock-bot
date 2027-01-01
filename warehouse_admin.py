"""Admin warehouse creation and safe deletion without schema migrations."""
from __future__ import annotations

import copy
import json
from typing import Any

from app import branches, db, permissions

lock = branches.write_lock

# Configuration and informational logs are not business history.
_IGNORED = {
    "branch_cfg", "branch_group_perm", "branch_user_perm", "branch_active_line",
    "kpi_settings", "logistics_settings", "ai_cfg", "ai_user_pref", "ai_qa_log",
    "backup_export_event", "stock", "guide_view",
}


class WarehouseError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _same(a: Any, code: str) -> bool:
    return isinstance(a, str) and a.strip().upper() == code


def references_warehouse(data: Any, code: str, warehouse_id: int, key: str = "", event: str = "") -> bool:
    k = key.lower()
    if isinstance(data, dict):
        for child_key, value in data.items():
            ck = str(child_key)
            if k in ("warehouses", "by_warehouse", "warehouse_stock", "warehouse_counts") and _same(ck, code):
                return True
            if references_warehouse(value, code, warehouse_id, ck, event):
                return True
        return False
    if isinstance(data, list):
        return any(references_warehouse(v, code, warehouse_id, key, event) for v in data)

    transfer_key = event == "stock_transfer" or "xfer" in event or "transfer" in event
    relevant = (
        "warehouse" in k or k in ("wh", "whs", "wh_id", "wh_ids", "wh_code", "from_wh", "to_wh", "po_wh")
        or k.endswith("_wh") or k.endswith("_wh_id") or k.endswith("_wh_code")
        or k in ("from_code", "to_code", "source_code", "destination_code")
        or (transfer_key and k in ("from", "to", "src", "dst", "source", "destination"))
    )
    if not relevant:
        return False
    if k.endswith("_id") or k.endswith("_ids"):
        try:
            return data is not None and not isinstance(data, bool) and int(data) == int(warehouse_id)
        except (TypeError, ValueError):
            return _same(data, code)
    return _same(data, code)


async def _insert_log(conn: Any, actor: int, payload: dict[str, Any], event: str) -> None:
    await conn.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (int(actor), json.dumps(payload, ensure_ascii=False, default=str), event),
    )


def _remove_permission(mapping: Any, code: str) -> tuple[Any, bool]:
    if isinstance(mapping, dict):
        out = {k: v for k, v in mapping.items() if not _same(k, code)}
        return out, len(out) != len(mapping)
    if isinstance(mapping, list):
        out_list = [v for v in mapping if not _same(v, code)]
        return out_list, len(out_list) != len(mapping)
    return mapping, False


async def _current_branches(conn: Any) -> list[dict[str, Any]]:
    cur = await conn.execute(
        "SELECT raw_query FROM chatbot_logs WHERE response_type=%s ORDER BY id DESC LIMIT 1",
        (branches.BRANCHES_EVENT,),
    )
    row = await cur.fetchone()
    if row and row.get("raw_query"):
        data = json.loads(row["raw_query"])
        return copy.deepcopy(data.get("branches") or [])
    return copy.deepcopy(branches.list_branches(include_inactive=True))


async def _unlink(conn: Any, code: str, actor: int, target_branch: str | None = None) -> None:
    brs = await _current_branches(conn)
    changed = False
    for b in brs:
        old = list(b.get("warehouse_codes") or [])
        new = [w for w in old if not _same(w, code)]
        if target_branch and b.get("code") == target_branch:
            new.append(code)
        if new != old:
            b["warehouse_codes"] = new
            changed = True
    if target_branch and not any(b.get("code") == target_branch for b in brs):
        raise WarehouseError(400, "ไม่พบสาขาที่เลือก")
    if changed:
        await _insert_log(conn, actor, {"branches": brs, "updated_at": branches._now_iso()}, branches.BRANCHES_EVENT)

    cur = await conn.execute(
        "SELECT raw_query FROM chatbot_logs WHERE response_type=%s ORDER BY id DESC LIMIT 1",
        (permissions.GROUPS_EVENT,),
    )
    row = await cur.fetchone()
    if row:
        data = json.loads(row["raw_query"])
        gchanged = False
        for g in (data.get("groups") or {}).values():
            if isinstance(g, dict) and "warehouses" in g:
                new_wh, did = _remove_permission(g["warehouses"], code)
                if did:
                    g["warehouses"] = new_wh
                    gchanged = True
        if gchanged:
            await _insert_log(conn, actor, dict(data, by=int(actor)), permissions.GROUPS_EVENT)

    cur = await conn.execute(
        """
        SELECT DISTINCT ON (raw_query::jsonb ->> 'target_user_id') raw_query
        FROM chatbot_logs
        WHERE response_type=%s
        ORDER BY raw_query::jsonb ->> 'target_user_id', id DESC
        """,
        (permissions.USER_WH_EVENT,),
    )
    for row in await cur.fetchall():
        data = json.loads(row["raw_query"])
        new_wh, did = _remove_permission(data.get("warehouses"), code)
        if did:
            data["warehouses"] = new_wh
            await _insert_log(conn, actor, data, permissions.USER_WH_EVENT)


async def _reload() -> None:
    permissions.invalidate()
    await permissions.ensure_loaded(force=True)
    await branches.ensure_loaded(force=True)


async def create(code: str, name: str, location: str | None, branch: str | None, actor: int) -> dict[str, Any]:
    from psycopg.errors import UniqueViolation

    async with lock:
        await branches.ensure_loaded(force=True)
        try:
            async with db._get_pool().connection() as conn:
                async with conn.transaction():
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('warehouse_admin'))")
                    await conn.execute("LOCK TABLE warehouses IN SHARE ROW EXCLUSIVE MODE")
                    cur = await conn.execute("SELECT id FROM warehouses WHERE upper(code)=%s", (code,))
                    if await cur.fetchone():
                        raise WarehouseError(409, f"รหัสคลัง {code} มีอยู่แล้ว กรุณาใช้รหัสอื่น")
                    if branch:
                        cur_branches = await _current_branches(conn)
                        found = next((b for b in cur_branches if b.get("code") == branch), None)
                        if not found or not found.get("is_active", True):
                            raise WarehouseError(400, "ไม่พบสาขาที่เลือก หรือสาขานี้ปิดใช้งานอยู่")
                    cur = await conn.execute(
                        """INSERT INTO warehouses (code, name, location, is_active)
                           VALUES (%s, %s, %s, TRUE) RETURNING id, code, name, location, is_active""",
                        (code, name, location),
                    )
                    wh = dict(await cur.fetchone())
                    # A reused code must not inherit stale permissions or links.
                    await _unlink(conn, code, actor, branch if branch and branch != branches.DEFAULT_BRANCH_CODE else None)
                    await _insert_log(conn, actor, {
                        "warehouse_id": int(wh["id"]), "code": code, "action": "create",
                        "changes": {"name": [None, name], "location": [None, location],
                                    "branch": [None, branch or branches.DEFAULT_BRANCH_CODE]},
                        "source": "web",
                    }, db.AUDIT_WAREHOUSE_EVENT)
        except UniqueViolation:
            raise WarehouseError(409, f"รหัสคลัง {code} มีอยู่แล้ว กรุณาใช้รหัสอื่น") from None
        await _reload()
        return wh


def _refusal(code: str, reasons: list[str]) -> WarehouseError:
    return WarehouseError(
        409,
        f"ลบคลัง {code} ไม่ได้ เนื่องจาก" + " และ".join(reasons) + " กรุณาใช้ ปิดการใช้งาน แทน",
    )


async def delete(warehouse_id: int, actor: int) -> dict[str, Any]:
    from psycopg import sql
    from psycopg.errors import ForeignKeyViolation

    async with lock:
        await branches.ensure_loaded(force=True)
        try:
            async with db._get_pool().connection() as conn:
                async with conn.transaction():
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('warehouse_admin'))")
                    cur = await conn.execute(
                        "SELECT id, code, name, location, is_active FROM warehouses WHERE id=%s FOR UPDATE",
                        (warehouse_id,),
                    )
                    wh = await cur.fetchone()
                    if not wh:
                        raise WarehouseError(404, "ไม่พบคลังนี้")
                    code = str(wh["code"]).upper()
                    if code == db.QUARANTINE_WAREHOUSE_CODE:
                        raise WarehouseError(409, "ไม่สามารถลบคลังรับคืนสินค้า (WH-RTN) ได้ เนื่องจากเป็นคลังของระบบ")

                    cur = await conn.execute(
                        """SELECT COALESCE(SUM(on_hand_qty),0) AS on_hand,
                                  COALESCE(SUM(reserved_qty),0) AS reserved,
                                  COALESCE(SUM(incoming_qty),0) AS incoming,
                                  count(*) FILTER (WHERE on_hand_qty<>0 OR reserved_qty<>0
                                                   OR incoming_qty<>0 OR available_qty<>0) AS nonempty
                           FROM inventory WHERE warehouse_id=%s""",
                        (warehouse_id,),
                    )
                    stock = await cur.fetchone()
                    reasons: list[str] = []
                    if stock["nonempty"]:
                        reasons.append(
                            f"ยังมีสต็อกคงเหลือ {int(stock['on_hand'])} หน่วย "
                            f"(จอง {int(stock['reserved'])}, กำลังเข้า {int(stock['incoming'])})")
                    for table, label in (("stock_movements", "มีประวัติการเคลื่อนไหวสต็อกหรือโอนย้าย"),
                                         ("reservations", "มีประวัติการจอง")):
                        cur = await conn.execute(
                            sql.SQL("SELECT 1 FROM {} WHERE warehouse_id=%s LIMIT 1").format(sql.Identifier(table)),
                            (warehouse_id,),
                        )
                        if await cur.fetchone():
                            reasons.append(label)

                    cur = await conn.execute(
                        """
                        SELECT n.nspname AS schema_name, t.relname AS table_name, a.attname AS column_name
                        FROM pg_constraint c
                        JOIN pg_class t ON t.oid=c.conrelid
                        JOIN pg_namespace n ON n.oid=t.relnamespace
                        JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=ANY(c.conkey)
                        WHERE c.contype='f' AND c.confrelid='warehouses'::regclass
                        """
                    )
                    for fk in await cur.fetchall():
                        if fk["table_name"] in ("inventory", "user_warehouses", "stock_movements", "reservations"):
                            continue
                        cur = await conn.execute(
                            sql.SQL("SELECT 1 FROM {}.{} WHERE {}=%s LIMIT 1").format(
                                sql.Identifier(fk["schema_name"]), sql.Identifier(fk["table_name"]),
                                sql.Identifier(fk["column_name"])),
                            (warehouse_id,),
                        )
                        if await cur.fetchone():
                            reasons.append("มีประวัติข้อมูลที่อ้างอิงคลังนี้")
                            break

                    cur = await conn.execute(
                        """
                        SELECT id, response_type, raw_query,
                               created_at >= NOW() - interval '30 minutes' AS recent
                        FROM chatbot_logs
                        WHERE strpos(upper(COALESCE(raw_query, '')), %s) > 0
                           OR strpos(lower(COALESCE(raw_query, '')), 'warehouse') > 0
                        """,
                        (code,),
                    )
                    history = False
                    for row in await cur.fetchall():
                        event = str(row["response_type"] or "")
                        if event in _IGNORED:
                            continue
                        if event.startswith("pending_") and not row["recent"]:
                            continue
                        try:
                            data = json.loads(row["raw_query"] or "")
                        except (TypeError, ValueError):
                            continue
                        if event.startswith("pending_") or any(
                            token in event.lower()
                            for token in ("shipment", "transfer", "xfer", "reserv", "rsv", "rma", "stock",
                                          "po_event", "quote", "trip", "bulk_import", "logi", "ocr", "accounting", "ar_invoice", "ar_payment", "sales")
                        ):
                            if references_warehouse(data, code, warehouse_id, event=event):
                                history = True
                                break
                    if history:
                        reasons.append("มีประวัติหรือรายการที่อ้างอิงคลังนี้ เช่น การโอนย้าย การจัดส่ง หรือการจอง")
                    if reasons:
                        raise _refusal(code, reasons)

                    await conn.execute("DELETE FROM warehouses WHERE id=%s", (warehouse_id,))
                    await _unlink(conn, code, actor)
                    await _insert_log(conn, actor, {
                        "warehouse_id": int(warehouse_id), "code": wh["code"], "action": "delete",
                        "changes": {"name": [wh["name"], None]}, "source": "web",
                    }, db.AUDIT_WAREHOUSE_EVENT)
        except ForeignKeyViolation:
            raise _refusal(str(warehouse_id), ["มีประวัติข้อมูลที่อ้างอิงคลังนี้"]) from None
        await _reload()
        return dict(wh)
