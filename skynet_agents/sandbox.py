"""The bubble (AI_FIRST.md §1): what a harness run may see. One run = one bwrap process. The sandbox
has no network except the Unix-socket bridges to the LLM proxy, the egress proxy and the tools
bridge, no secrets except a short-lived execution token (passed through a memfd, never on a command
line), and sees exactly two writable mounts — the agent's own folder (/agent) and the run's
directory (/session) — plus /sessions for a session-aware harness (ADR 0007). Everything else is
read-only system files. No bwrap -> no run (ADR 0005)."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import shutil
import signal
import sys
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("skynet_agents.sandbox")

SANDBOX_AGENT = "/agent"  # rw: agents/<agent_id>/
SANDBOX_SESSION = "/session"  # rw: runs/<exec>/
SANDBOX_WORK = "/session/work"  # scratch inside; the default cwd
SANDBOX_INBOX = "/session/inbox"  # <- runs/<exec>/inbox: attachments fetched for the agent
SANDBOX_OUTBOX = "/session/outbox"  # <- runs/<exec>/outbox: published after the run
SANDBOX_SESSIONS = "/sessions"  # rw: DATA_DIR/sessions/<agent_id>/ (pi sessions, ADR 0007)
SANDBOX_UDS = "/session/llm_proxy.sock"
SANDBOX_UDS_NET = "/session/egress_net.sock"
SANDBOX_UDS_TOOLS = "/session/skynet_tools.sock"  # the tools bridge (ADR 0006)
FORWARDER_PORT = 18777
FORWARDER_PORT_NET = 18778
FORWARDER_PORT_TOOLS = 18779
TOOLS_URL = f"http://127.0.0.1:{FORWARDER_PORT_TOOLS}"  # how the extension reaches the bridge
TOOLS_URL_ENV = "SKYNET_AGENTS_TOOLS_URL"
TOKEN_ENV = "SKYNET_AGENTS_PROXY_KEY"  # the scoped proxy token, set through the memfd --args
FORWARDER = Path(__file__).with_name("forwarder.py")
TOOLS_JS = Path(__file__).with_name("skynet_tools.js")  # the pi extension with the Skynet tools
SANDBOX_TOOLS_JS = "/runner/skynet_tools.js"


class SandboxError(Exception):
    pass


@dataclass(frozen=True)
class SandboxSpec:
    agent_dir: Path  # -> /agent (rw)
    run_dir: Path  # -> /session (rw); its work/ is the cwd
    runtime_paths: tuple[Path, ...]  # read-only, bound at their host paths (interpreter, tools)
    token: str  # the scoped proxy token: never on a command line
    uds_llm: Path | None = None  # the LLM proxy socket
    uds_net: Path | None = None  # the egress proxy socket (None = no internet at all)
    quota_bytes: int = 0  # egress bytes per run, 0 = unlimited
    tmpfs_mb: int = 512
    cpu_time_sec: int = 1800
    max_file_mb: int = 500
    max_procs: int = 256
    env: tuple[tuple[str, str], ...] = ()  # extra non-secret env for the program (HOME, ...)
    extra_binds: tuple[tuple[Path, str], ...] = ()  # (host path, sandbox path), read-only
    sessions_dir: Path | None = None  # -> /sessions (rw): only for a session-aware harness
    uds_tools: Path | None = None  # the tools bridge socket -> /session/skynet_tools.sock
    cwd: str = SANDBOX_WORK  # where the program starts (pi: /agent)

    @property
    def python(self) -> Path:
        """The interpreter that runs the forwarder: the host's real one, bound read-only."""
        py = Path(sys.executable).resolve()
        if not any(py == p or p in py.parents for p in self.runtime_paths):
            raise SandboxError(f"interpreter {py} is not under the bound runtime paths")
        return py


def require_bwrap() -> str:
    path = shutil.which("bwrap")
    if not path:
        raise SandboxError("bwrap (bubblewrap) is required: no run without isolation")
    return path


def _existing(paths: list[str]) -> list[str]:
    return [p for p in paths if Path(p).exists()]


BASE_ENV: tuple[tuple[str, str], ...] = (
    ("HOME", "/tmp"),
    ("USER", "agent"),
    ("LOGNAME", "agent"),
    ("PATH", "/usr/local/bin:/usr/bin:/bin"),
    ("LANG", "C.UTF-8"),
    ("TMPDIR", "/tmp"),
    ("TERM", "dumb"),
    ("NO_COLOR", "1"),
    ("NO_PROXY", "127.0.0.1,localhost"),
    ("no_proxy", "127.0.0.1,localhost"),
    ("GIT_CONFIG_NOSYSTEM", "1"),
    ("GIT_CONFIG_GLOBAL", "/dev/null"),
    ("GIT_TERMINAL_PROMPT", "0"),
)


