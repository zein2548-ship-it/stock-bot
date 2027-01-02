"""UO-67 Part A: LINE chat archive (groups + optional 1:1 DM), private media storage,
per-group RBAC, audit logging, PDPA notices, storage usage tracking, and retention purge.
All metadata lives in chatbot_logs (no SQL migrations).
"""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app import db, permissions, storage
from app.line_client import LineContentTooLarge

log = logging.getLogger(__name__)

BKK = timezone(timedelta(hours=7))

# response_type values in chatbot_logs (all <= 32 chars)
ARCHIVE_CFG_EVENT = "chat_arch_cfg"
ARCHIVE_MSG_EVENT = "chat_arch_msg"
ARCHIVE_AUDIT_EVENT = "chat_arch_audit"

MAX_ARCHIVE_MEDIA_BYTES = 25 * 1024 * 1024  # 25 MB cap for video/audio/files
STORAGE_LIMIT_BYTES = 1024 * 1024 * 1024    # 1 GB (Supabase free tier reference)
DEFAULT_RETENTION_DAYS = 365
SIGNED_URL_EXPIRES_SECONDS = 120

PDPA_NOTICE_TH = (
    "📢 แจ้งเพื่อทราบ (PDPA): กลุ่มนี้เปิดการบันทึกข้อความ รูปภาพ และไฟล์แนบเพื่อใช้ในการดำเนินงาน"
    "และการอ้างอิงทางธุรกิจของบริษัท ข้อมูลจะถูกจัดเก็บในพื้นที่ปลอดภัยและจำกัดสิทธิ์การเข้าถึงตามนโยบายบริษัทครับ"
)

_SAFE_SEG_RE = re.compile(r"[^A-Za-z0-9._-]+")


class ChatArchiveError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now_bkk() -> datetime:
    return datetime.now(BKK)


def _now_iso() -> str:
    return _now_bkk().isoformat(timespec="seconds")


def _safe_seg(val: str, fallback: str = "item", max_len: int = 48) -> str:
    s = _SAFE_SEG_RE.sub("_", str(val or "").strip()).strip("._-")
    return (s[:max_len] or fallback)


