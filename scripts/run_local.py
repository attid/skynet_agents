#!/usr/bin/env python3
"""Run an agent locally, without the навес (docs/spec.md §4.15): pi in the agent's own folder — the
same AGENTS.md as its context file, MEMORY.md in the system prompt — but none of the Skynet tools
(they exist only behind the навес). The model and provider come from your own pi configuration, so
the answer is close to, not identical to, the agent's in the chat.

    uv run python scripts/run_local.py <agent_id>              # interactive session
    uv run python scripts/run_local.py <agent_id> "текст"      # one answer, printed
    uv run python scripts/run_local.py <agent_id> --agents-dir /path/to/agents "текст"
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from skynet_agents.config import Settings  # noqa: E402
from skynet_agents.pi import PI_FLAGS  # noqa: E402
from skynet_agents.sandbox import TOOLS_JS  # noqa: E402


def pi_command(agent_dir: Path, model: str | None) -> list[str]:
    settings = Settings.from_env(require_token=False)
    try:
        node, cli = settings.pi_runtime()
        base = [str(node), str(cli)]
    except RuntimeError:
        exe = shutil.which("pi")
        if not exe:
            sys.exit(
                "pi is not installed: set PI_PACKAGE_DIR or install @earendil-works/pi-coding-agent"
            )
        base = [exe]
    cmd = [
        *base,
        "--no-extensions",
        "-e",
        str(TOOLS_JS),  # loads, but registers nothing without the навес's token
        *[f for f in PI_FLAGS if f not in ("--mode", "json", "-p", "--no-extensions", "-e")],
    ]
    if model:
        cmd += ["--model", model]
    if (agent_dir / "MEMORY.md").is_file():  # the memory index is part of every run, here too
        cmd += ["--append-system-prompt", str(agent_dir / "MEMORY.md")]
    return cmd


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("agent_id", help="the folder name under agents/")
    ap.add_argument("text", nargs="?", help="one prompt: print the answer and exit")
    ap.add_argument("--model", help="provider/model as your pi names it (default: pi's own)")
    ap.add_argument("--agents-dir", default=os.environ.get("AGENTS_DIR", str(ROOT / "agents")))
    args = ap.parse_args()
    agent_dir = Path(args.agents_dir) / args.agent_id
    if not (agent_dir / "AGENTS.md").is_file():
        sys.exit(
            f"{agent_dir / 'AGENTS.md'} is not there: clone the agents repository and pass "
            "--agents-dir (README: «Запустить агента локально»)"
        )
    cmd = pi_command(agent_dir, args.model)
    if args.text:
        cmd += ["--print", args.text]
    env = {k: v for k, v in os.environ.items() if not k.startswith("SKYNET_AGENTS_")}
    os.execvpe(cmd[0], cmd, env)  # type: ignore[arg-type]
    return 0


if __name__ == "__main__":
    sys.exit(main())
