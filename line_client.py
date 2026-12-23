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
