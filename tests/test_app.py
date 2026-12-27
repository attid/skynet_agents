"""Intake over HTTP against the fake Skynet: 202/401/403/400, one task once, order, stats."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from pathlib import Path
from typing import Any

import pytest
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


# -- M3: retention and the pi wiring ------------------------------------------------------


def test_prune_artifacts_keeps_recent_runs_and_live_sessions(tmp_path: Path) -> None:
    import os
    import time

    from skynet_agents.app import prune_artifacts

    old_run, new_run = tmp_path / "runs" / "old", tmp_path / "runs" / "new"
    for d, age in ((old_run, 20 * 86400), (new_run, 3600)):
        d.mkdir(parents=True)
        f = d / "stderr.log"
        f.write_text("x")
        os.utime(f, (time.time() - age, time.time() - age))
    archive = tmp_path / "sessions" / "alpha" / "archive"
    archive.mkdir(parents=True)
    for name, age in (("old.jsonl", 20 * 86400), ("fresh.jsonl", 3600)):
        f = archive / name
        f.write_text("{}")
        os.utime(f, (time.time() - age, time.time() - age))
    live = tmp_path / "sessions" / "alpha" / "2026_c-1.jsonl"
    live.write_text("{}")
    os.utime(live, (time.time() - 40 * 86400,) * 2)
    removed = prune_artifacts(tmp_path, 14)
    assert removed == {"runs": 1, "sessions": 1}
    assert not old_run.exists() and new_run.exists()
    assert not (archive / "old.jsonl").exists() and (archive / "fresh.jsonl").exists()
    assert live.exists()  # a live session is never pruned, however old


@run_async
async def test_stats_report_git_and_the_registry_follows_the_agent(settings, fake) -> None:  # type: ignore[no-untyped-def]
    app = create_app(settings, http_client=_http(fake), harness=_Boom())
    async with running(app) as c:
        st = (await c.get("/stats")).json()
        assert st["git"] == {"enabled": False, "reason": "disabled", "alerts": []}
        cfg = settings.agents_dir / "alpha" / "config.json"
        cfg.write_text(
            json.dumps(
                {
                    "agent_id": "alpha",
                    "display_name": "А",
                    "timezone": "UTC",
                    "error_reply": "правка из песа",
                },
                ensure_ascii=False,
            ),  # noqa: E231
            encoding="utf-8",
        )
        assert (await c.post("/v1/messages", json=task_body(), headers=AUTH)).status_code == 202
        await settle(app)
        assert fake.published[-1]["text"] == "правка из песа"  # no restart needed


class _Boom:
    name = "boom"

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        raise RuntimeError("boom")


@run_async
async def test_stats_show_the_ingress_addresses(settings, fake, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import socket

    import skynet_agents.egress as eg

    async def lookup(host: str, port: int | None) -> list[tuple[int, int, int, str, tuple]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.1.9", port or 0))]

    monkeypatch.setattr(eg, "lookup", lookup)
    s = dataclasses.replace(
        settings,
        harness="probe",
        proxy_uds=str(tmp_path / "p.sock"),
        llm_base_url="http://u/v1",
        llm_api_key="k",
        llm_models=("m",),
        egress_ingress_host="traefik_traefik",  # noqa: E231
    )
    app = create_app(s, http_client=_http(fake))
    async with running(app) as c:
        ingress = (await c.get("/stats")).json()["egress"]["ingress"]
        assert ingress == {
            "host": "traefik_traefik",
            "addresses": ["10.0.1.9"],
            "state": "ok",
            "age_s": ingress["age_s"],
        }


@run_async
async def test_pi_harness_without_pi_is_refused_at_startup(
    settings,
    fake,
    tmp_path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    import skynet_agents.config as config

    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.setattr(config, "discover_pi_package_dir", lambda: None)
    s = dataclasses.replace(
        settings,
        harness="pi",
        proxy_uds=str(tmp_path / "p.sock"),
        llm_base_url="http://u/v1",
        llm_api_key="k",
        llm_models=("m",),  # noqa: E231
    )
    app = create_app(s, http_client=_http(fake))
    with pytest.raises(RuntimeError, match="pi harness needs node"):
        async with running(app):
            pass


# -- M5: the schedule runs through the app ------------------------------------------------


@run_async
async def test_a_scheduled_job_runs_and_publishes(settings, fake) -> None:  # type: ignore[no-untyped-def]
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from skynet_agents.scheduler import ScheduleFile

    alpha = settings.agents_dir / "alpha"
    local_now = datetime.now(ZoneInfo("Europe/Podgorica")).strftime("%Y-%m-%dT%H:%M")
    ScheduleFile(alpha / "schedule.json", "Europe/Podgorica").write(
        [{"at": local_now, "chat_id": -1001800264199, "task": "Разовое задание из расписания"}]
    )
    app = create_app(settings, http_client=_http(fake))
    async with running(app) as c:
        assert (await c.post("/v1/messages", json=task_body(), headers=AUTH)).status_code == 202
        await settle(app)
        for task in await app.state.scheduler.tick():  # what the loop does every 30 s
            await app.state.fire(task)
        await settle(app)
        by_chat = {("chat" if "request_id" in m else "sched"): m for m in fake.published}
        assert set(by_chat) == {"chat", "sched"}  # the loop may fire before or after the chat task
        assert by_chat["chat"]["request_id"] == task_body()["request_id"]
        sched_msg = by_chat["sched"]
        assert "reply_to_message_id" not in sched_msg
        assert sched_msg["chat_id"] == -1001800264199 and "<b>Альфа</b>" in sched_msg["text"]
        app.state.store.recent_errors()
        sched = [
            r
            for r in app.state.store._db.execute(
                "SELECT request_id, source FROM runs WHERE source='schedule'"
            )
        ]  # noqa: E501
        assert len(list(sched)) == 1
        texts = [p.read_text() for p in (settings.data_dir / "runs").glob("*/task.md")]
        assert any(
            "Источник: расписание агента (задание 1" in t and "Разовое задание" in t for t in texts
        )
        assert json.loads((alpha / "schedule.json").read_text()) == {"jobs": []}  # one-shot removed
        st = (await c.get("/stats")).json()["schedule"]
        assert st["fired"] == 1 and st["agents"]["alpha"]["jobs"] == 0
        assert (await app.state.scheduler.tick()) == []  # never twice
