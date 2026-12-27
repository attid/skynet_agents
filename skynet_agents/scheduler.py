"""Schedule (docs/spec.md §4.12): each agent's `schedule.json` is data — `{jobs: [{cron | at,
chat_id, thread_id?, tz?, task}]}` — re-read on every tick. A periodic job (`cron`) fires at its
next occurrence in its own time zone; a one-shot job (`at`) fires once and is removed from the
file. The agent edits its schedule only through the tools bridge (`get_schedule`, `set_schedule`),
which validates every job before anything is written; a file broken by hand is skipped with a
problem report in /stats and a note in the agent's next task, never a crash. A run from the
schedule is a run like any other (the agent's queue, the bubble, publishing), with `request_id`
null for Skynet and `user` = schedule."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .agents import AgentRegistry
from .dispatcher import RunTask
from .skynet import ChatCache

log = logging.getLogger("skynet_agents.schedule")

MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}
WEEKDAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
AT_FORMAT = "%Y-%m-%dT%H:%M"
HORIZON_DAYS = 1461  # four years: a cron that never fires by then is reported as such


class ScheduleError(ValueError):
    """A schedule or a job that cannot be used; the text says what exactly."""


# -- cron ---------------------------------------------------------------------------------


def _number(text: str, lo: int, hi: int, names: dict[str, int] | None) -> int:
    text = text.strip().lower()
    if names and text in names:
        return names[text]
    if not re.fullmatch(r"\d{1,2}", text):
        raise ScheduleError(f"{text!r} is not a number between {lo} and {hi}")
    value = int(text)
    if not lo <= value <= hi:
        raise ScheduleError(f"{text!r} is not between {lo} and {hi}")
    return value


def _field(text: str, lo: int, hi: int, names: dict[str, int] | None = None) -> set[int] | None:
    """`*`, `a`, `a-b`, `a-b/n`, `*/n`, `a,b,c` -> the set of values, or None for `*`."""
    text = text.strip()
    if text == "*":
        return None
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        step = 1
        if "/" in part:
            part, _, raw_step = part.partition("/")
            if not raw_step.isdigit() or int(raw_step) < 1:
                raise ScheduleError(f"step {raw_step!r} is not a positive integer")
            step = int(raw_step)
        if part == "*":
            first, last = lo, hi
        elif "-" in part:
            a, _, b = part.partition("-")
            first, last = _number(a, lo, hi, names), _number(b, lo, hi, names)
            if first > last:  # a wrap such as 22-2: both ends count
                values.update(range(first, hi + 1, step))
                first, last = lo, last
        else:
            first = last = _number(part, lo, hi, names)
        values.update(range(first, last + 1, step))
    return values


class Cron:
    """Five fields: minute hour day-of-month month day-of-week (0 and 7 are Sunday). When both
    day-of-month and day-of-week are restricted, either match fires (the usual cron rule)."""

    def __init__(self, expr: str) -> None:
        self.expr = " ".join(expr.split())
        parts = self.expr.split(" ") if self.expr else []
        if len(parts) != 5:
            raise ScheduleError(
                f"cron {expr!r} must have 5 fields (minute hour day-of-month month day-of-week), "
                f"got {len(parts)}"
            )
        try:
            self.minute = _field(parts[0], 0, 59)
            self.hour = _field(parts[1], 0, 23)
            self.dom = _field(parts[2], 1, 31)
            self.month = _field(parts[3], 1, 12, MONTHS)
            self.dow = _field(parts[4], 0, 7, WEEKDAYS)
        except ScheduleError as e:
            raise ScheduleError(f"cron {expr!r}: {e}") from None
        if self.dow is not None:
            self.dow = {0 if v == 7 else v for v in self.dow}
        self._minutes = sorted(self.minute or range(60))
        self._hours = sorted(self.hour or range(24))

    def _day_ok(self, day) -> bool:  # type: ignore[no-untyped-def]
        if self.month is not None and day.month not in self.month:
            return False
        dom_any, dow_any = self.dom is None, self.dow is None
        if dom_any and dow_any:
            return True
        dow_ok = dow_any or (day.weekday() + 1) % 7 in self.dow  # Monday=1 -> cron Sunday=0
        dom_ok = dom_any or day.day in self.dom
        return (dom_ok and dow_ok) if (dom_any or dow_any) else (dom_ok or dow_ok)

    def next_after(self, t: datetime) -> datetime | None:
        """The next matching local time strictly after `t` (naive, in the job's zone), or None
        if nothing matches within four years."""
        day = t.date()
        end = day + timedelta(days=HORIZON_DAYS)
        while day <= end:
            if self._day_ok(day):
                for hour in self._hours:
                    for minute in self._minutes:
                        candidate = datetime.combine(day, dtime(hour, minute))
                        if candidate > t:
                            return candidate
            day += timedelta(days=1)
            t = datetime.combine(day, dtime(0, 0)) - timedelta(seconds=1)
        return None


def to_utc(local: datetime, tz: str) -> datetime:
    return local.replace(tzinfo=ZoneInfo(tz)).astimezone(UTC)


# -- jobs ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    index: int  # position in the file, from 1
    raw: dict[str, Any]
    cron: Cron | None
    at: datetime | None  # naive local time in the job's zone
    tz: str
    chat_id: int
    thread_id: int | None
    task: str

    @property
    def key(self) -> str:
        """Identity across ticks: a changed job counts as a new one."""
        when = self.cron.expr if self.cron else (self.at.isoformat() if self.at else "")
        return f"{self.index}|{when}|{self.task[:40]}"

    def occurrence_after(self, last_local: datetime) -> datetime | None:
        if self.cron is not None:
            return self.cron.next_after(last_local)
        return self.at if (self.at is not None and self.at > last_local) else None

    def next_run(self, now_utc: datetime) -> datetime | None:
        local = now_utc.astimezone(ZoneInfo(self.tz)).replace(tzinfo=None)
        occ = self.occurrence_after(local)
        return to_utc(occ, self.tz) if occ else None

    def describe(self, now_utc: datetime) -> dict[str, Any]:
        nxt = self.next_run(now_utc)
        return {
            "index": self.index,
            "cron": self.cron.expr if self.cron else None,
            "at": self.at.strftime(AT_FORMAT) if self.at else None,
            "tz": self.tz,
            "chat_id": self.chat_id,
            "thread_id": self.thread_id,
            "task": self.task,
            "next_utc": nxt.isoformat() if nxt else None,
        }


def _tz_or_error(name: str) -> str:
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError, ValueError:
        raise ScheduleError(
            f"unknown time zone {name!r} (IANA name expected, e.g. Europe/Podgorica)"
        ) from None
    return name


def validate_job(raw: Any, index: int, default_tz: str) -> tuple[Job | None, str | None]:
    """(job, None) or (None, what is wrong with job number `index`)."""
    label = f"job {index}"
    if not isinstance(raw, dict):
        return None, f"{label}: must be an object"
    cron_raw, at_raw = raw.get("cron"), raw.get("at")
    if bool(cron_raw) == bool(at_raw):
        return None, f"{label}: needs exactly one of cron or at"
    task = raw.get("task")
    if not isinstance(task, str) or not task.strip():
        return None, f"{label}: task must be a non-empty string"
    chat = raw.get("chat_id")
    if not isinstance(chat, int) or isinstance(chat, bool):
        return None, f"{label}: chat_id must be an integer Telegram chat id"
    thread = raw.get("thread_id")
    if thread is not None and (not isinstance(thread, int) or isinstance(thread, bool)):
        return None, f"{label}: thread_id must be an integer or absent"
    tz_name = raw.get("tz") or default_tz
    if not isinstance(tz_name, str):
        return None, f"{label}: tz must be a string"
    try:
        tz = _tz_or_error(tz_name)
        cron: Cron | None = None
        at: datetime | None = None
        if cron_raw:
            if not isinstance(cron_raw, str):
                raise ScheduleError("cron must be a string")
            cron = Cron(cron_raw)
            if cron.next_after(datetime(2000, 1, 1)) is None:
                raise ScheduleError("this cron never fires")
        else:
            if not isinstance(at_raw, str):
                raise ScheduleError("at must be a string YYYY-MM-DDTHH:MM")
            try:
                at = datetime.strptime(at_raw.strip(), AT_FORMAT)
            except ValueError:
                raise ScheduleError(f"at {at_raw!r} is not YYYY-MM-DDTHH:MM") from None
    except ScheduleError as e:
        return None, f"{label}: {e}"
    return Job(index, raw, cron, at, tz, chat, thread, task.strip()), None


def validate_jobs(raw_jobs: Any, default_tz: str) -> tuple[list[Job], list[str]]:
    if not isinstance(raw_jobs, list):
        return [], [f"jobs must be a list, got {type(raw_jobs).__name__}"]
    jobs: list[Job] = []
    errors: list[str] = []
    for i, raw in enumerate(raw_jobs, 1):
        job, error = validate_job(raw, i, default_tz)
        if job is None:
            errors.append(error or f"job {i}")
        else:
            jobs.append(job)
    return jobs, errors


# -- the file -----------------------------------------------------------------------------


class ScheduleFile:
    def __init__(self, path: Path, default_tz: str) -> None:
        self.path, self.default_tz = Path(path), default_tz

    def read(self) -> tuple[list[Job], list[str]]:
        """Valid jobs and the problems with the rest; a missing file is an empty schedule."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return [], []
        except (OSError, ValueError) as e:
            return [], [f"schedule.json: {e}"]
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
            return [], ['schedule.json: expected {"jobs": [...]}']
        return validate_jobs(data["jobs"], self.default_tz)

    def write(self, raw_jobs: list[dict[str, Any]]) -> None:
        """Replace the whole file atomically (a reader never sees a half-written schedule)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"jobs": raw_jobs}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(tmp, self.path)


# -- the scheduler ------------------------------------------------------------------------


@dataclass
class AgentState:
    problems: list[str] = field(default_factory=list)  # what is wrong with the file right now
    reported: set[str] = field(default_factory=set)  # problems already written to the log
    notices: list[str] = field(default_factory=list)  # one-time events, until the agent's next run
    jobs: int = 0
    next_utc: datetime | None = None
    last_utc: datetime | None = None
    seen: dict[str, datetime] = field(default_factory=dict)  # job key -> occurrence handled


class Scheduler:
    def __init__(
        self,
        registry: AgentRegistry,
        chats: ChatCache | None,
        *,
        grace_s: int,
        tick_s: int,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.registry = registry
        self.chats = chats
        self.grace_s, self.tick_s = grace_s, tick_s
        self._now = now or (lambda: datetime.now(UTC))
        self._agents: dict[str, AgentState] = {}
        self._boot = True
        self.fired = 0
        self._lock = asyncio.Lock()

    # -- reading ------------------------------------------------------------------------------
    def notes_for(self, agent_id: str, *, consume: bool = True) -> list[str]:
        """For the agent's next task: what is wrong with its schedule, and what happened to it.
        The one-time notices go with the task that reads them."""
        state = self._agents.get(agent_id)
        if state is None:
            return []
        notes: list[str] = []
        if state.problems:
            notes.append(
                f"- Расписание (`schedule.json`) прочитано с ошибками: "
                f"{'; '.join(state.problems)[:400]} — поправь через `set_schedule` "
                "(или владелец — на GitHub)."
            )
        if state.notices:
            notes.append("- Расписание: " + "; ".join(state.notices)[:400])
            if consume:
                state.notices = []
        return notes

    def describe(self, agent_id: str, now: datetime | None = None) -> dict[str, Any]:
        """What get_schedule returns: the jobs as stored, with their next runs."""
        now = now or self._now()
        agent = self.registry.get(agent_id)
        if agent is None:
            return {"ok": False, "jobs": [], "problems": ["unknown agent"]}
        jobs, problems = ScheduleFile(agent.directory / "schedule.json", agent.timezone).read()
        return {
            "ok": True,
            "tz": agent.timezone,
            "jobs": [j.describe(now) for j in jobs],
            "problems": problems,
        }

    async def replace(self, agent_id: str, raw_jobs: Any) -> dict[str, Any]:
        """set_schedule: validate everything, check the chats, write, start counting afresh."""
        agent = self.registry.get(agent_id)
        if agent is None:
            raise ScheduleError("unknown agent")
        jobs, errors = validate_jobs(raw_jobs, agent.timezone)
        if errors:
            raise ScheduleError("; ".join(errors))
        assert self.chats is not None
        allowed = await self.chats.titles(agent_id)
        if not allowed:
            raise ScheduleError(
                "the list of the agent's chats is unavailable right now: try again later"
            )
        foreign = [j.index for j in jobs if j.chat_id not in allowed]
        if foreign:
            raise ScheduleError(
                "chat_id must be a chat this agent is in; not allowed in job(s) "
                + ", ".join(str(i) for i in foreign)
            )
        async with self._lock:
            ScheduleFile(agent.directory / "schedule.json", agent.timezone).write(raw_jobs)
            self._agents[agent_id] = AgentState(jobs=len(jobs))  # new keys: no catch-up
        return self.describe(agent_id)

    # -- the tick ------------------------------------------------------------------------------
    async def tick(self) -> list[RunTask]:
        """Every agent's file; the tasks due now, each once."""
        now = self._now()
        tasks: list[RunTask] = []
        async with self._lock:
            for agent in list(self.registry.all()):
                tasks += await self._agent_due(agent, now)
            self._boot = False
        self.fired += len(tasks)
        return tasks

    async def _agent_due(self, agent: Any, now: datetime) -> list[RunTask]:
        schedule = ScheduleFile(agent.directory / "schedule.json", agent.timezone)
        jobs, problems = schedule.read()
        state = self._agents.setdefault(agent.agent_id, AgentState())
        state.problems, state.jobs = list(problems), len(jobs)
        allowed = await self.chats.titles(agent.agent_id) if (jobs and self.chats) else {}
        local_now = now.astimezone(ZoneInfo(agent.timezone)).replace(tzinfo=None)
        due: list[RunTask] = []
        nexts: list[datetime] = []
        for job in jobs:
            if job.chat_id not in allowed:  # known before it is due: the agent can fix it in time
                state.problems.append(
                    f"job {job.index}: chat {job.chat_id} is not one of the agent's chats"
                )
                continue
            seen = state.seen.get(job.key)
            if seen is not None:
                last_local = seen.astimezone(ZoneInfo(job.tz)).replace(tzinfo=None)
            elif job.at is not None or self._boot:
                # right after a start (or for a one-shot) the last grace window still counts
                last_local = local_now - timedelta(seconds=self.grace_s)
            else:
                last_local = local_now  # a job seen for the first time: no catch-up
                state.seen[job.key] = now  # ...and the clock starts for it here
            occurrence = job.occurrence_after(last_local)
            if occurrence is None:
                if job.at is not None:
                    if seen is None:  # older than the grace window: would never fire
                        self._drop_one_shot(schedule, job, state.notices, expired=True)
                    else:
                        self._drop_one_shot(schedule, job, state.notices)
                continue
            occ_utc = to_utc(occurrence, job.tz)
            if occ_utc > now:
                nexts.append(occ_utc)
                continue
            # One catch-up at most: when more occurrences are already overdue, the next one
            # counts from now (a minute-after-minute job never bursts after a downtime).
            following = job.occurrence_after(occurrence)
            state.seen[job.key] = (
                occ_utc if following is not None and to_utc(following, job.tz) > now else now
            )
            state.last_utc = occ_utc
            due.append(self._task(agent, job, occ_utc))
            if job.at is not None:  # one-shot: fired once, leaves the file
                self._drop_one_shot(schedule, job, state.notices)
        state.next_utc = min(nexts) if nexts else None
        current = {job.key for job in jobs}
        state.seen = {k: v for k, v in state.seen.items() if k in current}
        for text in state.problems:  # each problem once, until it is gone
            if text not in state.reported:
                log.warning("agents/%s: schedule.json: %s", agent.agent_id, text[:300])
        state.reported = set(state.problems)
        return due

    @staticmethod
    def _task(agent: Any, job: Job, occurrence: datetime) -> RunTask:
        return RunTask(
            request_id=None,  # nothing from Skynet to answer to
            claim_key=f"schedule:{agent.agent_id}:{job.index}:{occurrence:%Y-%m-%dT%H:%M}",
            agent=agent.agent_id,
            chat_id=job.chat_id,
            thread_id=job.thread_id,
            reply_to_message_id=None,
            author={"user_id": None, "full_name": "расписание"},
            text=job.task,
            context={"schedule": {"job": job.index, "tz": job.tz, "at": occurrence.isoformat()}},
            attachments=[],
            source="schedule",
        )

    def _drop_one_shot(
        self, schedule: ScheduleFile, job: Job, notes: list[str], *, expired: bool = False
    ) -> None:
        try:
            data = json.loads(schedule.path.read_text(encoding="utf-8"))
            listed = data.get("jobs", [])
            kept = [
                raw
                for raw in listed
                if not (
                    isinstance(raw, dict)
                    and raw.get("at") == job.raw.get("at")
                    and raw.get("task") == job.raw.get("task")
                )
            ]
            if len(kept) != len(listed):
                schedule.write(kept)
                what = (
                    f"job {job.index} at {job.raw.get('at')} is in the past, removed (it never ran)"
                    if expired
                    else f"one-shot job {job.index} fired, removed from the file"
                )
                notes.append(what)
                log.info("agents/%s: schedule %s", schedule.path.parent.name, what)
        except (OSError, ValueError) as e:
            log.warning("agents/%s: cannot remove a one-shot job: %r", schedule.path.parent.name, e)
            notes.append(f"job {job.index}: could not be removed from the file ({e})")

    async def run_forever(self, fire: Callable[[RunTask], Awaitable[None]]) -> None:
        while True:
            try:
                for task in await self.tick():
                    await fire(task)
            except Exception as e:  # noqa: BLE001 — the clock must keep ticking
                log.exception("schedule tick: %r", e)
            await asyncio.sleep(self.tick_s)

    def status(self) -> dict[str, Any]:
        return {
            "tick_s": self.tick_s,
            "grace_s": self.grace_s,
            "fired": self.fired,
            "agents": {
                agent_id: {
                    "jobs": s.jobs,
                    "problems": s.problems,
                    "next_utc": s.next_utc.isoformat() if s.next_utc else None,
                    "last_utc": s.last_utc.isoformat() if s.last_utc else None,
                }
                for agent_id, s in self._agents.items()
            },
        }
