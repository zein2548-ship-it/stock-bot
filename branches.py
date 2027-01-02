"""UO-49: Company branches (สาขาของบริษัท) and per-branch access control (view / edit / delete).

Storage: zero SQL migrations — all branch definitions, group branch defaults, per-user branch
overrides, and LINE active branch selections are stored in chatbot_logs using dedicated
response_type tags, mirroring app/permissions.py.

Default behavior:
- A default branch "สำนักงานใหญ่" (code "HQ", tax_branch_no "00000") always exists and cannot be deleted.
- Legacy records with no branch_code (or empty/None) lazily belong to "HQ".
- Admin users always have full view/edit/delete access to all branches.
- Non-admin users:
  1. If a per-user override (mode == "custom") exists, use it.
  2. Otherwise, if the user's effective group has branch rules configured, inherit them.
  3. Otherwise (no branch access configured yet for user or group), default to "HQ" ONLY
     (view/edit/delete on HQ, NO access to any additional branch until explicitly granted).
     This keeps existing single-branch deployments working seamlessly on deploy while ensuring
     any newly created branch is strictly isolated until assigned.
"""
from __future__ import annotations

import asyncio
import copy
import functools
import json
import re
from datetime import datetime, timezone
from typing import Any

from app import db, permissions

BRANCHES_EVENT = "branch_cfg"             # latest row wins: {"branches": [...]}
GROUP_BRANCH_EVENT = "branch_group_perm"  # latest row wins: {"groups": {gkey: {code: {view,edit,delete}}}}
USER_BRANCH_EVENT = "branch_user_perm"    # append log: {"target_user_id": N, "mode": "inherit"|"custom", "branches": {...}}
ACTIVE_BRANCH_EVENT = "branch_active_line"  # append log: {"user_id": N, "branch_code": "HQ"}

DEFAULT_BRANCH_CODE = "HQ"
BRANCH_ACTIONS = ("view", "edit", "delete")
BRANCH_ACTION_LABELS = {
    "view": "ดู",
    "edit": "แก้ไข / เพิ่ม",
    "delete": "ลบ",
}

_DEFAULT_BRANCH: dict[str, Any] = {
    "code": DEFAULT_BRANCH_CODE,
    "name": "สำนักงานใหญ่",
    "tax_branch_no": "00000",
    "address": "",
    "phone": "",
    "warehouse_codes": [],
    "default_company_id": "",
    "is_active": True,
    "is_default": True,
}

_loaded = False
_branches: dict[str, dict[str, Any]] = {DEFAULT_BRANCH_CODE: dict(_DEFAULT_BRANCH)}
_group_perms: dict[str, dict[str, dict[str, bool]]] = {}
_user_perms: dict[int, dict[str, Any]] = {}  # uid -> {"mode": "inherit"|"custom", "branches": {...}}
_active_line_branch: dict[int, str] = {}
write_lock = asyncio.Lock()     # uid -> branch_code


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_code(raw: Any) -> str:
    s = re.sub(r"[^A-Za-z0-9_-]", "", str(raw or "").strip().upper())[:24]
    return s


def normalize_branch_code(raw: Any) -> str:
    c = _clean_code(raw)
    return c or DEFAULT_BRANCH_CODE


def _clean_tax_no(raw: Any) -> str:
    s = re.sub(r"\s+", "", str(raw or "").strip())[:20]
    return s


def _clean_wh_codes(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        c = str(item or "").strip().upper()[:32]
        if c and c not in out:
            out.append(c)
    return out


def _clean_actions(raw: Any) -> dict[str, bool]:
    if not isinstance(raw, dict):
        return {"view": False, "edit": False, "delete": False}
    d = bool(raw.get("delete"))
    e = bool(raw.get("edit")) or d
    v = bool(raw.get("view")) or e
    return {"view": v, "edit": e, "delete": d}


def _clean_branch_map(raw: Any) -> dict[str, dict[str, bool]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, bool]] = {}
    for k, v in raw.items():
        code = _clean_code(k)
        if not code:
            continue
        acts = _clean_actions(v)
        if acts["view"] or acts["edit"] or acts["delete"]:
            out[code] = acts
    return out


def reset_cache() -> None:
    global _loaded, _branches, _group_perms, _user_perms, _active_line_branch
    _loaded = False
    _branches = {DEFAULT_BRANCH_CODE: dict(_DEFAULT_BRANCH)}
    _group_perms = {}
    _user_perms = {}
    _active_line_branch = {}


