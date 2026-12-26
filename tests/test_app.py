"""Intake over HTTP against the fake Skynet: 202/401/403/400, one task once, order, stats."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import FastAPI

from skynet_agents.app import create_app
from skynet_agents.harness import HarnessInput, HarnessOutput

from .conftest import TOKEN, FakeSkynet, make_task, run_async, running, settle, task_body

AUTH = {"Authorization": f"Bearer {TOKEN}"}


class SlowHarness:
    """Sleeps and records its runs' intervals, to see sequential vs parallel execution."""

    name = "slow"

    def __init__(self) -> None:
        self.spans: list[tuple[str, float, float]] = []

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        t0 = time.monotonic()
        await asyncio.sleep(0.15)
        self.spans.append((inp.agent.agent_id, t0, time.monotonic()))
        return HarnessOutput(text=f"{inp.agent.display_name}: готово")


def overlapping(a: tuple[str, float, float], b: tuple[str, float, float]) -> bool:
    return a[1] < b[2] and b[1] < a[2]


@run_async
async def test_intake_202_then_run_posts(settings, fake) -> None:  # type: ignore[no-untyped-def]
    app = create_app(settings, http_client=_http(fake))
    async with running(app) as c:
        r = await c.post("/v1/messages", json=task_body(), headers=AUTH)
        assert r.status_code == 202 and r.json() == {"request_id": make_task().request_id}
        assert r.elapsed.total_seconds() < 2
        await settle(app)
        assert app.state.store.get_run(make_task().request_id)["status"] == "posted"
        assert fake.published[0]["text"].startswith("<b>Альфа</b>")
        stats = (await c.get("/stats")).json()
        assert (
            stats["runs"] == {"posted": 1}
            and stats["active"] == 0
            and stats["agents"] == ["alpha", "beta"]
        )
        assert (await c.get("/health")).json()["status"] == "ok"


def _http(fake: FakeSkynet) -> Any:
    import httpx

    return httpx.AsyncClient(transport=fake.transport())


@run_async
async def test_repeated_task_is_accepted_again_without_a_second_run(settings, fake) -> None:  # type: ignore[no-untyped-def]
    app = create_app(settings, http_client=_http(fake))
    async with running(app) as c:
        for _ in range(3):
            r = await c.post("/v1/messages", json=task_body(), headers=AUTH)
            assert r.status_code == 202
        await settle(app)
        assert len(fake.published) == 1
        assert app.state.store.runs_by_status() == {"posted": 1}


@run_async
async def test_bearer_is_checked_first(settings, fake) -> None:  # type: ignore[no-untyped-def]
    app = create_app(settings, http_client=_http(fake))
    async with running(app) as c:
        r = await c.post("/v1/messages", json={"nonsense": True})
        assert r.status_code == 401 and r.json()["error"] == "unauthorized"
        r = await c.post("/v1/messages", json=task_body(), headers={"Authorization": "Bearer nope"})
        assert r.status_code == 401
        assert fake.requests == [] and app.state.store.runs_by_status() == {}


@run_async
async def test_unknown_agent_and_bad_body(settings, fake) -> None:  # type: ignore[no-untyped-def]
    app = create_app(settings, http_client=_http(fake))
    async with running(app) as c:
        r = await c.post("/v1/messages", json=task_body(agent="ghost"), headers=AUTH)
        assert r.status_code == 403 and r.json()["error"] == "agent_forbidden"
        bad = task_body()
        del bad["context"]
        r = await c.post("/v1/messages", json=bad, headers=AUTH)
        assert r.status_code == 400 and r.json()["error"] == "invalid_request"
        bad = task_body()
        bad["chat_id"] = "not-an-int"
        r = await c.post("/v1/messages", json=bad, headers=AUTH)
        assert r.status_code == 400
        await settle(app)
        assert app.state.store.runs_by_status() == {} and fake.published == []


@run_async
async def test_stage3_fields_are_accepted_and_extra_ignored(settings, fake) -> None:  # type: ignore[no-untyped-def]
    app = create_app(settings, http_client=_http(fake))
    async with running(app) as c:
        body = task_body(
            text="",
            media_group_id="987",
            attachments=[
                {
                    "type": "document",
                    "file_id": "BQACAg_x",
                    "file_unique_id": "AgAD_x",
                    "name": "reg.xlsx",
                    "mime_type": None,
                    "size": 145236,
                }
            ],  # noqa: E231
        )
        body["future_field"] = {"x": 1}
        r = await c.post("/v1/messages", json=body, headers=AUTH)
        assert r.status_code == 202
        await settle(app)
        assert app.state.store.get_run(body["request_id"])["status"] == "posted"
        assert "reg.xlsx" in fake.published[0]["text"]


@run_async
async def test_one_agent_sequential_agents_parallel(settings, fake) -> None:  # type: ignore[no-untyped-def]
    slow = SlowHarness()
    app = create_app(settings, http_client=_http(fake), harness=slow)
    async with running(app) as c:
        ids = []
        for i, agent in enumerate(("alpha", "alpha", "beta", "beta")):
            body = task_body(request_id=f"r{i}", agent=agent)
            ids.append(body["request_id"])
            assert (await c.post("/v1/messages", json=body, headers=AUTH)).status_code == 202
        await settle(app)
        spans = {a: [s for s in slow.spans if s[0] == a] for a in ("alpha", "beta")}
        assert [len(spans["alpha"]), len(spans["beta"])] == [2, 2]
        assert not overlapping(*spans["alpha"]) and not overlapping(*spans["beta"])
        assert overlapping(spans["alpha"][0], spans["beta"][0])  # different agents ran together
        assert all(app.state.store.get_run(i)["status"] == "posted" for i in ids)
        assert len(fake.published) == 4
        assert (await c.get("/stats")).json()["queue"] == {"alpha": 0, "beta": 0}


def test_settings_require_token(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from skynet_agents.config import Settings

    monkeypatch.setenv("AGENTS_AUTH_TOKEN", "")
    try:
        Settings.from_env()
    except RuntimeError as e:
        assert "AGENTS_AUTH_TOKEN" in str(e)
    else:
        raise AssertionError("expected RuntimeError")


def test_create_app_types(app: FastAPI) -> None:
    assert app.title == "skynet_agents"
