"""The bubble's command line and its fail-closed rule (no bwrap here: these never run a sandbox)."""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

from skynet_agents import sandbox
from skynet_agents.config import Settings
from skynet_agents.sandbox import (
    SANDBOX_AGENT,
    SANDBOX_SESSION,
    SANDBOX_SESSIONS,
    SANDBOX_UDS_TOOLS,
    SANDBOX_WORK,
    TOKEN_ENV,
    SandboxError,
    SandboxSpec,
    argv_for_record,
    build_argv,
    require_bwrap,
    run_in_sandbox,
    secret_in_argv,
)

from .conftest import run_async

PY = Path(sys.executable).resolve()


def spec(tmp_path: Path, **kw) -> SandboxSpec:  # type: ignore[no-untyped-def]
    base = {
        "agent_dir": tmp_path / "agents" / "alpha",
        "run_dir": tmp_path / "runs" / "e1",
        "runtime_paths": (PY.parent.parent,),
        "token": "v1.abc.def",
        "uds_llm": tmp_path / "proxy.sock",
        "uds_net": tmp_path / "egress.sock",
    }
    base.update(kw)
    return SandboxSpec(**base)


def pairs(argv: list[str], flag: str) -> list[tuple[str, str]]:
    return [(argv[i + 1], argv[i + 2]) for i, a in enumerate(argv) if a == flag]


def test_argv_shape(tmp_path: Path) -> None:
    argv, secret = build_argv(spec(tmp_path), ["/x/python", "/runner/probe.py", "--a", "b c"])
    assert argv[0] == "bwrap"
    for flag in ("--unshare-net", "--unshare-pid", "--cap-drop", "--clearenv", "--die-with-parent"):
        assert flag in argv
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert ("--ro-bind", "/usr", "/usr") in zip(argv, argv[1:], argv[2:], strict=True)  # type: ignore[arg-type]
    # exactly two writable mounts: the agent's folder and the run's directory
    binds = pairs(argv, "--bind")
    assert [(b[1]) for b in binds] == [SANDBOX_AGENT, SANDBOX_SESSION]
    assert binds[0][0].endswith("agents/alpha") and binds[1][0].endswith("runs/e1")
    ro = pairs(argv, "--ro-bind")
    assert ("proxy.sock", "/session/llm_proxy.sock") in [(Path(a).name, b) for a, b in ro]
    assert ("egress.sock", "/session/egress_net.sock") in [(Path(a).name, b) for a, b in ro]
    assert (str(PY.parent.parent), str(PY.parent.parent)) in ro  # the interpreter's tree, read-only
    assert (str(sandbox.FORWARDER), "/runner/forwarder.py") in ro
    # the secret travels through the memfd, never on the command line
    assert secret == ["--setenv", TOKEN_ENV, "v1.abc.def"]
    assert not secret_in_argv(argv) and "v1.abc.def" not in " ".join(argv)
    assert argv[argv.index("--args") + 1] == "__FD__"
    assert argv_for_record(argv)[argv.index("--args") + 1] == "<fd>"
    # environment: no keys, proxies set, cwd is the run's work dir
    env = dict(pairs(argv, "--setenv"))
    assert (
        env["HTTP_PROXY"] == "http://127.0.0.1:18778" and env["no_proxy"] == "127.0.0.1,localhost"
    )
    assert not [k for k in env if "KEY" in k or "TOKEN" in k]
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert argv[argv.index("--chdir") + 1] == SANDBOX_WORK
    inner = argv[-1]
    assert "ulimit -t 1800" in inner and "ulimit -f 1024000" in inner and "ulimit -u 256" in inner
    assert "forwarder.py" in inner and "exec /x/python /runner/probe.py --a 'b c'" in inner
    assert (tmp_path / "runs" / "e1" / "work").is_dir()


def test_no_egress_means_no_proxy_env_and_no_quota(tmp_path: Path) -> None:
    argv, _ = build_argv(spec(tmp_path, uds_net=None), ["/x/python"])
    env = dict(pairs(argv, "--setenv"))
    assert "HTTP_PROXY" not in env and "--quota-bytes" not in argv[-1]
    assert "/session/egress_net.sock" not in argv


def test_extra_env_wins_and_extra_binds(tmp_path: Path) -> None:
    argv, _ = build_argv(
        spec(
            tmp_path,
            env=(("HOME", "/agent/home"), ("LANG", "ru_RU.UTF-8")),
            extra_binds=((Path(__file__), "/runner/x.py"),),
        ),
        ["/x/python"],
    )
    env = dict(pairs(argv, "--setenv"))
    assert env["HOME"] == "/agent/home" and env["LANG"] == "ru_RU.UTF-8"
    assert (str(Path(__file__).resolve()), "/runner/x.py") in pairs(argv, "--ro-bind")


def test_interpreter_must_be_inside_the_runtime_paths(tmp_path: Path) -> None:
    with pytest.raises(SandboxError):
        _ = spec(tmp_path, runtime_paths=(Path("/nonexistent"),)).python


def test_require_bwrap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: None)
    with pytest.raises(SandboxError, match="bubblewrap"):
        require_bwrap()


