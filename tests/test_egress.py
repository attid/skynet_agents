"""The egress policy: globally routable addresses only; a real UDS proxy denies loopback."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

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
    writer.write_eof()  # half-close: a tunnel would otherwise wait for the client's EOF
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


# -- EGRESS_INGRESS_HOST (ADR 0003, amendment): the ingress behind its private address ---------


def ingress(*ips: str) -> set:
    return {ipaddress.ip_address(ip) for ip in ips}


def test_ingress_addresses_are_allowed_and_nothing_else() -> None:
    vip = ingress("10.0.1.9")
    assert [str(a) for a in vet_addresses("eurmtl.me", ["10.0.1.9"], vip)] == ["10.0.1.9"]
    for ip in ("10.0.0.5", "172.16.0.9", "192.168.1.1", "fd00::1"):  # other private: still denied
        with pytest.raises(Denied):
            vet_addresses("skynet_bot", [ip], vip)
    for ip in ("127.0.0.1", "169.254.169.254", "100.64.0.1", "fe80::1"):  # never, even in the set
        with pytest.raises(Denied):
            vet_addresses("x", [ip], vip | ingress(ip))
    with pytest.raises(Denied):  # a name with one public and one other private address
        vet_addresses("x", ["93.184.216.34", "10.0.0.5"], vip)
    with pytest.raises(Denied):  # without the setting: exactly the old policy
        vet_addresses("eurmtl.me", ["10.0.1.9"], None)
    assert [str(a) for a in vet_addresses("x", ["10.0.1.9", "93.184.216.34"], vip)] == [
        "10.0.1.9",
        "93.184.216.34",
    ]


def _dns(mapping: dict[str, list[str]] | Callable[..., list[str]]):  # type: ignore[no-untyped-def]
    """A resolver stand-in: host -> addresses; a callable gets the lookup count too."""
    calls = {"n": 0}

    async def lookup(host: str, port: int | None) -> list[tuple[int, int, int, str, tuple]]:
        calls["n"] += 1
        ips = mapping(host, calls["n"]) if callable(mapping) else mapping.get(host, [])
        if not ips:
            raise socket.gaierror(-2, "Name does not resolve")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0)) for ip in ips]

    return lookup, calls


class FakeRemote:
    """What the vetted address 'answers': records what the proxy sends."""

    def __init__(self) -> None:
        self.reader = asyncio.StreamReader()
        self.reader.feed_eof()  # the remote has nothing to say back
        self.sent = b""
        self.connected: list[tuple[str, int]] = []
        self.fail = False

    def connect(self, ip: str, port: int, family: int):  # type: ignore[no-untyped-def]
        async def go() -> tuple[asyncio.StreamReader, Any]:
            self.connected.append((ip, port))
            if self.fail:
                raise ConnectionError(f"{ip}:{port} down")
            return self.reader, self

        return go()

    def write(self, data: bytes) -> None:
        self.sent += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None


@run_async
async def test_proxy_reaches_the_ingress_vip_and_nothing_else_private(
    tmp_path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    import skynet_agents.egress as eg

    lookup, _ = _dns(
        {"traefik_traefik": ["10.0.1.9"], "eurmtl.me": ["10.0.1.9"], "skynet_bot": ["10.0.0.5"]}
    )
    monkeypatch.setattr(eg, "lookup", lookup)
    egress = EgressProxy(tmp_path / "egress.sock", ingress_host="traefik_traefik")
    remote = FakeRemote()
    monkeypatch.setattr(egress, "_connect", remote.connect)
    await egress.serve()
    try:
        assert (
            egress.ingress is not None and str(next(iter(egress.ingress.addresses))) == "10.0.1.9"
        )
        r = await _ask(egress.uds, b"CONNECT eurmtl.me:443 HTTP/1.1\r\nHost: eurmtl.me:443\r\n\r\n")
        assert r.startswith(b"HTTP/1.1 200") and remote.connected == [("10.0.1.9", 443)]
        remote.sent = b""
        r = await _ask(
            egress.uds, b"GET http://eurmtl.me/x?y=1 HTTP/1.1\r\nHost: eurmtl.me\r\n\r\n"
        )
        assert remote.connected[-1] == ("10.0.1.9", 80)
        assert (
            remote.sent.startswith(b"GET /x?y=1 HTTP/1.1\r\n") and b"Host: eurmtl.me" in remote.sent
        )
        r = await _ask(egress.uds, b"CONNECT skynet_bot:8082 HTTP/1.1\r\n\r\n")
        assert r.startswith(b"HTTP/1.1 403")
        r = await _ask(egress.uds, b"CONNECT 127.0.0.1:8082 HTTP/1.1\r\n\r\n")
        assert r.startswith(b"HTTP/1.1 403")
        r = await _ask(egress.uds, b"CONNECT 100.64.0.1:443 HTTP/1.1\r\n\r\n")
        assert r.startswith(b"HTTP/1.1 403")
        assert remote.connected == [("10.0.1.9", 443), ("10.0.1.9", 80)]  # nothing else was dialled
        st = egress.counters.as_dict()
        assert st["ingress"]["host"] == "traefik_traefik" and st["ingress"]["addresses"] == [
            "10.0.1.9"
        ]
    finally:
        await egress.stop()


@run_async
async def test_failed_ingress_connection_refreshes_the_set_and_retries(
    tmp_path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    import skynet_agents.egress as eg

    # lookups: 1 = ingress at startup (.9), 2 = the site (.9, dead), 3 = ingress renewed (.10),
    # 4 = the site again (.10)
    def answers(host: str, n: int) -> list[str]:  # noqa: ARG001
        return ["10.0.1.10"] if n >= 3 else ["10.0.1.9"]

    lookup, calls = _dns(answers)
    monkeypatch.setattr(eg, "lookup", lookup)
    egress = EgressProxy(tmp_path / "egress.sock", ingress_host="traefik_traefik")
    remote = FakeRemote()
    monkeypatch.setattr(egress, "_connect", remote.connect)

    async def first_fails(ip: str, port: int, family: int) -> Any:  # type: ignore[no-untyped-def]
        if ip == "10.0.1.9":
            remote.connected.append((ip, port))
            raise ConnectionError("old VIP down")
        return await remote.connect(ip, port, family)

    monkeypatch.setattr(egress, "_connect", first_fails)
    await egress.serve()
    try:
        r = await _ask(egress.uds, b"CONNECT eurmtl.me:443 HTTP/1.1\r\n\r\n")
        assert r.startswith(b"HTTP/1.1 200")
        assert remote.connected == [
            ("10.0.1.9", 443),
            ("10.0.1.10", 443),
        ]  # retried at the fresh VIP
        assert (
            egress.ingress is not None and str(next(iter(egress.ingress.addresses))) == "10.0.1.10"
        )
        assert calls["n"] == 4
    finally:
        await egress.stop()


@run_async
async def test_unresolvable_ingress_is_an_empty_set_with_one_warning(
    tmp_path,
    monkeypatch,
    caplog,  # type: ignore[no-untyped-def]
) -> None:
    import logging

    import skynet_agents.egress as eg

    lookup, _ = _dns({"eurmtl.me": ["10.0.1.9"]})  # the ingress name itself does not resolve
    monkeypatch.setattr(eg, "lookup", lookup)
    caplog.set_level(logging.WARNING, logger="skynet_agents.egress")
    egress = EgressProxy(tmp_path / "egress.sock", ingress_host="traefik_traefik")
    await egress.serve()  # the proxy still comes up
    try:
        assert egress.ingress is not None and egress.ingress.state == "error"
        for _ in range(3):
            await egress.ingress.refresh(force=True)
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "traefik_traefik" in r.getMessage()
        ]
        assert len(warnings) == 1  # one per state change, not one per refresh
        r = await _ask(egress.uds, b"CONNECT eurmtl.me:443 HTTP/1.1\r\n\r\n")
        assert r.startswith(
            b"HTTP/1.1 403"
        )  # denied again: the sites are not reachable, nothing more
        assert egress.counters.as_dict()["ingress"]["addresses"] == []
    finally:
        await egress.stop()


def test_ingress_cache_refreshes_on_demand_and_by_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    import skynet_agents.egress as eg
    from skynet_agents.egress import IngressAddresses

    answers = iter(["10.0.1.9", "10.0.1.10", "10.0.1.10", "10.0.1.10"])
    lookup, calls = _dns(lambda host, n: [next(answers)])

    @run_async
    async def go() -> IngressAddresses:
        monkeypatch.setattr(eg, "lookup", lookup)
        ing = IngressAddresses("traefik_traefik", refresh_s=0.05)
        await ing.refresh(force=True)
        assert str(next(iter(ing.addresses))) == "10.0.1.9" and ing.state == "ok"
        await ing.refresh()  # fresh: no lookup
        assert calls["n"] == 1
        ing.resolved_at = 0.0  # aged
        await ing.refresh()
        assert str(next(iter(ing.addresses))) == "10.0.1.10" and calls["n"] == 2
        assert ing.as_dict()["addresses"] == ["10.0.1.10"]
        return ing

    go()


@run_async
async def test_without_the_setting_the_policy_is_unchanged(tmp_path) -> None:  # type: ignore[no-untyped-def]
    egress = EgressProxy(tmp_path / "egress.sock")
    await egress.serve()
    try:
        assert egress.ingress is None and egress.counters.as_dict()["ingress"] is None
        r = await _ask(egress.uds, b"CONNECT 10.0.1.9:443 HTTP/1.1\r\n\r\n")
        assert r.startswith(b"HTTP/1.1 403")
    finally:
        await egress.stop()
