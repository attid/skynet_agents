"""Dispatcher: at most one run per agent at a time (an agent's memory is one folder), at most N
agents running in parallel; the rest waits in per-agent queues."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("skynet_agents.dispatcher")


@dataclass
class RunTask:
    request_id: str | None  # Skynet's id; None for a scheduled run
    agent: str
    chat_id: int
    thread_id: int | None
    reply_to_message_id: int | None
    author: dict[str, Any]
    text: str
    context: dict[str, Any]
    attachments: list[Any]
    media_group_id: str | None = None
    source: str = "webhook"  # webhook | schedule
    claim_key: str | None = None  # scheduled runs: what the store knows the run by
    exec_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: float = field(default_factory=time.time)

    @property
    def key(self) -> str:
        """The store's id of the run: Skynet's request_id, the schedule key, or the exec id."""
        return self.claim_key or self.request_id or f"run:{self.exec_id}"


class Dispatcher:
    def __init__(
        self, run_once: Callable[[RunTask], Awaitable[Any]], *, max_concurrent: int = 2
    ) -> None:
        self._run_once = run_once
        self._sem = asyncio.Semaphore(max_concurrent)
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._queues: dict[str, asyncio.Queue[RunTask]] = {}
        self._running: set[str] = set()

    def enqueue(self, task: RunTask) -> None:
        q = self._queues.setdefault(task.agent, asyncio.Queue())
        q.put_nowait(task)
        worker = self._workers.get(task.agent)
        if worker is None or worker.done():
            fresh = asyncio.create_task(self._worker(task.agent), name=f"agent-{task.agent}")
            fresh.add_done_callback(self._worker_done(task.agent))
            self._workers[task.agent] = fresh

    def _worker_done(self, agent: str) -> Callable[[asyncio.Task[None]], None]:
        """Per-run errors are logged where they happen; a worker that breaks outside that
        (the queue itself) would otherwise just vanish with its task."""

        def _done(task: asyncio.Task[None]) -> None:
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                log.error("worker for %s stopped on its own: %r", agent, exc)

        return _done

    def in_progress(self, agent: str) -> bool:
        return agent in self._running

    def queue_size(self, agent: str | None = None) -> int:
        if agent is not None:
            return self._queues[agent].qsize() if agent in self._queues else 0
        return sum(q.qsize() for q in self._queues.values())

    def queues(self) -> dict[str, int]:
        return {a: q.qsize() for a, q in sorted(self._queues.items())}

    @property
    def active(self) -> int:
        return len(self._running)

    async def drain(self, timeout: float = 30.0) -> list[RunTask]:
        """Wait up to `timeout` for running tasks, then stop the workers. Returns the tasks that
        never started (the caller marks them in the store)."""
        deadline = time.monotonic() + timeout
        while self._running and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        for task in self._workers.values():
            task.cancel()
        await asyncio.gather(*self._workers.values(), return_exceptions=True)
        self._workers.clear()
        self._running.clear()
        left: list[RunTask] = []
        for q in self._queues.values():
            while not q.empty():
                left.append(q.get_nowait())
        return left

    async def _worker(self, agent: str) -> None:
        q = self._queues[agent]
        while True:
            task = await q.get()
            try:
                self._running.add(agent)
                async with self._sem:
                    await self._run_once(task)
            except Exception:  # noqa: BLE001
                log.exception("run failed: agent=%s request=%s", agent, task.request_id)
            finally:
                self._running.discard(agent)
                q.task_done()
