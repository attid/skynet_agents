"""The bubble's command line and its fail-closed rule (no bwrap here: these never run a sandbox)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from skynet_agents import sandbox
from skynet_agents.config import Settings
from skynet_agents.sandbox import (
    SANDBOX_AGENT,
    SANDBOX_SESSION,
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
