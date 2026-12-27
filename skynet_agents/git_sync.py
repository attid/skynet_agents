"""Memory sync (ADR 0008, docs/spec.md §4.10–4.11): the навес is the only writer to GitHub for the
agents' files. Off until the owner turns it on; then before every run `pull --rebase --autostash
-X theirs` (the agent's commits win a content conflict), and after every run the changed files of
the allowed paths are scanned for secrets and — only if clean — committed on their own and pushed.
Nothing here may fail a run: every problem is an alert in /stats."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agents import AgentConfig
from .config import ROOT, Settings
from .secrets_check import Finding, known_secrets, scan_file

log = logging.getLogger("skynet_agents.git")

ALLOWED_FILES = ("AGENTS.md", "MEMORY.md", "config.json", "schedule.json")
ALLOWED_DIRS = ("memory", "skills")
ASKPASS = ROOT / "scripts" / "git_askpass.py"
MAX_ALERTS = 50


def redact(url: str) -> str:
    """A remote URL for /stats: no userinfo, no token in the query."""
    url = re.sub(r"(https?://)[^/@\s]+@", r"\1", url)
    return url.split("?")[0]


@dataclass
class Step:
    ts: float
    ok: bool
    error: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ts": self.ts, "ok": self.ok}
        if self.error:
            out["error"] = self.error[:300]
        out.update(self.detail)
        return out


class GitSync:
    def __init__(self, settings: Settings, agents_dir: Path | None = None) -> None:
        self.s = settings
        self.agents_dir = Path(agents_dir or settings.agents_dir)
        self.toplevel: Path | None = None
        self.git_dir: Path | None = None
        self.branch: str | None = None
        self.remote_url: str | None = None
        self.enabled = False
        self.reason = "disabled" if not settings.git_sync_enabled else "not_probed"
        self.last_pull: Step | None = None
        self.last_commit: Step | None = None
        self.last_push: Step | None = None
        self.alerts: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()

    # -- plumbing -----------------------------------------------------------------------
    def _env(self) -> dict[str, str]:
        """git gets a minimal environment: no Skynet token, no LLM key — only what it needs."""
        env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "LANG", "LC_ALL", "SystemRoot", "USERPROFILE")
            if k in os.environ
        }
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
        identity = {
            "GIT_AUTHOR_NAME": self.s.git_author_name,
            "GIT_AUTHOR_EMAIL": self.s.git_author_email,
            "GIT_COMMITTER_NAME": self.s.git_author_name,
            "GIT_COMMITTER_EMAIL": self.s.git_author_email,
        }
        env.update(identity)
        env["GIT_TERMINAL_PROMPT"] = "0"
        if self.s.github_token:
            env["GITHUB_TOKEN"] = self.s.github_token
            env["GIT_ASKPASS"] = str(ASKPASS)
        return env

    async def _git(self, *args: str, timeout: float = 120.0) -> tuple[int, str, str]:
        cwd = self.toplevel or self.agents_dir
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                str(cwd),
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._env(),
            )
        except (OSError, ValueError) as e:  # no git, or a bad environment
            return 127, "", repr(e)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "", f"git {' '.join(args[:2])} timed out after {timeout:.0f}s"
        return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def _alert(self, kind: str, **data: Any) -> None:
        self.alerts.append({"ts": time.time(), "kind": kind, **data})
        del self.alerts[:-MAX_ALERTS]
        log.warning("git: %s %s", kind, {k: v for k, v in data.items() if k != "error"})

    async def _recover(self) -> None:
        """Never leave the repository mid-rebase: the next run must start from a sane tree."""
        if self.git_dir is not None and any(
            (self.git_dir / d).exists() for d in ("rebase-merge", "rebase-apply")
        ):
            await self._git("rebase", "--abort")

    async def probe(self) -> bool:
        """Where is the repository, has it a remote and a branch; off otherwise."""
        if not self.s.git_sync_enabled:
            self.enabled, self.reason = False, "disabled"
            return False
        code, out, _ = await self._git("rev-parse", "--show-toplevel")
        if code != 0 or not out.strip():
            self.enabled, self.reason = False, "not_a_git_repo"
            return False
        self.toplevel = Path(out.strip()).resolve()
        code, out, _ = await self._git("rev-parse", "--absolute-git-dir")
        self.git_dir = Path(out.strip()) if code == 0 else None
        code, out, _ = await self._git("remote", "get-url", self.s.git_remote)
        if code != 0 or not out.strip():
            self.enabled, self.reason = False, "no_remote"
            return False
        self.remote_url = out.strip()
        code, out, _ = await self._git("rev-parse", "--abbrev-ref", "HEAD")
        self.branch = out.strip() if code == 0 and out.strip() not in ("", "HEAD") else None
        if self.branch is None:
            self.enabled, self.reason = False, "detached_head"
            return False
        self.enabled, self.reason = True, "ok"
        return True

    # -- paths ------------------------------------------------------------------------------
    def _rel(self, path: Path) -> str:
        assert self.toplevel is not None
        try:
            return path.resolve().relative_to(self.toplevel).as_posix()
        except ValueError:  # outside the repository: nothing to sync
            return ""

    def _pathspecs(self, agent: AgentConfig) -> list[str]:
        """What may go to GitHub for this agent (spec §4.11), limited to what exists."""
        rel = self._rel(agent.directory)
        if not rel:
            return []
        out = []
        for name in ALLOWED_FILES:
            if (agent.directory / name).is_file():
                out.append(f"{rel}/{name}")
        for name in ALLOWED_DIRS:
            d = agent.directory / name
            if d.is_dir() and any(f.is_file() for f in d.rglob("*")):
                out.append(f"{rel}/{name}")
        return out

    def memory_status(self, agent: AgentConfig) -> dict[str, Any]:
        """MEMORY.md against the agent's line limit (spec §4.10)."""
        path = agent.directory / "MEMORY.md"
        try:
            lines = len(path.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            lines = 0
        return {
            "lines": lines,
            "limit": agent.memory_max_lines,
            "oversized": lines > agent.memory_max_lines,
        }

    # -- the two moments of a run -------------------------------------------------------------
    async def before_run(self, agent: AgentConfig) -> dict[str, Any] | None:
        """Bring the owner's edits down; the agent's own pending commits stay on top."""
        if not self.enabled:
            return None
        async with self._lock:
            await self._recover()
            code, _, err = await self._git(
                "pull",
                "--rebase",
                "--autostash",
                "-X",
                "theirs",
                self.s.git_remote,
                self.branch or "HEAD",
            )
            self.last_pull = Step(time.time(), code == 0, None if code == 0 else err.strip()[-300:])
            if code != 0:
                self._alert("pull_failed", agent=agent.agent_id, error=err.strip()[-300:])
                await self._recover()
            low = err.lower()
            if "autostash" in low and "conflict" in low:
                self._alert("stash_kept", agent=agent.agent_id)
            return self.last_pull.as_dict()

    def _scan(self, agent: AgentConfig, changed: list[str]) -> list[Finding]:
        assert self.toplevel is not None
        known = known_secrets(self.s)
        found: list[Finding] = []
        for rel in changed:
            f = scan_file(self.toplevel / rel, rel, known)
            if f is None:
                continue
            found.append(f)
            if f.kind == "secret":
                self._alert(
                    "secret_refused", agent=agent.agent_id, file=rel, pattern=f.pattern, line=f.line
                )
            else:
                self._alert(f.kind, agent=agent.agent_id, file=rel)
            log.warning(
                "agents/%s: %s in %s:%s (%s) — not committed",
                agent.agent_id,
                f.kind,
                rel,
                f.line,
                f.pattern,
            )
        return found

    def _memory_check(self, agent: AgentConfig) -> None:
        st = self.memory_status(agent)
        self.alerts = [
            a
            for a in self.alerts
            if not (a["kind"] == "memory_oversized" and a.get("agent") == agent.agent_id)
        ]
        if st["oversized"]:
            self._alert(
                "memory_oversized", agent=agent.agent_id, lines=st["lines"], limit=st["limit"]
            )

    async def after_run(
        self, agent: AgentConfig, request_id: str | None = None
    ) -> dict[str, Any] | None:
        """Commit what the agent changed in its allowed paths — if clean — and push."""
        if not self.enabled:
            return None
        async with self._lock:
            await self._recover()
            paths = self._pathspecs(agent)
            changed: list[str] = []
            result: dict[str, Any] = {"committed": False, "files": []}
            if paths:
                code, _, err = await self._git("add", "--", *paths)
                if code != 0:
                    self._alert("add_failed", agent=agent.agent_id, error=err.strip()[-300:])
                    return result
                _, out, _ = await self._git("diff", "--cached", "--name-only", "--", *paths)
                changed = [line for line in out.splitlines() if line.strip()]
                if changed and self._scan(agent, changed):
                    await self._git("reset", "-q", "--", *paths)  # back to unstaged; stays on disk
                    return {**result, "files": changed, "refused": True}
                self._memory_check(agent)
            result["files"] = changed
            if changed:
                subject = f"memory({agent.agent_id}): request {request_id or '-'}"
                code, _, err = await self._git("commit", "-q", "-m", subject, "--", *paths)
                if code != 0:
                    self._alert("commit_failed", agent=agent.agent_id, error=err.strip()[-300:])
                    return result
                _, short, _ = await self._git("rev-parse", "--short", "HEAD")
                self.last_commit = Step(
                    time.time(), True, detail={"hash": short.strip(), "agent": agent.agent_id}
                )
                result.update(committed=True, hash=short.strip())
            # push even with nothing new: commits kept by an earlier failed push go now
            code, _, err = await self._git("push", "-q", self.s.git_remote, self.branch or "HEAD")
            self.last_push = Step(time.time(), code == 0, None if code == 0 else err.strip()[-300:])
            if code != 0:
                self._alert("push_failed", agent=agent.agent_id, error=err.strip()[-300:])
            return result

    # -- observability -------------------------------------------------------------------------
    async def _count(self, *args: str) -> int | None:
        code, out, _ = await self._git(*args)
        try:
            return int(out.strip()) if code == 0 else None
        except ValueError:
            return None

    async def status(self) -> dict[str, Any]:
        if not self.enabled:
            return {"enabled": False, "reason": self.reason, "alerts": self.alerts[-30:]}
        agents_rel = self._rel(self.agents_dir)
        code, out, _ = await self._git(
            "status", "--porcelain", "--untracked-files=normal", "--", agents_rel
        )
        untracked = (
            sum(1 for line in out.splitlines() if line.startswith("??")) if code == 0 else None
        )
        ahead = await self._count("rev-list", "--count", f"{self.s.git_remote}/{self.branch}..HEAD")
        return {
            "enabled": True,
            "reason": self.reason,
            "branch": self.branch,
            "remote": redact(self.remote_url or ""),
            "last_pull": self.last_pull.as_dict() if self.last_pull else None,
            "last_commit": self.last_commit.as_dict() if self.last_commit else None,
            "last_push": self.last_push.as_dict() if self.last_push else None,
            "ahead": ahead,
            "untracked": untracked,
            "alerts": self.alerts[-30:],
        }