async def ensure_loaded(force: bool = False) -> None:
    global _loaded, _branches, _group_perms, _user_perms, _active_line_branch
    if _loaded and not force:
        return
    await permissions.ensure_loaded(force=force)

    brs: dict[str, dict[str, Any]] = {DEFAULT_BRANCH_CODE: dict(_DEFAULT_BRANCH)}
    row = await db.fetch_one(
        "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 1",
        (BRANCHES_EVENT,),
    )
    if row and row.get("raw_query"):
        try:
            data = json.loads(row["raw_query"])
            for item in data.get("branches") or []:
                code = _clean_code(item.get("code"))
                if not code:
                    continue
                is_def = code == DEFAULT_BRANCH_CODE
                brs[code] = {
                    "code": code,
                    "name": str(item.get("name") or ("สำนักงานใหญ่" if is_def else code)).strip()[:120],
                    "tax_branch_no": _clean_tax_no(item.get("tax_branch_no") or ("00000" if is_def else "")),
                    "address": str(item.get("address") or "").strip()[:400],
                    "phone": str(item.get("phone") or "").strip()[:60],
                    "warehouse_codes": _clean_wh_codes(item.get("warehouse_codes")),
                    "default_company_id": _clean_code(item.get("default_company_id")),
                    "is_active": True if is_def else bool(item.get("is_active", True)),
                    "is_default": is_def,
                }
        except Exception:
            pass
    if DEFAULT_BRANCH_CODE not in brs:
        brs[DEFAULT_BRANCH_CODE] = dict(_DEFAULT_BRANCH)
    # Legacy snapshots may contain the same warehouse in several branches.
    # Keep the assignment previously used by stock views: active non-HQ, then other non-HQ, then HQ.
    _seen_wh: set[str] = set()
    for _b in sorted(brs.values(), key=lambda b: (
        1 if b["code"] == DEFAULT_BRANCH_CODE else 0,
        0 if b.get("is_active", True) else 1,
        b["code"],
    )):
        _unique: list[str] = []
        for _w in _b.get("warehouse_codes") or []:
            _wc = str(_w).upper()
            if _wc not in _seen_wh:
                _seen_wh.add(_wc)
                _unique.append(_wc)
        if _unique != list(_b.get("warehouse_codes") or []):
            _b["warehouse_codes"] = _unique

    gperms: dict[str, dict[str, dict[str, bool]]] = {}
    grow = await db.fetch_one(
        "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 1",
        (GROUP_BRANCH_EVENT,),
    )
    if grow and grow.get("raw_query"):
        try:
            gdata = json.loads(grow["raw_query"])
            for gk, bmap in (gdata.get("groups") or {}).items():
                if isinstance(gk, str) and gk.strip():
                    gperms[gk.strip()] = _clean_branch_map(bmap)
        except Exception:
            pass

    uperms: dict[int, dict[str, Any]] = {}
    for urow in await db.fetch_all(
        "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC",
        (USER_BRANCH_EVENT,),
    ):
        try:
            udata = json.loads(urow["raw_query"])
            tid = int(udata.get("target_user_id"))
            mode = "custom" if udata.get("mode") == "custom" else "inherit"
            uperms[tid] = {"mode": mode, "branches": _clean_branch_map(udata.get("branches"))}
        except Exception:
            continue

    active: dict[int, str] = {}
    for arow in await db.fetch_all(
        "SELECT id, raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC",
        (ACTIVE_BRANCH_EVENT,),
    ):
        try:
            adata = json.loads(arow["raw_query"])
            uid = int(adata.get("user_id"))
            bc = _clean_code(adata.get("branch_code"))
            if bc:
                active[uid] = bc
        except Exception:
            continue

    _branches = brs
    _group_perms = gperms
    _user_perms = uperms
    _active_line_branch = active
    _loaded = True


def list_branches(include_inactive: bool = False) -> list[dict[str, Any]]:
    items = [dict(b) for b in _branches.values() if include_inactive or b.get("is_active", True)]
    items.sort(key=lambda b: (0 if b["code"] == DEFAULT_BRANCH_CODE else 1, b["code"]))
    return items


