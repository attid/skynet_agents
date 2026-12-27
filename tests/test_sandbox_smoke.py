"""The real bubble on this host (`just smoke-sandbox`): the probe inside bwrap -> forwarder -> LLM
proxy -> the mock router; egress denies loopback; the whole навес answers with the probe's report.
Needs bwrap; without it the tests are skipped and `just smoke-sandbox` fails at its own check.
The `pi` tests (`just smoke-pi`) run the real pi inside the bubble: answer through the proxy, a
message through the tools bridge, a session that continues, the whole навес — skipped without pi."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from skynet_agents.app import create_app
from skynet_agents.bridge import ToolBridge
from skynet_agents.config import Settings, default_runtime_paths, discover_pi_package_dir
from skynet_agents.egress import EgressProxy
from skynet_agents.harness import HarnessInput, HarnessLimit, format_task
from skynet_agents.pi import PiHarness
from skynet_agents.probe import ProbeHarness
from skynet_agents.proxy import TokenMinter, create_proxy_app, make_upstream_client
from skynet_agents.skynet import ChatCache, SkynetClient
from skynet_agents.store import Store

from .conftest import TOKEN, FakeSkynet, make_task, run_async, running, settle

pytestmark = pytest.mark.sandbox


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def upstream() -> Any:
    from skynet_agents.testing import mock_upstream_app  # the mock router as an ASGI app

    return mock_upstream_app


@pytest.fixture
def sandbox_settings(tmp_path: Path, agents_dir: Path) -> Settings:
    return Settings(
        agents_auth_token=TOKEN,
        skynet_api_url="http://skynet.test",
        data_dir=tmp_path / "data",
        agents_dir=agents_dir,
        publish_retries=1,
        run_timeout=120,
        harness="probe",
        llm_base_url="http://mock-upstream/v1",
        llm_api_key="UPSTREAM-KEY",
        llm_models=("mock-a", "mock-b"),
        proxy_uds=str(tmp_path / "run" / "proxy.sock"),
        egress_quota_mb=50,
        tmpfs_mb=256,
    )


@run_async
async def test_probe_inside_the_bubble(
    sandbox_settings: Settings, upstream: Any, tmp_path: Path
) -> None:
    if not shutil.which("bwrap"):
        pytest.skip("bwrap (bubblewrap) is not installed")
    s = sandbox_settings
    store = Store(s.data_dir / "db.sqlite")
    minter = TokenMinter()
    upstream_http = make_upstream_client(s, httpx.ASGITransport(app=upstream))
    proxy = create_proxy_app(s, store, minter, upstream_http)
    uds = Path(s.proxy_uds)
    server_task, server = await _serve(proxy, uds)
    egress = EgressProxy(s.egress_uds)  # type: ignore[arg-type]
    await egress.serve()
    try:
        harness = ProbeHarness(
            s,
            minter,
            uds_llm=uds,
            uds_net=egress.uds,
            api="127.0.0.1:9",
            loop="127.0.0.1:9",
        )
        from skynet_agents.agents import AgentConfig
        from skynet_agents.harness import HarnessInput

        agent = AgentConfig("alpha", "Альфа", "UTC", "x", s.agents_dir / "alpha", {})
        run_dir = s.data_dir / "runs" / "e1"
        run_dir.mkdir(parents=True)
        inp = HarnessInput(
            agent=agent,  # type: ignore[arg-type]
            request_id="r1",
            chat_id=-1,
            thread_id=None,
            reply_to_message_id=None,
            author={"user_id": 123},
            text="проверь",
            context={},
            attachments=[],
            media_group_id=None,
            chat_title=None,
            source="webhook",
            workdir=run_dir / "work",
            run_dir=run_dir,
            exec_id="e1",
            user="123",
        )
        out = await harness.run(inp)
        report = json.loads(out.text)
        assert report["ok"] is True, report
        checks = report["checks"]
        assert checks["env_no_secrets"] and checks["env_token"]
        assert checks["agent_rw"] and checks["session_rw"] and checks["usr_ro"]
        assert checks["host_paths_absent"] and checks["no_host_dirs"]
        assert checks["api_unreachable"] and checks["no_direct_internet"]
        assert checks["egress_denies_loopback"]
        assert checks["llm_models"] and checks["llm_completion"]
        assert "agent" in checks["root"] and "session" in checks["root"]
        assert checks["tmp_mb"] <= 256 and checks["cpu_time_limit_s"] == 120
        # the proxy recorded the probe's call for this run and this user
        totals = store.usage_totals()
        assert totals and totals[0]["status"] == "ok"
        assert store.exec_spend("e1")[0] == 1
        # the egress counter saw the denied loopback attempt
        assert egress.counters.denied >= 1
        # the token is not on the recorded command line
        assert "v1." not in (run_dir / "bwrap.argv").read_text()
    finally:
        await egress.stop()
        server.should_exit = True
        await server_task
        await upstream_http.aclose()


async def _serve(app: Any, uds: Path) -> Any:
    import uvicorn

    if uds.exists():
        uds.unlink()
    uds.parent.mkdir(parents=True, exist_ok=True)
    cfg = uvicorn.Config(app, uds=str(uds), log_level="warning", lifespan="off", access_log=False)
    server = uvicorn.Server(cfg)
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if uds.exists():
            break
        await asyncio.sleep(0.05)
    return task, server


@run_async
async def test_whole_naves_with_the_bubble(
    sandbox_settings: Settings, upstream: Any, fake: FakeSkynet
) -> None:
    """Intake -> run -> the probe in bwrap -> its report published to the (mock) chat."""
    if not shutil.which("bwrap"):
        pytest.skip("bwrap (bubblewrap) is not installed")
    s = sandbox_settings
    fake.chats["alpha"] = [{"chat_id": -1001800264199, "title": "USDM"}]
    app = create_app(
        s,
        http_client=httpx.AsyncClient(transport=fake.transport()),
        upstream_transport=httpx.ASGITransport(app=upstream),
    )
    async with running(app) as c:
        assert (
            await c.post("/v1/messages", json=_body(), headers={"Authorization": f"Bearer {TOKEN}"})
        ).status_code == 202
        for _ in range(600):
            if app.state.store.runs_by_status().get("posted"):
                break
            await asyncio.sleep(0.1)
        await settle(app)
        stats = (await c.get("/stats")).json()
        assert stats["runs"] == {"posted": 1}, stats
        assert stats["harness"] == "probe" and stats["usage"][0]["status"] == "ok"
        assert stats["egress"]["denied"] >= 1
        text = fake.published[0]["text"]
        assert '"ok": true' in text  # the JSON report as the reply


def _body() -> dict[str, Any]:
    t = make_task()
    return {
        "request_id": t.request_id,
        "agent": "alpha",
        "chat_id": t.chat_id,
        "thread_id": None,
        "reply_to_message_id": 456,
        "author": t.author,
        "text": t.text,
        "context": t.context,
    }


# -- the real pi in the real bubble (just smoke-pi) ---------------------------------------


def _pi_parts() -> tuple[Path, Path] | None:
    """(pi package dir, node binary) on this host, or None when pi is not installed."""
    node = shutil.which("node")
    package = discover_pi_package_dir() if node else None
    return (package, Path(node)) if (package and node) else None


@pytest.fixture(scope="module")
def pi_runtime() -> tuple[Path, Path]:
    if not shutil.which("bwrap"):
        pytest.skip("bwrap (bubblewrap) is not installed")
    parts = _pi_parts()
    if parts is None:
        pytest.skip("pi is not installed (PI_PACKAGE_DIR / ~/.pi/agent/install)")
    return parts


def pi_settings(base: Settings, runtime: tuple[Path, Path], **kw: Any) -> Settings:
    package, node = runtime
    fields = {
        "harness": "pi",
        "pi_package_dir": package,
        "node_bin": node,
        "sandbox_runtime_paths": default_runtime_paths(package, node),
        "session_idle_ttl_h": 24,
    }
    fields.update(kw)
    return dataclasses.replace(base, **fields)


def _pi_input(
    s: Settings, agents_dir: Path, exec_id: str, text: str = "проверь расчёт"
) -> HarnessInput:
    from skynet_agents.agents import AgentConfig
    from skynet_agents.dispatcher import RunTask

    agent = AgentConfig("alpha", "Альфа", "UTC", "x", agents_dir / "alpha", {})
    run_dir = s.data_dir / "runs" / exec_id
    for d in ("work", "inbox", "outbox"):
        (run_dir / d).mkdir(parents=True, exist_ok=True)
    t = RunTask(
        request_id=f"r-{exec_id}",
        agent="alpha",
        chat_id=-1001800264199,
        thread_id=None,
        reply_to_message_id=456,
        author={"user_id": 123},
        text=text,
        context={},
        attachments=[],
    )  # noqa: E231
    inp = HarnessInput(
        agent=agent,
        request_id=t.request_id,
        chat_id=t.chat_id,
        thread_id=None,
        reply_to_message_id=456,
        author=t.author,
        text=t.text,
        context={},
        attachments=[],
        media_group_id=None,
        chat_title="USDM",
        source="webhook",
        workdir=run_dir / "work",
        run_dir=run_dir,
        exec_id=exec_id,
        user="123",
        inbox=run_dir / "inbox",
        outbox=run_dir / "outbox",
    )  # noqa: E231
    (run_dir / "task.md").write_text(format_task(inp), encoding="utf-8")
    return inp


class PiRig:
    """Proxy + egress + bridge on sockets, a PiHarness on top."""

    def __init__(self, s: Settings, upstream: Any, fake: FakeSkynet, store: Store) -> None:
        self.s, self.store = s, store
        self.minter = TokenMinter()
        self.upstream_http = make_upstream_client(s, httpx.ASGITransport(app=upstream))
        self.uds = Path(s.proxy_uds)
        self.proxy = create_proxy_app(s, store, self.minter, self.upstream_http)
        self.egress = EgressProxy(s.egress_uds)  # type: ignore[arg-type]
        self.skynet_http = httpx.AsyncClient(transport=fake.transport())
        client = SkynetClient("http://skynet.test", TOKEN, self.skynet_http, retries=1)
        self.bridge = ToolBridge(self.minter, client, store, ChatCache(client), s)
        self.tasks: list[Any] = []

    async def start(self) -> None:
        t, server = await _serve(self.proxy, self.uds)
        self.tasks += [t]
        self.proxy_server = server
        await self.egress.serve()
        t, server = await _serve(self.bridge.app(), Path(self.s.tools_uds))  # type: ignore[arg-type]
        self.tasks += [t]
        self.bridge_server = server

    def harness(self, runtime: tuple[Path, Path]) -> PiHarness:
        package, node = runtime
        cli = package / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle" / "cli.js"
        return PiHarness(
            self.s,
            self.minter,
            self.bridge,
            uds_llm=self.uds,
            uds_net=self.egress.uds,
            uds_tools=Path(self.s.tools_uds),
            node=node,
            cli=cli,  # type: ignore[arg-type]
        )

    async def behave(self, upstream: Any, body: dict[str, Any]) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=upstream), base_url="http://mock"
        ) as c:
            r = await c.post("/mock/behavior", json=body)
            assert r.status_code == 200

    async def calls(self, upstream: Any) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=upstream), base_url="http://mock"
        ) as c:
            return (await c.get("/mock/calls")).json()["calls"]

    async def stop(self) -> None:
        await self.egress.stop()
        for server in (self.proxy_server, self.bridge_server):
            server.should_exit = True
        for t in self.tasks:
            await t
        await self.upstream_http.aclose()
        await self.skynet_http.aclose()


@pytest.mark.pi
@run_async
async def test_pi_answers_inside_the_bubble(
    sandbox_settings: Settings, upstream: Any, fake: FakeSkynet, pi_runtime: tuple[Path, Path]
) -> None:
    s = pi_settings(sandbox_settings, pi_runtime)
    (s.agents_dir / "alpha" / "AGENTS.md").write_text(
        "# Альфа\nТы — агент Альфа. Рабочий пояс Europe/Podgorica.\n", encoding="utf-8"
    )
    (s.agents_dir / "alpha" / "MEMORY.md").write_text(
        "# Память Альфы\n\n- [2026-12-26] МАРКЕР ПАМЯТИ: выплаты по пятницам\n", encoding="utf-8"
    )
    store = Store(s.data_dir / "db.sqlite")
    rig = PiRig(s, upstream, fake, store)
    await rig.start()
    try:
        h = rig.harness(pi_runtime)
        out = await h.run(_pi_input(s, s.agents_dir, "e1"))
        assert "Мок-ответ модели mock-a" in out.text, out
        assert out.session_id == "c-1001800264199" and out.meta["session"] == "new"
        run_dir = s.data_dir / "runs" / "e1"
        assert (run_dir / "events.jsonl").stat().st_size > 0
        assert "v1." not in (run_dir / "bwrap.argv").read_text()
        assert "промежуто" not in (run_dir / "bwrap.argv").read_text()  # the task never on argv
        assert list((s.data_dir / "sessions" / "alpha").glob("*_c-1001800264199.jsonl"))
        assert store.usage_totals()[0]["status"] == "ok"
        calls = await rig.calls(upstream)
        assert (
            calls and calls[-1]["auth"] == "Bearer UPSTREAM-KEY"[:12]
        )  # the proxy swapped the key
        assert "Ты — агент Альфа" in calls[-1]["system"]  # the agent's AGENTS.md is pi's context
        assert "МАРКЕР ПАМЯТИ" in calls[-1]["system"]  # and MEMORY.md is appended every run (M4)
        assert "send_message" in calls[-1]["tools"] and "bash" in calls[-1]["tools"]
        out2 = await h.run(_pi_input(s, s.agents_dir, "e2", text="а теперь второй вопрос"))
        assert out2.meta["session"] == "continued"
        calls = await rig.calls(upstream)
        assert calls[-1]["n_messages"] > calls[-2]["n_messages"]  # the history came along
    finally:
        await rig.stop()


@pytest.mark.pi
@run_async
async def test_pi_sends_a_message_through_the_bridge(
    sandbox_settings: Settings, upstream: Any, fake: FakeSkynet, pi_runtime: tuple[Path, Path]
) -> None:
    s = pi_settings(sandbox_settings, pi_runtime)
    fake.chats["alpha"] = [{"chat_id": -1001800264199, "title": "USDM"}]
    store = Store(s.data_dir / "db.sqlite")
    rig = PiRig(s, upstream, fake, store)
    await rig.start()
    try:
        await rig.behave(
            upstream,
            {
                "model": "mock-a",
                "script": [
                    {"tool": "send_message", "args": {"text": "Смотрю **сейчас**"}},
                    {"tool": "get_history", "args": {"limit": 3}},
                    {"text": "Финальный **ответ**"},
                ],
            },  # noqa: E231
        )
        out = await rig.harness(pi_runtime).run(_pi_input(s, s.agents_dir, "e1"))
        assert out.text == "Финальный **ответ**"
        assert out.sent_messages == 1 and out.meta["tools"] == {"send_message": 1, "get_history": 1}
        sent = fake.published
        assert len(sent) == 1 and sent[0]["agent"] == "alpha"
        assert "Смотрю <b>сейчас</b>" in sent[0]["text"] and sent[0]["reply_to_message_id"] == 456
        assert sent[0]["request_id"] == "r-e1"
        assert any(r.url.path == "/agent/v1/history" for r in fake.requests)
        assert rig.bridge.counters.calls == {"send_message": 1, "get_history": 1}
        assert rig.bridge.sent_for("e1") == (0, 0)  # the run is forgotten once the bubble is gone
    finally:
        await rig.stop()


@pytest.mark.pi
@run_async
async def test_pi_reports_an_exhausted_limit(
    sandbox_settings: Settings, upstream: Any, fake: FakeSkynet, pi_runtime: tuple[Path, Path]
) -> None:
    s = pi_settings(sandbox_settings, pi_runtime, limit_usd_per_hour=0)
    store = Store(s.data_dir / "db.sqlite")
    rig = PiRig(s, upstream, fake, store)
    await rig.start()
    try:
        with pytest.raises(HarnessLimit):
            await rig.harness(pi_runtime).run(_pi_input(s, s.agents_dir, "e1"))
        assert fake.published == []
    finally:
        await rig.stop()


@pytest.mark.pi
@run_async
async def test_whole_naves_with_pi(
    sandbox_settings: Settings, upstream: Any, fake: FakeSkynet, pi_runtime: tuple[Path, Path]
) -> None:
    s = pi_settings(sandbox_settings, pi_runtime)
    fake.chats["alpha"] = [{"chat_id": -1001800264199, "title": "USDM"}]
    app = create_app(
        s,
        http_client=httpx.AsyncClient(transport=fake.transport()),
        upstream_transport=httpx.ASGITransport(app=upstream),
    )
    async with running(app) as c:
        body = _body()
        assert (
            await c.post("/v1/messages", json=body, headers={"Authorization": f"Bearer {TOKEN}"})
        ).status_code == 202
        for _ in range(600):
            if app.state.store.runs_by_status().get("posted"):
                break
            await asyncio.sleep(0.1)
        await settle(app)
        stats = (await c.get("/stats")).json()
        assert stats["runs"] == {"posted": 1}, stats
        assert stats["harness"] == "pi" and stats["tools"] == {
            "calls": {},
            "denied": 0,
            "failed": 0,
        }
        assert "Мок-ответ модели mock-a" in fake.published[0]["text"]
        assert fake.published[0]["reply_to_message_id"] == 456
        run = app.state.store.get_run(body["request_id"])
        assert run["session"] == "c-1001800264199"


@pytest.mark.pi
@run_async
async def test_pi_writes_memory_in_the_sandbox_and_the_naves_pushes_it(
    sandbox_settings: Settings,
    upstream: Any,
    fake: FakeSkynet,
    pi_runtime: tuple[Path, Path],
    agents_dir: Path,
    tmp_path: Path,
) -> None:
    """M4 end to end: the real pi writes a memory file inside the bubble; the навес commits the
    agent's allowed paths and pushes them to a bare repository playing GitHub."""
    from .test_git_sync import git

    fake.chats["alpha"] = [{"chat_id": -1001800264199, "title": "USDM"}]
    (agents_dir / "alpha" / "MEMORY.md").write_text("# Память Альфы\n\n- старт\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("data/\ngithub.git/\n")
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    origin = tmp_path / "github.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "remote", "add", "origin", str(origin))
    git(tmp_path, "push", "-q", "-u", "origin", "main")
    s = pi_settings(sandbox_settings, pi_runtime, git_sync_enabled=True, git_author_name="навес")
    app = create_app(
        s,
        http_client=httpx.AsyncClient(transport=fake.transport()),
        upstream_transport=httpx.ASGITransport(app=upstream),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream), base_url="http://mock"
    ) as mc:
        r = await mc.post(
            "/mock/behavior",
            json={
                "model": "mock-a",
                "script": [
                    {
                        "tool": "write",
                        "args": {
                            "path": "/agent/memory/note.md",
                            "content": "- [2026-12-26] факт из песа",
                        },
                    },
                    {"text": "Записал в память."},
                ],
            },  # noqa: E231
        )
        assert r.status_code == 200
    async with running(app) as c:
        body = _body()
        assert (
            await c.post("/v1/messages", json=body, headers={"Authorization": f"Bearer {TOKEN}"})
        ).status_code == 202
        for _ in range(600):
            if app.state.store.runs_by_status().get("posted"):
                break
            await asyncio.sleep(0.1)
        await settle(app)
        assert fake.published[0]["text"] == "Записал в память."
        st = (await c.get("/stats")).json()["git"]
        assert st["enabled"] and st["last_commit"]["ok"] and st["last_push"]["ok"], st
        assert st["last_commit"]["agent"] == "alpha" and st["ahead"] == 0 and st["alerts"] == []
    assert "факт из песа" in git(origin, "show", "main:agents/alpha/memory/note.md")
    assert git(origin, "log", "-1", "--format=%s") == f"memory(alpha): request {body['request_id']}"


