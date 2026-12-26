"""Runs INSIDE the sandbox (M2 smoke, ADR 0005): proves the isolation and both proxies without
an LLM. Prints one JSON line; exit 0 only when every required check holds.

    --api 127.0.0.1:PORT    the навес's own port: must be unreachable from inside (netns)
    --loop 127.0.0.1:PORT   any host loopback port: through the egress proxy it must be denied (403)
    --internet              also fetch https://example.org via egress (needs real internet)
    --absent PATH          a host path that must not exist inside (repeatable; e.g. ~/.ssh):
                            the runtime's own directory tree is bound, so ~ itself does exist
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import socket
import sys
import urllib.error
import urllib.request

FORBIDDEN_ENV = ("LLM_API_KEY", "AGENTS_AUTH_TOKEN", "GITHUB_TOKEN", "SKYNET_API_URL")
LLM_PROXY = "http://127.0.0.1:18777"
EGRESS_PORT = 18778


def raw_http(host: str, port: int, request: bytes, timeout: float = 10.0) -> str:
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.sendall(request)
        s.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            data = s.recv(65536)
            if not data:
                break
            chunks.append(data)
    return b"".join(chunks).decode("latin-1")


def direct_connect(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def fetch(
    url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _writable(path: str) -> bool:
    try:
        with open(path, "w") as f:
            f.write("probe")
        os.remove(path)
        return True
    except OSError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", required=True, help="host:port of the навес (must be unreachable)")
    ap.add_argument(
        "--loop", required=True, help="host:port of a host loopback service (must be denied)"
    )
    ap.add_argument("--internet", action="store_true")
    ap.add_argument("--absent", action="append", default=[])
    a = ap.parse_args()
    checks: dict[str, object] = {}
    errors: list[str] = []

    # 1. environment: no keys, only the scoped token
    present = [k for k in os.environ if k in FORBIDDEN_ENV or k.endswith("_API_KEY")]
    checks["env_no_secrets"] = not present
    if present:
        errors.append(f"env has {present}")
    token = os.environ.get("SKYNET_AGENTS_PROXY_KEY", "")
    checks["env_token"] = token.startswith("v1.") and token.count(".") == 2

    # 2. filesystem: /agent and /session/work writable, /usr read-only, no host home
    if os.path.isdir("/agent"):
        os.makedirs("/agent/memory", exist_ok=True)
    checks["agent_rw"] = _writable("/agent/memory/.probe")
    checks["session_rw"] = _writable("/session/work/.probe")
    checks["usr_ro"] = not _writable("/usr/.probe")
    checks["host_paths_absent"] = bool(a.absent) and not any(os.path.exists(p) for p in a.absent)
    root = sorted(os.listdir("/"))
    checks["root"] = root
    checks["no_host_dirs"] = "root" not in root

    # 3. network: no direct route; egress denies loopback; the LLM proxy answers through its bridge
    api_host, api_port = a.api.rsplit(":", 1)
    loop_host, loop_port = a.loop.rsplit(":", 1)
    checks["api_unreachable"] = not direct_connect(api_host, int(api_port))
    try:
        reply = raw_http(
            "127.0.0.1",
            EGRESS_PORT,
            f"GET http://{loop_host}:{loop_port}/ HTTP/1.1\r\nHost: {loop_host}:{loop_port}\r\n"
            "Connection: close\r\n\r\n".encode(),
        )
        checks["egress_denies_loopback"] = reply.startswith("HTTP/1.1 403")
    except OSError as e:
        checks["egress_denies_loopback"] = False
        errors.append(f"egress bridge: {e}")
    checks["no_direct_internet"] = not direct_connect("1.1.1.1", 443)
    try:
        status, body = fetch(f"{LLM_PROXY}/v1/models", headers={"Authorization": f"Bearer {token}"})
        models = [m["id"] for m in json.loads(body).get("data", [])] if status == 200 else []
        checks["llm_models"] = status == 200 and bool(models)
        if status != 200:
            errors.append(f"/v1/models -> {status} {body[:120]}")
        model = models[0] if models else "mock-a"
        payload = json.dumps(
            {"model": model, "messages": [{"role": "user", "content": "ping"}], "stream": False}
        ).encode()
        status, body = fetch(
            f"{LLM_PROXY}/v1/chat/completions",
            data=payload,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        text = ""
        if status == 200:
            text = str(
                (((json.loads(body).get("choices") or [{}])[0].get("message")) or {}).get("content")
            )
        checks["llm_completion"] = status == 200 and bool(text)
        if status != 200:
            errors.append(f"chat -> {status} {body[:120]}")
    except (OSError, ValueError) as e:
        checks["llm_models"] = checks["llm_completion"] = False
        errors.append(f"llm proxy: {e}")
    if a.internet:
        try:
            status, _ = fetch("https://example.org")
            checks["internet"] = status == 200
        except OSError as e:  # noqa: PERF203
            checks["internet"] = False
            errors.append(f"internet: {e}")

    # 4. resources
    v = os.statvfs("/tmp")
    checks["tmp_mb"] = round(v.f_bsize * v.f_blocks / (1024 * 1024))
    checks["cpu_time_limit_s"] = resource.getrlimit(resource.RLIMIT_CPU)[0]
    checks["file_size_limit_mb"] = resource.getrlimit(resource.RLIMIT_FSIZE)[0] // (1024 * 1024)
    checks["procs_visible"] = len([p for p in os.listdir("/proc") if p.isdigit()])

    informational = {
        "root",
        "internet",
        "tmp_mb",
        "cpu_time_limit_s",
        "file_size_limit_mb",
        "procs_visible",
    }
    required = [k for k in checks if k not in informational]
    ok = all(checks[k] is True for k in required)
    print(json.dumps({"ok": ok, "checks": checks, "errors": errors}, ensure_ascii=False))  # noqa: T201
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