def get_branch(code: Any) -> dict[str, Any] | None:
    c = normalize_branch_code(code)
    b = _branches.get(c)
    if b:
        return dict(b)
    return dict(_branches.get(DEFAULT_BRANCH_CODE, _DEFAULT_BRANCH)) if c == DEFAULT_BRANCH_CODE else None


def find_branch_by_query(query: str) -> dict[str, Any] | None:
    q = (query or "").strip()
    if not q:
        return None
    qu = q.upper()
    if qu in _branches and _branches[qu].get("is_active", True):
        return dict(_branches[qu])
    ql = q.lower()
    for b in list_branches():
        if b["name"].lower() == ql or b.get("tax_branch_no", "").lower() == ql:
            return b
    for b in list_branches():
        if ql in b["name"].lower() or ql in b["code"].lower():
            return b
    return None


def branch_label(code: Any) -> str:
    b = get_branch(code)
    if not b:
        return str(code or DEFAULT_BRANCH_CODE)
    tax = f" ({b['tax_branch_no']})" if b.get("tax_branch_no") else ""
    return f"{b['name']}{tax}"


def branch_print_info(code: Any, profile: dict[str, Any] | None = None) -> dict[str, str]:
    """Return branch header fields for quotation/invoice printouts, falling back to company profile."""
    b = get_branch(code) or dict(_DEFAULT_BRANCH)
    prof = profile or {}
    return {
        "code": b["code"],
        "name": b["name"],
        "tax_branch_no": b.get("tax_branch_no") or "",
        "address": b.get("address") or str(prof.get("address") or ""),
        "phone": b.get("phone") or str(prof.get("phone") or ""),
        "display_title": (
            f"{b['name']} (สาขาที่ {b['tax_branch_no']})"
            if b.get("tax_branch_no")
            else b["name"]
        ),
    }


async def _persist_branches(actor_id: int) -> None:
    payload = json.dumps({"branches": list_branches(include_inactive=True), "updated_at": _now_iso()}, ensure_ascii=False)
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (int(actor_id), payload, BRANCHES_EVENT),
    )


def _serialized_write(fn: Any) -> Any:
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        async with write_lock:
            return await fn(*args, **kwargs)
    return wrapper


async def _validated_branch_warehouses(fields: dict[str, Any], previous: set[str] | None = None) -> list[str]:
    previous = previous or set()
    raw = fields.get("warehouse_codes")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("รายการคลังสินค้าไม่ถูกต้อง")
    codes = _clean_wh_codes(raw)
    for item in raw:
        value = str(item or "").strip().upper()
        if value and value not in codes:
            raise ValueError("รหัสคลังสินค้าไม่ถูกต้อง")
    if codes and getattr(db, "_pool", None) is not None:
        rows = await db.fetch_all("SELECT upper(code) AS code FROM warehouses")
        existing = {r["code"] for r in rows}
        missing = [c for c in codes if c not in existing and c not in previous]
        if missing:
            raise ValueError("ไม่พบคลังสินค้า: " + ", ".join(missing))
        # Drop legacy references to warehouses that no longer exist.
        codes = [c for c in codes if c in existing]
    return codes


async def _save_exclusive_branch(br: dict[str, Any], actor_id: int, assign: bool) -> None:
    """Persist one snapshot in which every warehouse belongs to at most one branch."""
    previous = copy.deepcopy(_branches)
    code = br["code"]
    _branches[code] = dict(br)
    # The branch being explicitly saved owns its selected warehouses.
    preferred = code if assign else None
    ordered = list(_branches.values())
    ordered.sort(key=lambda b: (
        0 if b["code"] == preferred else 1,
        0 if b.get("is_active", True) else 1,
        1 if b["code"] == DEFAULT_BRANCH_CODE else 0,
        b["code"],
    ))
    seen: set[str] = set()
    for b in ordered:
        unique: list[str] = []
        for raw in b.get("warehouse_codes") or []:
            w = str(raw).strip().upper()
            if w and w not in seen:
                seen.add(w)
                unique.append(w)
        if unique != list(b.get("warehouse_codes") or []):
            _branches[b["code"]] = dict(b, warehouse_codes=unique)
    try:
        await _persist_branches(actor_id)
    except Exception:
        _branches.clear()
        _branches.update(previous)
        raise


