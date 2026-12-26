"""Mock Skynet: the agents API of docs/contracts/skynet-agent-api.md as an in-process ASGI app —
for the tests (httpx.ASGITransport) and for scripts/mock_skynet.py (a real port, `just smoke`).
Chats, text and file publishing in the contract's order (bearer -> validate -> reserve -> deliver),
history with filters and cursor, file download, debug endpoints (/__mock/*) and fault injection.
Not part of the навес."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

MAX_TEXT = 16_000
MAX_CAPTION = 1023
MAX_FILE = 10 * 1024 * 1024  # 10 MiB
MAX_PAGE = 500
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _err(status: int, code: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code}, status_code=status)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass
class Part:
    name: str
    filename: str | None
    content_type: str | None
    data: bytes


def parse_multipart(body: bytes, content_type: str) -> dict[str, Part]:
    """Just enough of multipart/form-data for the contract's file publication (metadata + file)."""
    m = re.search(r'boundary="?([^";]+)"?', content_type or "")
    if not m:
        return {}
    boundary = b"--" + m.group(1).encode()
    parts: dict[str, Part] = {}
    for chunk in body.split(boundary):
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        if not chunk or chunk == b"--":
            continue
        head, _, data = chunk.partition(b"\r\n\r\n")
        name = filename = ctype = None
        for line in head.decode("utf-8", "replace").split("\r\n"):
            key, _, value = line.partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "content-disposition":
                nm = re.search(r'name="([^"]*)"', value)
                fn = re.search(r'filename="([^"]*)"', value)
                name = nm.group(1) if nm else None
                filename = fn.group(1) if fn else None
            elif key == "content-type":
                ctype = value
        if name:
            parts[name] = Part(name, filename, ctype, data)
    return parts


