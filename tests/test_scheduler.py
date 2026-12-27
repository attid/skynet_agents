"""The schedule: cron parsing and its next occurrence (incl. the DST days), one-shot jobs, job
validation with messages the agent can act on, the file, and the scheduler's tick — fires each
occurrence once, catches up within the grace window after a start, never crashes on a broken
file, drops one-shots after they run."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from skynet_agents.agents import AgentRegistry
from skynet_agents.scheduler import (
    Cron,
    ScheduleError,
    ScheduleFile,
    Scheduler,
    to_utc,
    validate_jobs,
)
from skynet_agents.skynet import ChatCache, SkynetClient

from .conftest import CHAT, TOKEN, FakeSkynet, run_async

PODGORICA = "Europe/Podgorica"  # UTC+1 in winter, UTC+2 in summer (DST on the last Sundays)


def test_cron_fields() -> None:
    c = Cron("*/15 9-17 1 JAN mon-fri")
    assert c.minute == set(range(0, 60, 15)) and c.hour == set(range(9, 18))
    assert c.dom == {1} and c.month == {1} and c.dow == {1, 2, 3, 4, 5}
    assert Cron("0 6 * * 7").dow == {0}  # 7 is Sunday too
    assert Cron("* 0 * * *").minute is None and Cron("0 0 * * *").dom is None
    assert Cron("0 22-2 * * *").hour == {22, 23, 0, 1, 2}  # a wrapping range
    assert Cron("0 0 1-10/3 * *").dom == {1, 4, 7, 10}
    assert Cron("0,30 8,18 * * *").minute == {0, 30} and Cron("0,30 8,18 * * *").hour == {8, 18}
    for bad in (
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 32 * *",
        "* * * 13 *",
        "* * * * MONX",
        "*/0 * * * *",
        "a * * * *",
        "1- * * * *",
        "* * * * sun mon",
    ):  # noqa: E501
        with pytest.raises(ScheduleError):
            Cron(bad)


def test_cron_next_occurrence() -> None:
    # 2026-12-25 is a Friday: weekdays at 09:00 -> next is Monday the 28th
    assert Cron("0 9 * * 1-5").next_after(datetime(2026, 12, 25, 10, 0)) == datetime(
        2026, 12, 28, 9, 0
    )
    assert Cron("0 9 * * 1-5").next_after(datetime(2026, 12, 25, 8, 0)) == datetime(
        2026, 12, 25, 9, 0
    )
    assert Cron("*/15 * * * *").next_after(datetime(2026, 12, 26, 10, 7)) == datetime(
        2026, 12, 26, 10, 15
    )
    assert Cron("*/15 * * * *").next_after(datetime(2026, 12, 26, 10, 15)) == datetime(
        2026, 12, 26, 10, 30
    )
    assert Cron("0 6 1 * *").next_after(datetime(2026, 12, 26)) == datetime(2027, 1, 1, 6, 0)
    assert Cron("30 2 29 2 *").next_after(datetime(2026, 1, 1)) == datetime(2028, 2, 29, 2, 30)
    # the 13th or a Friday (both restricted: either matches); the 1st of the month otherwise
    assert Cron("0 0 13 * 5").next_after(datetime(2026, 12, 26)) == datetime(2027, 1, 1, 0, 0)
    assert Cron("0 0 1 * *").next_after(datetime(2026, 12, 26)) == datetime(2027, 1, 1, 0, 0)
    assert Cron("0 22-2 * * *").next_after(datetime(2026, 12, 26, 23, 30)) == datetime(
        2026, 12, 27, 0, 0
    )
    assert Cron("0 0 31 2 *").next_after(datetime(2026, 1, 1)) is None  # never


def test_dst_boundaries() -> None:
    # 2026-03-29 02:00 -> 03:00 in Podgorica; 2026-10-25 03:00 -> 02:00
    nine = Cron("0 9 * * *")
    before = to_utc(nine.next_after(datetime(2026, 3, 27, 12, 0)), PODGORICA)  # type: ignore[arg-type]
    after = to_utc(nine.next_after(datetime(2026, 3, 28, 12, 0)), PODGORICA)  # type: ignore[arg-type]
    assert before.strftime("%Y-%m-%d %H:%M%z") == "2026-03-28 08:00+0000"  # 09:00 at +01:00
    assert after.strftime("%Y-%m-%d %H:%M%z") == "2026-03-29 07:00+0000"  # 09:00 at +02:00
    hole = to_utc(Cron("30 2 * * *").next_after(datetime(2026, 3, 28, 12, 0)), PODGORICA)  # type: ignore[arg-type]
    assert (
        hole.date().isoformat() == "2026-03-29"
    )  # a time that does not exist still lands on its day
    ambiguous = to_utc(Cron("30 2 * * *").next_after(datetime(2026, 10, 24, 12, 0)), PODGORICA)  # type: ignore[arg-type]
    assert ambiguous.strftime("%Y-%m-%d %H:%M%z") == "2026-10-25 00:30+0000"  # the first of the two


def test_validate_jobs() -> None:
    good = [
        {"cron": "0 9 * * 1-5", "chat_id": CHAT, "task": "утренняя сводка"},
        {"at": "2026-12-27T10:00", "chat_id": CHAT, "task": "напомни", "tz": "UTC", "thread_id": 5},
    ]
    jobs, errors = validate_jobs(good, PODGORICA)
    assert not errors and [j.tz for j in jobs] == [PODGORICA, "UTC"]
    assert jobs[0].cron is not None and jobs[0].cron.expr == "0 9 * * 1-5"
    assert jobs[1].at == datetime(2026, 12, 27, 10, 0) and jobs[1].thread_id == 5
    bad = [
        {"cron": "x", "at": "2026-12-27T10:00", "chat_id": CHAT, "task": "both"},
        {"chat_id": CHAT, "task": "neither"},
        {"cron": "* * * * *", "chat_id": CHAT, "task": "   "},
        {"cron": "* * * * *", "chat_id": "-100", "task": "str chat"},
        {"cron": "* * * * *", "chat_id": CHAT, "task": "tz", "tz": "Mars/Olympus"},
        {"at": "tomorrow", "chat_id": CHAT, "task": "at"},
        {"cron": "0 0 31 2 *", "chat_id": CHAT, "task": "never fires"},
        "not an object",
    ]
    jobs2, errors2 = validate_jobs(bad, PODGORICA)
    assert jobs2 == []
    assert [e.split(":")[0] for e in errors2] == [f"job {i}" for i in range(1, 9)]
    assert "exactly one of cron or at" in errors2[0] and "never fires" in errors2[6]
    assert validate_jobs("nope", PODGORICA) == ([], ["jobs must be a list, got str"])


def test_schedule_file(tmp_path: Path) -> None:
    sf = ScheduleFile(tmp_path / "alpha" / "schedule.json", PODGORICA)
    assert sf.read() == ([], [])  # no file: no schedule, no problem
    sf.path.parent.mkdir()
    sf.path.write_text("{not json")
    jobs, problems = sf.read()
    assert jobs == [] and problems and problems[0].startswith("schedule.json:")
    sf.path.write_text('{"jobs": {"cron": "x"}}')
    assert sf.read()[1] == ['schedule.json: expected {"jobs": [...]}']
    sf.write([{"cron": "0 9 * * *", "chat_id": CHAT, "task": "x"}])
    assert json.loads(sf.path.read_text()) == {
        "jobs": [{"cron": "0 9 * * *", "chat_id": CHAT, "task": "x"}]
    }
    assert len(sf.read()[0]) == 1 and not sf.path.with_suffix(".json.tmp").exists()


class Rig:
    """Two agents, a fake Skynet for the chat list, a scheduler with a settable clock."""

    def __init__(self, agents_dir: Path, fake: FakeSkynet, now: datetime) -> None:
        self.registry = AgentRegistry(agents_dir, default_error_reply="x")
        self.registry.load()
        http = httpx.AsyncClient(transport=fake.transport())
        self.chats = ChatCache(SkynetClient("http://skynet.test", TOKEN, http))
        self.http = http
        self.now = now
        self.scheduler = Scheduler(
            self.registry, self.chats, grace_s=600, tick_s=30, now=lambda: self.now
        )
        self.alpha = agents_dir / "alpha" / "schedule.json"

    def set(self, jobs: Any) -> None:
        ScheduleFile(self.alpha, PODGORICA).write(jobs)

    async def close(self) -> None:
        await self.http.aclose()


NOW = datetime(2026, 12, 26, 10, 7, 30, tzinfo=UTC)  # 11:07:30 in Podgorica


@run_async
async def test_tick_fires_each_occurrence_once(agents_dir: Path, fake: FakeSkynet) -> None:
    r = Rig(agents_dir, fake, NOW)
    try:
        r.set([{"cron": "* * * * *", "chat_id": CHAT, "task": "ежеминутно"}])
        first = await r.scheduler.tick()  # boot: the last 10 minutes count -> one catch-up run
        assert len(first) == 1 and first[0].claim_key == "schedule:alpha:1:2026-12-26T09:58"
        t = first[0]
        assert t.request_id is None and t.key == t.claim_key and t.source == "schedule"
        assert t.chat_id == CHAT and t.text == "ежеминутно" and t.reply_to_message_id is None
        assert t.context["schedule"] == {
            "job": 1,
            "tz": PODGORICA,
            "at": "2026-12-26T09:58:00+00:00",
        }
        assert await r.scheduler.tick() == []  # one catch-up, then the clock counts from now
        assert await r.scheduler.tick() == []
        r.now = NOW + __import__("datetime").timedelta(
            seconds=150
        )  # 11:10:00: 11:08 and 11:09 are overdue
        again = await r.scheduler.tick()
        assert len(again) == 1 and again[0].claim_key == "schedule:alpha:1:2026-12-26T10:08"
        assert await r.scheduler.tick() == []  # one run, not a burst
        st = r.scheduler.status()
        assert st["fired"] == 2 and st["agents"]["alpha"]["jobs"] == 1
        assert st["agents"]["alpha"]["last_utc"] == "2026-12-26T10:08:00+00:00"
    finally:
        await r.close()


@run_async
async def test_a_new_job_does_not_catch_up_but_boot_does(
    agents_dir: Path, fake: FakeSkynet
) -> None:
    r = Rig(agents_dir, fake, NOW)
    try:
        await r.scheduler.tick()  # boot is over
        r.set([{"cron": "*/5 * * * *", "chat_id": CHAT, "task": "каждые пять минут"}])
        assert (
            await r.scheduler.tick() == []
        )  # added at 11:07: the 11:05 occurrence is not caught up
        r.now = datetime(2026, 12, 26, 10, 10, 5, tzinfo=UTC)  # 11:10:05
        due = await r.scheduler.tick()
        assert len(due) == 1 and due[0].claim_key.endswith("T10:10")
        fresh = Scheduler(r.registry, r.chats, grace_s=600, tick_s=30, now=lambda: r.now)
        # a restart at 11:10:05: the 11:05 occurrence is within the grace window and was never fired
        caught = await fresh.tick()
        assert [d.claim_key for d in caught] == ["schedule:alpha:1:2026-12-26T10:05"]
        assert await fresh.tick() == []
    finally:
        await r.close()


@run_async
async def test_broken_schedule_is_a_note_not_a_crash(agents_dir: Path, fake: FakeSkynet) -> None:
    r = Rig(agents_dir, fake, NOW)
    try:
        r.alpha.write_text(
            '{"jobs": [{"cron": "every day", "chat_id": -1001800264199, "task": "x"},'
            ' {"cron": "0 9 * * *", "chat_id": 42, "task": "чужой чат"}]}'
        )
        assert await r.scheduler.tick() == []
        note = r.scheduler.notes_for("alpha")
        assert len(note) == 1 and "job 1" in note[0] and "set_schedule" in note[0]
        problems = r.scheduler.status()["agents"]["alpha"]["problems"]
        assert any("chat 42" in p for p in problems) and r.scheduler.notes_for("beta") == []
        r.alpha.write_text("{not json")
        await r.scheduler.tick()
        notes = r.scheduler.notes_for("alpha")
        assert (
            len(notes) == 1 and "schedule.json" in notes[0]
        )  # the problem stays until it is fixed
        assert r.scheduler.describe("alpha")["problems"]
    finally:
        await r.close()


@run_async
async def test_one_shot_fires_once_and_leaves_the_file(agents_dir: Path, fake: FakeSkynet) -> None:
    r = Rig(agents_dir, fake, NOW)
    try:
        r.set(
            [
                {"at": "2026-12-26T11:05", "chat_id": CHAT, "task": "пять минут назад"},
                {"at": "2026-12-26T09:00", "chat_id": CHAT, "task": "давно"},
                {"at": "2026-12-26T11:20", "chat_id": CHAT, "task": "скоро"},
            ]
        )
        due = await r.scheduler.tick()
        assert [d.text for d in due] == [
            "пять минут назад"
        ]  # within the grace window; "давно" is not
        left = [j["task"] for j in json.loads(r.alpha.read_text())["jobs"]]
        assert left == ["скоро"]  # fired and expired one-shots are removed
        notes = r.scheduler.notes_for("alpha")
        assert len(notes) == 1 and "fired, removed" in notes[0] and "in the past" in notes[0]
        assert r.scheduler.notes_for("alpha") == []  # the agent reads them once
        r.now = datetime(2026, 12, 26, 10, 20, 0, tzinfo=UTC)  # 11:20:00
        due = await r.scheduler.tick()
        assert [d.text for d in due] == ["скоро"] and json.loads(r.alpha.read_text()) == {
            "jobs": []
        }
        assert await r.scheduler.tick() == []
    finally:
        await r.close()


@run_async
async def test_chat_must_be_one_of_the_agents(agents_dir: Path, fake: FakeSkynet) -> None:
    r = Rig(agents_dir, fake, NOW)
    try:
        r.set([{"cron": "* * * * *", "chat_id": 424242, "task": "в чужой чат"}])
        assert await r.scheduler.tick() == []
        assert (
            "not one of the agent's chats" in r.scheduler.status()["agents"]["alpha"]["problems"][0]
        )
    finally:
        await r.close()


@run_async
async def test_replace_validates_chats_and_writes(agents_dir: Path, fake: FakeSkynet) -> None:
    r = Rig(agents_dir, fake, NOW)
    try:
        fake.chats["alpha"] = [{"chat_id": CHAT, "title": "USDM"}]
        res = await r.scheduler.replace(
            "alpha", [{"cron": "0 9 * * *", "chat_id": CHAT, "task": "ok"}]
        )
        assert res["ok"] and res["jobs"][0]["cron"] == "0 9 * * *" and res["jobs"][0]["next_utc"]
        assert json.loads(r.alpha.read_text())["jobs"][0]["task"] == "ok"
        with pytest.raises(ScheduleError, match="job 1: cron"):
            await r.scheduler.replace("alpha", [{"cron": "nope", "chat_id": CHAT, "task": "x"}])
        with pytest.raises(ScheduleError, match="not allowed in job\\(s\\) 1"):
            await r.scheduler.replace(
                "alpha", [{"at": "2027-01-01T10:00", "chat_id": 7, "task": "x"}]
            )
        assert json.loads(r.alpha.read_text())["jobs"][0]["task"] == "ok"  # nothing was written
        assert (await r.scheduler.replace("alpha", []))["jobs"] == [] and json.loads(
            r.alpha.read_text()
        ) == {"jobs": []}
        fake.mock.fail_chats = 1
        fake.chats.pop("alpha")  # a cold cache with Skynet down: refused, not guessed
        r.chats._cache.clear()  # type: ignore[attr-defined]
        with pytest.raises(ScheduleError, match="unavailable"):
            await r.scheduler.replace(
                "alpha", [{"at": "2027-01-01T10:00", "chat_id": CHAT, "task": "x"}]
            )
    finally:
        await r.close()


def test_run_forever_survives_a_failing_fire(agents_dir: Path) -> None:
    import asyncio
    from unittest.mock import patch

    r = Rig(agents_dir, FakeSkynet(), NOW)
    r.scheduler.tick = lambda: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    fired: list[str] = []

    async def fire(task: Any) -> None:
        fired.append(task.text)

    async def go() -> None:
        task = asyncio.create_task(r.scheduler.run_forever(fire))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with patch.object(asyncio, "sleep", new=_no_sleep):
        asyncio.run(go())
    assert fired == []


async def _no_sleep(seconds: float) -> None:
    return None