def build_argv(spec: SandboxSpec, command: list[str]) -> tuple[list[str], list[str]]:
    """Returns (argv_without_secret, secret_args) — the latter go through a memfd `--args` fd.
    `command` is exec'd inside the bubble, in the spec's cwd, after the forwarder is up."""
    for p in (
        spec.agent_dir,
        spec.run_dir / "work",
        spec.run_dir / "inbox",
        spec.run_dir / "outbox",
    ):
        p.mkdir(parents=True, exist_ok=True)
    if spec.sessions_dir is not None:
        spec.sessions_dir.mkdir(parents=True, exist_ok=True)
    py = str(spec.python)
    fwd = f"{py} /runner/forwarder.py --uds {SANDBOX_UDS} --port {FORWARDER_PORT}"
    if spec.uds_net is not None:
        fwd += (
            f" --uds-net {SANDBOX_UDS_NET} --port-net {FORWARDER_PORT_NET}"
            f" --quota-bytes {spec.quota_bytes}"
        )
    if spec.uds_tools is not None:
        fwd += f" --uds-tools {SANDBOX_UDS_TOOLS} --port-tools {FORWARDER_PORT_TOOLS}"
    fwd += f" --ready {SANDBOX_SESSION}/forwarder.ready &\n"
    wait = (
        f"for i in $(seq 1 40); do [ -e {SANDBOX_SESSION}/forwarder.ready ] && break; "
        "sleep 0.1; done\n"
    )
    # ulimit -f is in 512-byte blocks (POSIX sh); one call per limit so a shell that lacks
    # an option (dash has no -u) does not drop the others.
    limits = (
        f"ulimit -t {spec.cpu_time_sec} 2>/dev/null\n"
        f"ulimit -f {spec.max_file_mb * 2048} 2>/dev/null\n"
        f"ulimit -u {spec.max_procs} 2>/dev/null\n"
        "ulimit -n 4096 2>/dev/null\n"
    )
    inner = fwd + wait + limits + "exec " + " ".join(shlex.quote(c) for c in command)
    argv = [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup-try",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--unshare-net",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
    ]
    for etc in _existing(
        [
            "/etc/passwd",
            "/etc/group",
            "/etc/localtime",
            "/etc/ssl/certs",
            "/etc/ca-certificates.conf",
            "/etc/ld.so.cache",
        ]
    ):
        argv += ["--ro-bind", etc, etc]
    for p in spec.runtime_paths:
        argv += ["--ro-bind", str(p), str(p)]
    argv += [
        "--ro-bind",
        str(FORWARDER),
        "/runner/forwarder.py",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        str(spec.tmpfs_mb * 1024 * 1024),
        "--tmpfs",
        "/tmp",
        "--bind",
        str(spec.agent_dir.resolve()),
        SANDBOX_AGENT,
        "--bind",
        str(spec.run_dir.resolve()),
        SANDBOX_SESSION,
    ]
    if spec.uds_llm is not None:
        argv += ["--ro-bind", str(spec.uds_llm), SANDBOX_UDS]
    if spec.uds_net is not None:
        argv += ["--ro-bind", str(spec.uds_net), SANDBOX_UDS_NET]
    if spec.sessions_dir is not None:
        argv += ["--bind", str(spec.sessions_dir.resolve()), SANDBOX_SESSIONS]
    if spec.uds_tools is not None:
        argv += ["--ro-bind", str(spec.uds_tools), SANDBOX_UDS_TOOLS]
        argv += ["--ro-bind", str(TOOLS_JS), SANDBOX_TOOLS_JS]
    for host_path, sandbox_path in spec.extra_binds:
        argv += ["--ro-bind", str(host_path), sandbox_path]
    env: dict[str, str] = dict(BASE_ENV)
    if spec.uds_net is not None:
        proxy = f"http://127.0.0.1:{FORWARDER_PORT_NET}"
        env.update(
            {
                "HTTP_PROXY": proxy,
                "HTTPS_PROXY": proxy,
                "http_proxy": proxy,
                "https_proxy": proxy,
            }
        )
    env.update(dict(spec.env))  # the harness's own non-secret settings win
    for k, v in env.items():
        argv += ["--setenv", k, v]
    argv += ["--chdir", spec.cwd, "--args", "__FD__", "--", "/bin/sh", "-c", inner]
    return argv, ["--setenv", TOKEN_ENV, spec.token]


async def run_in_sandbox(
    argv: list[str], secret_args: list[str], *, stdin: bytes, timeout: float
) -> tuple[int, bytes, bytes]:
    """Run the bubble; the token goes through an anonymous memfd, never on a command line."""
    require_bwrap()
    fd = os.memfd_create("skynet-agents-bwrap-args", os.MFD_CLOEXEC)
    os.write(fd, b"\0".join(a.encode() for a in secret_args) + b"\0")
    os.lseek(fd, 0, os.SEEK_SET)  # the child inherits the offset: rewind before exec
    argv = [str(fd) if a == "__FD__" else a for a in argv]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            pass_fds=(fd,),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    finally:
        os.close(fd)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except TimeoutError:
        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        raise SandboxError(f"sandbox run timed out after {timeout:.0f}s") from None
    tail = err.decode("utf-8", "replace")[-600:]
    if proc.returncode != 0 and "bwrap:" in tail:
        raise SandboxError(f"bubblewrap failed (exit {proc.returncode}): {tail[-300:]}")
    return proc.returncode, out, err


def argv_for_record(argv: list[str]) -> list[str]:
    """The argv as written to the run's artifacts: the fd placeholder stays a placeholder."""
    return [a if a != "__FD__" else "<fd>" for a in argv]


def secret_in_argv(argv: list[str]) -> bool:
    """A guard for tests: the raw argv never carries the token (it is in secret_args)."""
    return any(TOKEN_ENV in a for a in argv)
