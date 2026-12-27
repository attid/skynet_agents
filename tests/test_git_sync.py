"""Memory sync on real git (ADR 0008): a working repository with agents/ inside and a bare
repository playing GitHub. The owner's edit comes down before a run; the agent's changes go up
after it — only the allowed paths, never with a secret, never lost when GitHub is down; a
divergence is rebased with the agent's version on top; off means no git at all."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from skynet_agents.agents import AgentRegistry
from skynet_agents.config import ROOT, Settings
from skynet_agents.git_sync import GitSync, redact
from skynet_agents.secrets_check import known_secrets

from .conftest import TOKEN, run_async

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.org",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.org",
}


def git(cwd: Path, *args: str) -> str:
    r = subprocess.run(  # noqa: S603
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    )
    return r.stdout.strip()


class World:
    def __init__(self, tmp: Path, **kw: Any) -> None:
        self.repo = tmp / "repo"
        self.agents = self.repo / "agents"
        alpha = self.agents / "alpha"
        alpha.mkdir(parents=True)
        (alpha / "config.json").write_text(
            '{"agent_id": "alpha", "display_name": "Альфа", "timezone": "UTC"}', encoding="utf-8"
        )
        (alpha / "AGENTS.md").write_text("# Альфа\n", encoding="utf-8")
        (alpha / "MEMORY.md").write_text(
            "# Память\n\n- [2026-12-26] стартовая строка\n", encoding="utf-8"
        )
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        self.origin = tmp / "github.git"
        git(tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.repo, "remote", "add", "origin", str(self.origin))
        git(self.repo, "push", "-q", "-u", "origin", "main")
        fields = {
            "agents_auth_token": TOKEN,
            "data_dir": tmp / "data",
            "agents_dir": self.agents,
            "git_sync_enabled": True,
            "git_author_name": "навес",
            "git_author_email": "naves@example.org",
        }
        fields.update(kw)
        self.settings = Settings(**fields)
        self.sync = GitSync(self.settings)
        assert asyncio.run(self.sync.probe()), self.sync.reason
        registry = AgentRegistry(self.agents)
        self.agent = registry.load()["alpha"]

    def owner(self) -> Path:
        """A second clone: what the owner edits on 'GitHub'."""
        clone = self.origin.parent / "owner"
        git(self.origin.parent, "clone", "-q", str(self.origin), str(clone))
        return clone

    def origin_heads(self) -> str:
        return git(self.origin, "rev-parse", "main")

    def origin_file(self, rel: str) -> str:
        return git(self.origin, "show", f"main:{rel}") + "\n"


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


@run_async
async def test_pull_brings_the_owner_edit(world: World) -> None:
    w = world
    owner = w.owner()
    (owner / "agents/alpha/MEMORY.md").write_text(
        "# Память\n\n- [2026-12-27] правка владельца с GitHub\n", encoding="utf-8"
    )
    git(owner, "commit", "-qam", "owner edit")
    git(owner, "push", "-q")
    res = await w.sync.before_run(w.agent)
    assert res and res["ok"] and w.sync.last_pull is not None
    assert "правка владельца" in (w.agents / "alpha" / "MEMORY.md").read_text()


@run_async
async def test_after_run_pushes_only_the_allowed_paths(world: World) -> None:
    w = world
    alpha = w.agents / "alpha"
    (alpha / "MEMORY.md").write_text("# Память\n\n- [2026-12-26] новый факт\n", encoding="utf-8")
    (alpha / "memory").mkdir()
    (alpha / "memory" / "fact.md").write_text("детали факта", encoding="utf-8")
    (alpha / "skills").mkdir()
    (alpha / "skills" / "s.md").write_text("скилл", encoding="utf-8")
    for junk in ("notes.tmp", ".secrets/k.txt", ".pi/settings.json", "sessions/c-1.jsonl"):
        p = alpha / junk
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("не для github")
    before = w.origin_heads()
    res = await w.sync.after_run(w.agent, "r1")
    assert res == {
        "committed": True,
        "files": [
            "agents/alpha/MEMORY.md",
            "agents/alpha/memory/fact.md",
            "agents/alpha/skills/s.md",
        ],
        "hash": res["hash"],
    }
    assert w.origin_heads() != before
    assert "новый факт" in w.origin_file("agents/alpha/MEMORY.md")
    assert w.origin_file("agents/alpha/memory/fact.md") == "детали факта\n"
    tree = git(w.origin, "ls-tree", "-r", "--name-only", "main")
    assert ".secrets" not in tree and "notes.tmp" not in tree and ".pi" not in tree
    assert "sessions/" not in tree
    assert git(w.origin, "log", "-1", "--format=%s %an <%ae>") == (
        "memory(alpha): request r1 навес <naves@example.org>"
    )
    st = await w.sync.status()
    assert st["enabled"] and st["ahead"] == 0 and st["untracked"] == 4 and st["alerts"] == []
    assert st["branch"] == "main" and st["remote"].endswith("github.git")
    assert (await w.sync.after_run(w.agent, "r2"))["committed"] is False  # nothing new


@run_async
async def test_a_secret_blocks_the_whole_commit(world: World) -> None:
    w = world
    alpha = w.agents / "alpha"
    (alpha / "memory").mkdir()
    (alpha / "memory" / "bad.md").write_text(
        "# заметка\nбот группы 1234567890:AAEfarewqasdfvcxzgfdsqwerthgfdkjhyuiopq\n",
        encoding="utf-8",
    )
    (alpha / "MEMORY.md").write_text("# Память\n\n- тоже новая строка\n", encoding="utf-8")
    before = w.origin_heads()
    res = await w.sync.after_run(w.agent, "r1")
    assert res and res["committed"] is False and res["refused"] is True
    assert w.origin_heads() == before  # nothing went up, not even the clean file
    assert git(w.repo, "diff", "--name-only") == "agents/alpha/MEMORY.md"  # unstaged, on disk
    assert git(w.repo, "diff", "--cached", "--name-only") == ""
    st = await w.sync.status()
    alert = next(a for a in st["alerts"] if a["kind"] == "secret_refused")
    assert (alert["agent"], alert["file"], alert["pattern"], alert["line"]) == (
        "alpha",
        "agents/alpha/memory/bad.md",
        "telegram_bot_token",
        2,
    )
    assert "AAEfarewq" not in str(st)
    assert w.sync.last_commit is None


@run_async
async def test_a_known_secret_is_caught_by_value(world: World) -> None:
    w = world
    (w.agents / "alpha" / "MEMORY.md").write_text(
        f"# Память\n\n- токен навеса: {TOKEN}\n", encoding="utf-8"
    )
    assert known_secrets(w.settings) == [("AGENTS_AUTH_TOKEN", TOKEN)]
    res = await w.sync.after_run(w.agent, "r1")
    assert res and res.get("refused") and res["committed"] is False
    alert = w.sync.alerts[-1]
    assert alert["pattern"] == "known:AGENTS_AUTH_TOKEN" and alert["line"] == 3


@run_async
async def test_binary_and_oversized_files_are_refused(world: World) -> None:
    w = world
    mem = w.agents / "alpha" / "memory"
    mem.mkdir()
    (mem / "pic.png").write_bytes(b"\x89PNG\x00\x00\x00")
    res = await w.sync.after_run(w.agent, "r1")
    assert res and res.get("refused")
    (mem / "pic.png").unlink()
    (mem / "big.md").write_text("x" * (1024 * 1024 + 1), encoding="utf-8")
    res = await w.sync.after_run(w.agent, "r2")
    assert res and res.get("refused")
    assert {a["kind"] for a in w.sync.alerts} == {"binary", "too_large"}


@run_async
async def test_push_failure_keeps_the_commit_and_catches_up(world: World) -> None:
    w = world
    (w.agents / "alpha" / "MEMORY.md").write_text(
        "# Память\n\n- [2026-12-26] офлайн-факт\n", encoding="utf-8"
    )
    hidden = w.origin.with_name("github-hidden.git")
    w.origin.rename(hidden)
    try:
        res = await w.sync.after_run(w.agent, "r1")
        assert res and res["committed"] and w.sync.last_push and not w.sync.last_push.ok
        assert w.sync.alerts[-1]["kind"] == "push_failed"
        assert (await w.sync.status())["ahead"] == 1
        assert git(w.repo, "log", "-1", "--format=%s") == "memory(alpha): request r1"
    finally:
        hidden.rename(w.origin)
    res = await w.sync.after_run(w.agent, "r2")  # nothing new, but the pending commit goes now
    assert res and res["committed"] is False and w.sync.last_push and w.sync.last_push.ok
    assert (await w.sync.status())["ahead"] == 0
    assert "офлайн-факт" in w.origin_file("agents/alpha/MEMORY.md")


@run_async
async def test_divergence_is_rebased_with_the_agent_on_top(world: World) -> None:
    w = world
    mem = w.agents / "alpha" / "MEMORY.md"
    hidden = w.origin.with_name("github-hidden.git")
    w.origin.rename(hidden)
    try:
        mem.write_text("# Память\n\n- строка: версия агента\n", encoding="utf-8")
        await w.sync.after_run(w.agent, "r1")  # committed, not pushed
    finally:
        hidden.rename(w.origin)
    owner = w.owner()
    (owner / "agents/alpha/MEMORY.md").write_text(
        "# Память\n\n- строка: версия владельца\n", encoding="utf-8"
    )
    git(owner, "commit", "-qam", "owner")
    git(owner, "push", "-q")
    res = await w.sync.before_run(w.agent)
    assert res and res["ok"], w.sync.alerts
    assert "версия агента" in mem.read_text()  # the agent's pending commit wins the content
    await w.sync.after_run(w.agent, "r2")
    assert "версия агента" in w.origin_file("agents/alpha/MEMORY.md")
    assert (await w.sync.status())["ahead"] == 0
    assert not (w.repo / ".git" / "rebase-merge").exists()


@run_async
async def test_pull_failure_is_an_alert_not_a_crash(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    hidden = w.origin.with_name("github-hidden.git")
    w.origin.rename(hidden)
    try:
        res = await w.sync.before_run(w.agent)
        assert res and not res["ok"] and w.sync.alerts[-1]["kind"] == "pull_failed"
    finally:
        hidden.rename(w.origin)
    assert await w.sync.before_run(w.agent)  # back to normal


def test_off_means_no_git(tmp_path: Path) -> None:
    s = Settings(agents_auth_token="t", agents_dir=tmp_path / "nope")  # not even a directory
    sync = GitSync(s)
    assert asyncio.run(sync.probe()) is False and sync.reason == "disabled"
    assert asyncio.run(sync.before_run(None)) is None and asyncio.run(sync.after_run(None)) is None
    assert asyncio.run(sync.status()) == {"enabled": False, "reason": "disabled", "alerts": []}


@run_async
async def test_without_a_remote_it_turns_itself_off(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    git(tmp_path, "init", "-q", "-b", "main")
    sync = GitSync(
        Settings(agents_auth_token="t", agents_dir=tmp_path / "agents", git_sync_enabled=True)
    )
    assert await sync.probe() is False and sync.reason == "no_remote"
    outside = GitSync(
        Settings(agents_auth_token="t", agents_dir=tmp_path.parent / "x", git_sync_enabled=True)
    )
    assert await outside.probe() is False and outside.reason == "not_a_git_repo"
    assert await sync.before_run(None) is None


class Spy(GitSync):
    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.argv: list[tuple[str, ...]] = []
        self.envs: list[dict[str, str]] = []

    def _env(self) -> dict[str, str]:
        env = super()._env()
        self.envs.append(env)
        return env

    async def _git(self, *args: str, timeout: float = 120.0) -> tuple[int, str, str]:
        self.argv.append(args)
        return await super()._git(*args, timeout=timeout)


@run_async
async def test_the_token_stays_out_of_argv_and_config(world: World) -> None:
    w = world
    token = "ghp_" + "Z" * 36
    spy = Spy(dataclasses.replace(w.settings, github_token=token))
    assert await spy.probe()
    (w.agents / "alpha" / "MEMORY.md").write_text("# Память\n\n- факт\n", encoding="utf-8")
    await spy.before_run(w.agent)
    await spy.after_run(w.agent, "r1")
    assert spy.argv, "git was called"
    assert all(token not in " ".join(a) for a in spy.argv)  # never a command-line argument
    for env in spy.envs:
        assert env["GIT_ASKPASS"].endswith("git_askpass.py") and env["GITHUB_TOKEN"] == token
        assert (
            "AGENTS_AUTH_TOKEN" not in env
            and "LLM_API_KEY" not in env
            and "SKYNET_API_URL" not in env
        )
        assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert token not in (w.repo / ".git" / "config").read_text()
    assert token not in str(await spy.status())
    assert (
        redact(f"https://user:{token}@github.com/x/y.git?token=1") == "https://github.com/x/y.git"
    )


def test_the_askpass_script_answers_from_the_env(tmp_path: Path) -> None:
    """git runs GIT_ASKPASS as a program: the exec bit must survive checkout and COPY into the
    image (on prod a 644 file gave `fatal: cannot exec ... Permission denied`)."""
    script = ROOT / "scripts" / "git_askpass.py"
    assert os.access(script, os.X_OK), f"{script} must be executable (git update-index --chmod=+x)"
    env = {**os.environ, "GITHUB_TOKEN": "tok-from-env"}

    def ask(prompt: str) -> str:
        r = subprocess.run(  # noqa: S603
            [str(script), prompt],  # directly: shebang and exec bit, as git does it
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        return r.stdout.strip()

    assert ask("Username for 'https://github.com': ") == "x-access-token"
    assert ask("Password for 'https://x-access-token@github.com': ") == "tok-from-env"
    assert ask("password") == "tok-from-env"
    # the real thing: git itself asks through the script (no helper, no terminal: askpass only)
    clean = {
        **env,
        "GIT_ASKPASS": str(script),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "HOME": str(tmp_path),
    }
    r = subprocess.run(  # noqa: S603
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        env=clean,
        check=True,
    )
    assert "username=x-access-token" in r.stdout and "password=tok-from-env" in r.stdout
