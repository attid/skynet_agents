"""End to end (`just smoke`): the real навес process against the mock Skynet process on localhost —
intake, answer, repeat, refused markup, failed delivery, Skynet down, clean stop. Process boundaries
included: uvicorn, lifespan, signals, the SQLite file. The first six tests run in file order on one
pair of processes (module fixtures); the seventh starts its own pair with memory sync on."""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from skynet_agents.config import ROOT

from .test_git_sync import git

pytestmark = pytest.mark.e2e

TOKEN = "smoke-token"
CHAT = -1001800264199
CHAT2 = -1002000264199
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http(
    method: str, url: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def wait_up(url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            http("GET", url)
            return
        except urllib.error.URLError, OSError:
            time.sleep(0.1)
    raise AssertionError(f"{url} did not come up")


def wait_for(pred: Callable[[], Any], what: str, timeout: float = 30.0) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = pred()
        if last:
            return last
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}: {last!r}")


class Proc:
    def __init__(self, args: list[str], env: dict[str, str], log: Path) -> None:
        self.log = log.open("w")
        self.p = subprocess.Popen(  # noqa: S603
            args, env=env, stdout=self.log, stderr=subprocess.STDOUT, cwd=str(ROOT)
        )

    def stop(self, sig: int = signal.SIGTERM, timeout: float = 30.0) -> int:
        if self.p.poll() is None:
            self.p.send_signal(sig)
        code = self.p.wait(timeout)
        self.log.close()
        return code


def task(request_id: str, agent: str = "vasya", chat_id: int = CHAT) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "agent": agent,
        "chat_id": chat_id,
        "thread_id": None,
        "reply_to_message_id": 456,
        "author": {"user_id": 123, "username": "ivan", "full_name": "Иван"},
        "text": "проверь расчёт",
        "context": {
            "quote": "30 участников",
            "reply_message_id": 450,
            "reply_text": "итого 150",
            "reply_author": "Пётр",
        },
    }


@pytest.fixture(scope="module")
def mock(tmp_path_factory: pytest.TempPathFactory) -> Any:
    tmp = tmp_path_factory.mktemp("mock")
    port = free_port()
    log = tmp / "published.jsonl"
    proc = Proc(
        [
            sys.executable,
            "scripts/mock_skynet.py",
            "--port",
            str(port),
            "--token",
            TOKEN,
            "--agent",
            f"vasya={CHAT}",
            "--agent",
            f"petya={CHAT2}",
            "--log",
            str(log),
        ],
        {**os.environ, "PYTHONPATH": str(ROOT)},
        tmp / "mock.log",
    )
    base = f"http://127.0.0.1:{port}"
    wait_up(f"{base}/__mock/health")
    yield (base, proc, log)
    proc.stop()


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory, mock: Any) -> Any:
    base = mock[0]
    tmp = tmp_path_factory.mktemp("harness")
    agents = tmp / "agents"
    for agent_id, name in (("vasya", "Вася"), ("petya", "Пётр")):
        d = agents / agent_id
        d.mkdir(parents=True)
        (d / "config.json").write_text(
            json.dumps(
                {"agent_id": agent_id, "display_name": name, "timezone": "Europe/Podgorica"}
            ),
            encoding="utf-8",
        )
    data = tmp / "data"
    port = free_port()
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "AGENTS_AUTH_TOKEN": TOKEN,
        "SKYNET_API_URL": base,
        "AGENTS_DIR": str(agents),
        "DATA_DIR": str(data),
        "LISTEN_API": f"127.0.0.1:{port}",
        # one repeat: a 500 turns into `duplicate`, a dead Skynet into a failure
        "PUBLISH_RETRIES": "1",
        "LOG_LEVEL": "INFO",
    }
    log = tmp / "harness.log"
    proc = Proc([sys.executable, "-m", "skynet_agents"], env, log)
    url = f"http://127.0.0.1:{port}"
    wait_up(f"{url}/health")
    yield (url, proc, data, log)
    proc.stop()


