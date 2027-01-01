"""Minimal async LINE Messaging API / LINE Login client."""
from __future__ import annotations

import logging
from typing import Any

import httpx

log = logging.getLogger(__name__)

LINE_API = "https://api.line.me"
VERIFY_ID_TOKEN_URL = f"{LINE_API}/oauth2/v2.1/verify"


class LineApiError(RuntimeError):
    pass


class LineClient:
    def __init__(self, channel_access_token: str, timeout: float = 10.0) -> None:
        self._token = channel_access_token
        self._client = httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def reply_message(self, reply_token: str, messages: list[dict[str, Any]]) -> bool:
        """Reply to a webhook event (max 5 messages). Returns True on success."""
        if not reply_token or not messages:
            return False
        try:
            resp = await self._client.post(
                f"{LINE_API}/v2/bot/message/reply",
                headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
                json={"replyToken": reply_token, "messages": messages[:5]},
            )
        except httpx.HTTPError:
            log.exception("LINE reply request failed")
            return False
        if resp.status_code != 200:
            log.warning("LINE reply failed: %s %s", resp.status_code, resp.text[:500])
            return False
        return True

    async def start_loading_animation(self, chat_id: str, loading_seconds: int = 20) -> bool:
        """Best-effort LINE 1-on-1 chat loading animation (5-60s). Never raises."""
        if not chat_id:
            return False
        secs = max(5, min(60, int(loading_seconds)))
        try:
            resp = await self._client.post(
                f"{LINE_API}/v2/bot/chat/loading/start",
                headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
                json={"chatId": chat_id, "loadingSeconds": secs},
                timeout=3.0,
            )
            return resp.status_code in (200, 202)
        except Exception:
            return False

    async def push_message(self, to: str, messages: list[dict[str, Any]]) -> bool:
        try:
            resp = await self._client.post(
                f"{LINE_API}/v2/bot/message/push",
                headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
                json={"to": to, "messages": messages[:5]},
            )
        except httpx.HTTPError:
            log.exception("LINE push request failed")
            return False
        if resp.status_code != 200:
            log.warning("LINE push failed: %s %s", resp.status_code, resp.text[:500])
            return False
        return True

    async def get_group_member_profile(self, group_id: str, user_id: str) -> str | None:
        """Return the display name of a LINE group member, or None if unavailable."""
        if not group_id or not user_id:
            return None
        from urllib.parse import quote

        url = (
            f"{LINE_API}/v2/bot/group/{quote(str(group_id), safe='')}"
            f"/member/{quote(str(user_id), safe='')}"
        )
        try:
            resp = await self._client.get(
                url, headers={"Authorization": f"Bearer {self._token}"}, timeout=3.0
            )
            if resp.status_code != 200:
                log.info("LINE group member profile returned %s", resp.status_code)
                return None
            data = resp.json()
            name = data.get("displayName") if isinstance(data, dict) else None
            return name.strip() if isinstance(name, str) and name.strip() else None
        except (httpx.HTTPError, ValueError) as exc:
            log.info("LINE group member profile unavailable: %s", type(exc).__name__)
            return None

    async def verify_id_token(self, id_token: str, client_id: str) -> dict[str, Any] | None:
        """Verify a LIFF/LINE Login ID token. Returns claims (incl. 'sub' = LINE user id) or None."""
        if not id_token or not client_id:
            return None
        try:
            resp = await self._client.post(
                VERIFY_ID_TOKEN_URL,
                data={"id_token": id_token, "client_id": client_id},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError:
            log.exception("LINE ID token verification request failed")
            return None
        if resp.status_code != 200:
            log.info("LINE ID token rejected: %s", resp.status_code)
            return None
        claims = resp.json()
        if not claims.get("sub") or str(claims.get("aud", "")) != str(client_id):
            return None
        return claims

LINE_DATA_API = "https://api-data.line.me"


class LineContentTooLarge(LineApiError):
    pass


async def _download(client: httpx.AsyncClient, token: str, message_id: str, max_bytes: int) -> tuple[bytes, str]:
    url = f"{LINE_DATA_API}/v2/bot/message/{message_id}/content"
    chunks: list[bytes] = []
    total = 0
    async with client.stream("GET", url, headers={"Authorization": f"Bearer {token}"}) as resp:
        if resp.status_code != 200:
            raise LineApiError(f"LINE content download failed: {resp.status_code}")
        ctype = resp.headers.get("content-type", "")
        length = resp.headers.get("content-length")
        if length and length.isdigit() and int(length) > max_bytes:
            raise LineContentTooLarge("content too large")
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise LineContentTooLarge("content too large")
            chunks.append(chunk)
    return b"".join(chunks), ctype


async def get_message_content(self: LineClient, message_id: str, max_bytes: int = 5 * 1024 * 1024) -> tuple[bytes, str]:
    """Download image/video/audio content sent by a user. Stops reading once max_bytes is exceeded."""
    if not message_id or not str(message_id).isdigit():
        raise LineApiError("invalid message id")
    try:
        return await _download(self._client, self._token, str(message_id), max_bytes)
    except httpx.HTTPError as exc:
        log.warning("LINE content download error: %s", type(exc).__name__)
        raise LineApiError("LINE content download error") from exc


LineClient.get_message_content = get_message_content  # type: ignore[attr-defined]
