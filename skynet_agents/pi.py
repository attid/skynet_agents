"""PiHarness (M3, ADR 0001): pi answers from inside the bubble. The agent's folder is pi's project
(cwd /agent: its AGENTS.md is pi's context file), the task arrives on stdin, the run's history is
a pi session per agent + chat under DATA_DIR/sessions (ADR 0007), and the only ways out are the
LLM proxy and the tools bridge. What pi prints as JSON events becomes the reply; pi exits 0 even
when the model never answered, so "no final text and nothing sent" is a failure here."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .bridge import ToolBridge
from .config import Settings
from .harness import HarnessInput, HarnessLimit, HarnessOutput
from .proxy import TokenMinter
from .sandbox import (
    SANDBOX_AGENT,
    SANDBOX_SESSIONS,
    TOOLS_URL,
    TOOLS_URL_ENV,
    SandboxError,
    SandboxSpec,
    argv_for_record,
    build_argv,
    run_in_sandbox,
)

log = logging.getLogger("skynet_agents.pi")

PROVIDER = "skynet-agents"
SANDBOX_MEMORY = "/agent/MEMORY.md"  # appended to the system prompt each run (spec §4.10)
PI_FLAGS = (
    "--mode",
    "json",
    "-p",  # one run: the prompts (here: stdin) then exit
    "--no-extensions",
    "-e",
    "/runner/skynet_tools.js",  # the only extension: the Skynet tools
    "--no-mcp",
    "--no-skills",
    "--no-prompt-templates",
    "--no-themes",
    "--no-approve",  # a .pi/ folder in the agent's directory is not executable config
    "--offline",
)
SANDBOX_PI_AGENT = (
    "/session/pi-agent"  # <- runs/<exec>/pi-agent (generated here, rw: pi writes to it)
)
RESERVE_TOKENS = 16384  # pi compacts when this many tokens remain free...
KEEP_RECENT_TOKENS = 20_000
MAX_OUTPUT_TOKENS = 8192
LIMIT_MARKS = ("limit_reached", "execution_budget_exhausted", "HTTP 429", "429 Too Many")


def session_id_for(chat_id: int) -> str:
    """pi session ids: letters, numbers, `.`, `_`, `-`, starting and ending with a letter or
    digit."""
    return f"c{int(chat_id)}"


def find_session(sessions_dir: Path, sid: str) -> Path | None:
    """pi names a session file `<timestamp>_<id>.jsonl` inside --session-dir."""
    if not sessions_dir.is_dir():
        return None
    for p in sorted(sessions_dir.glob(f"*_{sid}.jsonl")):
        return p
    return None


def rotate_session(sessions_dir: Path, sid: str, *, ttl_h: float, now: float | None = None) -> str:
    """`continued`, or `new` after the session sat idle longer than the TTL (the old file is moved
    to archive/, pi then creates a fresh one under the same id)."""
    current = find_session(sessions_dir, sid)
    if current is None:
        return "new"
    now = time.time() if now is None else now
    if now - current.stat().st_mtime <= ttl_h * 3600:
        return "continued"
    archive = sessions_dir / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    current.rename(archive / current.name)
    return "new"


def models_json(settings: Settings) -> dict[str, Any]:
    """pi's provider: our proxy, one model (the chain's head: fallback is the proxy's job)."""
    return {
        "providers": {
            PROVIDER: {
                "name": "skynet agents proxy",
                "baseUrl": "http://127.0.0.1:18777/v1",
                "apiKey": "$SKYNET_AGENTS_PROXY_KEY",
                "api": "openai-completions",
                "models": [
                    {
                        "id": settings.llm_models[0],
                        "name": settings.llm_models[0],
                        "reasoning": False,
                        "input": ["text", "image"],
                        "cost": {
                            "input": settings.price_in_per_m,
                            "output": settings.price_out_per_m,
                            "cacheRead": settings.price_cached_in_per_m,
                            "cacheWrite": 0,
                        },
                        "contextWindow": settings.session_max_context_tokens + RESERVE_TOKENS,
                        "maxTokens": MAX_OUTPUT_TOKENS,
                    }
                ],
            }
        }
    }