def published(base: str) -> list[dict[str, Any]]:
    return http("GET", f"{base}/__mock/messages")[1]["published"]


def runs(url: str) -> dict[str, int]:
    return http("GET", f"{url}/stats")[1]["runs"]


def test_01_task_is_answered_through_real_processes(harness: Any, mock: Any) -> None:
    url, proc, data, log = harness
    base, _, log_path = mock
    assert http("POST", f"{url}/v1/messages", task("e2e0001"), AUTH) == (
        202,
        {"request_id": "e2e0001"},
    )
    msgs = wait_for(lambda: published(base) or None, "the answer in the mock")
    m = msgs[0]
    assert m["agent"] == "vasya" and m["request_id"] == "e2e0001"
    assert m["reply_to_message_id"] == 456 and m["parse_mode"] == "html"
    assert "<b>Вася</b>" in m["text"] and "«проверь расчёт»" in m["text"]
    wait_for(lambda: runs(url).get("posted") == 1, "run posted")
    wait_for(lambda: log_path.exists() and log_path.stat().st_size > 0, "mock JSONL log")
    rec = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
    assert rec["metadata"]["message_id"] == m["message_id"] and rec["telegram_message_id"] == 700
    assert list((data / "runs").glob("*/task.md"))
    # the second agent in the same process: its own run, its own answer
    assert http("POST", f"{url}/v1/messages", task("e2e0002", "petya", CHAT2), AUTH)[0] == 202
    wait_for(lambda: len(published(base)) == 2, "petya's answer")
    assert published(base)[1]["agent"] == "petya" and "<b>Пётр</b>" in published(base)[1]["text"]
    assert TOKEN not in log.read_text(encoding="utf-8")
    assert proc.p.poll() is None


def test_02_repeated_task_is_not_answered_twice(harness: Any, mock: Any) -> None:
    url = harness[0]
    base = mock[0]
    for _ in range(2):
        assert http("POST", f"{url}/v1/messages", task("e2e0001"), AUTH)[0] == 202
    time.sleep(1.0)
    assert len(published(base)) == 2
    assert runs(url) == {"posted": 2}


def test_03_refused_markup_falls_back_to_plain(harness: Any, mock: Any) -> None:
    url = harness[0]
    base = mock[0]
    http("POST", f"{base}/__mock/script", {"reject_html": True})
    assert http("POST", f"{url}/v1/messages", task("e2e0003"), AUTH)[0] == 202
    m = wait_for(
        lambda: [x for x in published(base) if x["request_id"] == "e2e0003"] or None, "plain answer"
    )[0]
    assert "parse_mode" not in m and "<b>" not in m["text"] and "Вася" in m["text"]
    http("POST", f"{base}/__mock/script", {"reject_html": False})


def test_04_failed_delivery_is_not_repeated_as_a_double(harness: Any, mock: Any) -> None:
    url = harness[0]
    base = mock[0]
    http("POST", f"{base}/__mock/script", {"fail_first": 1})
    assert http("POST", f"{url}/v1/messages", task("e2e0004"), AUTH)[0] == 202
    wait_for(lambda: runs(url).get("duplicate") == 1, "run duplicate")
    # reserved, then failed: the repeat got `duplicate` — an accepted loss, never a double
    assert not [x for x in published(base) if x["request_id"] == "e2e0004"]
    assert http("GET", f"{base}/__mock/script")[1]["fail_first"] == 0


def test_05_skynet_down_ends_in_publish_failed(harness: Any, mock: Any) -> None:
    url, proc, _, _ = harness
    mock[1].stop()  # Skynet is gone; the навес keeps running
    assert http("POST", f"{url}/v1/messages", task("e2e0005"), AUTH)[0] == 202
    wait_for(lambda: runs(url).get("publish_failed") == 1, "run publish_failed")
    assert proc.p.poll() is None


