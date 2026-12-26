"""The real bubble on this host (`just smoke-sandbox`): the probe inside bwrap -> forwarder -> LLM
proxy -> the mock router; egress denies loopback; the whole навес answers with the probe's report.
Needs bwrap; without it the tests are skipped and `just smoke-sandbox` fails at its own check."""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from skynet_agents.app import create_app
from skynet_agents.config import Settings
from skynet_agents.egress import EgressProxy
from skynet_agents.probe import ProbeHarness
from skynet_agents.proxy import TokenMinter, create_proxy_app, make_upstream_client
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