@run_async
async def test_bwrap_failure_is_an_error_not_a_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    fake = tmp_path / "bwrap"
    fake.write_text('#!/bin/sh\necho "bwrap: Can\'t make mount namespace" >&2\nexit 1\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{__import__('os').environ['PATH']}")
    with pytest.raises(SandboxError, match="mount namespace"):
        await run_in_sandbox(
            ["bwrap", "--args", "__FD__", "--", "/bin/true"],
            ["--setenv", "X", "1"],
            stdin=b"",
            timeout=10,
        )


def test_settings_know_what_needs_the_bubble() -> None:
    s = Settings(agents_auth_token="t", proxy_uds="/tmp/p.sock")
    assert s.egress_uds is not None and s.egress_uds.name == "p.sock.net"
    assert not s.needs_sandbox()
    import dataclasses

    assert dataclasses.replace(s, harness="probe").needs_sandbox()
    assert dataclasses.replace(s, harness="pi").needs_sandbox()
    assert Settings(agents_auth_token="t").egress_uds is None
    assert Settings(agents_auth_token="t").sandbox_runtime_paths == (PY.parent.parent,)


# -- M3: sessions mount, the tools bridge, the working directory --------------------------


def test_sessions_and_bridge_binds(tmp_path: Path) -> None:
    plain, _ = build_argv(spec(tmp_path), ["x"])
    assert SANDBOX_SESSIONS not in plain  # no sessions mount unless a harness asks for it
    argv, secret = build_argv(
        spec(
            tmp_path,
            sessions_dir=tmp_path / "sessions" / "alpha",
            uds_tools=tmp_path / "proxy.sock.tools",
            cwd="/agent",
        ),
        ["node", "cli.js"],
    )
    binds = pairs(argv, "--bind")
    assert [b[1] for b in binds] == [SANDBOX_AGENT, SANDBOX_SESSION, SANDBOX_SESSIONS]
    assert binds[2][0].endswith("sessions/alpha")
    assert (tmp_path / "sessions" / "alpha").is_dir()  # created before bwrap mounts it
    ro = [(Path(a).name, b) for a, b in pairs(argv, "--ro-bind")]
    assert ("proxy.sock.tools", SANDBOX_UDS_TOOLS) in ro
    assert ("skynet_tools.js", "/runner/skynet_tools.js") in ro
    assert argv[argv.index("--chdir") + 1] == "/agent"
    inner = argv[-1]
    assert "--uds-tools /session/skynet_tools.sock --port-tools 18779" in inner
    assert not secret_in_argv(argv) and secret == ["--setenv", TOKEN_ENV, "v1.abc.def"]


def test_run_dirs_are_created(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "e9"
    build_argv(spec(tmp_path, run_dir=run_dir), ["x"])
    assert all((run_dir / d).is_dir() for d in ("work", "inbox", "outbox"))


def test_pi_runtime_is_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import skynet_agents.config as config

    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.setattr(config, "discover_pi_package_dir", lambda: None)
    with pytest.raises(RuntimeError, match="node"):
        Settings(agents_auth_token="t").pi_runtime()
    fake_pkg = tmp_path / "node_modules"
    cli = fake_pkg / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle" / "cli.js"
    cli.parent.mkdir(parents=True)
    cli.write_text("// pi")
    with pytest.raises(RuntimeError, match="SANDBOX_RUNTIME_PATHS"):
        Settings(
            agents_auth_token="t", pi_package_dir=fake_pkg, node_bin=Path("/bin/node")
        ).pi_runtime()
    s = Settings(
        agents_auth_token="t",
        pi_package_dir=fake_pkg,
        node_bin=Path(sys.executable),  # any file: only its path matters here
        sandbox_runtime_paths=(
            PY.parent.parent,
            Path(sys.executable).resolve().parent.parent,
            fake_pkg,
        ),
    )
    node, got_cli = s.pi_runtime()
    assert got_cli == cli.resolve() and node == Path(sys.executable).resolve()


def test_default_runtime_paths_and_discovery() -> None:
    from skynet_agents.config import _python_dir, default_runtime_paths, discover_pi_package_dir

    assert default_runtime_paths(None, None) == (_python_dir(),)
    assert default_runtime_paths(Path("/x/node_modules"), Path("/opt/node/v24/bin/node")) == (
        _python_dir(),
        Path("/opt/node/v24"),
        Path("/x/node_modules"),
    )
    found = discover_pi_package_dir()
    assert found is None or (found / "@earendil-works").is_dir()


def test_settings_from_env_read_the_pi_block(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("PI_PACKAGE_DIR", "SESSION_IDLE_TTL_H", "SHORT_FINAL_CHARS", "RUN_RETENTION_DAYS"):
        monkeypatch.setenv(k, "")
    monkeypatch.setenv("AGENTS_AUTH_TOKEN", "t")
    monkeypatch.setenv("SESSION_IDLE_TTL_H", "12")
    monkeypatch.setenv("SHORT_FINAL_CHARS", "5")
    monkeypatch.setenv("RUN_RETENTION_DAYS", "3")
    s = Settings.from_env(env_file=Path("/nonexistent/.env"))
    assert (s.session_idle_ttl_h, s.short_final_chars, s.run_retention_days) == (12, 5, 3)
    assert s.tools_uds is None
    assert dataclasses.replace(s, proxy_uds="/run/x.sock").tools_uds == Path("/run/x.sock.tools")
