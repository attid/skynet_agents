"""ProbeHarness (M2): runs scripts/sandbox_probe.py inside the bubble and returns its report as
the reply. It proves the bubble, both proxies and the resources without an LLM; `just smoke-sandbox`
uses it.
pi replaces it behind the same interface in M3."""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

from .config import ROOT, Settings
from .harness import HarnessInput, HarnessOutput, format_task
from .proxy import TokenMinter
from .sandbox import SandboxError, SandboxSpec, argv_for_record, build_argv, run_in_sandbox

log = logging.getLogger("skynet_agents.probe")

PROBE = ROOT / "scripts" / "sandbox_probe.py"


def _last_json(out: bytes) -> dict | None:
    for line in reversed(out.decode("utf-8", "replace").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


class ProbeHarness:
    name = "probe"

    def __init__(
        self,
        settings: Settings,
        minter: TokenMinter,
        *,
        uds_llm: Path,
        uds_net: Path | None,
        api: str,
        loop: str = "127.0.0.1:9",
        internet: bool = False,
        absent: tuple[str, ...] = (".ssh", ".gnupg"),
    ) -> None:
        self.settings = settings
        self.minter = minter
        self.uds_llm = Path(uds_llm)
        self.uds_net = Path(uds_net) if uds_net else None
        self.api, self.loop, self.internet = api, loop, internet
        # host paths that must not be visible inside (a relative name is under the owner's home)
        self.absent = tuple(
            str(Path(p if Path(p).is_absolute() else Path.home() / p)) for p in absent
        )

    async def run(self, inp: HarnessInput) -> HarnessOutput:
        s = self.settings
        if not self.uds_llm.exists():
            raise SandboxError(
                f"proxy socket {self.uds_llm} does not exist (is the proxy running?)"
            )
        token = self.minter.mint(
            agent=inp.agent.agent_id, user=inp.user, exec_id=inp.exec_id, ttl=s.run_timeout + 120
        )
        command = [
            str(Path(sys.executable).resolve()),
            "/runner/sandbox_probe.py",
            "--api",
            self.api,
            "--loop",
            self.loop,
        ]
        for p in self.absent:
            command += ["--absent", p]
        if self.internet:
            command.append("--internet")
        spec = SandboxSpec(
            agent_dir=inp.agent.directory,
            run_dir=inp.run_dir,
            runtime_paths=s.sandbox_runtime_paths,
            token=token,
            uds_llm=self.uds_llm,
            uds_net=self.uds_net,
            quota_bytes=s.egress_quota_mb * 1024 * 1024,
            tmpfs_mb=s.tmpfs_mb,
            cpu_time_sec=int(s.run_timeout),
            max_file_mb=s.max_file_mb,
            max_procs=s.max_procs,
            extra_binds=((PROBE, "/runner/sandbox_probe.py"),),
        )
        argv, secret = build_argv(spec, command)
        (inp.run_dir / "bwrap.argv").write_text(
            json.dumps(argv_for_record(argv), indent=1), encoding="utf-8"
        )
        (inp.run_dir / "task.md").write_text(format_task(inp), encoding="utf-8")
        t0 = time.time()
        try:
            code, out, err = await run_in_sandbox(argv, secret, stdin=b"", timeout=s.run_timeout)
        except SandboxError:
            raise
        (inp.run_dir / "stdout.jsonl").write_bytes(out)
        (inp.run_dir / "stderr.log").write_bytes(err)
        report = _last_json(out)
        if code != 0 or not report or not report.get("ok"):
            tail = err.decode("utf-8", "replace")[-500:]
            raise SandboxError(f"probe failed (exit {code}): {report or tail}")
        return HarnessOutput(
            text=json.dumps(report, ensure_ascii=False, indent=1),
            meta={"duration_s": round(time.time() - t0, 1), "exit_code": code},
        )
