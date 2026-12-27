"""`python -m skynet_agents`: serve the навес on LISTEN_API (host:port); `bwrap-ok` — the
deployment check: the sandbox as the навес builds it, with the runtime it binds in."""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

import uvicorn

from .app import create_app
from .config import Settings
from .sandbox import SandboxError, SandboxSpec, build_argv, run_in_sandbox


def serve() -> None:
    settings = Settings.from_env()
    app = create_app(settings)
    host, _, port = settings.listen_api.rpartition(":")
    uvicorn.run(app, host=host or "127.0.0.1", port=int(port), log_level=settings.log_level.lower())


def bwrap_ok() -> int:
    """Print `bwrap-ok` and the versions of python, node and pi as seen from inside the bubble;
    a non-zero exit means no run will ever start on this host."""
    settings = Settings.from_env(require_token=False)
    try:
        node, cli = settings.pi_runtime()
    except RuntimeError as e:
        print(f"bwrap-ok: pi is not available: {e}", file=sys.stderr)
        return 2
    py = str(Path(sys.executable).resolve())
    script = (
        f"{py} -c 'import sys; print(\"python\", sys.version.split()[0])' && {node} {cli} --version"
    )
    with tempfile.TemporaryDirectory(prefix="skynet-agents-bwrap-ok-") as tmp:
        run_dir = Path(tmp) / "run"
        spec = SandboxSpec(
            agent_dir=Path(tmp) / "agent",
            run_dir=run_dir,
            runtime_paths=settings.sandbox_runtime_paths,
            token="",
        )
        try:
            argv, secret = build_argv(spec, ["/bin/sh", "-c", script])
            code, out, err = asyncio.run(run_in_sandbox(argv, secret, stdin=b"", timeout=120))
        except SandboxError as e:
            print(f"bwrap failed: {e}", file=sys.stderr)
            return 1
    text = out.decode("utf-8", "replace").strip()
    if code != 0 or not text:
        print(f"bwrap-ok: the bubble ran but the check failed (exit {code})", file=sys.stderr)
        print(err.decode("utf-8", "replace")[-1500:], file=sys.stderr)
        return 1
    print("bwrap-ok:", ", ".join(text.splitlines()))
    return 0


def main() -> None:
    if sys.argv[1:] == ["bwrap-ok"]:
        sys.exit(bwrap_ok())
    serve()


if __name__ == "__main__":
    main()