@_serialized_write
async def create_branch(fields: dict[str, Any], actor_id: int) -> dict[str, Any]:
    await ensure_loaded(force=True)
    code = _clean_code(fields.get("code"))
    name = " ".join(str(fields.get("name") or "").split())[:120]
    if not code:
        raise ValueError("กรุณาระบุรหัสสาขา (ภาษาอังกฤษ/ตัวเลข เช่น BR01)")
    if not name:
        raise ValueError("กรุณาระบุชื่อสาขา")
    if code in _branches:
        raise ValueError(f"มีรหัสสาขา {code} อยู่แล้ว")
    tax_no = _clean_tax_no(fields.get("tax_branch_no"))
    address = str(fields.get("address") or "").strip()[:400]
    phone = str(fields.get("phone") or "").strip()[:60]
    wh_codes = await _validated_branch_warehouses(fields)
    br = {
        "code": code,
        "name": name,
        "tax_branch_no": tax_no,
        "address": address,
        "phone": phone,
        "warehouse_codes": wh_codes,
        "default_company_id": _clean_code(fields.get("default_company_id")),
        "is_active": True,
        "is_default": False,
    }
    await _save_exclusive_branch(br, actor_id, assign=True)
    return dict(_branches[code])


@_serialized_write
async def update_branch(code: str, fields: dict[str, Any], actor_id: int) -> dict[str, Any]:
    await ensure_loaded(force=True)
    c = _clean_code(code)
    if c not in _branches:
        raise LookupError("ไม่พบสาขาที่ต้องการแก้ไข")
    br = dict(_branches[c])
    if "name" in fields:
        name = " ".join(str(fields.get("name") or "").split())[:120]
        if not name:
            raise ValueError("กรุณาระบุชื่อสาขา")
        br["name"] = name
    if "tax_branch_no" in fields:
        br["tax_branch_no"] = _clean_tax_no(fields.get("tax_branch_no"))
    if "address" in fields:
        br["address"] = str(fields.get("address") or "").strip()[:400]
    if "phone" in fields:
        br["phone"] = str(fields.get("phone") or "").strip()[:60]
    if "default_company_id" in fields:
        br["default_company_id"] = _clean_code(fields.get("default_company_id"))
    if "warehouse_codes" in fields:
        br["warehouse_codes"] = await _validated_branch_warehouses(
            fields, {str(w).upper() for w in (_branches[c].get("warehouse_codes") or [])})
    if "is_active" in fields and c != DEFAULT_BRANCH_CODE:
        br["is_active"] = bool(fields.get("is_active"))

    assign = "warehouse_codes" in fields
    # Saving an existing branch resends its whole list. If legacy data contains duplicates,
    # preserve the effective owner unless the requested list actually adds that warehouse.
    if assign:
        old = {str(w).upper() for w in (_branches[c].get("warehouse_codes") or [])}
        newly = set(br.get("warehouse_codes") or []) - old
        kept: list[str] = []
        for w in br.get("warehouse_codes") or []:
            if w in newly:
                kept.append(w)
                continue
            owners = [b for b in _branches.values()
                      if w in {str(x).upper() for x in (b.get("warehouse_codes") or [])}]
            owners.sort(key=lambda b: (
                0 if b.get("is_active", True) else 1,
                1 if b["code"] == DEFAULT_BRANCH_CODE else 0,
                b["code"],
            ))
            if not owners or owners[0]["code"] == c:
                kept.append(w)
        br["warehouse_codes"] = kept
    await _save_exclusive_branch(br, actor_id, assign=assign)
    return dict(_branches[c])


@_serialized_write
async def delete_branch(code: str, actor_id: int) -> dict[str, Any]:
    await ensure_loaded(force=True)
    c = _clean_code(code)
    if c == DEFAULT_BRANCH_CODE:
        raise ValueError("ไม่สามารถลบสาขาหลัก (สำนักงานใหญ่) ได้")
    if c not in _branches:
        raise LookupError("ไม่พบสาขาที่ต้องการลบ")
    removed = _branches.pop(c)
    await _persist_branches(actor_id)
    return dict(removed)


# ------------------------------------------------------------------
# Branch permission resolution
# ------------------------------------------------------------------
def _user_effective_group_key(user: dict[str, Any]) -> str:
    uid = user.get("id")
    if uid is not None:
        gid = permissions.user_group_id(int(uid))
        if gid:
            return gid
    return str(user.get("role") or "viewer")


