"""The tools bridge (ADR 0006) over ASGI: the token pins agent, chat and request; an explicit chat
must be one of the agent's; files come only from the sandbox's folders; history, downloads and
chats pass through to Skynet; what each run sent is counted for the reply decision."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from skynet_agents.bridge import ToolBridge
from skynet_agents.config import Settings
from skynet_agents.proxy import TokenMinter
from skynet_agents.scheduler import Scheduler
from skynet_agents.skynet import ChatCache, SkynetClient
from skynet_agents.store import Store

from .conftest import CHAT, TOKEN, FakeSkynet, run_async

OTHER = -1009999999999


class Wired:
    def __init__(self, tmp_path: Path, settings: Settings, fake: FakeSkynet) -> None:
        self.settings, self.fake = settings, fake
        self.store = Store(tmp_path / "db.sqlite")
        self.http = httpx.AsyncClient(transport=fake.transport())
        client = SkynetClient("http://skynet.test", TOKEN, self.http, retries=1)
        self.minter = TokenMinter()
        self.chats = ChatCache(client)
        self.bridge = ToolBridge(self.minter, client, self.store, self.chats, settings)
        self.run_dir, self.agent_dir = tmp_path / "runs" / "e1", settings.agents_dir / "alpha"
        self.run_dir.mkdir(parents=True)
        self.bridge.register("e1", run_dir=self.run_dir, agent_dir=self.agent_dir)
        self.c = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.bridge.app()), base_url="http://bridge"
        )

    def token(self, **extra: Any) -> dict[str, str]:
        claims = {"chat_id": CHAT, "thread_id": None, "request_id": "r1", "reply_to": 456}
        claims.update(extra)
        tok = self.minter.mint(agent="alpha", user="123", exec_id="e1", ttl=60, extra=claims)
        return {"Authorization": f"Bearer {tok}"}

    async def close(self) -> None:
        await self.c.aclose()
        await self.http.aclose()
        self.store.close()


@pytest.fixture
def w(tmp_path: Path, settings: Settings, fake: FakeSkynet) -> Wired:
    fake.chats["alpha"] = [
        {"chat_id": CHAT, "title": "USDM"},
        {"chat_id": OTHER, "title": "Другой чат"},
    ]
    return Wired(tmp_path, settings, fake)


@run_async
async def test_token_pins_the_run(w: Wired) -> None:
    r = await w.c.post("/tools/send_message", json={"text": "x"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_token"
    other = w.minter.mint(agent="alpha", user="1", exec_id="e2", ttl=60)
    r = await w.c.post(
        "/tools/send_message", json={"text": "x"}, headers={"Authorization": f"Bearer {other}"}
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "unknown_run"
    assert w.bridge.counters.denied == 2
    await w.close()


@run_async
async def test_send_message_publishes_as_the_agent(w: Wired) -> None:
    r = await w.c.post("/tools/send_message", json={"text": "Смотрю **сейчас**"}, headers=w.token())
    assert r.status_code == 200 and r.json() == {"ok": True, "status": "posted", "count": 1}
    body = w.fake.published[0]
    assert body["agent"] == "alpha" and body["chat_id"] == CHAT
    assert body["request_id"] == "r1" and body["reply_to_message_id"] == 456
    assert body["parse_mode"] == "html" and "Смотрю <b>сейчас</b>" in body["text"]
    assert w.bridge.sent_for("e1") == (1, 0)
    # the second message of the run stands alone
    await w.c.post("/tools/send_message", json={"text": "ещё"}, headers=w.token())
    assert "reply_to_message_id" not in w.fake.published[1]
    # the request body never carries agent: the model cannot post as someone else
    r = await w.c.post(
        "/tools/send_message", json={"text": "x", "agent": "beta"}, headers=w.token()
    )
    assert w.fake.published[-1]["agent"] == "alpha"
    await w.close()


@run_async
async def test_other_chats_are_checked_against_the_agent(w: Wired) -> None:
    r = await w.c.post(
        "/tools/send_message", json={"text": "x", "chat_id": OTHER}, headers=w.token()
    )
    assert r.status_code == 200 and w.fake.published[-1]["chat_id"] == OTHER
    r = await w.c.post("/tools/send_message", json={"text": "x", "chat_id": -42}, headers=w.token())
    assert r.status_code == 403 and r.json()["error"]["code"] == "chat_forbidden"
    assert len(w.fake.published) == 1
    await w.close()


@run_async
async def test_send_message_failure_is_reported_not_hidden(w: Wired) -> None:
    w.fake.next_responses = [httpx.Response(403, json={"ok": False, "error": "chat_forbidden"})]
    r = await w.c.post("/tools/send_message", json={"text": "x"}, headers=w.token())
    assert r.json()["ok"] is False and r.json()["status"] == "failed"
    assert w.bridge.sent_for("e1") == (0, 0) and w.bridge.counters.failed == 1
    r = await w.c.post("/tools/send_message", json={"text": "   "}, headers=w.token())
    assert r.status_code == 400 and r.json()["error"]["code"] == "text_required"
    await w.close()


@run_async
async def test_send_file_from_the_sandbox_folders_only(w: Wired) -> None:
    outbox = w.run_dir / "outbox"
    outbox.mkdir()
    (outbox / "report.pdf").write_bytes(b"%PDF-1.4")
    (w.agent_dir / "note.txt").write_text("заметка")
    r = await w.c.post(
        "/tools/send_file",
        json={"path": "/session/outbox/report.pdf", "caption": "Отчёт"},
        headers=w.token(),
    )
    assert r.status_code == 200 and w.bridge.sent_for("e1") == (0, 1)
    body = w.fake.published[0]
    assert body["kind"] == "document" and body["caption"] == "Отчёт"
    assert body["reply_to_message_id"] == 456  # the first message of the run
    assert w.fake.mock.files["mockfile1"]["data"] == b"%PDF-1.4"
    r = await w.c.post(
        "/tools/send_file",
        json={"path": "/agent/note.txt", "caption": "n"},
        headers=w.token(),
    )
    assert r.status_code == 200 and "reply_to_message_id" not in w.fake.published[1]
    for bad, code in (
        ("/etc/passwd", "path_forbidden"),
        ("/session/../../etc/passwd", "path_forbidden"),
        ("/session/../secret", "path_forbidden"),
        ("/session/outbox/missing.txt", "file_not_found"),
    ):
        r = await w.c.post(
            "/tools/send_file", json={"path": bad, "caption": "x"}, headers=w.token()
        )
        assert r.status_code in (403, 404) and r.json()["error"]["code"] == code, bad
    big = outbox / "big.bin"
    big.write_bytes(b"0" * (10 * 1024 * 1024 + 1))
    r = await w.c.post(
        "/tools/send_file",
        json={"path": "/session/outbox/big.bin", "caption": "x"},
        headers=w.token(),
    )
    assert r.status_code == 413 and r.json()["error"]["code"] == "file_too_large"
    r = await w.c.post(
        "/tools/send_file",
        json={"path": "/session/outbox/report.pdf", "caption": " "},
        headers=w.token(),
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "caption_required"
    assert len(w.fake.published) == 2
    await w.close()


@run_async
async def test_history_file_and_chats_pass_through(w: Wired) -> None:
    w.fake.mock.files["F1"] = {"chat_id": CHAT, "data": b"IMG", "mime": "image/jpeg"}
    w.fake.mock.archive[CHAT] = [
        {
            "message_id": 1,
            "date": "2026-12-26T10:00:00Z",
            "media_group_id": "987",
            "attachments": [],
        }
    ]
    r = await w.c.post(
        "/tools/get_history", json={"media_group_id": "987", "limit": 5}, headers=w.token()
    )
    assert r.status_code == 200 and r.json()["messages"][0]["message_id"] == 1
    q = w.fake.requests[-1].url
    assert q.path == "/agent/v1/history" and q.params["agent"] == "alpha"
    assert q.params["chat_id"] == str(CHAT) and q.params["media_group_id"] == "987"
    r = await w.c.post("/tools/get_history", json={}, headers=w.token())
    assert w.fake.requests[-1].url.params["limit"] == "50"  # a bounded default
    r = await w.c.post(
        "/tools/get_file", json={"file_id": "F1", "name": "../../photo.jpg"}, headers=w.token()
    )
    assert r.json() == {
        "ok": True,
        "path": "/session/inbox/photo.jpg",
        "size": 3,
        "mime_type": "image/jpeg",
    }
    assert (w.run_dir / "inbox" / "photo.jpg").read_bytes() == b"IMG"
    r = await w.c.post("/tools/get_file", json={"file_id": "unknown"}, headers=w.token())
    assert r.status_code == 403 and r.json()["error"]["code"] == "file_forbidden"
    r = await w.c.post("/tools/list_chats", json={}, headers=w.token())
    assert r.status_code == 200 and {c["chat_id"] for c in r.json()["chats"]} == {CHAT, OTHER}
    assert w.bridge.counters.calls == {"get_history": 2, "get_file": 2, "list_chats": 1}
    await w.close()


@run_async
async def test_skynet_down_is_a_502(w: Wired) -> None:
    w.fake.mock.fail_chats = 1
    r = await w.c.post("/tools/list_chats", json={}, headers=w.token())
    assert r.status_code == 502 and r.json()["error"]["code"] == "skynet_unreachable"
    await w.close()


def test_release_forgets_the_run(w: Wired) -> None:
    import asyncio

    w.bridge.release("e1")
    assert w.bridge.sent_for("e1") == (0, 0)
    asyncio.run(w.close())


# -- M5: the agent's schedule through the bridge ------------------------------------------


def with_scheduler(w: Wired) -> Scheduler:
    from skynet_agents.agents import AgentRegistry

    registry = AgentRegistry(w.settings.agents_dir)
    registry.load()
    w.bridge.scheduler = Scheduler(registry, w.chats, grace_s=600, tick_s=30)
    return w.bridge.scheduler


@run_async
async def test_get_and_set_schedule(w: Wired) -> None:
    sched = with_scheduler(w)
    r = await w.c.post("/tools/get_schedule", json={}, headers=w.token())
    assert r.status_code == 200 and r.json() == {
        "ok": True,
        "tz": "Europe/Podgorica",
        "jobs": [],
        "problems": [],
    }
    jobs = [
        {"cron": "0 9 * * 1-5", "chat_id": CHAT, "task": "утренняя сводка"},
        {"at": "2030-01-01T10:00", "chat_id": OTHER, "task": "разовое", "tz": "UTC"},
    ]
    r = await w.c.post("/tools/set_schedule", json={"jobs": jobs}, headers=w.token())
    body = r.json()
    assert (
        r.status_code == 200
        and body["ok"]
        and [j["task"] for j in body["jobs"]] == ["утренняя сводка", "разовое"]
    )
    assert body["jobs"][0]["cron"] == "0 9 * * 1-5" and body["jobs"][1]["at"] == "2030-01-01T10:00"
    assert body["jobs"][1]["tz"] == "UTC" and body["jobs"][0]["next_utc"].startswith("20")
    path = w.settings.agents_dir / "alpha" / "schedule.json"
    assert json.loads(path.read_text())["jobs"] == jobs
    r = await w.c.post("/tools/get_schedule", json={}, headers=w.token())
    assert [j["index"] for j in r.json()["jobs"]] == [1, 2]
    # a wrong job: nothing written, and the model learns what exactly is wrong
    r = await w.c.post(
        "/tools/set_schedule",
        json={
            "jobs": [
                {"cron": "каждый день", "chat_id": CHAT, "task": "x"},
                {"at": "2030-01-01T10:00", "chat_id": -42, "task": "y"},
            ]
        },  # noqa: E231
        headers=w.token(),
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_schedule"
    assert "job 1: cron" in r.json()["error"]["message"]
    assert json.loads(path.read_text())["jobs"] == jobs
    r = await w.c.post(
        "/tools/set_schedule",
        json={"jobs": [{"at": "2030-01-01T10:00", "chat_id": -42, "task": "y"}]},
        headers=w.token(),
    )
    assert r.status_code == 400 and "not allowed in job(s) 1" in r.json()["error"]["message"]
    r = await w.c.post("/tools/set_schedule", json={"jobs": []}, headers=w.token())
    assert r.status_code == 200 and json.loads(path.read_text()) == {"jobs": []}
    assert sched.notes_for("alpha") == []
    await w.close()


@run_async
async def test_schedule_tools_need_a_valid_token_and_a_known_run(w: Wired) -> None:
    with_scheduler(w)
    assert (await w.c.post("/tools/get_schedule", json={})).status_code == 401
    other = w.minter.mint(agent="alpha", user="1", exec_id="zz", ttl=60)
    r = await w.c.post(
        "/tools/set_schedule", json={"jobs": []}, headers={"Authorization": f"Bearer {other}"}
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "unknown_run"
    assert not (w.settings.agents_dir / "alpha" / "schedule.json").exists()
    await w.close()