def test_06_sigterm_stops_cleanly(harness: Any, mock: Any) -> None:
    url, proc, data, _ = harness
    assert mock[2] is not None  # the mock is down: this run cannot be delivered either
    assert http("POST", f"{url}/v1/messages", task("e2e0006"), AUTH)[0] == 202
    wait_for(lambda: sum(runs(url).values()) == 6, "the sixth run recorded")
    # uvicorn shuts down gracefully, then re-raises the captured signal: 0, -15 or 143 are all fine
    assert proc.stop(signal.SIGTERM, timeout=30) in (0, -15, 143)
    db = sqlite3.connect(data / "skynet_agents.db")
    try:
        statuses = {r[0] for r in db.execute("SELECT status FROM runs")}
    finally:
        db.close()
    assert statuses == {"posted", "duplicate", "publish_failed"}  # nothing left "running"


@pytest.fixture(scope="module")
def git_harness(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """A навес process with GIT_SYNC_ENABLED=1: agents/ inside a repository whose origin is a
    bare repository playing GitHub, where the owner has just edited the agent's memory."""
    tmp = tmp_path_factory.mktemp("githarness")
    port = free_port()
    mock = Proc(
        [
            sys.executable,
            "scripts/mock_skynet.py",
            "--port",
            str(port),
            "--token",
            TOKEN,
            "--agent",
            f"vasya={CHAT}",
        ],
        {**os.environ, "PYTHONPATH": str(ROOT)},
        tmp / "mock.log",
    )
    base = f"http://127.0.0.1:{port}"
    wait_up(f"{base}/__mock/health")
    repo, agents, origin = tmp / "repo", tmp / "repo" / "agents", tmp / "github.git"
    vasya = agents / "vasya"
    vasya.mkdir(parents=True)
    (vasya / "config.json").write_text(
        json.dumps({"agent_id": "vasya", "display_name": "Вася", "timezone": "Europe/Podgorica"}),
        encoding="utf-8",
    )
    (vasya / "AGENTS.md").write_text("# Вася\n", encoding="utf-8")
    (vasya / "MEMORY.md").write_text("# Память\n\n- [2026-12-26] старт\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "-u", "origin", "main")
    owner = tmp / "owner"
    git(tmp, "clone", "-q", str(origin), str(owner))
    (owner / "agents/vasya/MEMORY.md").write_text(
        "# Память\n\n- [2026-12-27] правка владельца на GitHub\n", encoding="utf-8"
    )
    git(owner, "commit", "-qam", "owner")
    git(owner, "push", "-q")
    port = free_port()
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "AGENTS_AUTH_TOKEN": TOKEN,
        "SKYNET_API_URL": base,
        "AGENTS_DIR": str(agents),
        "DATA_DIR": str(tmp / "data"),
        "LISTEN_API": f"127.0.0.1:{port}",
        "GIT_SYNC_ENABLED": "1",
        "GIT_AUTHOR_NAME": "e2e",
        "LOG_LEVEL": "INFO",
    }
    proc = Proc([sys.executable, "-m", "skynet_agents"], env, tmp / "harness.log")
    url = f"http://127.0.0.1:{port}"
    wait_up(f"{url}/health")
    yield (url, proc, vasya / "MEMORY.md", origin, tmp / "harness.log")
    proc.stop()
    mock.stop()


def test_07_memory_is_synced_by_the_real_process(git_harness: Any) -> None:
    url, proc, memory_md, origin, log_path = git_harness
    assert "правка владельца" not in memory_md.read_text()  # only on "GitHub" so far
    assert http("POST", f"{url}/v1/messages", task("e2e0007"), AUTH)[0] == 202
    wait_for(lambda: runs(url).get("posted") == 1, "run posted")
    # pulled by the навес process before the run: the agent started from the owner's version
    assert "правка владельца на GitHub" in memory_md.read_text()
    st = http("GET", f"{url}/stats")[1]["git"]
    assert st["enabled"] and st["reason"] == "ok" and st["branch"] == "main"
    assert st["last_pull"]["ok"] and st["last_push"]["ok"] and st["ahead"] == 0
    assert st["alerts"] == [] and TOKEN not in log_path.read_text(encoding="utf-8")
    assert proc.p.poll() is None
