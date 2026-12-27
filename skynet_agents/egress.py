"""Host-side egress proxy for the sandbox (ADR 0003): full internet, nothing internal.

Speaks the minimal HTTP forward-proxy protocol over a Unix socket (bridged by the in-sandbox
forwarder): `CONNECT host:port` for HTTPS/TLS, absolute-form request lines for plain HTTP.

Policy (AI_FIRST.md §1): every resolved address of the target must be globally routable
(`ipaddress.ip_address(...).is_global`), which excludes RFC1918, loopback, link-local (cloud
metadata included), CGNAT 100.64.0.0/10 (Tailscale), Docker 172.16.0.0/12, benchmarking,
multicast, reserved, and the IPv6 ULA/link-local ranges. The connection is made to the vetted IP,
never to the hostname, so DNS rebinding cannot slip past. Bytes are counted for /stats.

One exception (ADR 0003, amendment of 2026-12-27): `EGRESS_INGRESS_HOST` names the ingress the
навес itself sits behind (Traefik as a Docker service: its VIP is answered for every site alias).
The addresses that name resolves to are "ingress addresses": a target may resolve to them even
though they are private — the agent can open the owner's sites directly instead of reading them
through a third party. Loopback, link-local and CGNAT stay denied even if they land in the set.
The set is cached, refreshed periodically and after a failed connection, and the connection still
goes to the vetted IP, never to the name. Empty setting: the policy exactly as before.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("skynet_agents.egress")

IDLE_TIMEOUT = 300.0
HEADER_LIMIT = 32 * 1024
INGRESS_REFRESH_S = 60.0
CGNAT = ipaddress.ip_network("100.64.0.0/10")
IP = ipaddress.IPv4Address | ipaddress.IPv6Address
DENY_BODY = "skynet_agents egress: {host} is not allowed (private, loopback or internal address)\n"


class Denied(ValueError):
    def __init__(self, host: str, detail: str) -> None:
        super().__init__(detail)
        self.host = host


def _allowed(ip: IP) -> bool:
    """Globally routable unicast only (is_global alone lets multicast through)."""
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _never(ip: IP) -> bool:
    """Loopback, link-local (metadata included) and CGNAT: denied even as ingress addresses."""
    return ip.is_loopback or ip.is_link_local or (ip.version == 4 and ip in CGNAT)


def _permitted(ip: IP, ingress: Collection[IP] | None) -> bool:
    if _never(ip):
        return False
    return _allowed(ip) or (ingress is not None and ip in ingress)


def vet_addresses(host: str, ips: list[str], ingress: Collection[IP] | None = None) -> list[IP]:
    """Return the vetted addresses, or raise Denied if any of them is not allowed: globally
    routable, or one of the ingress addresses. Every address must pass — a name that resolves
    to one public and one internal address is still denied."""
    parsed = [ipaddress.ip_address(ip) for ip in ips]
    bad = [ip for ip in parsed if not _permitted(ip, ingress)]
    if bad:
        raise Denied(host, f"{host} resolves to non-global {bad[0]}")
    if not parsed:
        raise Denied(host, f"{host} has no addresses")
    return parsed


async def lookup(host: str, port: int | None) -> list[tuple[int, str, int]]:
    """The resolver (all A/AAAA of the name); raises OSError/TimeoutError when it fails."""
    loop = asyncio.get_running_loop()
    return await asyncio.wait_for(  # type: ignore[return-value]
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), 15
    )


async def resolve(
    host: str, port: int, ingress: Collection[IP] | None = None
) -> list[tuple[int, str, int]]:
    """All (family, ip, port) for the host; raises Denied when vetting fails."""
    try:
        infos = await lookup(host, port)
    except (OSError, TimeoutError) as e:
        raise Denied(host, f"{host}: DNS lookup failed ({e})") from e
    found: list[tuple[int, str, int]] = []
    for fam, _, _, _, sockaddr in infos:
        found.append((fam, sockaddr[0], sockaddr[1]))
    vet_addresses(host, [ip for _, ip, _ in found], ingress)
    return found


class IngressAddresses:
    """What `EGRESS_INGRESS_HOST` resolves to, kept warm: refreshed every `refresh_s`, on demand
    after a failed connection, and reported in /stats. An unresolvable name is an empty set (the
    sites are simply denied again) with one warning per state change, not one per refresh."""

    def __init__(self, host: str, *, refresh_s: float = INGRESS_REFRESH_S) -> None:
        self.host = host
        self.refresh_s = refresh_s
        self.addresses: frozenset[IP] = frozenset()
        self.state = "pending"  # pending | ok | empty | error
        self.resolved_at = 0.0
        self.ready = asyncio.Event()
        self._lock = asyncio.Lock()

    def __contains__(self, ip: IP) -> bool:
        return ip in self.addresses

    def covers(self, found: list[tuple[int, str, int]]) -> bool:
        return any(ipaddress.ip_address(ip) in self.addresses for _, ip, _ in found)

    async def refresh(self, *, force: bool = False) -> None:
        async with self._lock:
            if not force and self.ready.is_set():
                if time.monotonic() - self.resolved_at < self.refresh_s:
                    return
            try:
                infos = await lookup(self.host, None)
                addresses = frozenset(ipaddress.ip_address(sockaddr[0]) for *_, sockaddr in infos)
                error: Exception | None = None
            except (OSError, TimeoutError, ValueError) as e:
                addresses, error = frozenset(), e
            state = "ok" if addresses else ("error" if error else "empty")
            if state != self.state:
                if state == "ok":
                    log.info("egress: ingress %s = %s", self.host, ", ".join(map(str, addresses)))
                else:
                    log.warning(
                        "egress: ingress %s has no addresses (%s): the sites behind it are denied "
                        "until it resolves again",
                        self.host,
                        error or "no records",
                    )
            self.addresses, self.state = addresses, state
            self.resolved_at = time.monotonic()
            self.ready.set()

    def as_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "addresses": sorted(map(str, self.addresses)),
            "state": self.state,
            "age_s": int(time.monotonic() - self.resolved_at) if self.resolved_at else None,
        }


@dataclass
class EgressCounters:
    connections: int = 0
    denied: int = 0
    failed: int = 0
    bytes_in: int = 0  # sandbox -> internet
    bytes_out: int = 0  # internet -> sandbox
    recent: list[dict[str, Any]] = field(default_factory=list)
    ingress: dict[str, Any] | None = None  # the EGRESS_INGRESS_HOST addresses, for /stats

    def as_dict(self) -> dict[str, Any]:
        return {
            "connections": self.connections,
            "denied": self.denied,
            "failed": self.failed,
            "bytes_in": self.bytes_in,
            "bytes_out": self.bytes_out,
            "recent": self.recent[-30:],
            "ingress": self.ingress,
        }

    def note(self, **entry: Any) -> None:
        self.recent.append({"ts": time.strftime("%H:%M:%S"), **entry})
        del self.recent[:-30]


class EgressProxy:
    def __init__(self, uds: Path, *, ingress_host: str | None = None) -> None:
        self.uds = Path(uds)
        self.counters = EgressCounters()
        self._server: asyncio.AbstractServer | None = None
        self.ingress = IngressAddresses(ingress_host) if ingress_host else None
        self._ingress_task: asyncio.Task[None] | None = None

    async def serve(self) -> None:
        self.uds.parent.mkdir(parents=True, exist_ok=True)
        if self.uds.exists():
            self.uds.unlink()
        if self.ingress is not None:  # the first resolution before the first connection
            await self.ingress.refresh(force=True)
            self.counters.ingress = self.ingress.as_dict()
            self._ingress_task = asyncio.create_task(self._keep_ingress(), name="egress-ingress")
        self._server = await asyncio.start_unix_server(self._handle, path=str(self.uds))
        self.uds.chmod(0o660)
        where = f" + ingress {self.ingress.host}" if self.ingress else ""
        log.info("egress proxy on %s (internet only, internal ranges denied%s)", self.uds, where)

    async def _keep_ingress(self) -> None:
        """The set behind the ingress name follows it (a redeployed Traefik gets a new VIP)."""
        assert self.ingress is not None
        while True:
            await asyncio.sleep(self.ingress.refresh_s)
            try:
                await self.ingress.refresh(force=True)
                self.counters.ingress = self.ingress.as_dict()
            except Exception:  # noqa: BLE001 — the set just ages; never let the loop die
                log.exception("egress: ingress refresh failed")

    async def _renew_ingress(self) -> None:
        assert self.ingress is not None
        await self.ingress.refresh(force=True)
        self.counters.ingress = self.ingress.as_dict()

    async def stop(self) -> None:
        if self._ingress_task is not None:
            self._ingress_task.cancel()
            self._ingress_task = None
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2)
            except TimeoutError:  # a sandboxed client may still hold a connection open
                pass

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        c = self.counters
        try:
            head = await asyncio.wait_for(reader.readline(), 60)
            if not head:
                return
            headers = await asyncio.wait_for(_read_headers(reader), 30)
            parts = head.decode("latin-1").split()
            if len(parts) < 3:
                return await _reply(writer, 400, "bad request line")
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                await self._connect_tunnel(reader, writer, target)
            elif "://" in target:
                await self._absolute(reader, writer, method, target, headers)
            else:
                await _reply(writer, 400, "not a proxy request")
        except ValueError as e:
            c.denied += 1
            host = e.host if isinstance(e, Denied) else "?"
            c.note(status="denied", host=host, detail=str(e)[:120])
            log.warning("egress denied: %s", e)
            try:
                await _reply(writer, 403, DENY_BODY.format(host=host))
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            c.failed += 1
            log.warning("egress failed: %r", e)
        finally:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 2)
            except Exception:  # noqa: BLE001
                pass

    async def _dial(
        self, found: list[tuple[int, str, int]]
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        last: Exception | None = None
        for fam, ip, p in found[:3]:
            try:
                return await self._connect(ip, p, fam)
            except (OSError, TimeoutError) as e:
                last = e
        raise (
            ConnectionError(f"{found[0][1]}:{found[0][2]} unreachable ({last})")
            if found
            else ConnectionError("no addresses")
        )

    async def _connect(self, ip: str, port: int, family: int) -> tuple[Any, Any]:
        """One outbound connection: to the vetted IP, never to the name."""
        return await asyncio.wait_for(
            asyncio.open_connection(ip, port, family=family, server_hostname=None), 20
        )

    async def _open(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to a vetted address of `host` (never to the hostname itself)."""
        ingress = self.ingress.addresses if self.ingress else None
        found = await resolve(host, port, ingress)
        try:
            return await self._dial(found)
        except ConnectionError:
            if self.ingress is None or not self.ingress.covers(found):
                raise
            # the target was an ingress address and it did not answer: the ingress may have moved
            await self._renew_ingress()
            tried = {(ip, p) for _, ip, p in found}
            fresh = [
                f
                for f in await resolve(host, port, self.ingress.addresses)
                if (f[1], f[2]) not in tried
            ]
            log.warning(
                "egress: %s:%s did not answer at the ingress address, retrying at %s",
                host,
                port,
                [ip for _, ip, _ in fresh],
            )
            return await self._dial(fresh)

    async def _connect_tunnel(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, target: str
    ) -> None:
        host, port = _split_hostport(target, default_port=443)
        try:
            remote_r, remote_w = await self._open(host, port)
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001
            self.counters.failed += 1
            self.counters.note(status="failed", host=host, port=port, detail=str(e)[:80])
            await _reply(writer, 502, f"skynet_agents egress: {e}\n")
            return
        self.counters.connections += 1
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        self.counters.note(status="ok", host=host, port=port)
        await _splice(reader, writer, remote_r, remote_w, self.counters)

    async def _absolute(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        target: str,
        headers: bytes,
    ) -> None:
        # http://host[:port]/path?query  ->  origin-form to the vetted host
        rest = target.split("://", 1)[1]
        hostport, slash, pathq = rest.partition("/")
        host, port = _split_hostport(hostport, default_port=80)
        pathq = "/" + pathq if slash else "/"
        try:
            remote_r, remote_w = await self._open(host, port)
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001
            self.counters.failed += 1
            self.counters.note(status="failed", host=host, port=port, detail=str(e)[:80])
            await _reply(writer, 502, f"skynet_agents egress: {e}\n")
            return
        self.counters.connections += 1
        kept = [
            line
            for line in headers.split(b"\r\n")
            if line and not line.lower().startswith((b"proxy-connection", b"proxy-authorization"))
        ]
        remote_w.write(
            f"{method} {pathq} HTTP/1.1\r\n".encode("latin-1") + b"\r\n".join(kept) + b"\r\n\r\n"
        )
        await remote_w.drain()
        self.counters.note(status="ok", host=host, port=port, method=method)
        await _splice(reader, writer, remote_r, remote_w, self.counters)


