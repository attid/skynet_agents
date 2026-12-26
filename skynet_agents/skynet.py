"""Skynet agents API client (docs/contracts/skynet-agent-api.md): chats, text and file publishing,
history, file download — with the contract's retry rules. Never logs the token."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

log = logging.getLogger("skynet_agents.skynet")

MAX_FILE_BYTES = 10 * 1024 * 1024  # the contract's limit per file, both ways
MAX_CAPTION_CHARS = 1023
PHOTO_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})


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


def file_kind(name: str) -> str:
    """document | photo for the contract: a photo is a jpeg or png, everything else a document."""
    return "photo" if Path(name).suffix.lower() in PHOTO_EXTENSIONS else "document"


def guess_mime(name: str) -> str | None:
    return mimetypes.guess_type(name)[0]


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

    # -- reads -----------------------------------------------------------------------
    async def history(
        self,
        *,
        agent: str,
        chat_id: int,
        date: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        user_id: int | None = None,
        files_only: bool | None = None,
        media_group_id: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """`GET /agent/v1/history` (contract, Этап 2): dates YYYY-MM-DD in UTC, `from` inclusive,
        `to` exclusive; returns `{chat_id, messages[], next_cursor}`."""
        params: dict[str, Any] = {"agent": agent, "chat_id": chat_id}
        for key, value in (
            ("date", date),
            ("from", from_date),
            ("to", to_date),
            ("user_id", user_id),
            ("files_only", files_only),
            ("media_group_id", media_group_id),
            ("limit", limit),
            ("cursor", cursor),
        ):
            if value is not None:
                params[key] = str(value).lower() if isinstance(value, bool) else value
        try:
            r = await self._client.get(
                f"{self.base_url}/agent/v1/history", params=params, headers=self._headers()
            )
        except httpx.TransportError as e:
            raise SkynetTransportError(f"history: {e!r}") from e
        if r.status_code != 200:
            raise SkynetApiError(r.status_code, _error_code(r), r.text[:300])
        data = r.json()
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            raise SkynetApiError(200, "invalid_response", r.text[:300])
        return data

    async def download_file(
        self, *, agent: str, chat_id: int, file_id: str, max_bytes: int = MAX_FILE_BYTES
    ) -> tuple[bytes, str | None]:
        """`GET /agent/v1/files/{file_id}` -> (bytes, mime). 403 file_forbidden, 404
        file_unavailable, 413 file_too_large come as SkynetApiError."""
        segment = quote(file_id, safe="")  # one path segment, no matter the id
        try:
            r = await self._client.get(
                f"{self.base_url}/agent/v1/files/{segment}",
                params={"agent": agent, "chat_id": chat_id},
                headers=self._headers(),
            )
        except httpx.TransportError as e:
            raise SkynetTransportError(f"file: {e!r}") from e
        if r.status_code != 200:
            raise SkynetApiError(r.status_code, _error_code(r), r.text[:300])
        if len(r.content) > max_bytes:
            raise SkynetApiError(413, "file_too_large")
        return r.content, (r.headers.get("content-type") or "").split(";")[0] or None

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

        async def send() -> httpx.Response:
            return await self._client.post(
                f"{self.base_url}/agent/v1/messages", json=payload, headers=self._headers()
            )

        return await self._deliver(send, message_id)

    async def publish_file(
        self,
        *,
        agent: str,
        message_id: str,
        chat_id: int,
        filename: str,
        data: bytes,
        kind: str,
        caption: str,
        content_type: str | None = None,
        request_id: str | None = None,
        thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        parse_mode: str | None = None,
    ) -> PublishResult:
        """`POST /agent/v1/messages` multipart (contract, Этап 3): part `metadata` (JSON) + part
        `file` (bytes). Same dedup and retry rules as text. The caption must be non-empty and at
        most 1023 characters; one file per request."""
        if not caption.strip():
            raise ValueError("caption is required")
        if len(caption) > MAX_CAPTION_CHARS:
            raise ValueError(f"caption is {len(caption)} characters, at most {MAX_CAPTION_CHARS}")
        if len(data) > MAX_FILE_BYTES:
            raise ValueError(f"file is {len(data)} bytes, at most {MAX_FILE_BYTES}")
        metadata: dict[str, Any] = {
            "agent": agent,
            "message_id": message_id,
            "chat_id": chat_id,
            "kind": kind,
            "caption": caption,
        }
        if request_id is not None:
            metadata["request_id"] = request_id
        if thread_id is not None:
            metadata["thread_id"] = thread_id
        if reply_to_message_id is not None:
            metadata["reply_to_message_id"] = reply_to_message_id
        if parse_mode:
            metadata["parse_mode"] = parse_mode
        files = {
            "metadata": (None, json.dumps(metadata, ensure_ascii=False), "application/json"),
            "file": (Path(filename).name, data, content_type or guess_mime(filename)),
        }
        headers = self._headers()

        async def send() -> httpx.Response:
            return await self._client.post(
                f"{self.base_url}/agent/v1/messages", files=files, headers=headers
            )

        return await self._deliver(send, message_id)

    async def _deliver(
        self, send: Callable[[], Awaitable[httpx.Response]], message_id: str
    ) -> PublishResult:
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                r = await send()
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
        raise SkynetTransportError(
            f"publish of {message_id} failed after {self._retries + 1} attempts"
        ) from last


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
