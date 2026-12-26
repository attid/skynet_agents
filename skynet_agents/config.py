"""Runtime settings from the environment (.env for local runs); names as in .env.example."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ERROR_REPLY = "Не смог ответить (внутренняя ошибка). Попробуйте позже."


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    # Skynet contract (docs/contracts/skynet-agent-api.md)
    agents_auth_token: (
        str  # AGENTS_AUTH_TOKEN: both directions; without it no intake, no publishing
    )
    skynet_api_url: str = "http://skynet_bot:8082"  # inside the Docker network
    skynet_timeout: float = 30.0
    publish_retries: int = 3  # transport error / 5xx: the same message_id again
    max_text_chars: int = 16_000  # contract limit per publication, markup included
    # runtime
    data_dir: Path = ROOT / "data"
    agents_dir: Path = ROOT / "agents"
    listen_api: str = "127.0.0.1:8090"
    max_concurrent_runs: int = 2
    run_timeout: float = 900.0  # one harness run, seconds
    error_reply: str = DEFAULT_ERROR_REPLY  # default; agents/<id>/config.json may override
    harness: str = "echo"  # echo (no LLM) | pi (M3: in bwrap, through the proxies)
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Settings:
        load_dotenv(env_file or ROOT / ".env")
        token = os.environ.get("AGENTS_AUTH_TOKEN", "").strip()
        if not token:
            raise RuntimeError("AGENTS_AUTH_TOKEN is missing (.env): no intake, no publishing")
        return cls(
            agents_auth_token=token,
            skynet_api_url=os.environ.get("SKYNET_API_URL", "http://skynet_bot:8082").rstrip("/"),
            skynet_timeout=_float("SKYNET_TIMEOUT", 30.0),
            publish_retries=_int("PUBLISH_RETRIES", 3),
            max_text_chars=_int("MAX_TEXT_CHARS", 16_000),
            data_dir=Path(os.environ.get("DATA_DIR", str(ROOT / "data"))),
            agents_dir=Path(os.environ.get("AGENTS_DIR", str(ROOT / "agents"))),
            listen_api=os.environ.get("LISTEN_API", "127.0.0.1:8090"),
            max_concurrent_runs=_int("MAX_CONCURRENT_RUNS", 2),
            run_timeout=_float("RUN_TIMEOUT", 900.0),
            error_reply=os.environ.get("ERROR_REPLY", DEFAULT_ERROR_REPLY),
            harness=os.environ.get("SKYNET_AGENTS_HARNESS", "echo"),
            log_level=os.environ.get("LOG_LEVEL", "INFO"),
        )
