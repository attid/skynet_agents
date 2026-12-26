"""Fixtures: a fake Skynet behind httpx.MockTransport (shapes and codes of
docs/contracts/skynet-agent-api.md), a temporary agents/ directory with two agents, settings, and
the app wired to the fake. Async tests run without pytest-asyncio (`run_async`)."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from skynet_agents.app import create_app
from skynet_agents.config import Settings
from skynet_agents.dispatcher import RunTask

TOKEN = "test-token"
CHAT = -1001800264199


def run_async(test: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an async test (may take sync fixtures)."""

    @functools.wraps(test)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return asyncio.run(test(*args, **kwargs))

    return wrapper


class FakeSkynet:
    """Chats and text publishing in the contract's order: bearer -> validate -> reserve the
    delivery key -> deliver. `next_responses` scripts what the delivery does (a Response or a
    transport Exception); a 5xx or an exception after reservation makes the retry a `duplicate`."""

    def __init__(self, token: str = TOKEN) -> None:
        self.token = token
        self.chats: dict[str, list[dict[str, Any]]] = {}
        self.published: list[dict[str, Any]] = []  # bodies that got 200 ok
        self.requests: list[httpx.Request] = []
        self.next_responses: list[httpx.Response | Exception] = []
        self._reserved: set[tuple[str, str]] = set()

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"ok": False, "error": "unauthorized"})
        path = request.url.path
        if request.method == "GET" and path == "/agent/v1/chats":
            agent = request.url.params.get("agent") or ""
            if agent not in self.chats:
                return httpx.Response(403, json={"ok": False, "error": "agent_forbidden"})
            return httpx.Response(200, json={"chats": self.chats[agent]})
        if request.method == "POST" and path == "/agent/v1/messages":
            return self._publish(request, json.loads(request.content))
        return httpx.Response(404, json={"ok": False, "error": "invalid_request"})

    def _publish(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if not body.get("text") or len(body["text"]) > 16_000:
            return httpx.Response(400, json={"ok": False, "error": "text_too_long"})
        scripted = self.next_responses[0] if self.next_responses else None
        if isinstance(scripted, httpx.Response) and scripted.status_code < 500:
            self.next_responses.pop(0)  # refused before any reservation
            return scripted
        key = (body["agent"], body["message_id"])
        if key in self._reserved:
            return httpx.Response(200, json={"ok": False, "duplicate": True})
        self._reserved.add(key)
        if scripted is not None:
            self.next_responses.pop(0)
            if isinstance(scripted, Exception):
                self._reserved.discard(key)  # the request never reached Skynet
                raise scripted
            return scripted
        self.published.append(body)
        return httpx.Response(
            200,
            json={"ok": True, "message_id": 699 + len(self.published), "chat_id": body["chat_id"]},
        )

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.method == "POST"]


@pytest.fixture
def agents_dir(tmp_path: Path) -> Path:
    root = tmp_path / "agents"
    for agent_id, name in (("alpha", "Альфа"), ("beta", "Бета")):
        d = root / agent_id
        d.mkdir(parents=True)
        (d / "config.json").write_text(
            json.dumps(
                {
                    "agent_id": agent_id,
                    "display_name": name,
                    "timezone": "Europe/Podgorica",
                    "error_reply": f"{name}: не смог ответить.",
                }
            ),
            encoding="utf-8",
        )
    (root / "_template").mkdir()
    (root / "_template" / "config.json").write_text('{"agent_id": "template"}', encoding="utf-8")
    (root / "nocode").mkdir()  # no config.json: not an agent
    return root


@pytest.fixture
def settings(agents_dir: Path, tmp_path: Path) -> Settings:
    return Settings(
        agents_auth_token=TOKEN,
        skynet_api_url="http://skynet.test",
        data_dir=tmp_path / "data",
        agents_dir=agents_dir,
        publish_retries=2,
        run_timeout=2.0,
    )


@pytest.fixture
def fake() -> FakeSkynet:
    f = FakeSkynet()
    f.chats["alpha"] = [{"chat_id": CHAT, "title": "USDM"}]
    f.chats["beta"] = [{"chat_id": CHAT, "title": None}]
    return f


@pytest.fixture
def app(settings: Settings, fake: FakeSkynet):  # type: ignore[no-untyped-def]
    return create_app(settings, http_client=httpx.AsyncClient(transport=fake.transport()))


def make_task(**kw: Any) -> RunTask:
    base: dict[str, Any] = {
        "request_id": "3f2c9a1e8b7d4c6e9f0a1b2c3d4e5f60",
        "agent": "alpha",
        "chat_id": CHAT,
        "thread_id": None,
        "reply_to_message_id": 456,
        "author": {"user_id": 123, "username": "ivan", "full_name": "Иван"},
        "text": "проверь расчёт",
        "context": {
            "quote": "30 участников",
            "reply_message_id": 450,
            "reply_text": "30 по 5",
            "reply_author": "Пётр",
        },
        "attachments": [],
        "media_group_id": None,
        "started": time.time(),
    }
    base.update(kw)
    return RunTask(**base)


def task_body(**kw: Any) -> dict[str, Any]:
    """A valid task as Skynet sends it (contract, Этап 1 example)."""
    t = make_task(**kw)
    return {
        "request_id": t.request_id,
        "agent": t.agent,
        "chat_id": t.chat_id,
        "thread_id": t.thread_id,
        "reply_to_message_id": t.reply_to_message_id,
        "author": t.author,
        "text": t.text,
        "context": t.context,
        "media_group_id": t.media_group_id,
        "attachments": t.attachments,
    }


@contextlib.asynccontextmanager
async def running(app):  # type: ignore[no-untyped-def]
    """The app with its lifespan (store, client, dispatcher) and an HTTP client over ASGI."""
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://harness"
        ) as c:
            yield c


async def settle(app) -> None:  # type: ignore[no-untyped-def]
    """Wait until the dispatcher has nothing running or queued."""
    d = app.state.dispatcher
    for _ in range(500):
        if d.active == 0 and d.queue_size() == 0:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("dispatcher did not settle")
