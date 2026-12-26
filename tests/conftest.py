"""Fixtures: the mock Skynet (skynet_agents/testing/mock_skynet.py — the shapes and codes of
docs/contracts/skynet-agent-api.md) over httpx.ASGITransport, a temporary agents/ directory with
two agents, settings, and the app wired to the mock. Async tests run without pytest-asyncio."""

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
from skynet_agents.testing.mock_skynet import MockSkynet

TOKEN = "test-token"
CHAT = -1001800264199


def run_async(test: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an async test (may take sync fixtures)."""

    @functools.wraps(test)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return asyncio.run(test(*args, **kwargs))

    return wrapper


class FakeSkynet:
    """The shared mock (skynet_agents.testing.mock_skynet) with the helpers the tests use. Chats
    and publishing follow the contract's order: bearer -> validate -> reserve the delivery key ->
    deliver. `next_responses` scripts what a delivery does (an httpx.Response or a transport
    Exception); a 5xx or an exception after reservation makes the retry a `duplicate`."""

    def __init__(self, token: str = TOKEN) -> None:
        self.mock = MockSkynet(token=token)
        self.app = self.mock.app()

    @property
    def chats(self) -> dict[str, list[dict[str, Any]]]:
        return self.mock.chats

    @property
    def published(self) -> list[dict[str, Any]]:
        return self.mock.published

    @property
    def requests(self) -> list[httpx.Request]:
        return self.mock.requests

    @property
    def next_responses(self) -> list[httpx.Response | Exception]:
        return self.mock.next_responses

    @next_responses.setter
    def next_responses(self, value: list[httpx.Response | Exception]) -> None:
        self.mock.next_responses = value

    def transport(self) -> httpx.ASGITransport:
        return httpx.ASGITransport(app=self.app)

    def bodies(self) -> list[dict[str, Any]]:
        return self.mock.bodies()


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