class MockSkynet:
    """State and handlers of the mock. `chats`: agent -> allowed groups; `archive`: chat_id ->
    messages in the contract's archive shape (seeded, then grown by publishing); `files`: file_id ->
    registered file for a chat. Fault injection: `next_responses` (per delivery, tests),
    `fail_first`, `fail_chats`, `reject_html`, `latency` (also over POST /__mock/script)."""

    def __init__(
        self,
        *,
        token: str,
        chats: dict[str, list[dict[str, Any]]] | None = None,
        history: dict[int, list[dict[str, Any]]] | None = None,
        files: dict[str, dict[str, Any]] | None = None,
        files_dir: Path | None = None,
        on_publish: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.token = token
        self.chats: dict[str, list[dict[str, Any]]] = {a: list(c) for a, c in (chats or {}).items()}
        self.archive: dict[int, list[dict[str, Any]]] = {
            int(c): list(m) for c, m in (history or {}).items()
        }
        self.files: dict[str, dict[str, Any]] = dict(files or {})
        self.files_dir = files_dir
        self.on_publish = on_publish
        self.published: list[dict[str, Any]] = []  # what got 200 ok
        self.requests: list[httpx.Request] = []
        self.next_responses: list[httpx.Response | Exception] = []
        self.fail_first = 0
        self.fail_chats = 0  # the next N chats calls raise (as if Skynet were unreachable)
        self.reject_html = False
        self.latency = 0.0
        self._reserved: set[tuple[str, str]] = set()
        self._next_file_id = 1

    # -- helpers -----------------------------------------------------------------------
    def app(self) -> Starlette:
        return Starlette(
            routes=[
                Route("/agent/v1/chats", self.chats_handler),
                Route("/agent/v1/messages", self.publish_handler, methods=["POST"]),
                Route("/agent/v1/history", self.history_handler),
                Route("/agent/v1/files/{file_id}", self.file_handler),
                Route("/__mock/health", self.debug_health),
                Route("/__mock/messages", self.debug_messages),
                Route("/__mock/archive", self.debug_archive),
                Route("/__mock/script", self.debug_script, methods=["GET", "POST"]),
            ]
        )

    def chat_allowed(self, agent: str, chat_id: int) -> bool:
        return any(int(c["chat_id"]) == int(chat_id) for c in self.chats.get(agent, []))

    def bodies(self) -> list[dict[str, Any]]:
        """JSON bodies of the POSTs seen (text publications)."""
        return [
            json.loads(r.content)
            for r in self.requests
            if r.method == "POST" and r.content[:1] == b"{"
        ]

    async def _record(self, request: Request) -> bytes:
        body = await request.body()
        url = httpx.URL(f"http://mock{request.url.path}?{request.url.query}")
        self.requests.append(
            httpx.Request(request.method, url, headers=dict(request.headers), content=body)
        )
        return body

    def _auth(self, request: Request) -> bool:
        got = request.headers.get("authorization", "").encode()
        return hmac.compare_digest(got, f"Bearer {self.token}".encode())

    def _agent_chat(self, agent: Any, chat_id: Any) -> JSONResponse | None:
        if agent not in self.chats:
            return _err(403, "agent_forbidden")
        if not _is_int(chat_id) or not self.chat_allowed(agent, chat_id):
            return _err(403, "chat_forbidden")
        return None

    # -- agents API --------------------------------------------------------------------
    async def chats_handler(self, request: Request) -> Response:
        await self._record(request)
        if not self._auth(request):
            return _err(401, "unauthorized")
        agent = request.query_params.get("agent")
        if self.fail_chats > 0:
            self.fail_chats -= 1
            raise httpx.ConnectError("mock: chats unreachable")
        if agent not in self.chats:
            return _err(403, "agent_forbidden")
        return JSONResponse({"chats": self.chats[agent]})

    async def publish_handler(self, request: Request) -> Response:
        body = await self._record(request)
        if not self._auth(request):
            return _err(401, "unauthorized")
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            return await self._publish_file(request, body)
        try:
            data = json.loads(body)
        except ValueError:
            return _err(400, "invalid_request")
        if not isinstance(data, dict):
            return _err(400, "invalid_request")
        refused = self._agent_chat(data.get("agent"), data.get("chat_id"))
        if refused:
            return refused
        for key in ("message_id", "text"):
            if not isinstance(data.get(key), str) or not data[key]:
                return _err(400, "invalid_request")
        if len(data["text"]) > MAX_TEXT:
            return _err(400, "text_too_long")
        parse_mode = data.get("parse_mode")
        if parse_mode not in (None, "html"):
            return _err(400, "invalid_request")
        if parse_mode == "html" and self.reject_html:
            return _err(400, "invalid_request")
        return await self._deliver(data, text=data["text"])

    async def _publish_file(self, request: Request, body: bytes) -> Response:
        parts = parse_multipart(body, request.headers.get("content-type", ""))
        meta, file = parts.get("metadata"), parts.get("file")
        if meta is None or file is None:
            return _err(400, "invalid_request")
        try:
            data = json.loads(meta.data)
        except ValueError:
            return _err(400, "invalid_request")
        if not isinstance(data, dict):
            return _err(400, "invalid_request")
        refused = self._agent_chat(data.get("agent"), data.get("chat_id"))
        if refused:
            return refused
        if not isinstance(data.get("message_id"), str) or not data["message_id"]:
            return _err(400, "invalid_request")
        kind, caption = data.get("kind"), data.get("caption")
        if kind not in ("document", "photo") or not isinstance(caption, str) or not caption.strip():
            return _err(400, "invalid_request")
        if len(caption) > MAX_CAPTION:
            return _err(400, "invalid_request")
        if len(file.data) > MAX_FILE:
            return _err(413, "file_too_large")
        return await self._deliver(data, text=caption, file=file, kind=kind)

    async def _deliver(
        self,
        data: dict[str, Any],
        *,
        text: str,
        file: Part | None = None,
        kind: str | None = None,
    ) -> Response:
        scripted = self.next_responses[0] if self.next_responses else None
        if isinstance(scripted, httpx.Response) and scripted.status_code < 500:
            self.next_responses.pop(0)  # refused before any reservation
            return Response(scripted.content, status_code=scripted.status_code)
        key = (data["agent"], data["message_id"])
        if key in self._reserved:
            return JSONResponse({"ok": False, "duplicate": True})
        self._reserved.add(key)
        if self.latency:
            await asyncio.sleep(self.latency)
        if scripted is not None:
            self.next_responses.pop(0)
            if isinstance(scripted, Exception):
                self._reserved.discard(key)  # the request never reached Skynet
                raise scripted
            return Response(scripted.content, status_code=scripted.status_code)
        if self.fail_first > 0:
            self.fail_first -= 1
            return _err(500, "delivery_failed")
        chat_id = data["chat_id"]
        self.published.append(data)
        telegram_id = 699 + len(self.published)
        attachments: list[dict[str, Any]] = []
        if file is not None:
            file_id = f"mockfile{self._next_file_id}"
            self._next_file_id += 1
            self.files[file_id] = {"chat_id": chat_id, "data": file.data, "mime": file.content_type}
            if self.files_dir:
                self.files_dir.mkdir(parents=True, exist_ok=True)
                (self.files_dir / file_id).write_bytes(file.data)
            attachments.append(
                {
                    "type": kind,
                    "file_id": file_id,
                    "file_unique_id": file_id + "u",
                    "name": file.filename,
                    "mime_type": file.content_type,
                    "size": len(file.data),
                }
            )
        self.archive.setdefault(chat_id, []).append(
            {
                "message_id": telegram_id,
                "date": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "edited_at": None,
                "thread_id": data.get("thread_id"),
                "author": {"user_id": None, "username": None, "full_name": data["agent"]},
                "text": text,
                "reply_to_message_id": data.get("reply_to_message_id"),
                "media_group_id": None,
                "attachments": attachments,
            }
        )
        if self.on_publish:
            self.on_publish(
                {
                    "ts": time.time(),
                    "metadata": data,
                    "telegram_message_id": telegram_id,
                    "file": {"name": file.filename, "size": len(file.data)} if file else None,
                }
            )
        return JSONResponse({"ok": True, "message_id": telegram_id, "chat_id": chat_id})

    async def history_handler(self, request: Request) -> Response:
        await self._record(request)
        if not self._auth(request):
            return _err(401, "unauthorized")
        q = request.query_params
        agent, raw_chat = q.get("agent"), q.get("chat_id")
        try:
            chat_id = int(raw_chat) if raw_chat is not None else 0
        except ValueError:
            chat_id = -1
        refused = self._agent_chat(agent, chat_id)
        if refused:
            return refused
        date, start, end = q.get("date"), q.get("from"), q.get("to")
        if (date and (start or end)) or any(
            d and not _DATE.fullmatch(d) for d in (date, start, end)
        ):
            return _err(400, "invalid_request")
        user_id = q.get("user_id")
        try:
            user = int(user_id) if user_id else None
        except ValueError:
            return _err(400, "invalid_request")
        try:
            limit = int(q.get("limit", "100"))
            offset = (
                int(base64.urlsafe_b64decode(q.get("cursor", "").encode()))
                if q.get("cursor")
                else 0
            )
        except ValueError:
            return _err(400, "invalid_request")
        if not 1 <= limit <= MAX_PAGE or offset < 0:
            return _err(400, "invalid_request")
        files_only = q.get("files_only") in ("true", "1")
        media_group = q.get("media_group_id")

        def keep(m: dict[str, Any]) -> bool:
            day = str(m.get("date", ""))[:10]
            if start and day < start or end and day >= end or date and day != date:
                return False
            if user is not None and (m.get("author") or {}).get("user_id") != user:
                return False
            if files_only and not m.get("attachments"):
                return False
            if media_group and m.get("media_group_id") != media_group:
                return False
            return True

        rows = sorted(self.archive.get(chat_id, []), key=lambda m: (m["date"], m["message_id"]))
        selected = [m for m in rows if keep(m)]
        page = selected[offset : offset + limit]
        nxt = (
            base64.urlsafe_b64encode(str(offset + limit).encode()).decode()
            if offset + limit < len(selected)
            else None
        )
        return JSONResponse({"chat_id": chat_id, "messages": page, "next_cursor": nxt})

    async def file_handler(self, request: Request) -> Response:
        await self._record(request)
        if not self._auth(request):
            return _err(401, "unauthorized")
        q = request.query_params
        try:
            chat_id = int(q.get("chat_id") or "")
        except ValueError:
            chat_id = -1
        refused = self._agent_chat(q.get("agent"), chat_id)
        if refused:
            return refused
        file_id = request.path_params["file_id"]
        info = self.files.get(file_id)
        if not info or info["chat_id"] != chat_id:
            return _err(403, "file_forbidden")
        data = info.get("data")
        if data is None:
            return _err(404, "file_unavailable")
        if len(data) > MAX_FILE:
            return _err(413, "file_too_large")
        return Response(data, media_type=info.get("mime") or "application/octet-stream")

    # -- debug (not part of the contract) ----------------------------------------------
    async def debug_health(self, request: Request) -> Response:
        return JSONResponse({"ok": True, "mock": "skynet"})

    async def debug_messages(self, request: Request) -> Response:
        return JSONResponse({"published": self.published, "requests": len(self.requests)})

    async def debug_archive(self, request: Request) -> Response:
        chat = int(request.query_params.get("chat_id", "0"))
        return JSONResponse({"chat_id": chat, "messages": self.archive.get(chat, [])})

    async def debug_script(self, request: Request) -> Response:
        if request.method == "POST":
            body = await request.json()
            for key in ("fail_first", "fail_chats", "reject_html", "latency"):
                if key in body:
                    setattr(self, key, body[key])
            if body.get("clear_reserved"):
                self._reserved.clear()
        return JSONResponse(self.script())

    def script(self) -> dict[str, Any]:
        return {
            "fail_first": self.fail_first,
            "fail_chats": self.fail_chats,
            "reject_html": self.reject_html,
            "latency": self.latency,
        }
