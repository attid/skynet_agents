"""PiHarness without a bubble: the generated pi configuration, the command line, session
rotation, and the reading of pi's event stream (incl. its exit 0 after a failure)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from skynet_agents.config import Settings
from skynet_agents.harness import HarnessInput, HarnessLimit
from skynet_agents.pi import (
    KEEP_RECENT_TOKENS,
    PROVIDER,
    RESERVE_TOKENS,
    PiHarness,
    find_session,
    models_json,
    parse_events,
    pi_command,
    rotate_session,
    session_id_for,
    write_pi_agent_dir,
)
from skynet_agents.proxy import TokenMinter
from skynet_agents.sandbox import SandboxError, secret_in_argv

from .conftest import CHAT


def settings(tmp_path: Path, **kw) -> Settings:  # type: ignore[no-untyped-def]
    base = {
        "agents_auth_token": "t",
        "data_dir": tmp_path,
        "harness": "pi",
        "llm_base_url": "http://upstream/v1",
        "llm_api_key": "UPSTREAM-KEY",
        "llm_models": ("glm-4.6", "glm-4.5-air"),
        "price_in_per_m": 1.5,
        "price_out_per_m": 4.0,
        "price_cached_in_per_m": 0.15,
        "session_max_context_tokens": 200_000,
    }
    base.update(kw)
    return Settings(**base)


def test_models_json_points_pi_at_the_proxy(tmp_path: Path) -> None:
    s = settings(tmp_path)
    d = write_pi_agent_dir(tmp_path / "run", s)
    models = json.loads((d / "models.json").read_text())
    provider = models["providers"][PROVIDER]
    assert provider["baseUrl"] == "http://127.0.0.1:18777/v1"
    assert provider["apiKey"] == "$SKYNET_AGENTS_PROXY_KEY"  # the scoped token, from the env
    assert provider["api"] == "openai-completions"
    (model,) = provider["models"]
    assert model["id"] == "glm-4.6"  # the chain's head: fallback is the proxy's job
    assert model["input"] == ["text", "image"]
    assert model["contextWindow"] == 200_000 + RESERVE_TOKENS
    assert model["cost"] == {"input": 1.5, "output": 4.0, "cacheRead": 0.15, "cacheWrite": 0}
    assert "UPSTREAM-KEY" not in (d / "models.json").read_text()  # never the router's key
    cfg = json.loads((d / "settings.json").read_text())
    assert cfg["retry"] == {"maxRetries": 1, "baseDelayMs": 1000}
    assert cfg["compaction"] == {
        "enabled": True,
        "reserveTokens": RESERVE_TOKENS,
        "keepRecentTokens": KEEP_RECENT_TOKENS,
    }
    assert models_json(s)["providers"][PROVIDER]["models"][0]["name"] == "glm-4.6"


def test_command_line(tmp_path: Path) -> None:
    cmd = pi_command(Path("/opt/node/bin/node"), Path("/pi/cli.js"), sid="c-100", model="glm")
    joined = " ".join(cmd)
    assert cmd[:2] == ["/opt/node/bin/node", "/pi/cli.js"]
    for flag in (
        "--mode json -p",
        "--agent-dir /session/pi-agent",
        "--session-dir /sessions",
        "--session-id c-100",
        "--model skynet-agents/glm",
        "--no-extensions",
        "-e /runner/skynet_tools.js",
        "--no-mcp --no-skills --no-prompt-templates",
        "--no-themes --no-approve --offline",
    ):  # noqa: E501
        assert flag in joined, flag
    assert not secret_in_argv(cmd)  # the task comes on stdin, the token on a memfd


def test_memory_is_appended_only_when_the_file_exists(tmp_path: Path) -> None:
    base = pi_command(Path("node"), Path("cli.js"), sid="c-1", model="m")
    with_mem = pi_command(Path("node"), Path("cli.js"), sid="c-1", model="m", with_memory=True)
    assert "--append-system-prompt" not in base
    i = with_mem.index("--append-system-prompt")
    assert with_mem[i + 1] == "/agent/MEMORY.md" and with_mem[:i] == base[:i]


def test_session_ids_and_rotation(tmp_path: Path) -> None:
    assert session_id_for(CHAT) == "c-1001800264199"
    sessions = tmp_path / "sessions" / "alpha"
    assert rotate_session(sessions, "c-1", ttl_h=24) == "new"
    sessions.mkdir(parents=True)
    fresh = sessions / "2026-12-26T10-00-00-000Z_c-1.jsonl"
    fresh.write_text("{}")
    assert find_session(sessions, "c-1") == fresh
    assert rotate_session(sessions, "c-1", ttl_h=24) == "continued"
    old = time.time() - 25 * 3600
    import os

    os.utime(fresh, (old, old))
    assert rotate_session(sessions, "c-1", ttl_h=24) == "new"
    assert find_session(sessions, "c-1") is None
    assert (sessions / "archive" / fresh.name).exists()  # kept for the retention window
    other = sessions / "x_c-2.jsonl"
    other.write_text("{}")
    assert find_session(sessions, "c-1") is None and find_session(sessions, "c-2") == other


def ev(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode() + b"\n"


def assistant(stop: str, content: list[dict], **extra) -> dict:  # type: ignore[no-untyped-def]
    return {
        "type": "message_end",
        "message": {"role": "assistant", "stopReason": stop, "content": content, **extra},
    }  # noqa: E231


def test_events_final_text_tools_and_compaction() -> None:
    out = b"".join(
        [
            ev({"type": "session", "id": "c-1"}),
            ev(
                {
                    "type": "message_end",
                    "message": {"role": "user", "content": [{"type": "text", "text": "вопрос"}]},
                }
            ),
            ev(
                assistant(
                    "toolUse",
                    [
                        {
                            "type": "toolCall",
                            "id": "c",
                            "name": "send_message",
                            "arguments": {"text": "смотрю\u2028тут"},
                        }
                    ],
                )
            ),
            ev(
                {
                    "type": "tool_execution_end",
                    "toolName": "send_message",
                    "isError": False,
                    "result": {},
                }
            ),
            ev({"type": "compaction_start", "reason": "threshold"}),
            ev({"type": "auto_retry_start", "attempt": 1, "errorMessage": "overloaded"}),
            ev(
                assistant(
                    "stop",
                    [{"type": "text", "text": "Финальный "}, {"type": "text", "text": "ответ"}],
                )
            ),
            ev({"type": "agent_settled", "aborted": False}),
        ]
    )
    r = parse_events(out)
    assert r.final_text == "Финальный ответ"
    assert r.tool_calls == 1 and r.tools == {"send_message": 1}
    assert r.compactions == 1 and r.retries == 1 and r.error == "overloaded"
    assert not r.limit and not r.aborted


def test_events_failure_is_seen_even_though_pi_exits_zero() -> None:
    out = b"".join(
        [
            ev({"type": "message_end", "message": {"role": "user", "content": "q"}}),
            ev(
                assistant(
                    "error",
                    [],
                    errorMessage="Connection error.: connect ECONNREFUSED 127.0.0.1:18777",
                )
            ),
            ev(
                {
                    "type": "auto_retry_end",
                    "success": False,
                    "attempt": 1,
                    "finalError": "Connection error.",
                }
            ),
            ev({"type": "agent_settled", "aborted": False}),
        ]
    )
    r = parse_events(out)
    assert r.final_text == "" and "ECONNREFUSED" in r.error and not r.limit
    limited = out.replace(b"ECONNREFUSED 127.0.0.1:18777", b"HTTP 429: limit_reached")
    assert parse_events(limited).limit is True
    budget = out.replace(b"ECONNREFUSED 127.0.0.1:18777", b"execution_budget_exhausted")
    assert parse_events(budget).limit is True
    assert parse_events(b"").final_text == ""


def test_harness_refuses_without_sockets(tmp_path: Path) -> None:
    from skynet_agents.agents import AgentConfig
    from skynet_agents.bridge import ToolBridge

    s = settings(tmp_path)
    run_dir = tmp_path / "runs" / "e1"
    run_dir.mkdir(parents=True)
    (run_dir / "task.md").write_text("задача")
    agent = AgentConfig("alpha", "Альфа", "UTC", "x", tmp_path / "agents" / "alpha", {})
    inp = HarnessInput(
        agent=agent,
        request_id="r",
        chat_id=CHAT,
        thread_id=None,
        reply_to_message_id=5,
        author={"user_id": 1},
        text="вопрос",
        context={},
        attachments=[],
        media_group_id=None,
        chat_title=None,
        source="webhook",
        workdir=run_dir / "work",
        run_dir=run_dir,
        exec_id="e1",
        user="1",  # noqa: E231
    )
    minter = TokenMinter()
    bridge = ToolBridge(minter, None, None, None, s)  # type: ignore[arg-type]
    h = PiHarness(
        s,
        minter,
        bridge,
        uds_llm=tmp_path / "missing.sock",
        uds_tools=tmp_path / "missing.tools",
        node=Path("/bin/node"),
        cli=Path("/pi/cli.js"),  # noqa: E231
    )
    import asyncio

    with pytest.raises(SandboxError, match="LLM proxy socket"):
        asyncio.run(h.run(inp))
    assert not list((tmp_path / "runs" / "e1").glob("bwrap.argv"))  # nothing was launched


def test_harness_limit_is_a_distinct_error() -> None:
    assert issubclass(HarnessLimit, Exception) and not issubclass(HarnessLimit, SandboxError)
