"""Tools bridge (ADR 0006): the навес-side endpoint behind the sandbox's 127.0.0.1:18779, reached
through the forwarder over a Unix socket. The agent's harness (pi + skynet_tools.js) calls it with
the run's scoped token; the bridge adds what the model must never set — `agent` from the token's
claims, the chat and the reply anchor from the run — checks an explicit chat against the agent's
allowed chats, and publishes through the same code path as the runner. The Skynet token and the
LLM key never enter the sandbox."""

from __future__ import annotations

import logging
import mimetypes
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .config import Settings
from .harness import render_parts
from .proxy import TokenMinter
from .publish import Target, publish_file, publish_parts
from .sandbox import SANDBOX_AGENT, SANDBOX_INBOX, SANDBOX_SESSION
from .scheduler import ScheduleError, Scheduler
from .skynet import (
    MAX_FILE_BYTES,
    ChatCache,
    SkynetApiError,
    SkynetClient,
    SkynetTransportError,
    file_kind,
    guess_mime,
)
from .store import Store

log = logging.getLogger("skynet_agents.bridge")

SAFE_NAME = re.compile(r"[^\w.\-]", re.UNICODE)
DEFAULT_HISTORY_LIMIT = 50


class BridgeError(Exception):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status, self.code, self.message = status, code, message or code


@dataclass(frozen=True)
class RunDirs:
    run_dir: Path  # -> /session
    agent_dir: Path  # -> /agent


class Counters:
    def __init__(self) -> None:
        self.calls: dict[str, int] = defaultdict(int)
        self.denied = 0
        self.failed = 0

    def as_dict(self) -> dict[str, Any]:
        return {"calls": dict(self.calls), "denied": self.denied, "failed": self.failed}


# -- request bodies (what the model sends; `agent` and the default chat never do) ------------


class SendMessageIn(BaseModel):
    text: str
    chat_id: int | None = None
    thread_id: int | None = None
    reply_to: int | None = None


class SendFileIn(BaseModel):
    path: str
    caption: str
    kind: str | None = None
    chat_id: int | None = None
    reply_to: int | None = None


class HistoryIn(BaseModel):
    chat_id: int | None = None
    date: str | None = None
    from_date: str | None = Field(None, alias="from")
    to: str | None = None
    user_id: int | None = None
    files_only: bool | None = None
    media_group_id: str | None = None
    limit: int | None = None
    cursor: str | None = None


class GetFileIn(BaseModel):
    file_id: str
    chat_id: int | None = None
    name: str | None = None


class SetScheduleIn(BaseModel):
    jobs: list[dict[str, Any]]  # the whole schedule, as schedule.json's "jobs"


class EmptyIn(BaseModel):
    pass


def _err(status: int, code: str, message: str = "") -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message or code}}, status_code=status)


def _safe_name(name: str, fallback: str) -> str:
    cleaned = SAFE_NAME.sub("_", Path(name).name).strip("._")
    return cleaned[:120] or fallback