def _parse_json(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _default_group_cfg(group_id: str, group_name: str = "") -> dict[str, Any]:
    gid = str(group_id or "").strip()
    return {
        "kind": "group",
        "group_id": gid,
        "group_name": (group_name or f"กลุ่ม {gid[:8]}").strip()[:120],
        "enabled": False,
        "store_text": True,
        "store_image": True,
        "store_video": True,
        "store_file": True,
        "store_audio": True,
        "senders_mode": "all",  # "all" | "registered"
        "retention_days": DEFAULT_RETENTION_DAYS,
        "access_groups": ["admin"],
        "access_users": [],
        "pdpa_notified_at": None,
        "updated_at": None,
        "updated_by": None,
    }


def _default_dm_cfg(user_id: int, username: str = "", full_name: str = "") -> dict[str, Any]:
    return {
        "kind": "dm_user",
        "user_id": int(user_id),
        "username": str(username or ""),
        "full_name": str(full_name or ""),
        "enabled": False,
        "store_text": True,
        "store_image": True,
        "store_video": False,
        "store_file": True,
        "store_audio": False,
        "retention_days": DEFAULT_RETENTION_DAYS,
        "updated_at": None,
        "updated_by": None,
    }


async def _insert_log(response_type: str, payload: dict[str, Any],
                      user_id: int | None = None, line_user_id: str | None = None) -> int:
    """Insert full JSON into chatbot_logs.raw_query without the 2,000-char db.log_chat truncation."""
    row = await db.fetch_one(
        "INSERT INTO chatbot_logs (user_id, line_user_id, raw_query, response_type) "
        "VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, line_user_id, json.dumps(payload, ensure_ascii=False), response_type),
    )
    return int(row["id"]) if row and row.get("id") else 0


async def _load_all_cfgs() -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
    """Load latest archive configs for groups and 1:1 DM users."""
    groups: dict[str, dict[str, Any]] = {}
    dms: dict[int, dict[str, Any]] = {}

    # Seed known groups from secretary work groups (sec_group_cfg)
    sec_rows = await db._rows_of_type("sec_group_cfg")
    for r in sec_rows:
        if not isinstance(r, dict) or not r.get("group_id"):
            continue
        gid = str(r["group_id"])
        g = _default_group_cfg(gid, str(r.get("group_name") or ""))
        groups[gid] = g

    cfg_rows = await db._rows_of_type(ARCHIVE_CFG_EVENT)
    for r in cfg_rows:
        if not isinstance(r, dict):
            continue
        kind = r.get("kind")
        if kind == "group" and r.get("group_id"):
            gid = str(r["group_id"])
            base = _default_group_cfg(gid, str(r.get("group_name") or ""))
            base.update(r)
            groups[gid] = base
        elif kind == "dm_user" and r.get("user_id"):
            uid = int(r["user_id"])
            base = _default_dm_cfg(uid, str(r.get("username") or ""), str(r.get("full_name") or ""))
            base.update(r)
            dms[uid] = base
    return groups, dms


async def get_group_config(group_id: str) -> dict[str, Any]:
    groups, _ = await _load_all_cfgs()
    return groups.get(str(group_id), _default_group_cfg(str(group_id)))


async def get_dm_config(user_id: int) -> dict[str, Any]:
    _, dms = await _load_all_cfgs()
    return dms.get(int(user_id), _default_dm_cfg(int(user_id)))


async def list_group_configs() -> list[dict[str, Any]]:
    groups, _ = await _load_all_cfgs()
    return sorted(groups.values(), key=lambda g: (not g.get("enabled"), str(g.get("group_name") or "")))


async def list_dm_configs() -> list[dict[str, Any]]:
    _, dms = await _load_all_cfgs()
    users = await db.fetch_all("SELECT id, username, full_name, role, is_active FROM users ORDER BY id ASC")
    out: list[dict[str, Any]] = []
    for u in users or []:
        uid = int(u["id"])
        cfg = dict(dms.get(uid) or _default_dm_cfg(uid, u.get("username") or "", u.get("full_name") or ""))
        cfg["username"] = u.get("username") or cfg.get("username") or ""
        cfg["full_name"] = u.get("full_name") or cfg.get("full_name") or ""
        cfg["role"] = u.get("role") or ""
        cfg["is_active"] = bool(u.get("is_active", True))
        out.append(cfg)
    return out


async def save_group_config(
    group_id: str,
    fields: dict[str, Any],
    actor: dict[str, Any],
    *,
    line: Any = None,
    send_pdpa_push: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Save per-group archive settings (admin-only). Returns (cfg, pdpa_pushed)."""
    if actor.get("role") != "admin":
        raise ChatArchiveError("⛔ ตั้งค่าคลังแชทได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น", 403)
    gid = str(group_id or "").strip()
    if not gid:
        raise ChatArchiveError("กรุณาระบุรหัสกลุ่ม LINE")

    prev = await get_group_config(gid)
    was_enabled = bool(prev.get("enabled"))
    rec = dict(prev)
    rec["kind"] = "group"
    rec["group_id"] = gid
    if "group_name" in fields and str(fields["group_name"] or "").strip():
        rec["group_name"] = str(fields["group_name"]).strip()[:120]
    for bkey in ("enabled", "store_text", "store_image", "store_video", "store_file", "store_audio"):
        if bkey in fields:
            rec[bkey] = bool(fields[bkey])
    if "senders_mode" in fields:
        sm = str(fields["senders_mode"] or "all").strip().lower()
        rec["senders_mode"] = "registered" if sm == "registered" else "all"
    if "retention_days" in fields:
        try:
            rd = int(fields["retention_days"])
        except (TypeError, ValueError):
            rd = DEFAULT_RETENTION_DAYS
        rec["retention_days"] = max(1, min(rd, 3650))
    if "access_groups" in fields and isinstance(fields["access_groups"], list):
        rec["access_groups"] = sorted({str(x).strip() for x in fields["access_groups"] if str(x).strip()})
    if "access_users" in fields and isinstance(fields["access_users"], list):
        uids: set[int] = set()
        for x in fields["access_users"]:
            try:
                uids.add(int(x))
            except (TypeError, ValueError):
                pass
        rec["access_users"] = sorted(uids)

    pdpa_pushed = False
    if rec["enabled"] and not was_enabled:
        rec["pdpa_notified_at"] = _now_iso()
        if send_pdpa_push and line is not None:
            try:
                from app import flex
                await line.push_message(gid, [flex.text_message(PDPA_NOTICE_TH)])
                pdpa_pushed = True
            except Exception:
                log.warning("PDPA notice push failed for group %s", gid, exc_info=True)

    rec["updated_at"] = _now_iso()
    rec["updated_by"] = actor.get("username") or str(actor.get("id") or "")
    await _insert_log(ARCHIVE_CFG_EVENT, rec, int(actor["id"]), actor.get("line_user_id"))
    await record_audit("config_update", actor, group_id=gid, detail=f"enabled={rec['enabled']}")
    return rec, pdpa_pushed


async def save_dm_config(
    target_user_id: int,
    fields: dict[str, Any],
    actor: dict[str, Any],
) -> dict[str, Any]:
    """Save 1:1 DM archive settings for a user (admin-only)."""
    if actor.get("role") != "admin":
        raise ChatArchiveError("⛔ ตั้งค่าคลังแชทได้เฉพาะผู้ดูแลระบบ (admin) เท่านั้น", 403)
    uid = int(target_user_id)
    u = await db.fetch_one("SELECT id, username, full_name FROM users WHERE id = %s", (uid,))
    if not u:
        raise ChatArchiveError("ไม่พบผู้ใช้ที่ระบุ", 404)
    prev = await get_dm_config(uid)
    rec = dict(prev)
    rec["kind"] = "dm_user"
    rec["user_id"] = uid
    rec["username"] = u.get("username") or ""
    rec["full_name"] = u.get("full_name") or ""
    for bkey in ("enabled", "store_text", "store_image", "store_video", "store_file", "store_audio"):
        if bkey in fields:
            rec[bkey] = bool(fields[bkey])
    if "retention_days" in fields:
        try:
            rd = int(fields["retention_days"])
        except (TypeError, ValueError):
            rd = DEFAULT_RETENTION_DAYS
        rec["retention_days"] = max(1, min(rd, 3650))
    rec["updated_at"] = _now_iso()
    rec["updated_by"] = actor.get("username") or str(actor.get("id") or "")
    await _insert_log(ARCHIVE_CFG_EVENT, rec, int(actor["id"]), actor.get("line_user_id"))
    await record_audit("config_update", actor, group_id=f"dm:{uid}", detail=f"dm_enabled={rec['enabled']}")
    return rec


# ------------------------------------------------------------------ Permissions
def can_view_group(user: dict[str, Any], group_cfg: dict[str, Any]) -> bool:
    if not user or not user.get("is_active", True):
        return False
    if user.get("role") == "admin":
        return True
    if not permissions.can(user, "chat.archive.view"):
        return False
    uid = int(user.get("id") or 0)
    if uid and uid in [int(x) for x in (group_cfg.get("access_users") or []) if str(x).isdigit()]:
        return True
    ug = permissions.user_group_id(user) if hasattr(permissions, "user_group_id") else None
    if not ug:
        ug = user.get("role")
    allowed_groups = set(str(x) for x in (group_cfg.get("access_groups") or []))
    return bool(ug and str(ug) in allowed_groups)


def can_view_dm(user: dict[str, Any], target_user_id: int) -> bool:
    if not user or not user.get("is_active", True):
        return False
    if user.get("role") == "admin":
        return True
    if not permissions.can(user, "chat.archive.view"):
        return False
    return int(user.get("id") or 0) == int(target_user_id)


async def visible_scopes_for_user(user: dict[str, Any]) -> list[dict[str, Any]]:
    """Return list of groups and DM scopes this user is allowed to view."""
    await permissions.ensure_loaded()
    groups, dms = await _load_all_cfgs()
    out: list[dict[str, Any]] = []
    for gid, g in sorted(groups.items(), key=lambda kv: str(kv[1].get("group_name") or "")):
        if can_view_group(user, g):
            out.append({
                "scope": "group",
                "group_id": gid,
                "label": g.get("group_name") or f"กลุ่ม {gid[:8]}",
                "enabled": bool(g.get("enabled")),
            })
    for uid, d in sorted(dms.items()):
        if d.get("enabled") and can_view_dm(user, uid):
            out.append({
                "scope": "dm",
                "group_id": f"dm:{uid}",
                "label": f"แชท 1:1: {d.get('full_name') or d.get('username') or uid}",
                "enabled": True,
            })
    return out


# ------------------------------------------------------------------ Recording
def _ext_for_media(msg_type: str, mime: str, filename: str | None) -> str:
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].lower()
        ext = re.sub(r"[^a-z0-9]", "", ext)[:10]
        if ext:
            return ext
    guessed = mimetypes.guess_extension((mime or "").split(";")[0].strip()) or ""
    if guessed.startswith("."):
        return guessed[1:].lower()[:10]
    return {"image": "jpg", "video": "mp4", "audio": "m4a", "file": "bin"}.get(msg_type, "bin")


async def _store_media_bytes(
    *,
    scope_key: str,
    archive_id: str,
    msg_type: str,
    data: bytes,
    mime_type: str,
    filename: str | None,
    settings: Any,
) -> dict[str, Any]:
    """Compress images + make thumbnail, upload to private Supabase Storage path."""
    ym = _now_bkk().strftime("%Y-%m")
    safe_scope = _safe_seg(scope_key, "grp", 40)
    storage_bucket = storage.private_bucket(settings) if getattr(settings, "storage_upload_enabled", False) else ""

    if msg_type == "image":
        try:
            opt_bytes, opt_mime, opt_ext = storage.optimize_image(data, "archive")
        except Exception:
            opt_bytes, opt_mime, opt_ext = data, mime_type or "image/jpeg", "jpg"
        try:
            thumb_bytes = storage.make_thumbnail(opt_bytes, max_side=320, quality=75)
        except Exception:
            thumb_bytes = b""
        obj_path = f"archive/{safe_scope}/{ym}/{archive_id}.{opt_ext}"
        thumb_path = f"archive/{safe_scope}/{ym}/{archive_id}.thumb.jpg" if thumb_bytes else None
        if getattr(settings, "storage_upload_enabled", False):
            storage_bucket, obj_path = await storage.upload_private_object(settings, obj_path, opt_bytes, opt_mime)
            if thumb_bytes and thumb_path:
                _, thumb_path = await storage.upload_private_object(settings, thumb_path, thumb_bytes, "image/jpeg")
        else:
            obj_path = None
            thumb_path = None
        return {
            "mime_type": opt_mime,
            "file_size": len(opt_bytes),
            "thumb_size": len(thumb_bytes),
            "storage_bucket": storage_bucket or None,
            "storage_path": obj_path,
            "thumb_path": thumb_path,
        }

    ext = _ext_for_media(msg_type, mime_type, filename)
    obj_path = f"archive/{safe_scope}/{ym}/{archive_id}.{ext}"
    if getattr(settings, "storage_upload_enabled", False):
        storage_bucket, obj_path = await storage.upload_private_object(
            settings, obj_path, data, mime_type or "application/octet-stream"
        )
    else:
        obj_path = None
    return {
        "mime_type": mime_type or "application/octet-stream",
        "file_size": len(data),
        "thumb_size": 0,
        "storage_bucket": storage_bucket or None,
        "storage_path": obj_path,
        "thumb_path": None,
    }


async def archive_line_event(
    event: dict[str, Any],
    settings: Any,
    line: Any = None,
) -> dict[str, Any] | None:
    """Silently archive a LINE message event (group, room, or 1:1 DM) if archiving is enabled.
    Never raises to the webhook caller; never produces a reply.
    """
    if event.get("type") != "message":
        return None
    message = event.get("message") or {}
    msg_type = str(message.get("type") or "").lower()
    if msg_type not in ("text", "image", "video", "file", "audio"):
        return None

    source = event.get("source") or {}
    stype = source.get("type")
    line_user_id = source.get("userId")
    user = await db.get_user_by_line_id(line_user_id) if line_user_id else None

    if stype in ("group", "room"):
        gid = str(source.get("groupId") or source.get("roomId") or "").strip()
        if not gid:
            return None
        cfg = await get_group_config(gid)
        if not cfg.get("enabled"):
            return None
        if cfg.get("senders_mode") == "registered" and (not user or not user.get("is_active", True)):
            return None
        scope = "group"
        scope_id = gid
        scope_name = cfg.get("group_name") or f"กลุ่ม {gid[:8]}"
    elif stype == "user":
        if not user or not user.get("is_active", True):
            return None
        cfg = await get_dm_config(int(user["id"]))
        if not cfg.get("enabled"):
            return None
        scope = "dm"
        scope_id = f"dm:{int(user['id'])}"
        scope_name = f"แชท 1:1: {user.get('full_name') or user.get('username')}"
    else:
        return None

    toggle_key = f"store_{msg_type}"
    if not cfg.get(toggle_key, True):
        return None

    # Resolve sender display name
    sender = ""
    if stype == "group" and line_user_id:
        try:
            from app import secretary
            sender = await secretary.group_member_display_name(scope_id, line_user_id, line=line, settings=settings)
        except Exception:
            sender = ""
    if not sender and user:
        sender = str(user.get("full_name") or user.get("username") or "")
    if not sender:
        sender = f"ผู้ใช้ LINE ({str(line_user_id)[-4:]})" if line_user_id else "สมาชิก"

    archive_id = f"CA{_now_bkk().strftime('%Y%m%d')}-{secrets.token_hex(4)}"
    rec: dict[str, Any] = {
        "archive_id": archive_id,
        "scope": scope,
        "group_id": scope_id,
        "group_name": scope_name,
        "message_id": str(message.get("id") or ""),
        "line_user_id": line_user_id,
        "user_id": int(user["id"]) if user else None,
        "username": user.get("username") if user else None,
        "sender": sender[:100],
        "msg_type": msg_type,
        "text": "",
        "file_name": str(message.get("fileName") or "")[:200] or None,
        "file_size": int(message.get("fileSize") or 0) if str(message.get("fileSize") or "").isdigit() else 0,
        "thumb_size": 0,
        "mime_type": None,
        "storage_bucket": None,
        "storage_path": None,
        "thumb_path": None,
        "skipped": False,
        "skip_reason": None,
        "ts": _now_iso(),
    }

    if msg_type == "text":
        # Store FULL text (no 800-char cut)
        rec["text"] = str(message.get("text") or "")
    else:
        # Media: download immediately from LINE content API
        declared_size = rec["file_size"]
        if declared_size and declared_size > MAX_ARCHIVE_MEDIA_BYTES:
            rec["skipped"] = True
            rec["skip_reason"] = f"ไฟล์มีขนาดเกิน {MAX_ARCHIVE_MEDIA_BYTES // (1024 * 1024)} MB"
        elif line is None or not rec["message_id"]:
            rec["skipped"] = True
            rec["skip_reason"] = "ไม่สามารถดาวน์โหลดไฟล์จาก LINE ได้"
        else:
            try:
                data, ctype = await line.get_message_content(rec["message_id"], max_bytes=MAX_ARCHIVE_MEDIA_BYTES)
                meta = await _store_media_bytes(
                    scope_key=scope_id,
                    archive_id=archive_id,
                    msg_type=msg_type,
                    data=data,
                    mime_type=ctype,
                    filename=rec["file_name"],
                    settings=settings,
                )
                rec.update(meta)
            except LineContentTooLarge:
                rec["skipped"] = True
                rec["skip_reason"] = f"ไฟล์มีขนาดเกิน {MAX_ARCHIVE_MEDIA_BYTES // (1024 * 1024)} MB"
            except Exception as exc:
                log.warning("archive media download/upload failed (%s): %s", archive_id, exc)
                rec["skipped"] = True
                rec["skip_reason"] = "ดาวน์โหลดหรือจัดเก็บไฟล์ไม่สำเร็จ"

    await _insert_log(ARCHIVE_MSG_EVENT, rec, rec["user_id"], line_user_id)
    return rec


# ------------------------------------------------------------------ Search & Media Access
async def get_archive_item(archive_id: str) -> dict[str, Any] | None:
    aid = str(archive_id or "").strip()
    if not aid:
        return None
    row = await db.fetch_one(
        "SELECT id, raw_query, created_at FROM chatbot_logs "
        "WHERE response_type = %s AND raw_query LIKE %s ORDER BY id DESC LIMIT 1",
        (ARCHIVE_MSG_EVENT, f'%"{aid}"%'),
    )
    if not row:
        return None
    d = _parse_json(row.get("raw_query"))
    if d and d.get("archive_id") == aid:
        return d
    return None


async def check_item_access(user: dict[str, Any], item: dict[str, Any]) -> None:
    await permissions.ensure_loaded()
    scope = item.get("scope")
    gid = str(item.get("group_id") or "")
    if scope == "dm":
        try:
            uid = int(gid.split(":", 1)[1])
        except Exception:
            uid = int(item.get("user_id") or 0)
        if not can_view_dm(user, uid):
            raise ChatArchiveError("⛔ คุณไม่มีสิทธิ์เข้าถึงข้อความแชท 1:1 นี้", 403)
    else:
        cfg = await get_group_config(gid)
        if not can_view_group(user, cfg):
            raise ChatArchiveError("⛔ คุณไม่มีสิทธิ์เข้าถึงคลังแชทของกลุ่มนี้", 403)


async def search_messages(
    user: dict[str, Any],
    *,
    group_id: str | None = None,
    sender: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    keyword: str | None = None,
    msg_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    await permissions.ensure_loaded()
    if user.get("role") != "admin" and not permissions.can(user, "chat.archive.view"):
        raise ChatArchiveError("⛔ บัญชีนี้ไม่มีสิทธิ์ดูคลังแชท (chat.archive.view)", 403)

    scopes = await visible_scopes_for_user(user)
    allowed_ids = {s["group_id"] for s in scopes}
    if group_id:
        if group_id not in allowed_ids:
            raise ChatArchiveError("⛔ คุณไม่มีสิทธิ์ดูคลังแชทของกลุ่มที่เลือก", 403)
        target_ids = {group_id}
    else:
        target_ids = allowed_ids

    if not target_ids:
        return {"items": [], "total": 0, "scopes": scopes}

    rows = await db.fetch_all(
        "SELECT id, raw_query, created_at FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT 5000",
        (ARCHIVE_MSG_EVENT,),
    )
    kw = (keyword or "").strip().lower()
    snd = (sender or "").strip().lower()
    mt = (msg_type or "").strip().lower()
    df = (date_from or "").strip()[:10]
    dt = (date_to or "").strip()[:10]

    matched: list[dict[str, Any]] = []
    for row in rows or []:
        d = _parse_json(row.get("raw_query"))
        if not d:
            continue
        gid = str(d.get("group_id") or "")
        if gid not in target_ids:
            continue
        if mt and str(d.get("msg_type") or "").lower() != mt:
            continue
        ts_str = str(d.get("ts") or "")
        day = ts_str[:10]
        if df and day and day < df:
            continue
        if dt and day and day > dt:
            continue
        if snd:
            hay_s = f"{d.get('sender') or ''} {d.get('username') or ''} {d.get('line_user_id') or ''}".lower()
            if snd not in hay_s:
                continue
        if kw:
            hay = f"{d.get('text') or ''} {d.get('file_name') or ''} {d.get('sender') or ''}".lower()
            if kw not in hay:
                continue
        aid = d.get("archive_id")
        has_media = bool(d.get("storage_path"))
        has_thumb = bool(d.get("thumb_path"))
        matched.append({
            "archive_id": aid,
            "scope": d.get("scope"),
            "group_id": gid,
            "group_name": d.get("group_name") or gid,
            "sender": d.get("sender") or "สมาชิก",
            "username": d.get("username"),
            "msg_type": d.get("msg_type") or "text",
            "text": d.get("text") or "",
            "file_name": d.get("file_name"),
            "file_size": int(d.get("file_size") or 0),
            "mime_type": d.get("mime_type"),
            "skipped": bool(d.get("skipped")),
            "skip_reason": d.get("skip_reason"),
            "ts": ts_str,
            "has_media": has_media,
            "media_url": f"/api/chat-archive/media/{aid}" if has_media else None,
            "thumb_url": f"/api/chat-archive/media/{aid}?kind=thumb" if has_thumb else None,
            "download_url": f"/api/chat-archive/media/{aid}?download=1" if has_media else None,
        })

    total = len(matched)
    lim = max(1, min(int(limit or 50), 200))
    off = max(0, int(offset or 0))
    return {"items": matched[off:off + lim], "total": total, "scopes": scopes}


# ------------------------------------------------------------------ Audit & Usage & Purge
async def record_audit(
    action: str,
    user: dict[str, Any] | None,
    *,
    archive_id: str | None = None,
    group_id: str | None = None,
    detail: str | None = None,
    ip: str | None = None,
) -> None:
    rec = {
        "action": str(action or "view"),
        "archive_id": archive_id,
        "group_id": group_id,
        "detail": (detail or "")[:300] or None,
        "user_id": int(user["id"]) if user and user.get("id") else None,
        "username": user.get("username") if user else "system",
        "full_name": user.get("full_name") if user else "ระบบ",
        "ip": (ip or "")[:64] or None,
        "ts": _now_iso(),
    }
    try:
        await _insert_log(ARCHIVE_AUDIT_EVENT, rec, rec["user_id"], user.get("line_user_id") if user else None)
    except Exception:
        log.debug("archive audit log failed", exc_info=True)


async def list_audit(limit: int = 100) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT raw_query FROM chatbot_logs WHERE response_type = %s ORDER BY id DESC LIMIT %s",
        (ARCHIVE_AUDIT_EVENT, max(1, min(int(limit or 100), 500))),
    )
    out = []
    for r in rows or []:
        d = _parse_json(r.get("raw_query"))
        if d:
            out.append(d)
    return out


async def get_storage_usage() -> dict[str, Any]:
    rows = await db.fetch_all(
        "SELECT raw_query FROM chatbot_logs WHERE response_type = %s",
        (ARCHIVE_MSG_EVENT,),
    )
    total_bytes = 0
    file_count = 0
    skipped_count = 0
    msg_count = 0
    by_type: dict[str, dict[str, int]] = {}
    for r in rows or []:
        d = _parse_json(r.get("raw_query"))
        if not d:
            continue
        msg_count += 1
        mt = str(d.get("msg_type") or "text")
        bt = by_type.setdefault(mt, {"count": 0, "bytes": 0})
        bt["count"] += 1
        if d.get("skipped"):
            skipped_count += 1
            continue
        sz = int(d.get("file_size") or 0) + int(d.get("thumb_size") or 0)
        if d.get("storage_path"):
            file_count += 1
            total_bytes += sz
            bt["bytes"] += sz
    pct = round((total_bytes / STORAGE_LIMIT_BYTES) * 100, 2) if STORAGE_LIMIT_BYTES else 0.0
    return {
        "msg_count": msg_count,
        "file_count": file_count,
        "skipped_count": skipped_count,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "limit_bytes": STORAGE_LIMIT_BYTES,
        "limit_mb": round(STORAGE_LIMIT_BYTES / (1024 * 1024), 0),
        "pct": pct,
        "warn": pct >= 80.0,
        "critical": pct >= 95.0,
        "by_type": by_type,
    }


async def purge_expired_archives(settings: Any) -> dict[str, Any]:
    """Delete archived messages older than each group/user retention_days and clean up storage objects."""
    groups, dms = await _load_all_cfgs()
    now = _now_bkk()
    rows = await db.fetch_all(
        "SELECT id, raw_query, created_at FROM chatbot_logs WHERE response_type = %s ORDER BY id ASC",
        (ARCHIVE_MSG_EVENT,),
    )
    deleted_rows = 0
    deleted_files = 0
    for r in rows or []:
        d = _parse_json(r.get("raw_query"))
        if not d:
            continue
        gid = str(d.get("group_id") or "")
        if d.get("scope") == "dm":
            try:
                uid = int(gid.split(":", 1)[1])
            except Exception:
                uid = 0
            ret = int((dms.get(uid) or {}).get("retention_days") or DEFAULT_RETENTION_DAYS)
        else:
            ret = int((groups.get(gid) or {}).get("retention_days") or DEFAULT_RETENTION_DAYS)
        ret = max(1, ret)
        ts_raw = d.get("ts")
        dt = None
        if ts_raw:
            try:
                dt = datetime.fromisoformat(str(ts_raw))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=BKK)
            except Exception:
                dt = None
        if dt is None and isinstance(r.get("created_at"), datetime):
            dt = r["created_at"]
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        if dt is None:
            continue
        if (now - dt).total_seconds() < ret * 86400:
            continue
        bucket = d.get("storage_bucket")
        if d.get("storage_path"):
            if await storage.delete_private_object(settings, d["storage_path"], bucket=bucket):
                deleted_files += 1
        if d.get("thumb_path"):
            await storage.delete_private_object(settings, d["thumb_path"], bucket=bucket)
        await db.execute("DELETE FROM chatbot_logs WHERE id = %s", (int(r["id"]),))
        deleted_rows += 1

    if deleted_rows:
        await record_audit("purge", None, detail=f"deleted_rows={deleted_rows}, deleted_files={deleted_files}")
    return {"ok": True, "deleted_rows": deleted_rows, "deleted_files": deleted_files}
