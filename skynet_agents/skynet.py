"""Skynet agents API client (docs/contracts/skynet-agent-api.md): chats and text publishing with the
contract's retry rules. Never logs the token."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger("skynet_agents.skynet")


class SkynetError(Exception):
    """Base error for the agents API."""


class SkynetTransportError(SkynetError):
    """No usable answer after retries."""


class SkynetApiError(SkynetError):
    """A JSON error response (`{"ok": false, "error": "<code>"}`) or an unexpected 2xx body."""

    def __init__(self, status: int, code: str, body: str = "") -> None:
        super().__init__(f"HTTP {status}: {code}")
        self.status = status
        self.code = code
        self.body = body


@dataclass(frozen=True)
class PublishResult:
    status: str  # posted | duplicate
    telegram_message_id: int | None
    raw: dict[str, Any]


def _error_code(r: httpx.Response) -> str:
    try:
        data = r.json()
    except ValueError:
        return "non_json"
    return str(data.get("error") or "unknown") if isinstance(data, dict) else "unknown"


class SkynetClient:
    def __init__(
        self, base_url: str, token: str, client: httpx.AsyncClient, *, retries: int = 3
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._client = client
        self._retries = retries

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    # -- reads -----------------------------------------------------------------------
    async def chats(self, agent: str) -> list[dict[str, Any]]:
        try:
            r = await self._client.get(
                f"{self.base_url}/agent/v1/chats", params={"agent": agent}, headers=self._headers()
            )
        except httpx.TransportError as e:
            raise SkynetTransportError(f"chats: {e!r}") from e
        if r.status_code != 200:
            raise SkynetApiError(r.status_code, _error_code(r), r.text[:300])
        data = r.json()
        chats = data.get("chats") if isinstance(data, dict) else None
        return [c for c in chats if isinstance(c, dict)] if isinstance(chats, list) else []

    # -- writes ----------------------------------------------------------------------
    async def publish_text(
        self,
        *,
        agent: str,
        message_id: str,
        chat_id: int,
        text: str,
        request_id: str | None = None,
        thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        parse_mode: str | None = None,
    ) -> PublishResult:
        """Publish one text. Transport errors and 5xx are retried with the same message_id (the
        contract's idempotent repeat); `duplicate` means the attempt had started earlier and is
        returned as such."""
        payload: dict[str, Any] = {
            "agent": agent,
            "message_id": message_id,
            "chat_id": chat_id,
            "text": text,
        }
        if request_id is not None:
            payload["request_id"] = request_id
        if thread_id is not None:
            payload["thread_id"] = thread_id
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = reply_to_message_id
        if parse_mode:
            payload["parse_mode"] = parse_mode
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                r = await self._client.post(
                    f"{self.base_url}/agent/v1/messages", json=payload, headers=self._headers()
                )
            except httpx.TransportError as e:
                last = e
                log.warning("publish transport error (attempt %d): %r", attempt + 1, e)
            else:
                if r.status_code == 200:
                    data = r.json()
                    if data.get("ok") is True:
                        return PublishResult("posted", data.get("message_id"), data)
                    if data.get("duplicate") is True:
                        return PublishResult("duplicate", data.get("message_id"), data)
                    raise SkynetApiError(200, str(data.get("error") or "unknown"), r.text[:300])
                if r.status_code >= 500:
                    last = SkynetApiError(r.status_code, _error_code(r), r.text[:300])
                    log.warning("publish %s (attempt %d)", last, attempt + 1)
                else:
                    raise SkynetApiError(r.status_code, _error_code(r), r.text[:300])
            if attempt < self._retries:
                await asyncio.sleep(min(2**attempt, 10))
        raise SkynetTransportError(f"publish failed after {self._retries + 1} attempts") from last


class ChatCache:
    """`GET /agent/v1/chats` per agent, refreshed every `ttl` seconds: titles for the task."""

    def __init__(self, client: SkynetClient, *, ttl: float = 300.0) -> None:
        self._client = client
        self._ttl = ttl
        self._cache: dict[str, tuple[float, dict[int, str]]] = {}

    async def titles(self, agent: str) -> dict[int, str]:
        hit = self._cache.get(agent)
        if hit and time.time() - hit[0] < self._ttl:
            return hit[1]
        try:
            chats = await self._client.chats(agent)
        except Exception as e:  # noqa: BLE001 — the title is a nicety, never a reason to fail a run
            log.warning("chats(%s): %r", agent, e)
            return hit[1] if hit else {}
        titles = {int(c["chat_id"]): str(c.get("title") or "") for c in chats if "chat_id" in c}
        self._cache[agent] = (time.time(), titles)
        return titles