class ToolBridge:
    """State of the bridge: which run is which (registered by the harness before the sandbox
    starts), what each run has sent, and counters for /stats."""

    def __init__(
        self,
        minter: TokenMinter,
        client: SkynetClient,
        store: Store,
        chats: ChatCache,
        settings: Settings,
        scheduler: Scheduler | None = None,
    ) -> None:
        self.minter, self.client, self.store, self.chats, self.settings = (
            minter,
            client,
            store,
            chats,
            settings,
        )
        self.scheduler = scheduler  # the agent's schedule lives here (get_schedule / set_schedule)
        self._runs: dict[str, RunDirs] = {}
        self._sent: dict[str, dict[str, int]] = defaultdict(lambda: {"messages": 0, "files": 0})
        self.counters = Counters()

    def register(self, exec_id: str, *, run_dir: Path, agent_dir: Path) -> None:
        self._runs[exec_id] = RunDirs(run_dir, agent_dir)

    def release(self, exec_id: str) -> None:
        self._runs.pop(exec_id, None)
        self._sent.pop(exec_id, None)

    def sent_for(self, exec_id: str) -> tuple[int, int]:
        s = self._sent.get(exec_id) or {"messages": 0, "files": 0}
        return s["messages"], s["files"]

    # -- helpers -----------------------------------------------------------------------
    async def _context(
        self, request: Request, chat_id: int | None, *, need_chat: bool = True
    ) -> dict[str, Any]:
        auth = request.headers.get("authorization", "")
        claims = self.minter.verify(auth[7:]) if auth.startswith("Bearer ") else None
        if not claims:
            self.counters.denied += 1
            raise BridgeError(401, "invalid_token", "bad or expired execution token")
        exec_id = str(claims["exec"])
        run = self._runs.get(exec_id)
        if run is None:
            self.counters.denied += 1
            raise BridgeError(403, "unknown_run", "the run is not registered at the bridge")
        agent = str(claims["agent"])
        if not need_chat:  # the schedule tools: any chat, the job names its own
            return {"exec_id": exec_id, "run": run, "claims": claims, "target": None}
        token_chat = claims.get("chat_id")
        chat = token_chat if chat_id is None else chat_id
        if chat is None:
            raise BridgeError(400, "chat_required", "no chat in this run; pass chat_id")
        if int(chat) != int(token_chat) and int(chat) not in await self.chats.titles(agent):
            self.counters.denied += 1
            raise BridgeError(403, "chat_forbidden", "the agent is not in that chat")
        return {
            "exec_id": exec_id,
            "run": run,
            "claims": claims,
            "target": Target(
                agent=agent,
                chat_id=int(chat),
                thread_id=claims.get("thread_id") if chat_id is None else None,
                request_id=claims.get("request_id") or None,
            ),
        }

    def _reply_to(self, ctx: dict[str, Any], asked: int | None) -> int | None:
        """The task's message anchors the first message of the run; later ones stand alone."""
        if asked is not None:
            return asked
        sent = self._sent[ctx["exec_id"]]
        if sent["messages"] + sent["files"]:
            return None
        claims = ctx["claims"]
        same_chat = (
            int(claims.get("chat_id")) == ctx["target"].chat_id if claims.get("chat_id") else False
        )
        return int(claims["reply_to"]) if same_chat and claims.get("reply_to") is not None else None

    def _host_path(self, run: RunDirs, path: str) -> Path:
        for prefix, base in ((SANDBOX_SESSION, run.run_dir), (SANDBOX_AGENT, run.agent_dir)):
            if path == prefix or path.startswith(prefix + "/"):
                host = (base / path[len(prefix) :].lstrip("/")).resolve()
                root = base.resolve()
                if host == root or root not in host.parents:
                    raise BridgeError(403, "path_forbidden", "the path leaves the sandbox folder")
                return host
        raise BridgeError(403, "path_forbidden", "only /session and /agent are readable")

    def _skynet_error(self, e: Exception, tool: str, ctx: dict[str, Any]) -> BridgeError:
        """The model gets the code; the operator gets a line with the run behind it."""
        if isinstance(e, SkynetApiError):
            log.warning(
                "bridge: %s -> skynet %d %s (agent=%s exec=%s)",
                tool,
                e.status,
                e.code,
                ctx["claims"]["agent"],
                ctx["exec_id"][:8],
            )
            return BridgeError(e.status, e.code)
        log.warning(
            "bridge: %s -> skynet unreachable: %r (agent=%s exec=%s)",
            tool,
            e,
            ctx["claims"]["agent"],
            ctx["exec_id"][:8],
        )
        return BridgeError(502, "skynet_unreachable", "Skynet did not answer")

    # -- the app -----------------------------------------------------------------------
    def app(self) -> FastAPI:
        app = FastAPI(title="skynet-agents-tools", docs_url=None, openapi_url=None)
        m = self.settings.max_text_chars

        @app.exception_handler(BridgeError)
        async def bridge_error(request: Request, e: BridgeError) -> JSONResponse:
            return _err(e.status, e.code, e.message)

        @app.post("/tools/send_message")
        async def send_message(request: Request, body: SendMessageIn) -> dict[str, Any]:
            self.counters.calls["send_message"] += 1
            ctx = await self._context(request, body.chat_id)
            if not body.text.strip():
                raise BridgeError(400, "text_required", "text is empty")
            results = await publish_parts(
                self.client,
                self.store,
                ctx["target"],
                render_parts(body.text, m),
                reply_to_message_id=self._reply_to(ctx, body.reply_to),
            )
            return self._reported(ctx, results, "messages")

        @app.post("/tools/send_file")
        async def send_file(request: Request, body: SendFileIn) -> dict[str, Any]:
            self.counters.calls["send_file"] += 1
            ctx = await self._context(request, body.chat_id)
            if not body.caption.strip():
                raise BridgeError(400, "caption_required", "caption is empty")
            host = self._host_path(ctx["run"], body.path)
            if not host.is_file():
                raise BridgeError(404, "file_not_found", f"{body.path} is not a file")
            data = host.read_bytes()
            if len(data) > MAX_FILE_BYTES:
                raise BridgeError(
                    413, "file_too_large", f"{len(data)} bytes, at most {MAX_FILE_BYTES}"
                )
            status = await publish_file(
                self.client,
                self.store,
                ctx["target"],
                name=host.name,
                data=data,
                kind=body.kind or file_kind(host.name),
                caption=body.caption,
                content_type=guess_mime(host.name),
                reply_to_message_id=self._reply_to(ctx, body.reply_to),
            )
            return self._reported(ctx, [status], "files")

        @app.post("/tools/get_history")
        async def get_history(request: Request, body: HistoryIn) -> dict[str, Any]:
            self.counters.calls["get_history"] += 1
            ctx = await self._context(request, body.chat_id)
            t = ctx["target"]
            try:
                return await self.client.history(
                    agent=t.agent,
                    chat_id=t.chat_id,
                    date=body.date,
                    from_date=body.from_date,
                    to_date=body.to,
                    user_id=body.user_id,
                    files_only=body.files_only,
                    media_group_id=body.media_group_id,
                    limit=min(body.limit or DEFAULT_HISTORY_LIMIT, 500),
                    cursor=body.cursor,
                )
            except (SkynetApiError, SkynetTransportError) as e:
                raise self._skynet_error(e, "get_history", ctx) from e

        @app.post("/tools/get_file")
        async def get_file(request: Request, body: GetFileIn) -> dict[str, Any]:
            self.counters.calls["get_file"] += 1
            ctx = await self._context(request, body.chat_id)
            t = ctx["target"]
            try:
                data, mime = await self.client.download_file(
                    agent=t.agent, chat_id=t.chat_id, file_id=body.file_id
                )
            except (SkynetApiError, SkynetTransportError) as e:
                raise self._skynet_error(e, "get_file", ctx) from e
            name = _safe_name(body.name or "", "file")
            if "." not in name and mime:  # unnamed photos and voice: give them their extension
                ext = mimetypes.guess_extension(mime)
                if ext:
                    name += ext
            inbox = ctx["run"].run_dir / "inbox"
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / name).write_bytes(data)
            return {
                "ok": True,
                "path": f"{SANDBOX_INBOX}/{name}",
                "size": len(data),
                "mime_type": mime,
            }

        @app.post("/tools/get_schedule")
        async def get_schedule(request: Request, body: EmptyIn) -> dict[str, Any]:
            self.counters.calls["get_schedule"] += 1
            ctx = await self._context(request, None, need_chat=False)
            if self.scheduler is None:
                raise BridgeError(404, "no_schedule", "schedules are not served by this навес")
            return self.scheduler.describe(str(ctx["claims"]["agent"]))

        @app.post("/tools/set_schedule")
        async def set_schedule(request: Request, body: SetScheduleIn) -> dict[str, Any]:
            self.counters.calls["set_schedule"] += 1
            ctx = await self._context(request, None, need_chat=False)
            if self.scheduler is None:
                raise BridgeError(404, "no_schedule", "schedules are not served by this навес")
            try:
                return await self.scheduler.replace(str(ctx["claims"]["agent"]), body.jobs)
            except ScheduleError as e:
                raise BridgeError(400, "invalid_schedule", str(e)[:1500]) from e

        @app.post("/tools/list_chats")
        async def list_chats(request: Request, body: EmptyIn) -> dict[str, Any]:
            self.counters.calls["list_chats"] += 1
            auth = request.headers.get("authorization", "")
            claims = self.minter.verify(auth[7:]) if auth.startswith("Bearer ") else None
            if not claims:
                self.counters.denied += 1
                raise BridgeError(401, "invalid_token", "bad or expired execution token")
            ctx = {"claims": claims, "exec_id": str(claims["exec"])}
            try:
                chats = await self.client.chats(str(claims["agent"]))
            except (SkynetApiError, SkynetTransportError) as e:
                raise self._skynet_error(e, "list_chats", ctx) from e
            return {"ok": True, "chats": chats}

        return app

    def _reported(self, ctx: dict[str, Any], results: list[str], kind: str) -> dict[str, Any]:
        """What the tool tells the model: the worst outcome first, then the ids."""
        sent = self._sent[ctx["exec_id"]]
        ok = [r for r in results if r != "failed"]
        sent[kind] += len(ok)
        if "failed" in results:
            self.counters.failed += 1
            rows = self.store.messages_for(ctx["target"].request_id)
            last_error = next((r["error"] for r in reversed(rows) if r["status"] == "failed"), None)
            log.warning(
                "bridge: %s failed agent=%s exec=%s chat=%s: %s",
                kind,
                ctx["claims"]["agent"],
                ctx["exec_id"][:8],
                ctx["target"].chat_id,
                last_error or "delivery_failed",
            )
            return {
                "ok": False,
                "status": "failed",
                "error": last_error or "delivery_failed",
                "hint": "the message did not reach the chat; do not repeat it blindly",
            }
        statuses = sorted(set(results))
        return {"ok": True, "status": "+".join(statuses), "count": len(results)}
