"""The egress policy: globally routable addresses only; a real UDS proxy denies loopback."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from skynet_agents.egress import Denied, EgressProxy, vet_addresses

from .conftest import run_async


@pytest.mark.parametrize(
    "ip",
    ["93.184.216.34", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946", "2001:4860:4860::8888"],
)
def test_public_addresses_pass(ip: str) -> None:
    assert str(vet_addresses("example.org", [ip])[0]) == ip


@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.1",
        "172.16.0.1",  # Docker
        "172.20.0.9",
        "192.168.1.1",
        "127.0.0.1",
        "169.254.169.254",  # cloud metadata
        "100.64.0.1",  # CGNAT / Tailscale
        "0.0.0.0",
        "224.0.0.1",  # multicast
        "fd00::1",  # ULA
        "fe80::1",
        "::",
    ],
)
def test_internal_addresses_are_denied(ip: str) -> None:
    with pytest.raises(Denied):
        vet_addresses("host", [ip])


def test_one_bad_address_spoils_the_set() -> None:
    with pytest.raises(Denied):
        vet_addresses("host", ["93.184.216.34", "10.0.0.1"])
    with pytest.raises(Denied):
        vet_addresses("host", [])


async def _ask(uds: Path, request: bytes) -> bytes:
    reader, writer = await asyncio.open_unix_connection(str(uds))
    writer.write(request)
    await writer.drain()
    data = await reader.read()
    writer.close()
    return data


@run_async
async def test_proxy_denies_loopback(tmp_path) -> None:  # type: ignore[no-untyped-def]
    egress = EgressProxy(tmp_path / "egress.sock")
    await egress.serve()
    try:
        r = await _ask(
            egress.uds, b"CONNECT 127.0.0.1:8082 HTTP/1.1\r\nHost: 127.0.0.1:8082\r\n\r\n"
        )
        assert r.startswith(b"HTTP/1.1 403") and b"not allowed" in r
        r = await _ask(egress.uds, b"GET http://127.0.0.1:9/ HTTP/1.1\r\nHost: 127.0.0.1:9\r\n\r\n")
        assert r.startswith(b"HTTP/1.1 403")
        r = await _ask(egress.uds, b"GET /relative HTTP/1.1\r\nHost: x\r\n\r\n")
        assert r.startswith(b"HTTP/1.1 400")  # not a proxy request
        for _ in range(10):
            if egress.counters.denied == 2:
                break
            await asyncio.sleep(0.05)
        assert egress.counters.denied == 2 and egress.counters.connections == 0
    finally:
        await egress.stop()