@pytest.mark.pi
@run_async
async def test_pi_sets_a_reminder_through_the_bridge_and_it_fires(
    sandbox_settings: Settings, upstream: Any, fake: FakeSkynet, pi_runtime: tuple[Path, Path]
) -> None:
    """M5 end to end: the real pi calls set_schedule inside the bubble; the навес validates and
    writes schedule.json; a tick turns the reminder into a run that answers in the chat."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    s = pi_settings(
        sandbox_settings, pi_runtime, schedule_tick_s=3600
    )  # the loop stays out of the way
    fake.chats["alpha"] = [{"chat_id": -1001800264199, "title": "USDM"}]
    app = create_app(
        s,
        http_client=httpx.AsyncClient(transport=fake.transport()),
        upstream_transport=httpx.ASGITransport(app=upstream),
    )
    local_now = datetime.now(ZoneInfo("Europe/Podgorica")).strftime("%Y-%m-%dT%H:%M")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream), base_url="http://mock"
    ) as mc:
        r = await mc.post(
            "/mock/behavior",
            json={
                "model": "mock-a",
                "script": [
                    {
                        "tool": "set_schedule",
                        "args": {
                            "jobs": [
                                {
                                    "at": local_now,
                                    "chat_id": -1001800264199,
                                    "task": "Напомни про отчёт",
                                }
                            ]
                        },
                    },
                    {"text": "Поставил напоминание."},
                ],
            },  # noqa: E231
        )
        assert r.status_code == 200
    async with running(app) as c:
        body = _body()
        assert (
            await c.post("/v1/messages", json=body, headers={"Authorization": f"Bearer {TOKEN}"})
        ).status_code == 202
        for _ in range(600):
            if app.state.store.runs_by_status().get("posted"):
                break
            await asyncio.sleep(0.1)
        await settle(app)
        assert fake.published[0]["text"] == "Поставил напоминание."
        schedule = s.agents_dir / "alpha" / "schedule.json"
        assert (
            json.loads(schedule.read_text())["jobs"][0]["task"] == "Напомни про отчёт"
        )  # on the host
        for task in await app.state.scheduler.tick():  # the reminder is due now
            await app.state.fire(task)
        for _ in range(600):
            if app.state.store.runs_by_status().get("posted") == 2:
                break
            await asyncio.sleep(0.1)
        await settle(app)
        reminder = fake.published[1]
        assert "request_id" not in reminder and "Мок-ответ" in reminder["text"]
        assert json.loads(schedule.read_text()) == {"jobs": []}  # one-shot: fired and removed
        st = (await c.get("/stats")).json()
        assert st["tools"]["calls"]["set_schedule"] == 1 and st["schedule"]["fired"] == 1
        assert st["schedule"]["agents"]["alpha"]["problems"] == []
