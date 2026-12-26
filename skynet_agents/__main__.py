"""`python -m skynet_agents`: serve the навес on LISTEN_API (host:port)."""

from __future__ import annotations

import uvicorn

from .app import create_app
from .config import Settings


def main() -> None:
    settings = Settings.from_env()
    app = create_app(settings)
    host, _, port = settings.listen_api.rpartition(":")
    uvicorn.run(app, host=host or "127.0.0.1", port=int(port), log_level=settings.log_level.lower())


if __name__ == "__main__":
    main()
