"""Runtime settings from the environment (.env for local runs); names as in .env.example."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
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


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    return default if not raw else raw in ("1", "true", "yes", "on")


def _multiplier(item: str) -> tuple[str, float]:
    name, _, mult = item.partition(":")
    return name.strip(), float(mult.strip() or 1.0)


def _python_dir() -> Path:
    """The real interpreter's directory tree (the venv's python is a symlink into it): bound
    read-only into the sandbox so stdlib-only programs run there."""
    return Path(sys.executable).resolve().parent.parent


def _node_dir(node: Path | None) -> Path | None:
    """The node installation directory (.../v24.19.0/bin/node -> .../v24.19.0)."""
    return node.resolve().parent.parent if node else None


def default_runtime_paths(pi_dir: Path | None, node: Path | None) -> tuple[Path, ...]:
    paths = [_python_dir()]
    for p in (_node_dir(node), pi_dir):
        if p is not None and p not in paths:
            paths.append(p)
    return tuple(paths)


def _pi_dir(raw: str) -> Path | None:
    return Path(raw.strip()).resolve() if raw.strip() else None


def discover_pi_package_dir() -> Path | None:
    """Where pi's package lives, when PI_PACKAGE_DIR is not set: the managed install
    (~/.pi/agent/install/current-version) or an npm global install (the pi bin symlink)."""
    agent = Path.home() / ".pi" / "agent"
    current = agent / "install" / "current-version"
    try:
        if current.is_file():
            release = agent / "install" / "releases" / current.read_text().strip() / "node_modules"
            if release.is_dir():
                return release.resolve()
    except OSError:
        pass
    exe = shutil.which("pi")
    if exe:
        real = Path(exe).resolve()
        for parent in real.parents:
            if parent.name == "node_modules":
                return parent
    return None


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
    harness: str = "echo"  # echo (no LLM) | probe (sandbox check, M2) | pi (M3: in bwrap)
    log_level: str = "INFO"
    # LLM proxy (ADR 0002, 0004): one OpenAI-compatible router; the key lives in the proxy only
    llm_base_url: str = ""  # e.g. https://api.z.ai/api/coding/paas/v4
    llm_api_key: str = ""
    llm_models: tuple[str, ...] = ()  # ordered fallback chain, primary first
    upstream_ttfb_timeout: float = 30.0  # no first byte for this long -> next model
    price_in_per_m: float = 1.0  # USD per 1M prompt tokens (cache miss)
    price_cached_in_per_m: float = 0.1
    price_out_per_m: float = 5.0
    model_price_multipliers: tuple[tuple[str, float], ...] = ()
    limit_usd_per_hour: float = 10.0  # per user (the author of the message), sliding windows
    limit_usd_per_day: float = 100.0
    limit_usd_per_week: float = 500.0
    exec_max_calls: int = 40  # per run
    exec_max_usd: float = 3.0
    # sandbox (ADR 0003, 0005): bwrap, proxies on Unix sockets, resources
    proxy_uds: str = ""  # e.g. /run/skynet_agents/proxy.sock; empty = no proxy (echo only)
    egress_quota_mb: int = 2048  # internet bytes per run, enforced by the in-sandbox forwarder
    egress_ingress_host: str = (
        ""  # EGRESS_INGRESS_HOST: whose private addresses the agent may reach
    )
    tmpfs_mb: int = 512  # /tmp inside the sandbox is RAM: bound it
    max_file_mb: int = 500  # RLIMIT_FSIZE inside the sandbox
    max_procs: int = 256
    # read-only binds for the harness runtime; default: the real interpreter's directory tree
    sandbox_runtime_paths: tuple[Path, ...] = field(default_factory=lambda: (_python_dir(),))
    # pi as the harness (M3, ADR 0001): its runtime is bound read-only into the sandbox
    pi_package_dir: Path | None = None  # the release's node_modules: the bundle needs jiti & co
    pi_cli: Path | None = (
        None  # default: <pi_package_dir>/@earendil-works/pi-coding-agent/dist/bundle/cli.js
    )
    node_bin: Path | None = None  # default: `node` from PATH
    session_idle_ttl_h: float = 24.0  # a session idle longer than this starts over
    session_max_context_tokens: int = 200_000  # compaction starts near this many tokens
    max_inbox_files: int = 10  # attachments fetched for the agent per run
    short_final_chars: int = 80  # a final this short after a sent message is not published
    run_retention_days: int = 14  # runs/ and archived sessions live this long
    # memory + GitHub (M4, ADR 0008): off until the owner turns it on; then only allowed paths,
    # only after the secrets check
    git_sync_enabled: bool = False
    git_remote: str = "origin"
    github_token: str = ""  # fine-grained PAT: the навес's env only, handed to git via GIT_ASKPASS
    git_author_name: str = "skynet_agents"
    git_author_email: str = "skynet_agents@users.noreply.github.com"
    memory_max_lines: int = 150  # default; agents/<id>/config.json may override
    # schedule (M5, spec §4.12): how often schedule.json files are re-read; after a downtime,
    # occurrences this recent still run once, older ones are skipped
    schedule_tick_s: int = 30
    schedule_grace_s: int = 600

    @classmethod
    def from_env(cls, env_file: Path | None = None, *, require_token: bool = True) -> Settings:
        """`require_token=False`: the maintenance commands (bwrap-ok) work without a token."""
        load_dotenv(env_file or ROOT / ".env")
        token = os.environ.get("AGENTS_AUTH_TOKEN", "").strip()
        if not token and require_token:
            raise RuntimeError("AGENTS_AUTH_TOKEN is missing (.env): no intake, no publishing")
        runtime = os.environ.get("SANDBOX_RUNTIME_PATHS", "").strip()
        pi_dir = _pi_dir(os.environ.get("PI_PACKAGE_DIR", "")) or discover_pi_package_dir()
        node = shutil.which("node")
        paths = tuple(Path(p) for p in runtime.split(":") if p) or default_runtime_paths(
            pi_dir, Path(node).resolve() if node else None
        )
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
            llm_base_url=os.environ.get("LLM_BASE_URL", "").strip(),
            llm_api_key=os.environ.get("LLM_API_KEY", "").strip(),
            llm_models=tuple(
                m.strip() for m in os.environ.get("LLM_MODELS", "").split(",") if m.strip()
            ),
            upstream_ttfb_timeout=_float("UPSTREAM_TTFB_TIMEOUT", 30.0),
            price_in_per_m=_float("PRICE_IN_PER_M", 1.0),
            price_cached_in_per_m=_float("PRICE_CACHED_IN_PER_M", 0.1),
            price_out_per_m=_float("PRICE_OUT_PER_M", 5.0),
            model_price_multipliers=tuple(
                _multiplier(m)
                for m in os.environ.get("MODEL_PRICE_MULTIPLIERS", "").split(",")
                if m.strip()
            ),
            limit_usd_per_hour=_float("LIMIT_USD_PER_HOUR", 10.0),
            limit_usd_per_day=_float("LIMIT_USD_PER_DAY", 100.0),
            limit_usd_per_week=_float("LIMIT_USD_PER_WEEK", 500.0),
            exec_max_calls=_int("EXEC_MAX_CALLS", 40),
            exec_max_usd=_float("EXEC_MAX_USD", 3.0),
            proxy_uds=os.environ.get("PROXY_UDS", "").strip(),
            egress_quota_mb=_int("EGRESS_QUOTA_MB", 2048),
            egress_ingress_host=os.environ.get("EGRESS_INGRESS_HOST", "").strip(),
            tmpfs_mb=_int("TMPFS_MB", 512),
            max_file_mb=_int("MAX_FILE_MB", 500),
            max_procs=_int("MAX_PROCS", 256),
            sandbox_runtime_paths=paths,
            pi_package_dir=pi_dir,
            node_bin=Path(node) if node else None,
            session_idle_ttl_h=_float("SESSION_IDLE_TTL_H", 24.0),
            session_max_context_tokens=_int("SESSION_MAX_CONTEXT_TOKENS", 200_000),
            max_inbox_files=_int("MAX_INBOX_FILES", 10),
            short_final_chars=_int("SHORT_FINAL_CHARS", 80),
            run_retention_days=_int("RUN_RETENTION_DAYS", 14),
            git_sync_enabled=_flag("GIT_SYNC_ENABLED"),
            git_remote=os.environ.get("GIT_REMOTE", "origin").strip() or "origin",
            github_token=os.environ.get("GITHUB_TOKEN", "").strip(),
            git_author_name=os.environ.get("GIT_AUTHOR_NAME", "skynet_agents").strip()
            or "skynet_agents",
            git_author_email=os.environ.get("GIT_AUTHOR_EMAIL", "").strip()
            or "skynet_agents@users.noreply.github.com",
            memory_max_lines=_int("MEMORY_MAX_LINES", 150),
            schedule_tick_s=_int("SCHEDULE_TICK_S", 30),
            schedule_grace_s=_int("SCHEDULE_GRACE_S", 600),
        )

    @property
    def egress_uds(self) -> Path | None:
        """Second socket for internet egress; derived from PROXY_UDS when not set explicitly."""
        raw = os.environ.get("EGRESS_UDS", "").strip()
        if raw:
            return Path(raw)
        return Path(self.proxy_uds + ".net") if self.proxy_uds else None

    def needs_sandbox(self) -> bool:
        """Harnesses that execute a program run it in the bubble, behind the proxies."""
        return self.harness in ("probe", "pi")

    def pi_runtime(self) -> tuple[Path, Path]:
        """(node binary, pi cli.js) for the pi harness; fails closed when pi is not installed."""
        node = self.node_bin or shutil.which("node")
        if not node:
            raise RuntimeError("pi harness needs node: not found (NODE_BIN)")
        package = self.pi_package_dir or discover_pi_package_dir()
        if package is None:
            raise RuntimeError("pi harness needs PI_PACKAGE_DIR (the release's node_modules)")
        cli = self.pi_cli or (
            package / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle" / "cli.js"
        )
        if not cli.is_file():
            raise RuntimeError(f"pi cli not found: {cli} (PI_CLI)")
        if not any(package == p or p in package.parents for p in self.sandbox_runtime_paths):
            raise RuntimeError(
                f"PI_PACKAGE_DIR {package} is not under SANDBOX_RUNTIME_PATHS: pi cannot load"
            )
        return Path(node).resolve(), cli.resolve()

    @property
    def tools_uds(self) -> Path | None:
        """The tools bridge socket (ADR 0006), derived from PROXY_UDS."""
        return Path(self.proxy_uds + ".tools") if self.proxy_uds else None
