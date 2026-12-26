"""Mock OpenAI-compatible router as a process (skynet_agents.testing.mock_upstream):
`uv run python scripts/mock_upstream.py --port 18790`."""

from __future__ import annotations

import argparse

import uvicorn

from skynet_agents.testing.mock_upstream import app


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18790)
    a = ap.parse_args(argv)
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
