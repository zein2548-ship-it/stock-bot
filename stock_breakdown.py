"""UO-56: per-branch, per-warehouse stock, restricted to the user's visible scope."""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app import branches, db, permissions


def branch_map() -> dict[str, dict[str, str]]:
    """Map linked warehouses to branches. Unlinked warehouses belong to HQ."""
    all_branches = branches.list_branches(include_inactive=True)
    mapping: dict[str, dict[str, str]] = {}
    ordered = sorted(
        (b for b in all_branches if b["code"] != branches.DEFAULT_BRANCH_CODE),
        key=lambda b: (not b.get("is_active", True), b["code"]),
    )
    for b in ordered:
        for code in b.get("warehouse_codes") or []:
            name = str(b.get("name") or b["code"])
            if not b.get("is_active", True):
                name += " (ปิดใช้งาน)"
            mapping.setdefault(str(code).upper(), {"code": b["code"], "name": name})
    return mapping


def branch_of(code: str, mapping: dict[str, dict[str, str]]) -> dict[str, str]:
    found = mapping.get(str(code or "").strip().upper())
    if found:
        return found
    hq = branches.get_branch(branches.DEFAULT_BRANCH_CODE) or {}
    return {"code": branches.DEFAULT_BRANCH_CODE, "name": str(hq.get("name") or "สำนักงานใหญ่")}


def denied() -> HTTPException:
    return HTTPException(403, detail="บัญชีนี้ไม่มีสิทธิ์ดูข้อมูลสาขาหรือคลังที่เลือก",
                         headers={"Cache-Control": "no-store"})


async def resolve(user: dict[str, Any], branch: str | None = None, warehouse: str | None = None,
                  *, export_all: bool = False) -> dict[str, Any]:
    await permissions.ensure_loaded()
    await branches.ensure_loaded()
    is_admin = user.get("role") == "admin"
    if export_all:
        all_wh = await db.fetch_all("SELECT id, code, name, is_active FROM warehouses ORDER BY code")
    else:
        all_wh = await db.list_warehouses()

    allowed_ids: set[int] | None = None
    if not is_admin:
        eff = permissions.effective_warehouses(user)
        if eff is not None:
            codes = {str(c).upper() for c, acts in eff.items() if acts.get("view")}
            allowed_ids = {int(w["id"]) for w in all_wh if str(w["code"]).upper() in codes}
        elif user.get("role") == "sales":
            assigned = await db.list_user_assigned_warehouses(int(user["id"]))
            allowed_ids = {int(w["id"]) for w in assigned}

    visible_branches = branches.visible_branch_codes(user)
    mapping = branch_map()
    visible: list[dict[str, Any]] = []
    for w in all_wh:
        wid = int(w["id"])
        br = branch_of(str(w["code"]), mapping)
        if allowed_ids is not None and wid not in allowed_ids:
            continue
        if visible_branches is not None and br["code"] not in visible_branches:
            continue
        visible.append({
            "id": wid, "code": str(w["code"]), "name": str(w.get("name") or w["code"]),
            "branch_code": br["code"], "branch_name": br["name"],
        })
    visible.sort(key=lambda w: (0 if w["branch_code"] == branches.DEFAULT_BRANCH_CODE else 1,
                                w["branch_code"], w["code"]))

    branch_opts: list[dict[str, str]] = []
    seen: set[str] = set()
    for w in visible:
        if w["branch_code"] not in seen:
            seen.add(w["branch_code"])
            branch_opts.append({"code": w["branch_code"], "name": w["branch_name"]})

    bc = str(branch or "").strip().upper()
    wc = str(warehouse or "").strip().upper()
    if bc and bc not in seen:
        # Permit an empty selection for a branch the user can view; otherwise deny without details.
        if not branches.get_branch(bc) or (visible_branches is not None and bc not in visible_branches):
            raise denied()
    if wc and not any(w["code"].upper() == wc for w in visible):
        raise denied()

    selected = [w for w in visible
                if (not bc or w["branch_code"] == bc) and (not wc or w["code"].upper() == wc)]
    filtered = bool(bc or wc)
    restricted = (not is_admin) and (len(visible) != len(all_wh))
    return {
        "branches": branch_opts,
        "availableWarehouses": visible,
        "warehouses": selected,
        "ids": [w["id"] for w in selected],
        "branch": bc,
        "warehouse": wc,
        "filtered": filtered,
        "restricted": restricted or filtered,
        "is_admin": is_admin,
    }


def public(scope: dict[str, Any]) -> dict[str, Any]:
    return {k: scope[k] for k in ("branches", "availableWarehouses", "warehouses", "branch", "warehouse", "filtered")}


async def attach(items: list[dict[str, Any]], scope: dict[str, Any]) -> list[dict[str, Any]]:
    pids = [int(p["id"]) for p in items]
    by_key: dict[tuple[int, int], dict[str, Any]] = {}
    if pids and scope["ids"]:
        rows = await db.fetch_all(
            """
            SELECT product_id, warehouse_id, on_hand_qty, reserved_qty, available_qty, incoming_qty
            FROM inventory
            WHERE product_id = ANY(%s::int[]) AND warehouse_id = ANY(%s::int[])
            """,
            (pids, list(scope["ids"])),
        )
        by_key = {(int(r["product_id"]), int(r["warehouse_id"])): r for r in rows}
    for p in items:
        stock = []
        totals = {"on_hand_qty": 0, "reserved_qty": 0, "available_qty": 0, "incoming_qty": 0}
        for w in scope["warehouses"]:
            r = by_key.get((int(p["id"]), int(w["id"]))) or {}
            entry = {"warehouse_id": int(w["id"])}
            for k in totals:
                entry[k] = int(r.get(k) or 0)
                totals[k] += entry[k]
            stock.append(entry)
        p["warehouse_stock"] = stock
        p["total_on_hand"] = totals["on_hand_qty"]
        p["total_reserved"] = totals["reserved_qty"]
        p["total_available"] = totals["available_qty"]
        p["total_incoming"] = totals["incoming_qty"]
    return items


async def counts(scope: dict[str, Any]) -> dict[str, int]:
    row = await db.fetch_one(
        """
        SELECT count(*) AS total,
               count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM product_images pi WHERE pi.product_id = p.id))
                   AS missing_image,
               count(*) FILTER (WHERE NOT p.is_active) AS inactive
        FROM products p
        WHERE EXISTS (SELECT 1 FROM inventory i WHERE i.product_id = p.id AND i.warehouse_id = ANY(%s::int[]))
        """,
        (list(scope["ids"]),),
    )
    return {k: int(v or 0) for k, v in (row or {}).items()}
