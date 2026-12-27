"""Every quiet place has a line in the log (the owner asked: «сможем найти проблему?»): proxy
refusals, bridge failures, a dying proxy server, the retention clock, egress pump bugs, a dispatcher
worker that stops on its own, unfetched attachments, schedule problems, unparsable events."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

import skynet_agents.app as app_module
from skynet_agents.app import _serve_proxy, _server_died, retention_loop
from skynet_agents.dispatcher import Dispatcher
from skynet_agents.egress import EgressCounters, _pump
from skynet_agents.pi import parse_events

from .conftest import CHAT, make_task, run_async
from .test_bridge import OTHER, Wired
from .test_proxy import BODY, token, wired
from .test_runner import run
from .test_scheduler import NOW, Rig

LOGGER = logging.getLogger("skynet_agents")


def lines(caplog: pytest.LogCaptureFixture, needle: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if needle in r.getMessage()]


# -- the LLM proxy -------------------------------------------------------------------------


@run_async
async def test_proxy_refusals_are_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="skynet_agents.proxy")
    c, _, _, minter = wired(tmp_path, limit_usd_per_hour=0, exec_max_calls=0)
    try:
        r = await c.post("/v1/chat/completions", json=BODY)
        assert r.status_code == 401 and lines(caplog, "401 invalid_token")
        r = await c.post(
            "/v1/chat/completions",
            json={**BODY, "model": "nope"},
            headers={"Authorization": f"Bearer {token(minter)}"},
        )
        assert r.status_code == 400 and lines(caplog, "400 model_not_found")
        r = await c.post(
            "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {token(minter)}"}
        )
        assert r.status_code == 429 and lines(caplog, "429 limit_reached")
        assert any(
            "agent=alpha" in m and "user=123" in m for m in lines(caplog, "429 limit_reached")
        )
    finally:
        await c.aclose()
    c, _, _, minter = wired(tmp_path / "b", exec_max_calls=0)
    try:
        with caplog.at_level(logging.WARNING, logger="skynet_agents.proxy"):
            r = await c.post(
                "/v1/chat/completions",
                json=BODY,
                headers={"Authorization": f"Bearer {token(minter)}"},
            )
            assert r.status_code == 429 and lines(caplog, "429 execution_budget_exhausted")
    finally:
        await c.aclose()


# -- the tools bridge ----------------------------------------------------------------------


@pytest.fixture
def w(tmp_path: Path, settings: Any, fake: Any) -> Wired:
    fake.chats["alpha"] = [
        {"chat_id": CHAT, "title": "USDM"},
        {"chat_id": OTHER, "title": "Другой чат"},
    ]
    return Wired(tmp_path, settings, fake)


@run_async
async def test_bridge_failures_are_logged(
    w: Wired, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.WARNING, logger="skynet_agents.bridge")
    w.fake.next_responses = [httpx.Response(403, json={"ok": False, "error": "chat_forbidden"})]
    r = await w.c.post("/tools/send_message", json={"text": "x"}, headers=w.token())
    assert r.json()["ok"] is False
    assert lines(caplog, "messages failed") and any(
        "chat_forbidden" in m for m in lines(caplog, "messages failed")
    )
    from skynet_agents.skynet import SkynetTransportError

    async def down(**kw: Any) -> dict[str, Any]:
        raise SkynetTransportError("history: ConnectError('mock: down')")

    monkeypatch.setattr(w.bridge.client, "history", down)
    r = await w.c.post("/tools/get_history", json={}, headers=w.token())
    assert r.status_code == 502
    assert any(
        "get_history -> skynet unreachable" in m and "agent=alpha" in m
        for m in lines(caplog, "bridge")
    )
    await w.close()


# -- the socket servers and the retention clock --------------------------------------------


@run_async
async def test_a_server_that_dies_at_startup_is_a_startup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import uvicorn

    async def broken(self: Any) -> None:  # noqa: ARG001
        raise RuntimeError("bind failed: permission denied")

    monkeypatch.setattr(uvicorn.Server, "serve", broken)
    with pytest.raises(RuntimeError, match="bind failed"):
        await _serve_proxy(None, tmp_path / "p.sock")  # type: ignore[arg-type]


@run_async
async def test_a_server_that_dies_later_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR, logger="skynet_agents")

    async def boom() -> None:
        raise RuntimeError("crashed at runtime")

    task = asyncio.create_task(boom())
    task.add_done_callback(_server_died("/run/x.sock"))
    with pytest.raises(RuntimeError):
        await task
    await asyncio.sleep(0)
    assert any(
        "/run/x.sock: the server stopped on its own" in m
        for m in lines(caplog, "the server stopped")
    )


@run_async
async def test_retention_survives_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = {"n": 0}

    def flaky(data_dir: Path, days: int) -> dict[str, int]:  # noqa: ARG001
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk on fire")
        return {"runs": 0, "sessions": 0}

    monkeypatch.setattr(app_module, "prune_artifacts", flaky)
    with caplog.at_level(logging.ERROR, logger="skynet_agents"):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(retention_loop(tmp_path, 14, interval=0.01), 0.2)
    assert calls["n"] >= 2  # the clock kept going after the error
    assert any("retention failed" in m for m in lines(caplog, "retention"))


# -- egress ---------------------------------------------------------------------------------


class Reader:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)

    async def read(self, n: int) -> bytes:  # noqa: ARG002
        return self.chunks.pop(0) if self.chunks else b""


class Writer:
    def __init__(self, error: Exception | None) -> None:
        self.error = error

    def write(self, data: bytes) -> None:  # noqa: ARG002
        return None

    async def drain(self) -> None:
        if self.error:
            raise self.error

    def close(self) -> None:
        return None


@run_async
async def test_egress_pump_logs_a_bug_but_not_a_reset(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="skynet_agents.egress")
    c = EgressCounters()
    await _pump(Reader([b"x"]), Writer(ConnectionResetError("reset")), c, up=True)  # type: ignore[arg-type]
    assert not lines(caplog, "egress pump")
    await _pump(Reader([b"x"]), Writer(RuntimeError("a bug")), c, up=False)  # type: ignore[arg-type]
    assert any("unexpected error" in m and "a bug" in m for m in lines(caplog, "egress pump"))


# -- the dispatcher -------------------------------------------------------------------------


@run_async
async def test_a_worker_that_stops_on_its_own_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR, logger="skynet_agents.dispatcher")
    ran: list[str] = []

    async def ok_run(task: Any) -> str:
        ran.append(task.agent)
        return "posted"

    d = Dispatcher(ok_run)
    d.enqueue(make_task())

    async def broken_queue_get(self: Any) -> Any:
        raise RuntimeError("queue broken")

    d._queues["alpha"].get = broken_queue_get.__get__(d._queues["alpha"])  # type: ignore[method-assign]
    await asyncio.sleep(0.05)
    assert ran == []  # the task was never run...
    assert any(
        "worker for alpha stopped on its own" in m for m in lines(caplog, "stopped on its own")
    )
    d.enqueue(make_task(request_id="r2"))  # ...and the next task gets a fresh worker
    d._queues["alpha"].get = asyncio.Queue.get.__get__(d._queues["alpha"])  # type: ignore[method-assign]
    for _ in range(50):
        if len(ran) == 2:
            break
        await asyncio.sleep(0.01)
    assert ran == ["alpha", "alpha"]  # the task that was waiting is not lost
    await d.drain(timeout=0.1)


# -- the small ones ---------------------------------------------------------------------------


@run_async
async def test_an_unfetched_attachment_is_logged(
    settings, fake, caplog: pytest.LogCaptureFixture
) -> None:  # type: ignore[no-untyped-def]
    caplog.set_level(logging.INFO, logger="skynet_agents.runner")
    att = {"type": "photo", "file_id": "nope", "file_unique_id": "u2", "name": "shot.jpg"}
    await run(settings, fake, task=make_task(attachments=[att]))
    assert any(
        "inbox: shot.jpg not fetched (file_forbidden)" in m for m in lines(caplog, "not fetched")
    )


@run_async
async def test_schedule_problems_are_logged_once(
    agents_dir: Path, fake, caplog: pytest.LogCaptureFixture
) -> None:  # type: ignore[no-untyped-def]
    from skynet_agents.scheduler import ScheduleFile

    r = Rig(agents_dir, fake, NOW)
    caplog.set_level(logging.WARNING, logger="skynet_agents.schedule")
    try:
        ScheduleFile(r.alpha, "Europe/Podgorica").write(
            [{"cron": "every day", "chat_id": CHAT, "task": "x"}]
        )
        await r.scheduler.tick()
        await r.scheduler.tick()
        assert len(lines(caplog, "schedule.json: job 1")) == 1  # once, not every tick
        assert any("job 1" in m for m in lines(caplog, "schedule.json"))
    finally:
        await r.close()


def test_unparsable_event_lines_are_counted() -> None:
    out = b'{"type": "agent_start"}\nnot json\n{"type": "\n{}\n'
    r = parse_events(out)
    assert r.bad_lines == 2 and r.final_text == ""  # `{}` is valid JSON, just not an event
    assert parse_events(b'{"type": "agent_settled", "aborted": false}\n').bad_lines == 0
