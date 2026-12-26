"""FastAPI app: POST /v1/messages (Skynet -> навес), /health, /stats; the dispatcher lives in the
lifespan. Intake per the contract: Bearer first (401), body (400), known agent (403), one task once
per request_id, 202 within seconds, the work runs asynchronously."""

from __future__ import annotations

import hmac
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .agents import AgentConfigError, AgentRegistry
from .config import Settings
from .dispatcher import Dispatcher, RunTask
from .harness import EchoHarness, Harness
from .runner import run_task
from .skynet import ChatCache, SkynetClient
from .store import Store

log = logging.getLogger("skynet_agents")


# -- intake models (docs/contracts/skynet-agent-api.md, Этап 1 and 3) ---------------------


class AttachmentIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: str
    file_id: str
    file_unique_id: str
    name: str | None = None
    mime_type: str | None = None
    size: int | None = None


class AuthorIn(BaseModel):
    model_config = ConfigDict(extra="allow")  # sender_chat_id and the like

    user_id: int | None = None
    username: str | None = None
    full_name: str | None = None


class ContextIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    quote: str | None = None
    reply_message_id: int | None = None
    reply_text: str | None = None
    reply_author: str | None = None
    media_group_id: str | None = None
    attachments: list[AttachmentIn] = Field(default_factory=list)


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    request_id: str
    agent: str
    chat_id: int
    thread_id: int | None  # required, nullable
    reply_to_message_id: int | None
    author: AuthorIn
    text: str
    context: ContextIn
    media_group_id: str | None = None
    attachments: list[AttachmentIn] = Field(default_factory=list)


def _error(status: int, code: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, **extra}, status_code=status)


def build_harness(settings: Settings) -> Harness:
    if settings.harness == "echo":
        return EchoHarness()
    raise ValueError(f"unknown harness {settings.harness!r} (echo; pi arrives in M3)")


def create_app(
    settings: Settings | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
    harness: Harness | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    store = Store(settings.data_dir / "skynet_agents.db")
    registry = AgentRegistry(settings.agents_dir, default_error_reply=settings.error_reply)
    try:
        agents = registry.load()
    except AgentConfigError as e:
        raise RuntimeError(str(e)) from e
    log.info("agents: %s", ", ".join(agents) or "(none)")
    harness = harness or build_harness(settings)
    expected = f"Bearer {settings.agents_auth_token}"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        http = http_client or httpx.AsyncClient(timeout=settings.skynet_timeout)
        client = SkynetClient(
            settings.skynet_api_url,
            settings.agents_auth_token,
            http,
            retries=settings.publish_retries,
        )
        chats = ChatCache(client)

        async def run_once(task: RunTask) -> str:
            return await run_task(
                task,
                client=client,
                store=store,
                settings=settings,
                registry=registry,
                harness=harness,
                chats=chats,
            )

        dispatcher = Dispatcher(run_once, max_concurrent=settings.max_concurrent_runs)
        app.state.dispatcher = dispatcher
        app.state.client = client
        try:
            yield
        finally:
            left = await dispatcher.drain()
            for t in left:  # accepted but never started: say so, do not leave them "running"
                store.finish_run(t.exec_id, status="dropped", error="shutdown before start")
            if http_client is None:
                await http.aclose()
            store.close()

    app = FastAPI(
        title="skynet_agents", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.store = store
    app.state.registry = registry
    app.state.settings = settings

    @app.middleware("http")
    async def bearer_first(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path == "/v1/messages":
            auth = request.headers.get("authorization", "")
            if not hmac.compare_digest(auth.encode(), expected.encode()):
                return _error(401, "unauthorized")
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid_body(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(400, "invalid_request", detail=str(exc.errors())[:300])

    @app.post("/v1/messages")
    async def intake(task: TaskIn, request: Request) -> JSONResponse:
        if registry.get(task.agent) is None:
            return _error(403, "agent_forbidden")
        run = RunTask(
            request_id=task.request_id,
            agent=task.agent,
            chat_id=task.chat_id,
            thread_id=task.thread_id,
            reply_to_message_id=task.reply_to_message_id,
            author=task.author.model_dump(),
            text=task.text,
            context=task.context.model_dump(),
            attachments=[a.model_dump() for a in task.attachments],
            media_group_id=task.media_group_id,
            started=time.time(),
        )
        claimed = store.claim_request(
            request_id=task.request_id,
            exec_id=run.exec_id,
            agent=task.agent,
            chat_id=task.chat_id,
            thread_id=task.thread_id,
            source="webhook",
            started=run.started,
        )
        if not claimed:  # the same task again: accepted once, no second run
            log.info("request %s repeated: 202 without a new run", task.request_id)
            return JSONResponse({"request_id": task.request_id}, status_code=202)
        request.app.state.dispatcher.enqueue(run)
        return JSONResponse({"request_id": task.request_id}, status_code=202)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "agents": sorted(a.agent_id for a in registry.all())}

    @app.get("/stats")
    async def stats(request: Request) -> dict[str, Any]:
        dispatcher: Dispatcher = request.app.state.dispatcher
        return {
            "agents": sorted(a.agent_id for a in registry.all()),
            "runs": store.runs_by_status(),
            "messages_out": store.messages_by_status(),
            "errors": store.recent_errors(),
            "queue": dispatcher.queues(),
            "active": dispatcher.active,
            "harness": harness.name,
        }

    return app
