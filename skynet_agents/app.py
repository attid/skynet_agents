"""FastAPI app: POST /v1/messages (Skynet -> навес), /health, /stats; the dispatcher, the LLM proxy,
the egress proxy and the tools bridge live in the lifespan. Intake per the contract: Bearer first
(401), body (400), known agent (403), one task once per request_id, 202 within seconds, work runs
asynchronously. Run artifacts and archived sessions are pruned daily (docs/spec.md §4.9)."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .agents import AgentConfigError, AgentRegistry
from .bridge import ToolBridge
from .config import Settings
from .dispatcher import Dispatcher, RunTask
from .egress import EgressProxy
from .git_sync import GitSync
from .harness import EchoHarness, Harness
from .pi import PiHarness
from .probe import ProbeHarness
from .proxy import TokenMinter, create_proxy_app, make_upstream_client
from .runner import run_task
from .scheduler import Scheduler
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


def build_harness(
    settings: Settings,
    minter: TokenMinter,
    *,
    uds_llm: Path | None,
    uds_net: Path | None,
    uds_tools: Path | None = None,
    bridge: ToolBridge | None = None,
    probe_api: str | None = None,
) -> Harness:
    """The harness behind the `Harness` interface (ADR 0001). echo needs nothing; probe and pi
    need the proxy socket and bwrap; pi also needs the tools bridge and a pi installation —
    missing pieces stop the навес at startup, never a run without them."""
    if settings.harness == "echo":
        return EchoHarness()
    if settings.harness == "probe":
        if not uds_llm:
            raise RuntimeError("the probe harness needs PROXY_UDS (the LLM proxy socket)")
        return ProbeHarness(
            settings,
            minter,
            uds_llm=uds_llm,
            uds_net=uds_net,
            api=probe_api or settings.listen_api,
        )
    if settings.harness == "pi":
        if not uds_llm or not uds_tools or bridge is None:
            raise RuntimeError("the pi harness needs PROXY_UDS and the tools bridge")
        node, cli = settings.pi_runtime()
        log.info("pi harness: node %s, cli %s", node, cli)
        return PiHarness(
            settings,
            minter,
            bridge,
            uds_llm=uds_llm,
            uds_net=uds_net,
            uds_tools=uds_tools,
            node=node,
            cli=cli,
        )
    raise ValueError(f"unknown harness {settings.harness!r} (echo | probe | pi)")


def prune_artifacts(data_dir: Path, days: int, *, now: float | None = None) -> dict[str, int]:
    """Retention (docs/spec.md §4.9): run directories and archived sessions older than `days` are
    deleted. Live sessions and the database stay."""
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    removed = {"runs": 0, "sessions": 0}

    def _old(path: Path) -> bool:
        try:  # by the newest file inside: the directory itself is touched by its neighbours
            files = [f.stat().st_mtime for f in path.rglob("*") if f.is_file()]
            newest = max(files) if files else path.stat().st_mtime
        except OSError:
            return False
        return newest < cutoff

    runs = data_dir / "runs"
    if runs.is_dir():
        for d in runs.iterdir():
            if d.is_dir() and _old(d):
                shutil.rmtree(d, ignore_errors=True)
                removed["runs"] += 1
    for archive in (data_dir / "sessions").glob("*/archive"):
        if not archive.is_dir():
            continue
        for f in archive.iterdir():
            if f.is_file():
                try:
                    old = f.stat().st_mtime < cutoff
                except OSError:
                    old = False
                if old:
                    f.unlink(missing_ok=True)
                    removed["sessions"] += 1
    return removed


def _server_died(name: str) -> Callable[[asyncio.Task[None]], None]:
    """A proxy server that stops on its own is the last thing to go unnoticed: every run fails
    after it, with a symptom but no cause. Say it, with the exception."""

    def _done(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(
                "%s: the server stopped on its own: %r — runs will fail until restart", name, exc
            )

    return _done


async def retention_loop(data_dir: Path, days: int, interval: float = 86400.0) -> None:
    """Retention once a day; an error is written and the clock keeps going."""
    while True:
        await asyncio.sleep(interval)
        try:
            removed = prune_artifacts(data_dir, days)
            if removed["runs"] or removed["sessions"]:
                log.info("retention: removed %s", removed)
        except Exception:  # noqa: BLE001
            log.exception("retention failed: will try again next time")


async def _serve_proxy(app: Any, uds: Path) -> tuple[asyncio.Task[None], uvicorn.Server]:
    """Serve an app on a Unix socket; without the socket there is no навес: fail at startup with
    the cause, never continue into runs that cannot work."""
    if uds.exists():
        uds.unlink()
    uds.parent.mkdir(parents=True, exist_ok=True)
    cfg = uvicorn.Config(app, uds=str(uds), log_level="warning", lifespan="off", access_log=False)
    server = uvicorn.Server(cfg)
    task = asyncio.create_task(server.serve(), name=f"serve:{uds.name}")
    for _ in range(100):  # up to 5 s: the socket, or the server dying
        if uds.exists() or task.done():
            break
        await asyncio.sleep(0.05)
    if not uds.exists():
        exc: BaseException | None = None
        if task.done():
            try:
                task.result()
            except BaseException as e:  # noqa: BLE001 — reported below
                exc = e
        else:
            server.should_exit = True
            await asyncio.wait_for(task, 10)
        raise RuntimeError(
            f"cannot serve {uds}: the server did not start ({exc or 'no socket in 5 s'})"
        ) from exc
    task.add_done_callback(_server_died(str(uds)))
    os.chmod(uds, 0o660)
    return task, server


def create_app(
    settings: Settings | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
    harness: Harness | None = None,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    store = Store(settings.data_dir / "skynet_agents.db")
    registry = AgentRegistry(
        settings.agents_dir,
        default_error_reply=settings.error_reply,
        default_memory_max_lines=settings.memory_max_lines,
    )
    try:
        agents = registry.load()
    except AgentConfigError as e:
        raise RuntimeError(str(e)) from e
    log.info("agents: %s", ", ".join(agents) or "(none)")
    expected = f"Bearer {settings.agents_auth_token}"
    uds = Path(settings.proxy_uds) if settings.proxy_uds else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.needs_sandbox() and uds is None:
            raise RuntimeError(
                f"harness {settings.harness!r} needs PROXY_UDS: no run without the proxy"
            )
        minter = TokenMinter()
        http = http_client or httpx.AsyncClient(timeout=settings.skynet_timeout)
        client = SkynetClient(
            settings.skynet_api_url,
            settings.agents_auth_token,
            http,
            retries=settings.publish_retries,
        )
        chats = ChatCache(client)
        proxy_task = proxy_server = upstream = egress = None
        bridge_task = bridge_server = bridge = None
        if uds is not None:  # the proxy first: the sandbox needs its socket
            if not (settings.llm_base_url and settings.llm_api_key and settings.llm_models):
                raise RuntimeError(
                    "PROXY_UDS needs LLM_BASE_URL, LLM_API_KEY and LLM_MODELS in .env"
                )
            upstream = make_upstream_client(settings, upstream_transport)
            proxy_app = create_proxy_app(settings, store, minter, upstream)
            proxy_task, proxy_server = await _serve_proxy(proxy_app, uds)
            log.info(
                "llm proxy on %s -> %s (models: %s)",
                uds,
                settings.llm_base_url,
                settings.llm_models,
            )
        uds_net = settings.egress_uds
        if (
            uds_net is not None and settings.needs_sandbox()
        ):  # internet for the sandbox, internal denied
            egress = EgressProxy(uds_net, ingress_host=settings.egress_ingress_host or None)
            await egress.serve()
        scheduler = Scheduler(
            registry, chats, grace_s=settings.schedule_grace_s, tick_s=settings.schedule_tick_s
        )
        if settings.harness == "pi":  # the tools bridge (ADR 0006) on its own socket
            if uds is None:
                raise RuntimeError("the pi harness needs PROXY_UDS")
            bridge = ToolBridge(minter, client, store, chats, settings, scheduler)
            bridge_task, bridge_server = await _serve_proxy(bridge.app(), settings.tools_uds)
            log.info("tools bridge on %s", settings.tools_uds)
        run_harness = harness or build_harness(
            settings,
            minter,
            uds_llm=uds,
            uds_net=egress.uds if egress else None,
            uds_tools=settings.tools_uds if bridge else None,
            bridge=bridge,
        )
        pruned = prune_artifacts(settings.data_dir, settings.run_retention_days)
        if pruned["runs"] or pruned["sessions"]:
            log.info("retention: removed %s", pruned)

        daily_task = asyncio.create_task(
            retention_loop(settings.data_dir, settings.run_retention_days), name="retention"
        )

        git = GitSync(settings)
        await git.probe()  # off, or where the repository and its remote are
        log.info("memory sync: %s (%s)", "on" if git.enabled else "off", git.reason)

        async def run_once(task: RunTask) -> str:
            return await run_task(
                task,
                client=client,
                store=store,
                settings=settings,
                registry=registry,
                harness=run_harness,
                chats=chats,
                git=git,
                extra_notes=scheduler.notes_for(task.agent),
            )

        async def fire(task: RunTask) -> None:
            """A due schedule job becomes a run like any other, once per occurrence."""
            if store.claim_request(
                request_id=task.key,
                exec_id=task.exec_id,
                agent=task.agent,
                chat_id=task.chat_id,
                thread_id=task.thread_id,
                source="schedule",
                started=task.started,
            ):
                log.info("schedule: agent=%s fires %s", task.agent, task.key)
                dispatcher.enqueue(task)

        dispatcher = Dispatcher(run_once, max_concurrent=settings.max_concurrent_runs)
        app.state.fire = fire
        schedule_task = asyncio.create_task(scheduler.run_forever(fire), name="schedule")
        app.state.dispatcher = dispatcher
        app.state.client = client
        app.state.egress = egress
        app.state.harness = run_harness
        app.state.bridge = bridge
        app.state.git = git
        app.state.scheduler = scheduler
        try:
            yield
        finally:
            left = await dispatcher.drain()
            for t in left:  # accepted but never started: say so, do not leave them "running"
                store.finish_run(t.exec_id, status="dropped", error="shutdown before start")
            daily_task.cancel()
            schedule_task.cancel()
            if bridge_server is not None:
                bridge_server.should_exit = True
                await bridge_task
            if egress is not None:
                await egress.stop()
            if proxy_server is not None:
                proxy_server.should_exit = True
                await proxy_task
            if upstream is not None:
                await upstream.aclose()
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
        egress: EgressProxy | None = getattr(request.app.state, "egress", None)
        bridge: ToolBridge | None = getattr(request.app.state, "bridge", None)
        git: GitSync | None = getattr(request.app.state, "git", None)
        scheduler: Scheduler | None = getattr(request.app.state, "scheduler", None)
        return {
            "agents": sorted(a.agent_id for a in registry.all()),
            "runs": store.runs_by_status(),
            "messages_out": store.messages_by_status(),
            "usage": store.usage_totals(),
            "errors": store.recent_errors(),
            "queue": dispatcher.queues(),
            "active": dispatcher.active,
            "harness": getattr(request.app.state, "harness", None).name,
            "egress": egress.counters.as_dict() if egress else None,
            "tools": bridge.counters.as_dict() if bridge else None,
            "git": await git.status() if git else None,
            "schedule": scheduler.status() if scheduler else None,
        }

    return app
