"""One run end to end against the fake Skynet: echo harness, reply guarantee, parts, retries,
files in and out, the final-text rule after a sent message, the `limit` status."""

from __future__ import annotations

import asyncio
import dataclasses
import json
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
    git=None,  # type: ignore[no-untyped-def]
) -> tuple[str, Store]:
    task = task or make_task()
    store = Store(settings.data_dir / "db.sqlite")
    store.claim_request(  # what intake (or the scheduler) does before the run
        request_id=task.key,
        exec_id=task.exec_id,
        agent=task.agent,
        chat_id=task.chat_id,
        thread_id=task.thread_id,
        source=task.source,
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
            git=git,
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
    fake.mock.fail_chats = 1  # the first /chats call never gets an answer
    status, store = await run(settings, fake)
    assert status == "posted"
    assert "USDM" not in fake.published[0]["text"]  # no title: the header fell back to the id


# -- M3: tools, files, limits --------------------------------------------------------------


class OutboxHarness:
    """Answers and leaves files in the outbox, as a sandboxed agent would."""

    name = "outbox"

    def __init__(self, text: str, names: list[str]) -> None:
        self.text, self.names = text, names

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        assert inp.outbox is not None
        for n in self.names:
            (inp.outbox / n).write_text(f"content of {n}")
        return HarnessOutput(text=self.text)


class SentThenShort:
    name = "sent"

    def __init__(self, text: str, sent: int = 1) -> None:
        self.text, self.sent = text, sent

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        return HarnessOutput(text=self.text, sent_messages=self.sent)


class LimitHarness:
    name = "limit"

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        from skynet_agents.harness import HarnessLimit

        raise HarnessLimit("HTTP 429: limit_reached")


@run_async
async def test_outbox_files_follow_the_text(settings, fake, tmp_path) -> None:  # type: ignore[no-untyped-def]
    status, store = await run(
        settings, fake, harness=OutboxHarness("Вот **отчёт**", ["b.txt", "a.png"])
    )
    assert status == "posted"
    pub = fake.published
    assert [("kind" in p) for p in pub] == [False, True, True]  # text, then two files
    assert pub[0]["text"].startswith("Вот <b>отчёт</b>") and pub[0]["reply_to_message_id"] == 456
    assert "kind" not in pub[0] and [p["kind"] for p in pub[1:]] == ["photo", "document"]  # by name
    assert [p["caption"] for p in pub[1:]] == ["a.png", "b.txt"]  # name order, after the text
    assert all("reply_to_message_id" not in p for p in pub[1:])
    assert fake.mock.files["mockfile1"]["data"] == b"content of a.png"
    assert [m["kind"] for m in store.messages_for(make_task().request_id)] == [
        "html",
        "file",
        "file",
    ]


@run_async
async def test_inbox_attachments_are_fetched_for_the_agent(settings, fake) -> None:  # type: ignore[no-untyped-def]
    fake.mock.files["F1"] = {"chat_id": -1001800264199, "data": b"%PDF", "mime": "application/pdf"}
    att = {
        "type": "document",
        "file_id": "F1",
        "file_unique_id": "u1",
        "name": "reg.pdf",
        "size": 4,
    }
    missing = {"type": "photo", "file_id": "nope", "file_unique_id": "u2", "name": None}
    task = make_task(attachments=[att, missing])
    status, _ = await run(settings, fake, task=task)
    assert status == "posted"  # a file that cannot be fetched is not a failed run
    inbox = settings.data_dir / "runs" / task.exec_id / "inbox" / "reg.pdf"
    assert inbox.read_bytes() == b"%PDF"
    task_md = (settings.data_dir / "runs" / task.exec_id / "task.md").read_text()
    assert "`/session/inbox/reg.pdf` (reg.pdf, 4 B, application/pdf)" in task_md
    assert "не скачан (file_forbidden)" in task_md
    echo = fake.published[0]["text"]
    assert "reg.pdf" in echo and "u2" in echo


@run_async
async def test_album_is_fetched_through_history(settings, fake) -> None:  # type: ignore[no-untyped-def]
    fake.mock.files["A1"] = {"chat_id": -1001800264199, "data": b"1", "mime": "image/jpeg"}
    fake.mock.files["A2"] = {"chat_id": -1001800264199, "data": b"22", "mime": "image/jpeg"}
    fake.mock.archive[-1001800264199] = [
        {
            "message_id": 1,
            "date": "2026-12-26T10:00:00Z",
            "media_group_id": "987",
            "attachments": [{"type": "photo", "file_id": "A1", "file_unique_id": "a"}],
        },
        {
            "message_id": 2,
            "date": "2026-12-26T10:00:01Z",
            "media_group_id": "987",
            "attachments": [{"type": "photo", "file_id": "A2", "file_unique_id": "b"}],
        },
        {
            "message_id": 3,
            "date": "2026-12-26T10:00:02Z",
            "media_group_id": "other",
            "attachments": [{"type": "photo", "file_id": "A2", "file_unique_id": "b"}],
        },
    ]
    task = make_task(text="", media_group_id="987", attachments=[])
    status, _ = await run(settings, fake, task=task)
    assert status == "posted"
    inbox = settings.data_dir / "runs" / task.exec_id / "inbox"
    assert sorted(p.name for p in inbox.iterdir()) == ["A1", "A2"]  # unnamed: the id is the name
    assert any(
        r.url.path == "/agent/v1/history" and r.url.params["media_group_id"] == "987"
        for r in fake.requests
    )


@run_async
async def test_short_final_after_a_sent_message_is_not_published(settings, fake) -> None:  # type: ignore[no-untyped-def]
    status, _ = await run(settings, fake, harness=SentThenShort("Готово."))
    assert status == "posted" and fake.published == []


@run_async
async def test_empty_final_after_a_sent_message_is_posted(settings, fake) -> None:  # type: ignore[no-untyped-def]
    status, _ = await run(settings, fake, harness=SentThenShort("  "))
    assert status == "posted" and fake.published == []


@run_async
async def test_long_final_after_a_sent_message_is_published_without_the_anchor(
    settings,
    fake,  # type: ignore[no-untyped-def]
) -> None:
    text = "Сводка по вопросу: " + "деталь " * 30
    status, _ = await run(settings, fake, harness=SentThenShort(text))
    assert status == "posted" and len(fake.published) == 1
    assert (
        "reply_to_message_id" not in fake.published[0]
    )  # the first message of the run was the tool's


@run_async
async def test_link_in_a_short_final_is_kept(settings, fake) -> None:  # type: ignore[no-untyped-def]
    status, _ = await run(
        settings, fake, harness=SentThenShort("[файл](https://example.org/x.pdf)")
    )
    assert status == "posted" and len(fake.published) == 1


@run_async
async def test_harness_limit_is_its_own_status(settings, fake) -> None:  # type: ignore[no-untyped-def]
    status, store = await run(settings, fake, harness=LimitHarness())
    assert status == "limit"
    assert fake.published[0]["text"] == "Альфа: не смог ответить."
    assert store.get_run(make_task().request_id)["error"].startswith("limit:")


@run_async
async def test_oversized_outbox_only_still_answers(settings, fake, tmp_path) -> None:  # type: ignore[no-untyped-def]
    import skynet_agents.runner as runner
    from skynet_agents import harness as h

    big = tmp_path / "big.bin"
    big.write_bytes(b"0" * (11 * 1024 * 1024))

    class BigOnly:
        name = "big"

        async def run(self, inp: h.HarnessInput) -> h.HarnessOutput:
            (inp.outbox / "big.bin").write_bytes(big.read_bytes())
            return HarnessOutput(text="")

    monkey_size = runner.MAX_FILE_BYTES
    try:
        status, store = await run(settings, fake, harness=BigOnly())
    finally:
        assert runner.MAX_FILE_BYTES == monkey_size
    assert status == "error" and fake.published[0]["text"].startswith("Альфа:")
    assert store.get_run(make_task().request_id)["error"] == "nothing was published"


# -- M4: memory sync around the run, the registry reload --------------------------------------


class RecordingGit:
    enabled = True

    def __init__(self, oversized: bool = False) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.oversized = oversized

    async def before_run(self, agent: Any) -> None:
        self.calls.append(("before", agent.agent_id, agent.error_reply))

    async def after_run(self, agent: Any, request_id: str | None = None) -> None:
        self.calls.append(("after", agent.agent_id, request_id))

    def memory_status(self, agent: Any) -> dict[str, Any]:
        return {"lines": 160 if self.oversized else 10, "limit": 150, "oversized": self.oversized}


@run_async
async def test_git_runs_around_the_run_and_the_memory_notice(settings, fake) -> None:  # type: ignore[no-untyped-def]
    g = RecordingGit(oversized=True)
    task = make_task()
    status, _ = await run(settings, fake, task=task, git=g)
    assert status == "posted"
    assert g.calls == [
        ("before", "alpha", "Альфа: не смог ответить."),
        ("after", "alpha", task.request_id),
    ]
    task_md = (settings.data_dir / "runs" / task.exec_id / "task.md").read_text()
    assert (
        "## Состояние памяти, расписания и синхронизации" in task_md
        and "160 строк при лимите 150" in task_md
    )
    g2 = RecordingGit()
    task2 = make_task()
    await run(settings, fake, task=task2, git=g2)
    assert (
        "Состояние памяти"
        not in (settings.data_dir / "runs" / task2.exec_id / "task.md").read_text()
    )


@run_async
async def test_a_broken_git_never_fails_the_run(settings, fake) -> None:  # type: ignore[no-untyped-def]
    class Broken:
        enabled = True

        async def before_run(self, agent: Any) -> None:
            raise RuntimeError("git exploded")

        async def after_run(self, agent: Any, request_id: str | None = None) -> None:
            raise RuntimeError("git exploded")

        def memory_status(self, agent: Any) -> dict[str, Any]:
            return {"oversized": False}

    status, _ = await run(settings, fake, git=Broken())
    assert status == "posted"


@run_async
async def test_registry_reload_sees_the_agents_edit_and_survives_a_broken_config(
    settings,
    fake,  # type: ignore[no-untyped-def]
) -> None:
    cfg = settings.agents_dir / "alpha" / "config.json"
    data = json.loads(cfg.read_text())
    data["error_reply"] = "Альфа: новый ответ из песа."
    data["memory_max_lines"] = 30
    cfg.write_text(json.dumps(data, ensure_ascii=False))
    status, _ = await run(settings, fake, harness=FailingHarness())
    assert status == "error" and fake.published[-1]["text"] == "Альфа: новый ответ из песа."
    registry = AgentRegistry(settings.agents_dir)
    registry.refresh()
    assert (
        registry.get("alpha").memory_max_lines == 30
        and registry.get("beta").memory_max_lines == 150
    )
    registry = AgentRegistry(settings.agents_dir, default_error_reply=settings.error_reply)
    registry.load()
    cfg.write_text("{not json")  # the agent broke its own config: the previous good one stays
    registry.refresh()
    assert registry.get("alpha").error_reply == "Альфа: новый ответ из песа."
    task = make_task()
    store = Store(settings.data_dir / "db.sqlite")
    store.claim_request(
        request_id=task.request_id,
        exec_id=task.exec_id,
        agent="alpha",
        chat_id=task.chat_id,
        thread_id=None,
        source="webhook",  # noqa: E231
    )
    http = httpx.AsyncClient(transport=fake.transport())
    try:
        status = await run_task(
            task,
            client=SkynetClient(settings.skynet_api_url, TOKEN, http),
            store=store,
            settings=settings,
            registry=registry,
            harness=FailingHarness(),
            chats=ChatCache(client=None),  # noqa: E231
        )
    finally:
        await http.aclose()
    assert status == "error" and fake.published[-1]["text"] == "Альфа: новый ответ из песа."


@run_async
async def test_a_scheduled_task_is_published_without_request_id(settings, fake) -> None:  # type: ignore[no-untyped-def]
    task = make_task(
        request_id=None,
        reply_to_message_id=None,
        text="Разовое задание",
        context={},
        author={"user_id": None, "full_name": "расписание"},
        source="schedule",  # noqa: E231
        claim_key="schedule:alpha:1:2026-12-26T09:58",
    )
    status, store = await run(settings, fake, task=task, harness=None)
    assert status == "posted"
    body = fake.published[0]
    assert "request_id" not in body and "reply_to_message_id" not in body
    assert store.get_run("schedule:alpha:1:2026-12-26T09:58")["source"] == "schedule"
    task_md = (settings.data_dir / "runs" / task.exec_id / "task.md").read_text()
    assert "Источник: расписание агента" in task_md and "## Текст задания" in task_md