def group_branch_config(group_key: str) -> dict[str, dict[str, bool]]:
    return {k: dict(v) for k, v in (_group_perms.get(group_key) or {}).items()}


def all_group_branch_configs() -> dict[str, dict[str, dict[str, bool]]]:
    return {gk: {bc: dict(a) for bc, a in bmap.items()} for gk, bmap in _group_perms.items()}


def user_branch_override(user_id: int) -> dict[str, Any]:
    ov = _user_perms.get(int(user_id))
    if not ov:
        return {"mode": "inherit", "branches": {}}
    return {"mode": ov["mode"], "branches": {bc: dict(a) for bc, a in ov["branches"].items()}}


async def save_group_branch_config(group_key: str, branches_map: dict[str, Any], actor_id: int) -> dict[str, dict[str, bool]]:
    await ensure_loaded(force=True)
    gk = str(group_key or "").strip()
    if not gk:
        raise ValueError("กรุณาระบุกลุ่ม")
    cleaned = _clean_branch_map(branches_map)
    _group_perms[gk] = cleaned
    payload = json.dumps({"groups": _group_perms, "updated_at": _now_iso()}, ensure_ascii=False)
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (int(actor_id), payload, GROUP_BRANCH_EVENT),
    )
    return group_branch_config(gk)


async def save_user_branch_override(
    target_user_id: int,
    mode: str,
    branches_map: dict[str, Any] | None,
    actor_id: int,
) -> dict[str, Any]:
    await ensure_loaded(force=True)
    m = "custom" if mode == "custom" else "inherit"
    cleaned = _clean_branch_map(branches_map) if m == "custom" else {}
    _user_perms[int(target_user_id)] = {"mode": m, "branches": cleaned}
    payload = json.dumps(
        {
            "target_user_id": int(target_user_id),
            "mode": m,
            "branches": cleaned,
            "updated_at": _now_iso(),
        },
        ensure_ascii=False,
    )
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (int(actor_id), payload, USER_BRANCH_EVENT),
    )
    return user_branch_override(int(target_user_id))


def effective_branch_matrix(user: dict[str, Any] | None) -> dict[str, dict[str, bool]]:
    """Return {branch_code: {view, edit, delete}} for active branches."""
    active_codes = [b["code"] for b in list_branches()]
    if not user:
        return {c: {"view": False, "edit": False, "delete": False} for c in active_codes}
    if user.get("role") == "admin":
        return {c: {"view": True, "edit": True, "delete": True} for c in active_codes}

    uid = user.get("id")
    ov = _user_perms.get(int(uid)) if uid is not None else None
    if ov and ov.get("mode") == "custom":
        src = ov.get("branches") or {}
        return {c: _clean_actions(src.get(c)) for c in active_codes}

    gkey = _user_effective_group_key(user)
    if gkey in _group_perms:
        src = _group_perms[gkey]
        return {c: _clean_actions(src.get(c)) for c in active_codes}

    # Unconfigured fallback: HQ only (keeps single-branch setups working; new branches stay isolated)
    return {
        c: ({"view": True, "edit": True, "delete": True} if c == DEFAULT_BRANCH_CODE else {"view": False, "edit": False, "delete": False})
        for c in active_codes
    }



def inherited_branch_matrix(group_key: str) -> dict[str, dict[str, bool]]:
    active = [b["code"] for b in list_branches()]
    if group_key in _group_perms:
        src = _group_perms[group_key]
        return {c: _clean_actions(src.get(c)) for c in active}
    return {
        c: ({"view": True, "edit": True, "delete": True} if c == DEFAULT_BRANCH_CODE
            else {"view": False, "edit": False, "delete": False})
        for c in active
    }


def user_branch_summary(user: dict[str, Any], group_key: str | None = None) -> dict[str, Any]:
    gkey = group_key if group_key is not None else _user_effective_group_key(user)
    return {
        "override": user_branch_override(int(user["id"])),
        "effective": effective_branch_matrix(user),
        "inherited": inherited_branch_matrix(gkey),
    }


def visible_branch_codes(user: dict[str, Any] | None) -> set[str] | None:
    if not user:
        return set()
    if user.get("role") == "admin":
        return None
    mat = effective_branch_matrix(user)
    return {c for c, a in mat.items() if a["view"]}