def settings_json(settings: Settings) -> dict[str, Any]:
    """Fallback and limits are the proxy's; pi retries once and compacts by itself near 200K."""
    return {
        "retry": {"maxRetries": 1, "baseDelayMs": 1000},
        "compaction": {
            "enabled": True,
            "reserveTokens": RESERVE_TOKENS,
            "keepRecentTokens": KEEP_RECENT_TOKENS,
        },
    }


def write_pi_agent_dir(run_dir: Path, settings: Settings) -> Path:
    """The --agent-dir for this run: generated, writable (pi keeps auth.json and its model store
    there), thrown away with the run."""
    d = run_dir / "pi-agent"
    d.mkdir(parents=True, exist_ok=True)
    (d / "models.json").write_text(json.dumps(models_json(settings), indent=1), encoding="utf-8")
    (d / "settings.json").write_text(
        json.dumps(settings_json(settings), indent=1), encoding="utf-8"
    )
    return d


def pi_command(
    node: Path, cli: Path, *, sid: str, model: str, with_memory: bool = False
) -> list[str]:
    """The pi process: cwd is the agent's folder (its AGENTS.md is pi's context file); the task
    comes on stdin. `with_memory` appends MEMORY.md to the system prompt — pi loads only
    AGENTS.md/CLAUDE.md by itself, and the memory index must be there every run."""
    cmd = [
        str(node),
        str(cli),
        "--agent-dir",
        SANDBOX_PI_AGENT,
        "--session-dir",
        SANDBOX_SESSIONS,
        "--session-id",
        sid,
        "--model",
        f"{PROVIDER}/{model}",
    ]
    if with_memory:
        cmd += ["--append-system-prompt", SANDBOX_MEMORY]
    return cmd + list(PI_FLAGS)


@dataclass
class RunEvents:
    """What pi's JSON event stream says about the run."""

    final_text: str = ""  # the last assistant message that ended with `stop`
    error: str | None = None  # the last error pi reported (provider or tool)
    limit: bool = False  # a spending limit or the run budget stopped it
    tool_calls: int = 0
    tools: dict[str, int] = field(default_factory=dict)  # tool name -> successful calls
    tool_errors: int = 0
    compactions: int = 0
    retries: int = 0
    aborted: bool = False
    bad_lines: int = 0  # lines of the stream that were not events


def _texts(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"
    )


def parse_events(out: bytes) -> RunEvents:
    """One JSON object per line (LF only: U+2028 inside strings is not a boundary)."""
    r = RunEvents()
    for line in out.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        if not line.startswith(b"{"):
            r.bad_lines += 1
            continue
        try:
            e = json.loads(line)
        except ValueError:
            r.bad_lines += 1
            continue
        t = e.get("type")
        if t == "message_end":
            m = e.get("message") or {}
            if m.get("role") == "assistant":
                stop = m.get("stopReason")
                if stop == "stop":
                    r.final_text = _texts(m)
                elif stop == "toolUse":
                    r.tool_calls += 1
                if m.get("errorMessage"):
                    r.error = str(m["errorMessage"])[:500]
        elif t == "tool_execution_end":
            if e.get("isError"):
                r.tool_errors += 1
            else:
                name = str(e.get("toolName"))
                r.tools[name] = r.tools.get(name, 0) + 1
        elif t == "compaction_start":
            r.compactions += 1
        elif t == "auto_retry_start":
            r.retries += 1
            r.error = str(e.get("errorMessage") or r.error)[:500]
        elif t == "agent_settled":
            r.aborted = bool(e.get("aborted"))
    text = r.error or ""
    r.limit = any(mark in text for mark in LIMIT_MARKS)
    return r