def _split_hostport(target: str, *, default_port: int) -> tuple[str, int]:
    target = target.strip()
    if target.startswith("["):  # [v6]:port
        host, _, rest = target[1:].partition("]")
        port = int(rest.lstrip(":") or default_port)
    elif ":" in target:
        host, _, p = target.rpartition(":")
        port = int(p or default_port)
    else:
        host, port = target, default_port
    if not host:
        raise Denied(target, "empty host")
    return host, port


async def _read_headers(reader: asyncio.StreamReader) -> bytes:
    buf = b""
    while True:
        line = await reader.readline()
        if not line or line in (b"\r\n", b"\n") or len(buf) > HEADER_LIMIT:
            return buf
        buf += line


async def _reply(writer: asyncio.StreamWriter, status: int, body: str) -> None:
    data = body.encode("utf-8")
    writer.write(
        f"HTTP/1.1 {status} X\r\nContent-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
        + data
    )
    await writer.drain()


async def _pump(
    src: asyncio.StreamReader, dst: asyncio.StreamWriter, c: EgressCounters, up: bool
) -> None:
    try:
        while True:
            chunk = await asyncio.wait_for(src.read(65536), IDLE_TIMEOUT)
            if not chunk:
                break
            if up:
                c.bytes_in += len(chunk)
            else:
                c.bytes_out += len(chunk)
            dst.write(chunk)
            await dst.drain()
    except asyncio.IncompleteReadError, ConnectionError, TimeoutError:
        pass  # the normal end of a connection: EOF, a reset, or the idle timeout
    except Exception as e:  # noqa: BLE001 — a bug here would otherwise be invisible
        log.warning("egress pump (up=%s): unexpected error: %r", up, e)
    finally:
        try:
            dst.close()
        except Exception:  # noqa: BLE001
            pass


async def _splice(
    cr: asyncio.StreamReader,
    cw: asyncio.StreamWriter,
    rr: asyncio.StreamReader,
    rw: asyncio.StreamWriter,
    c: EgressCounters,
) -> None:
    await asyncio.gather(
        asyncio.create_task(_pump(cr, rw, c, up=True)),
        asyncio.create_task(_pump(rr, cw, c, up=False)),
        return_exceptions=True,
    )