def editable_branch_codes(user: dict[str, Any] | None) -> set[str] | None:
    if not user:
        return set()
    if user.get("role") == "admin":
        return None
    mat = effective_branch_matrix(user)
    return {c for c, a in mat.items() if a["edit"]}


def deletable_branch_codes(user: dict[str, Any] | None) -> set[str] | None:
    if not user:
        return set()
    if user.get("role") == "admin":
        return None
    mat = effective_branch_matrix(user)
    return {c for c, a in mat.items() if a["delete"]}


def can_branch(user: dict[str, Any] | None, branch_code: Any, action: str = "view") -> bool:
    if not user:
        return False
    if user.get("role") == "admin":
        return True
    code = normalize_branch_code(branch_code)
    mat = effective_branch_matrix(user)
    acts = mat.get(code)
    if not acts:
        return False
    if action == "delete":
        return bool(acts.get("delete"))
    if action == "edit":
        return bool(acts.get("edit") or acts.get("delete"))
    return bool(acts.get("view") or acts.get("edit") or acts.get("delete"))


def can_move_branch(user: dict[str, Any] | None, old_code: Any, new_code: Any) -> bool:
    old_c = normalize_branch_code(old_code)
    new_c = normalize_branch_code(new_code)
    if old_c == new_c:
        return can_branch(user, old_c, "edit")
    return can_branch(user, old_c, "edit") and can_branch(user, new_c, "edit")


def user_visible_branches(user: dict[str, Any] | None) -> list[dict[str, Any]]:
    vis = visible_branch_codes(user)
    out: list[dict[str, Any]] = []
    mat = effective_branch_matrix(user)
    for b in list_branches():
        if vis is None or b["code"] in vis:
            acts = mat.get(b["code"], {"view": False, "edit": False, "delete": False})
            out.append({**b, "canView": acts["view"], "canEdit": acts["edit"], "canDelete": acts["delete"]})
    return out


def user_editable_branches(user: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [b for b in user_visible_branches(user) if b["canEdit"]]


def default_branch_for_user(user: dict[str, Any] | None, *, require_edit: bool = False) -> str | None:
    if not user:
        return None
    uid = user.get("id")
    active = _active_line_branch.get(int(uid)) if uid is not None else None
    if active and active in _branches and _branches[active].get("is_active", True):
        if can_branch(user, active, "edit" if require_edit else "view"):
            return active
    candidates = user_editable_branches(user) if require_edit else user_visible_branches(user)
    return candidates[0]["code"] if candidates else None


def get_active_line_branch(user: dict[str, Any] | None) -> str | None:
    return default_branch_for_user(user, require_edit=False)


async def set_active_line_branch(user: dict[str, Any], branch_code: str) -> dict[str, Any]:
    await ensure_loaded(force=True)
    code = _clean_code(branch_code)
    if code not in _branches or not _branches[code].get("is_active", True):
        raise ValueError("ไม่พบสาขาที่ระบุ")
    if not can_branch(user, code, "view"):
        raise PermissionError("บัญชีนี้ไม่มีสิทธิ์เข้าถึงสาขานี้")
    uid = int(user["id"])
    _active_line_branch[uid] = code
    payload = json.dumps({"user_id": uid, "branch_code": code, "updated_at": _now_iso()}, ensure_ascii=False)
    await db.execute(
        "INSERT INTO chatbot_logs (user_id, raw_query, response_type) VALUES (%s, %s, %s)",
        (uid, payload, ACTIVE_BRANCH_EVENT),
    )
    return dict(_branches[code])


def filter_records_by_branch(
    records: list[dict[str, Any]],
    user: dict[str, Any] | None,
    requested_branch: str | None = None,
) -> list[dict[str, Any]]:
    vis = visible_branch_codes(user)
    req = _clean_code(requested_branch) if requested_branch and requested_branch.lower() != "all" else ""
    out: list[dict[str, Any]] = []
    for r in records:
        bc = normalize_branch_code(r.get("branch_code"))
        if vis is not None and bc not in vis:
            continue
        if req and bc != req:
            continue
        out.append(r)
    return out


def warehouses_for_branch(branch_code: str) -> set[str]:
    b = get_branch(branch_code)
    if not b:
        return set()
    return {str(w).upper() for w in (b.get("warehouse_codes") or []) if w}
