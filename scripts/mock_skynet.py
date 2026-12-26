"""Mock Skynet as a process: the agents API of the contract on a real port — for `just smoke`
and manual runs without a Skynet. Publications are appended to --log, one JSON per line.

    uv run python scripts/mock_skynet.py --port 18082 --token secret \\
        --agent vasya=-1001800264199 --history history.json --log data/mock.jsonl
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import uvicorn

from skynet_agents.testing.mock_skynet import MockSkynet


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=18082)
    p.add_argument(
        "--token", default="mock-token", help="the shared AGENTS_AUTH_TOKEN the навес must send"
    )
    p.add_argument(
        "--agent",
        action="append",
        default=[],
        metavar="NAME=CHAT_ID[,CHAT_ID...]",
        help="an agent and its allowed groups (repeatable)",
    )
    p.add_argument("--history", type=Path, help="JSON {chat_id: [archive message, ...]} to seed")
    p.add_argument(
        "--files-dir", type=Path, help="registered files live here as <file_id> (seeded by name)"
    )
    p.add_argument("--log", type=Path, help="JSONL of successful publications")
    p.add_argument("--fail-first", type=int, default=0, help="the first N deliveries answer 500")
    p.add_argument("--reject-html", action="store_true", help="parse_mode html answers 400")
    p.add_argument(
        "--latency", type=float, default=0.0, help="seconds before answering a publication"
    )
    a = p.parse_args(argv)

    chats: dict[str, list[dict]] = {}
    for spec in a.agent:
        name, _, ids = spec.partition("=")
        chats[name] = [
            {"chat_id": int(x), "title": f"{name} chat {x}"} for x in ids.split(",") if x
        ]
    history = json.loads(a.history.read_text(encoding="utf-8")) if a.history else {}
    files: dict[str, dict] = {}
    if a.files_dir and a.files_dir.is_dir():
        for f in a.files_dir.iterdir():
            if f.is_file():
                files[f.name] = {"chat_id": None, "data": f.read_bytes(), "mime": None}

    log = a.log.open("a", encoding="utf-8") if a.log else None

    def on_publish(record: dict) -> None:
        if log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
            log.flush()

    mock = MockSkynet(
        token=a.token, chats=chats, history=history, files=files, on_publish=on_publish
    )
    mock.fail_first = a.fail_first
    mock.reject_html = a.reject_html
    mock.latency = a.latency
    print(f"mock skynet on {a.host}:{a.port}, agents: {', '.join(chats) or '(none)'}")  # noqa: T201
    try:
        uvicorn.run(mock.app(), host=a.host, port=a.port, log_level="warning")
    finally:
        if log:
            log.close()


if __name__ == "__main__":
    main()