class PiHarness:
    name = "pi"

    def __init__(
        self,
        settings: Settings,
        minter: TokenMinter,
        bridge: ToolBridge,
        *,
        uds_llm: Path,
        uds_net: Path | None = None,
        uds_tools: Path | None = None,
        node: Path,
        cli: Path,
    ) -> None:
        self.settings = settings
        self.minter = minter
        self.bridge = bridge
        self.uds_llm = Path(uds_llm)
        self.uds_net = Path(uds_net) if uds_net else None
        self.uds_tools = Path(uds_tools) if uds_tools else None
        self.node, self.cli = Path(node), Path(cli)

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        s = self.settings
        for path, what in ((self.uds_llm, "LLM proxy"), (self.uds_tools, "tools bridge")):
            if path is None or not path.exists():
                raise SandboxError(f"{what} socket {path} does not exist (is the навес up?)")
        sid = session_id_for(inp.chat_id)
        sessions_dir = s.data_dir / "sessions" / inp.agent.agent_id
        session_state = rotate_session(sessions_dir, sid, ttl_h=s.session_idle_ttl_h)
        token = self.minter.mint(
            agent=inp.agent.agent_id,
            user=inp.user,
            exec_id=inp.exec_id,
            ttl=s.run_timeout + 120,
            extra={
                "chat_id": inp.chat_id,
                "thread_id": inp.thread_id,
                "request_id": inp.request_id,
                "reply_to": inp.reply_to_message_id,
            },
        )
        self.bridge.register(inp.exec_id, run_dir=inp.run_dir, agent_dir=inp.agent.directory)
        write_pi_agent_dir(inp.run_dir, s)
        command = pi_command(
            self.node,
            self.cli,
            sid=sid,
            model=s.llm_models[0],
            with_memory=(inp.agent.directory / "MEMORY.md").is_file(),
        )
        spec = SandboxSpec(
            agent_dir=inp.agent.directory,
            run_dir=inp.run_dir,
            runtime_paths=s.sandbox_runtime_paths,
            token=token,
            uds_llm=self.uds_llm,
            uds_net=self.uds_net,
            uds_tools=self.uds_tools,
            quota_bytes=s.egress_quota_mb * 1024 * 1024,
            tmpfs_mb=s.tmpfs_mb,
            cpu_time_sec=int(s.run_timeout),
            max_file_mb=s.max_file_mb,
            max_procs=s.max_procs,
            env=(("PI_OFFLINE", "1"), (TOOLS_URL_ENV, TOOLS_URL)),
            sessions_dir=sessions_dir,
            cwd=SANDBOX_AGENT,
        )
        argv, secret = build_argv(spec, command)
        (inp.run_dir / "bwrap.argv").write_text(
            json.dumps(argv_for_record(argv), indent=1), encoding="utf-8"
        )
        task_md = inp.run_dir / "task.md"  # written by the runner before the harness runs
        task = task_md.read_text(encoding="utf-8") if task_md.exists() else ""
        t0 = time.time()
        try:
            code, out, err = await run_in_sandbox(
                argv, secret, stdin=task.encode("utf-8"), timeout=s.run_timeout
            )
        finally:  # the bridge forgets the run; what it sent is kept for the reply decision
            sent_messages, sent_files = self.bridge.sent_for(inp.exec_id)
            self.bridge.release(inp.exec_id)
        (inp.run_dir / "events.jsonl").write_bytes(out)
        (inp.run_dir / "stderr.log").write_bytes(err)
        events = parse_events(out)
        if events.bad_lines:
            log.warning(
                "agent=%s exec=%s pi: %d line(s) of the event stream were not events",
                inp.agent.agent_id,
                inp.exec_id[:8],
                events.bad_lines,
            )
        meta = {
            "duration_s": round(time.time() - t0, 1),
            "exit_code": code,
            "session": session_state,
            "tool_calls": events.tool_calls,
            "tools": events.tools,
            "tool_errors": events.tool_errors,
            "compactions": events.compactions,
            "retries": events.retries,
            "bad_lines": events.bad_lines,
        }
        if code != 0:
            tail = err.decode("utf-8", "replace")[-500:]
            raise SandboxError(f"pi exited with {code}: {tail}")
        if events.limit:
            raise HarnessLimit(events.error or "limit reached")
        if not events.final_text and not (sent_messages or sent_files):
            raise SandboxError(f"pi produced no reply: {events.error or 'no assistant text'}")
        return HarnessOutput(
            text=events.final_text,
            meta=meta,
            sent_messages=sent_messages,
            sent_files=sent_files,
            session_id=sid,
        )
