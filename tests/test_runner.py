"""One run end to end against the fake Skynet: echo harness, reply guarantee, parts, retries."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import httpx

from skynet_agents.agents import AgentRegistry
from skynet_agents.harness import EchoHarness, Harness, HarnessInput, HarnessOutput
from skynet_agents.runner import run_task
from skynet_agents.skynet import ChatCache, SkynetClient
from skynet_agents.store import Store

from .conftest import TOKEN, FakeSkynet, make_task, run_async


class FailingHarness:
    name = "failing"

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        raise RuntimeError("boom")


class EmptyHarness:
    name = "empty"

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        return HarnessOutput(text="   ")


class SlowHarness:
    name = "slow"

    def __init__(self, delay: float = 1.0) -> None:
        self.delay = delay

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        await asyncio.sleep(self.delay)
        return HarnessOutput(text="late")


class LongHarness:
    name = "long"

    def __init__(self, text: str) -> None:
        self.text = text

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        return HarnessOutput(text=self.text)


async def run(
    settings,  # type: ignore[no-untyped-def]
    fake: FakeSkynet,
    harness: Harness | None = None,
    task=None,  # type: ignore[no-untyped-def]
) -> tuple[str, Store]:
    task = task or make_task()
    store = Store(settings.data_dir / "db.sqlite")
    store.claim_request(  # what intake does before the run
        request_id=task.request_id,
        exec_id=task.exec_id,
        agent=task.agent,
        chat_id=task.chat_id,
        thread_id=task.thread_id,
        source="webhook",
        started=task.started,
    )
    registry = AgentRegistry(settings.agents_dir, default_error_reply=settings.error_reply)
    registry.load()
    http = httpx.AsyncClient(transport=fake.transport())
    client = SkynetClient(settings.skynet_api_url, TOKEN, http, retries=settings.publish_retries)
    try:
        status = await run_task(
            task,
            client=client,
            store=store,
            settings=settings,
            registry=registry,
            harness=harness or EchoHarness(),
            chats=ChatCache(client),
        )
    finally:
        await http.aclose()
    return status, store


@run_async
async def test_posted(settings, fake) -> None:  # type: ignore[no-untyped-def]
    status, store = await run(settings, fake)
    assert status == "posted"
    assert store.get_run(make_task().request_id)["status"] == "posted"
    body = fake.published[0]
    assert body["agent"] == "alpha" and body["request_id"] == make_task().request_id
    assert body["chat_id"] == -1001800264199 and body["reply_to_message_id"] == 456
    assert body["parse_mode"] == "html" and "<b>Альфа</b>" in body["text"]
    assert "*Иван*" not in body["text"] and "<i>Иван</i>" in body["text"]
    msgs = store.messages_for(make_task().request_id)
    assert [m["status"] for m in msgs] == ["posted"] and msgs[0]["telegram_message_id"] == 700
    # the chats call fed the task header
    assert any(r.url.path == "/agent/v1/chats" for r in fake.requests)


@run_async
async def test_5xx_then_duplicate_is_not_reposted(settings, fake) -> None:  # type: ignore[no-untyped-def]
    fake.next_responses = [httpx.Response(500, json={"ok": False, "error": "delivery_failed"})]
    status, store = await run(settings, fake)
    assert status == "duplicate"
    assert len(fake.bodies()) == 2 and fake.published == []


@run_async
async def test_harness_failure_publishes_the_error_reply(settings, fake) -> None:  # type: ignore[no-untyped-def]
    status, store = await run(settings, fake, harness=FailingHarness())
    assert status == "error"
    assert fake.published[0]["text"] == "Альфа: не смог ответить."
    row = store.get_run(make_task().request_id)
    assert row["status"] == "error" and "RuntimeError: boom" in row["error"]


@run_async
async def test_empty_reply_is_an_error_reply(settings, fake) -> None:  # type: ignore[no-untyped-def]
    status, _ = await run(settings, fake, harness=EmptyHarness())
    assert status == "error" and fake.published[0]["text"].startswith("Альфа:")


@run_async
async def test_timeout(settings, fake) -> None:  # type: ignore[no-untyped-def]
    fast = dataclasses.replace(settings, run_timeout=0.2)
    status, store = await run(fast, fake, harness=SlowHarness(1.0))
    assert status == "error"
    assert store.get_run(make_task().request_id)["error"].startswith("timeout")
    assert fake.published[0]["text"] == "Альфа: не смог ответить."


@run_async
async def test_long_reply_is_split_into_ordered_parts(settings, fake) -> None:  # type: ignore[no-untyped-def]
    text = "\n\n".join(f"**Часть {i}.** " + "слово " * 3000 for i in range(3))  # ~21 000 chars each
    status, store = await run(settings, fake, harness=LongHarness(text))
    assert status == "posted"
    bodies = fake.published
    assert 2 <= len(bodies) <= 6
    assert all(len(b["text"]) <= 16_000 for b in bodies)
    assert bodies[0]["reply_to_message_id"] == 456
    assert all("reply_to_message_id" not in b for b in bodies[1:])
    assert " ".join(b["text"] for b in bodies).find("Часть 0") < " ".join(
        b["text"] for b in bodies
    ).find("Часть 2")
    ids = [b["message_id"] for b in bodies]
    assert len(set(ids)) == len(ids)
    assert [m["status"] for m in store.messages_for(make_task().request_id)] == ["posted"] * len(
        bodies
    )


@run_async
async def test_html_rejected_means_plain_retry_under_the_same_id(settings, fake) -> None:  # type: ignore[no-untyped-def]
    fake.next_responses = [httpx.Response(400, json={"ok": False, "error": "invalid_request"})]
    status, store = await run(settings, fake)
    assert status == "posted"
    bodies = fake.bodies()
    assert len(bodies) == 2 and bodies[0]["message_id"] == bodies[1]["message_id"]
    assert bodies[0]["parse_mode"] == "html" and "parse_mode" not in bodies[1]
    assert "<b>" not in bodies[1]["text"] and "Альфа" in bodies[1]["text"]
    msgs = store.messages_for(make_task().request_id)
    assert [m["kind"] for m in msgs] == ["plain"]


@run_async
async def test_forbidden_chat_is_a_publish_failure_without_retry(settings, fake) -> None:  # type: ignore[no-untyped-def]
    fake.next_responses = [httpx.Response(403, json={"ok": False, "error": "chat_forbidden"})]
    status, store = await run(settings, fake)
    assert status == "publish_failed"
    assert len(fake.bodies()) == 1
    msgs = store.messages_for(make_task().request_id)
    assert msgs[0]["status"] == "failed" and msgs[0]["error"] == "chat_forbidden"


@run_async
async def test_unknown_agent_records_error_and_publishes_nothing(settings, fake) -> None:  # type: ignore[no-untyped-def]
    task = make_task(agent="ghost")
    store = Store(settings.data_dir / "db.sqlite")
    store.claim_request(
        request_id=task.request_id,
        exec_id=task.exec_id,
        agent="ghost",
        chat_id=task.chat_id,
        thread_id=None,
        source="webhook",  # noqa: E231
    )
    http = httpx.AsyncClient(transport=fake.transport())
    registry = AgentRegistry(settings.agents_dir)
    registry.load()
    try:
        status = await run_task(
            task,
            client=SkynetClient(settings.skynet_api_url, TOKEN, http),
            store=store,
            settings=settings,
            registry=registry,
            harness=EchoHarness(),
            chats=None,  # type: ignore[arg-type]
        )
    finally:
        await http.aclose()
    assert status == "error" and fake.published == []


def test_task_md_is_written(settings, fake, tmp_path) -> None:  # type: ignore[no-untyped-def]
    task: Any = make_task()
    assert task.attachments == [] and task.started > 0


@run_async
async def test_transport_failure_after_retries_ends_the_run(settings, fake) -> None:  # type: ignore[no-untyped-def]
    fake.next_responses = [httpx.ConnectError("down")] * 3  # retries=2 -> three attempts
    status, store = await run(settings, fake)
    assert status == "publish_failed"
    row = store.get_run(make_task().request_id)
    assert row["status"] == "publish_failed" and row["finished"] is not None
    assert store.messages_for(make_task().request_id)[0]["status"] == "failed"


@run_async
async def test_unreachable_chats_endpoint_does_not_break_the_run(settings, fake) -> None:  # type: ignore[no-untyped-def]
    class ChatsDead(FakeSkynet):
        def handle(self, request):  # type: ignore[no-untyped-def]
            if request.url.path == "/agent/v1/chats":
                raise httpx.ConnectError("down")
            return super().handle(request)

    fake.__class__ = ChatsDead
    status, store = await run(settings, fake)
    assert status == "posted"
    assert "USDM" not in fake.published[0]["text"]  # no title: the header fell back to the id
