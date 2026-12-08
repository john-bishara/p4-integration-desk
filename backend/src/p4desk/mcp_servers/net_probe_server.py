"""MCP server "net-probe": DNS + TLS + HEAD probe of one http(s) URL, SSRF-guarded (DESIGN §11).

Order: validate the URL, resolve, check every resolved IP against the blocklist, then connect to the
checked IP only (SNI and Host = hostname, no second DNS lookup). Redirects are reported, never followed.
DNS runs on a bounded pool of DNS_THREADS threads; when all are busy the probe answers `dns_busy` at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import ssl
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

from mcp.server import MCPServer

from p4desk.core.security import SSRFBlocked, default_resolver, is_blocked_ip, resolve_public
from p4desk.mcp_servers import is_leaky

PROBE_TIMEOUT_S = 5.0
TOTAL_DEADLINE_S = 15.0  # DNS + all connects; under the stdio client read timeout (20 s)
MAX_READ_BYTES = 64 * 1024
DEFAULT_PORTS = {"https": 443, "http": 80}
_X509_V_ERR_CERT_HAS_EXPIRED = 10
_RESULT_KEYS = ("tls_ok", "cert_not_after", "cert_expired", "tls_error", "status", "location", "error")

DNS_THREADS = 8
Resolver = Callable[[str, int], list[str]]

# Ports a probe may connect to (security review I-2): without a limit a signed sender could use the worker as a
# HEAD/TLS relay to any host:port. The parent passes NET_PROBE_ALLOWED_PORTS (Settings.net_probe_allowed_ports)
# to this child explicitly; "*" allows every port.
ALLOWED_PORTS_ENV = "NET_PROBE_ALLOWED_PORTS"
DEFAULT_ALLOWED_PORTS = frozenset({80, 443, 8080, 8443})


def allowed_ports(raw: str | None = None) -> frozenset[int] | None:
    """The configured port allowlist; None = any port ("*"). Unset or unparseable = the default four."""
    value = os.environ.get(ALLOWED_PORTS_ENV) if raw is None else raw
    if value is None or not value.strip():
        return DEFAULT_ALLOWED_PORTS
    if value.strip() == "*":
        return None
    try:
        ports = frozenset(int(p) for p in value.split(",") if p.strip())
    except ValueError:
        return DEFAULT_ALLOWED_PORTS
    return ports if ports and all(0 < p < 65536 for p in ports) else DEFAULT_ALLOWED_PORTS


class DnsPool:
    """A bounded thread pool for the blocking resolver that refuses instead of queueing.

    `wait_for` abandons a resolver thread at PROBE_TIMEOUT_S, but the thread stays blocked in getaddrinfo until
    libc gives up (often 10-30 s). One probe child serves every delivery on a worker (DECISIONS #61), so a burst of
    blackholed hosts could otherwise starve the shared default executor and make every later probe time out.
    A slot is held until its thread really returns, abandoned or not; with every slot taken, `submit` returns None
    at once and the probe answers `dns_busy`."""

    def __init__(self, size: int = DNS_THREADS) -> None:
        self._executor = ThreadPoolExecutor(max_workers=size, thread_name_prefix="probe-dns")
        self._size = size
        self._busy = 0
        self._lock = threading.Lock()

    @property
    def busy(self) -> int:
        return self._busy

    def submit(self, fn: Callable[..., list[str]], *args: object) -> Future[list[str]] | None:
        with self._lock:
            if self._busy >= self._size:
                return None
            self._busy += 1
        try:
            fut = self._executor.submit(fn, *args)
        except BaseException:
            self._release(None)
            raise
        fut.add_done_callback(self._release)
        return fut

    def _release(self, _fut: object) -> None:
        with self._lock:
            self._busy -= 1


DNS_POOL = DnsPool()


class Connector(Protocol):
    def __call__(
        self, ip: str, port: int, server_hostname: str, timeout: float, *, use_tls: bool, path: str
    ) -> Awaitable[dict[str, Any]]: ...


# ---- pure helpers (unit-tested; the real connector is built from them) ----


def parse_head_response(raw: bytes) -> tuple[int | None, str | None]:
    """Status code and Location header from a raw HTTP/1.x response head."""
    head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1", errors="replace")
    lines = head.split("\r\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/") or not (parts[1].isascii() and parts[1].isdigit()):
        return None, None
    location = None
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep and name.strip().lower() == "location":
            location = value.strip()[:2048]
            break
    return int(parts[1]), location


async def read_head(reader: asyncio.StreamReader, timeout: float) -> bytes:
    """Read until the end of the response head, EOF or MAX_READ_BYTES, whichever comes first."""
    buf = b""
    while len(buf) < MAX_READ_BYTES and b"\r\n\r\n" not in buf:
        chunk = await asyncio.wait_for(reader.read(min(4096, MAX_READ_BYTES - len(buf))), timeout)
        if not chunk:
            break
        buf += chunk
    return buf[:MAX_READ_BYTES]


def cert_not_after_from_der(der: bytes | None) -> str | None:
    if not der:
        return None
    from cryptography import x509

    try:
        return x509.load_der_x509_certificate(der).not_valid_after_utc.isoformat()
    except ValueError:
        return None


def is_cert_expired(not_after: str | None, now: datetime | None = None) -> bool | None:
    if not_after is None:
        return None
    return datetime.fromisoformat(not_after) < (now or datetime.now(UTC))


def _host_header(host: str, port: int, scheme: str) -> str:
    h = f"[{host}]" if ":" in host else host
    return h if DEFAULT_PORTS[scheme] == port else f"{h}:{port}"


# ---- real connector: asyncio sockets to the checked IP, never httpx (it would re-resolve DNS) ----


async def _peer_der(writer: asyncio.StreamWriter) -> bytes | None:
    obj = writer.get_extra_info("ssl_object")
    return obj.getpeercert(binary_form=True) if obj is not None else None


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), 1.0)


async def socket_connector(
    ip: str, port: int, server_hostname: str, timeout: float, *, use_tls: bool, path: str
) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    ctx = ssl.create_default_context() if use_tls else None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port, ssl=ctx, server_hostname=server_hostname if use_tls else None), timeout
        )
    except ssl.SSLCertVerificationError as exc:
        facts.update(tls_ok=False, tls_error=(exc.verify_message or str(exc))[:200])
        if exc.verify_code == _X509_V_ERR_CERT_HAS_EXPIRED:
            facts["cert_expired"] = True
        # Second handshake, verification off, only to read notAfter. No request is sent over it.
        loose = ssl.create_default_context()
        loose.check_hostname = False
        loose.verify_mode = ssl.CERT_NONE
        with contextlib.suppress(OSError, TimeoutError, ssl.SSLError):
            _, w2 = await asyncio.wait_for(
                asyncio.open_connection(ip, port, ssl=loose, server_hostname=server_hostname), timeout
            )
            try:
                facts["cert_not_after"] = cert_not_after_from_der(await _peer_der(w2))
            finally:
                await _close(w2)
        if facts.get("cert_not_after") is not None:  # e.g. self-signed AND expired: OpenSSL reports only one
            facts["cert_expired"] = bool(is_cert_expired(facts["cert_not_after"]))
        facts["error"] = "tls_handshake_failed"
        return facts
    except ssl.SSLError as exc:
        return {"tls_ok": False, "tls_error": str(exc)[:200], "error": "tls_handshake_failed"}
    except (OSError, TimeoutError) as exc:
        return {"error": f"connect_failed: {type(exc).__name__}"}
    try:
        if use_tls:
            facts.update(tls_ok=True, cert_not_after=cert_not_after_from_der(await _peer_der(writer)))
        host_header = _host_header(server_hostname, port, "https" if use_tls else "http")
        writer.write(
            f"HEAD {path} HTTP/1.1\r\nHost: {host_header}\r\nUser-Agent: p4desk-net-probe\r\n"
            f"Accept: */*\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        await asyncio.wait_for(writer.drain(), timeout)
        status, location = parse_head_response(await read_head(reader, timeout))
        facts.update(status=status, location=location)
        if status is None:
            facts["error"] = "bad_http_response"
    except (OSError, TimeoutError, ssl.SSLError) as exc:
        facts["error"] = f"http_failed: {type(exc).__name__}"
    finally:
        await _close(writer)
    return facts


# ---- core ----


def _scrub(out: dict[str, Any]) -> dict[str, Any]:
    """Drop any string that could leak a fault/demo/token name; the agent sees only neutral facts."""
    for key, value in out.items():
        if isinstance(value, str) and key != "blocked" and is_leaky(value):
            out[key] = "[redacted]"
    return out


def _normalise_ip(ip: str) -> str:
    """Canonical, unscoped IP string; anything else is refused so the connector can never resolve a name."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError as exc:
        raise SSRFBlocked("unparseable address") from exc
    if isinstance(addr, ipaddress.IPv6Address) and addr.scope_id is not None:
        raise SSRFBlocked("scoped address")
    return str(addr)


def _err(url: str, error: str) -> dict[str, Any]:
    return _scrub({"url": url, "blocked": False, "error": error})


async def probe(url: str, resolver: Resolver = default_resolver, connector: Connector | None = None) -> dict[str, Any]:
    conn: Connector = connector or socket_connector
    deadline = asyncio.get_running_loop().time() + TOTAL_DEADLINE_S  # covers DNS and every connect attempt
    if (
        not isinstance(url, str)
        or len(url) > 2048
        or not url.isascii()
        or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url)
    ):
        return _err(str(url)[:200], "invalid_url")
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in DEFAULT_PORTS:
            return _err(url, f"unsupported_scheme: {scheme or 'none'}")
        host = (parts.hostname or "").rstrip(".")
        port = parts.port if parts.port is not None else DEFAULT_PORTS[scheme]
    except ValueError:
        return _err(url, "invalid_url")
    if port == 0 or "%" in host:  # no DNS name contains '%'; scoped literals are refused, never re-resolved
        return _err(url, "invalid_url")
    if not host:
        return _err(url, "missing_host")
    ports = allowed_ports()
    if ports is not None and port not in ports:  # checked before any DNS lookup or connect
        return _scrub({"url": url, "blocked": True, "reason": f"port {port} is not an allowed probe port"})
    try:
        literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    try:
        if literal is not None:
            raw_ips = [str(literal)]
            if is_blocked_ip(raw_ips[0]):
                raise SSRFBlocked("literal")
        else:
            job = DNS_POOL.submit(resolve_public, host, port, resolver)
            if job is None:  # every resolver thread is stuck: say so, never pretend this host's DNS timed out
                return _err(url, "dns_busy")
            raw_ips = await asyncio.wait_for(asyncio.wrap_future(job), PROBE_TIMEOUT_S)
        ips = [_normalise_ip(ip) for ip in raw_ips]
    except TimeoutError:
        return _err(url, "dns_timeout")
    except SSRFBlocked:
        return _scrub({"url": url, "blocked": True, "reason": "resolves to a non-public or unresolvable address"})
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    out: dict[str, Any] = {"url": url, "resolved_ips": ips, "blocked": False, "connected_ip": None}
    out.update(dict.fromkeys(_RESULT_KEYS))
    facts: dict[str, Any] = {}
    for ip in ips:  # every ip was checked; try them in order until one connects, within one overall deadline
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            facts = {"error": "timeout"}
            break
        try:
            facts = await asyncio.wait_for(
                conn(ip, port, host, PROBE_TIMEOUT_S, use_tls=scheme == "https", path=path), remaining
            )
        except TimeoutError:
            facts = {"error": "timeout"}
        except Exception as exc:  # a probe tool returns facts, never raises
            facts = {"error": f"probe_failed: {type(exc).__name__}"}
        error = str(facts.get("error") or "")
        if error.startswith("connect_failed"):
            continue
        if not error.startswith(("timeout", "probe_failed")):
            out["connected_ip"] = ip
        break
    out.update({k: facts.get(k) for k in _RESULT_KEYS})
    if scheme == "https" and out["cert_expired"] is None:
        out["cert_expired"] = is_cert_expired(out["cert_not_after"])
    return _scrub(out)


def build_server(resolver: Resolver = default_resolver, connector: Connector | None = None) -> MCPServer:
    server = MCPServer("net-probe")

    @server.tool()
    async def probe_endpoint(url: str) -> dict[str, Any]:
        """Read-only DNS + TLS + HEAD probe of an http(s) URL. Private/metadata addresses are refused."""
        return await probe(url, resolver=resolver, connector=connector)

    return server


if __name__ == "__main__":
    build_server().run()
