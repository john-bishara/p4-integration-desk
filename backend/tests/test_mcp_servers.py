"""Task 8: read-only MCP diagnostic servers (net-probe, provider-inspector) and the client. No real network."""

from __future__ import annotations

import asyncio
import ipaddress
import ssl
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
from mcp import Client
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.agent.mcp_client import DiagnosticsClient, InProcessDiagnostics, unwrap_result
from p4desk.db.models import Provider, Workspace
from p4desk.db.repositories import insert_delivery
from p4desk.mcp_servers import net_probe_server as nps
from p4desk.mcp_servers import provider_inspector_server as pis

PUBLIC_IP = "93.184.216.34"


def _resolver(mapping: dict[str, list[str]]) -> Any:
    def resolve(host: str, port: int) -> list[str]:
        return mapping[host]

    return resolve


def _assert_parsed_ip(ip: str) -> None:
    """The connector must only ever see a normalised, unscoped IP address string (no hostname, no %zone)."""
    assert "%" not in ip and str(ipaddress.ip_address(ip)) == ip


class FakeConnector:
    def __init__(self, facts: dict[str, Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.facts = facts or {"tls_ok": True, "cert_not_after": "2030-01-01T00:00:00+00:00", "status": 200}

    async def __call__(
        self, ip: str, port: int, server_hostname: str, timeout: float, *, use_tls: bool, path: str
    ) -> dict[str, Any]:
        self.calls.append(  # record first, so a swallowed assertion below still shows up in `calls`
            {"ip": ip, "port": port, "server_hostname": server_hostname, "use_tls": use_tls, "path": path}
        )
        _assert_parsed_ip(ip)
        return dict(self.facts)


# ---- probe ----


async def test_metadata_ip_is_blocked_without_connect() -> None:
    conn = FakeConnector()
    out = await nps.probe(
        "https://evil.example/", resolver=_resolver({"evil.example": ["169.254.169.254"]}), connector=conn
    )
    assert out["blocked"] is True and "reason" in out
    assert conn.calls == []


async def test_mixed_public_and_private_resolution_is_blocked() -> None:
    conn = FakeConnector()
    res = _resolver({"rebind.example": [PUBLIC_IP, "10.0.0.5"]})
    out = await nps.probe("https://rebind.example/x", resolver=res, connector=conn)
    assert out["blocked"] is True
    assert conn.calls == []


async def test_ip_literal_loopback_is_blocked() -> None:
    conn = FakeConnector()

    def boom(host: str, port: int) -> list[str]:
        raise AssertionError("resolver must not be needed for a literal")

    out = await nps.probe("http://127.0.0.1/", resolver=boom, connector=conn)
    assert out["blocked"] is True and conn.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "ftp://files.example/a",
        "file:///etc/passwd",
        "gopher://x/",
        "https://",
        "http://a:99999/",
        "http://a.example:0/",
        "https://a.example:0/",
        "https://a.example/ü",
    ],
)
async def test_bad_url_is_error_without_resolve_or_connect(url: str) -> None:
    conn = FakeConnector()

    def boom(host: str, port: int) -> list[str]:
        raise AssertionError("must not resolve")

    out = await nps.probe(url, resolver=boom, connector=conn)
    assert out["error"] and out.get("blocked") is not True
    assert conn.calls == []


async def test_connector_receives_checked_ip_and_sni_hostname() -> None:
    conn = FakeConnector()
    out = await nps.probe(
        "https://api.example/v1/ping?q=1", resolver=_resolver({"api.example": [PUBLIC_IP]}), connector=conn
    )
    assert out["blocked"] is False and out["resolved_ips"] == [PUBLIC_IP]
    assert conn.calls == [
        {"ip": PUBLIC_IP, "port": 443, "server_hostname": "api.example", "use_tls": True, "path": "/v1/ping?q=1"}
    ]
    assert out["tls_ok"] is True and out["status"] == 200 and out["cert_expired"] is False


async def test_http_default_port_80_and_no_tls() -> None:
    conn = FakeConnector({"status": 204})
    out = await nps.probe("http://api.example", resolver=_resolver({"api.example": [PUBLIC_IP]}), connector=conn)
    assert conn.calls[0]["port"] == 80 and conn.calls[0]["use_tls"] is False and conn.calls[0]["path"] == "/"
    assert out["status"] == 204 and out["tls_ok"] is None


async def test_expired_cert_reported() -> None:
    conn = FakeConnector(
        {"tls_ok": False, "cert_not_after": "2020-01-01T00:00:00+00:00", "tls_error": "certificate has expired"}
    )
    out = await nps.probe("https://old.example/", resolver=_resolver({"old.example": [PUBLIC_IP]}), connector=conn)
    assert out["cert_expired"] is True and out["tls_ok"] is False


async def test_redirect_is_reported_not_followed() -> None:
    conn = FakeConnector({"tls_ok": True, "status": 302, "location": "http://169.254.169.254/latest"})
    out = await nps.probe("https://r.example/", resolver=_resolver({"r.example": [PUBLIC_IP]}), connector=conn)
    assert out["status"] == 302 and out["location"] == "http://169.254.169.254/latest"
    assert len(conn.calls) == 1


async def test_resolver_oserror_is_blocked() -> None:
    def fail(host: str, port: int) -> list[str]:
        raise OSError("nxdomain")

    out = await nps.probe("https://nx.example/", resolver=fail, connector=FakeConnector())
    assert out["blocked"] is True


async def test_stuck_dns_threads_make_the_probe_refuse_fast_as_dns_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    """One probe child serves every delivery (DECISIONS #61): a resolver thread abandoned by the 5 s timeout stays
    blocked in getaddrinfo, so DNS runs on its own bounded pool and a full pool answers `dns_busy` at once, never
    `dns_timeout` (which would misreport a healthy host as a DNS failure)."""
    import threading

    monkeypatch.setattr(nps, "DNS_POOL", nps.DnsPool(2))
    monkeypatch.setattr(nps, "PROBE_TIMEOUT_S", 0.2)
    release = threading.Event()
    blackholed: list[str] = []

    def resolver(host: str, port: int) -> list[str]:
        if host == "blackholed.example":
            blackholed.append(host)
            release.wait(10)
        return [PUBLIC_IP]

    stuck = await asyncio.gather(*(nps.probe("https://blackholed.example/", resolver=resolver) for _ in range(2)))
    assert [o["error"] for o in stuck] == ["dns_timeout", "dns_timeout"] and len(blackholed) == 2
    started = time.perf_counter()
    busy = await nps.probe("https://fine.example/", resolver=resolver, connector=FakeConnector())
    assert busy["error"] == "dns_busy" and busy["blocked"] is False
    assert time.perf_counter() - started < 0.1  # refused without waiting for the DNS timeout
    release.set()
    for _ in range(100):  # the abandoned threads return: their slots are free again
        if nps.DNS_POOL.busy == 0:
            break
        await asyncio.sleep(0.02)
    ok = await nps.probe("https://fine.example/", resolver=resolver, connector=FakeConnector())
    assert ok["error"] is None and ok["resolved_ips"] == [PUBLIC_IP]


# ---- pure helpers used by the real connector ----


def test_parse_head_response() -> None:
    raw = b"HTTP/1.1 301 Moved Permanently\r\nLocation: https://x.example/new\r\nServer: s\r\n\r\n"
    assert nps.parse_head_response(raw) == (301, "https://x.example/new")
    assert nps.parse_head_response(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n") == (200, None)
    assert nps.parse_head_response(b"garbage") == (None, None)


async def test_read_head_caps_at_64kb() -> None:
    import asyncio

    reader = asyncio.StreamReader()
    reader.feed_data(b"HTTP/1.1 200 OK\r\nX: " + b"a" * 200_000)
    reader.feed_eof()
    data = await nps.read_head(reader, timeout=1.0)
    assert len(data) <= 64 * 1024


def _der_cert(not_after: datetime) -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "t.example")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(not_after - timedelta(days=30))
        .not_valid_after(not_after)
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(Encoding.DER)


def test_cert_not_after_from_der() -> None:
    when = datetime(2021, 5, 6, 7, 8, 9, tzinfo=UTC)
    assert nps.cert_not_after_from_der(_der_cert(when)) == when.isoformat()
    assert nps.cert_not_after_from_der(b"junk") is None


def test_cert_expired_helper() -> None:
    now = datetime(2026, 12, 7, tzinfo=UTC)
    assert nps.is_cert_expired("2020-01-01T00:00:00+00:00", now) is True
    assert nps.is_cert_expired("2030-01-01T00:00:00+00:00", now) is False
    assert nps.is_cert_expired(None, now) is None


# ---- inspect ----


async def _workspace(s: AsyncSession) -> uuid.UUID:
    ws = Workspace(name="t8")
    s.add(ws)
    await s.flush()
    return ws.id


async def _delivery(s: AsyncSession, ws: uuid.UUID, **kw: Any) -> uuid.UUID:
    fields: dict[str, Any] = {
        "workspace_id": ws,
        "provider": Provider.github,
        "external_delivery_id": uuid.uuid4().hex,
        "signature_valid": True,
        "headers": {},
        "payload": {},
        "http_status": 202,
    }
    fields.update(kw)
    d = await insert_delivery(s, **fields)
    assert d is not None
    return d.id


async def test_inspect_reports_retry_after_from_429(db_session: AsyncSession) -> None:
    ws = await _workspace(db_session)
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    await _delivery(db_session, ws, created_at=t0 - timedelta(hours=2), signature_valid=True)
    await _delivery(db_session, ws, created_at=t0 - timedelta(hours=1), signature_valid=False)
    await _delivery(db_session, ws, created_at=t0 + timedelta(hours=1), signature_valid=True)  # later: ignored
    await _delivery(db_session, ws, provider=Provider.stripe, created_at=t0 - timedelta(minutes=5))  # other provider
    did = await _delivery(
        db_session,
        ws,
        created_at=t0,
        headers={
            "x-hub-signature-256": "<present>",
            "x-ratelimit-limit": "5000",
            "x-ratelimit-remaining": "0",
            "x-ratelimit-reset": "1765000000",
            "retry-after": "60",
            "x-oauth-scopes": "repo, read:org",
            "x-accepted-oauth-scopes": "repo",
            "x-github-event": "push",
        },
        payload={"simulated_response_status": 429},
    )
    await db_session.commit()
    out = await pis.inspect(db_session, did)
    await db_session.rollback()
    assert out["provider"] == "github"
    assert out["signature_header_present"] is True and out["signature_valid"] is True
    assert out["rate_limit"] == {"limit": "5000", "remaining": "0", "reset": "1765000000", "retry_after": "60"}
    assert out["oauth"] == {"scopes": "repo, read:org", "accepted_scopes": "repo"}
    assert out["upstream_status"] == 429 and out["ack_status"] == 202 and "http_status" not in out
    assert out["last_valid_delivery_at"] == (t0 - timedelta(hours=2)).isoformat()


async def test_inspect_without_simulated_status_uses_http_status(db_session: AsyncSession) -> None:
    ws = await _workspace(db_session)
    did = await _delivery(db_session, ws, http_status=401, signature_valid=False, payload={"x": 1})
    await db_session.commit()
    out = await pis.inspect(db_session, did)
    await db_session.rollback()
    assert out["upstream_status"] == 401 and out["ack_status"] == 401
    assert out["signature_header_present"] is False
    assert out["last_valid_delivery_at"] is None
    assert out["rate_limit"]["retry_after"] is None


async def test_inspect_unknown_delivery(db_session: AsyncSession) -> None:
    out = await pis.inspect(db_session, uuid.uuid4())
    await db_session.rollback()
    assert out == {"error": "not_found"}


async def test_inspect_transaction_is_read_only(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import text

    ws = await _workspace(db_session)
    did = await _delivery(db_session, ws)
    await db_session.commit()
    seen: list[str] = []

    async def spy(session: AsyncSession, delivery_id: uuid.UUID) -> dict[str, Any]:
        seen.append((await session.execute(text("SHOW transaction_read_only"))).scalar_one())
        return {}

    monkeypatch.setattr(pis, "_inspect_in_tx", spy)
    await pis.inspect(db_session, did)
    await db_session.rollback()
    assert seen == ["on"]


# ---- MCP wiring ----


async def test_in_memory_servers_list_tools_and_return_dicts() -> None:
    async with Client(nps.build_server()) as c:
        tools = await c.list_tools()
        assert [t.name for t in tools.tools] == ["probe_endpoint"]
        res = await c.call_tool("probe_endpoint", {"url": "ftp://x.example/"})
        assert unwrap_result(res)["error"]
    async with Client(pis.build_server()) as c:
        assert [t.name for t in (await c.list_tools()).tools] == ["inspect_delivery"]


async def test_in_process_diagnostics_dispatches() -> None:
    diag = InProcessDiagnostics(
        sessionmaker=None, resolver=_resolver({"h.example": ["10.1.1.1"]}), connector=FakeConnector()
    )
    out = await diag.call("net_probe", "probe_endpoint", {"url": "https://h.example/"})
    assert out["blocked"] is True
    bad = await diag.call("provider_inspector", "inspect_delivery", {"delivery_id": "not-a-uuid"})
    assert bad == {"error": "invalid_delivery_id"}
    with pytest.raises(ValueError):
        await diag.call("net_probe", "nope", {})


async def test_stdio_smoke_net_probe_blocked() -> None:
    started = time.monotonic()
    client = DiagnosticsClient(python=sys.executable)
    try:
        assert "probe_endpoint" in await client.list_tools("net_probe")
        out = await client.call("net_probe", "probe_endpoint", {"url": "http://127.0.0.1/"})
    finally:
        await client.aclose()
    assert out["blocked"] is True
    assert time.monotonic() - started < 30


@pytest.mark.slow
async def test_stdio_provider_inspector_against_db(
    db_session: AsyncSession, pg_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from p4desk.core.config import get_settings

    monkeypatch.setenv("DATABASE_URL", pg_url)  # default client must forward the parent's DB URL to the child
    get_settings.cache_clear()
    ws = await _workspace(db_session)
    did = await _delivery(db_session, ws, headers={"retry-after": "30"}, http_status=202)
    await db_session.commit()
    client = DiagnosticsClient()
    try:
        assert "inspect_delivery" in await client.list_tools("provider_inspector")
        out = await client.call("provider_inspector", "inspect_delivery", {"delivery_id": str(did)})
    finally:
        await client.aclose()
    get_settings.cache_clear()
    assert out["rate_limit"]["retry_after"] == "30" and out["provider"] == "github"


async def test_connector_exception_becomes_error_dict() -> None:
    async def explode(ip: str, port: int, server_hostname: str, timeout: float, *, use_tls: bool, path: str) -> dict:
        raise RuntimeError("boom")

    out = await nps.probe("https://api.example/", resolver=_resolver({"api.example": [PUBLIC_IP]}), connector=explode)
    assert out["blocked"] is False and out["error"] == "probe_failed: RuntimeError"


def test_unwrap_result_scrubs_leaky_tool_error() -> None:
    from mcp.types import CallToolResult, TextContent

    res = CallToolResult(content=[TextContent(type="text", text="KeyError demo_tok_expired")], is_error=True)
    assert unwrap_result(res) == {"error": "tool_error", "error_type": "ToolError"}


def test_unwrap_result_rejects_non_calltoolresult() -> None:
    assert unwrap_result({"x": 1}) == {"error": "tool_error", "error_type": "dict"}  # type: ignore[arg-type]


async def test_in_process_exceptions_become_tool_error() -> None:
    diag = InProcessDiagnostics(sessionmaker=None)  # no sessionmaker: raises RuntimeError inside the call
    out = await diag.call("provider_inspector", "inspect_delivery", {"delivery_id": str(uuid.uuid4())})
    assert out == {"error": "tool_error", "error_type": "RuntimeError"}


@pytest.mark.parametrize("resolver_kind", ["boom", "echo"])
async def test_scoped_ipv4_literal_never_reaches_connector(resolver_kind: str) -> None:
    conn = FakeConnector()

    def boom(host: str, port: int) -> list[str]:
        raise OSError("no such host")

    def echo(host: str, port: int) -> list[str]:
        return [host]

    res = boom if resolver_kind == "boom" else echo
    out = await nps.probe("http://93.184.216.34%25evil/", resolver=res, connector=conn)
    assert out["blocked"] is True or out["error"] == "invalid_url"
    assert conn.calls == []


async def test_resolver_returning_scoped_or_junk_ip_is_refused() -> None:
    for bad in (["93.184.216.34%eth0"], ["2001:4860:4860::8888%3"], ["not-an-ip"]):
        conn = FakeConnector()
        out = await nps.probe("https://h.example/", resolver=_resolver({"h.example": bad}), connector=conn)
        assert out["blocked"] is True and conn.calls == [], bad


async def test_resolved_ips_are_normalised_before_connect() -> None:
    conn = FakeConnector()
    out = await nps.probe(
        "https://h.example/",
        resolver=_resolver({"h.example": ["2606:4700:4700:0000:0000:0000:0000:1111"]}),
        connector=conn,
    )
    assert conn.calls[0]["ip"] == "2606:4700:4700::1111" and out["connected_ip"] == "2606:4700:4700::1111"


async def test_connected_ip_only_set_on_success() -> None:
    conn = FakeConnector({"error": "connect_failed: OSError"})
    out = await nps.probe("https://h.example/", resolver=_resolver({"h.example": [PUBLIC_IP]}), connector=conn)
    assert out["connected_ip"] is None and out["error"] == "connect_failed: OSError"


# ---- socket_connector against loopback only (bypasses probe's SSRF check on purpose; connector-only test) ----


async def test_socket_connector_reports_302_location_over_plain_http() -> None:
    seen: list[bytes] = []

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        seen.append(await r.readuntil(b"\r\n\r\n"))
        w.write(b"HTTP/1.1 302 Found\r\nLocation: https://elsewhere.example/next\r\nContent-Length: 0\r\n\r\n")
        await w.drain()
        w.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        port = srv.sockets[0].getsockname()[1]
        facts = await nps.socket_connector("127.0.0.1", port, "api.example", 2.0, use_tls=False, path="/a?b=1")
    finally:
        srv.close()
        await srv.wait_closed()
    assert facts["status"] == 302 and facts["location"] == "https://elsewhere.example/next"
    assert seen[0].startswith(b"HEAD /a?b=1 HTTP/1.1\r\nHost: api.example:")
    assert b"Connection: close" in seen[0]


async def test_socket_connector_reports_expired_cert() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    not_after = datetime(2021, 1, 2, tzinfo=UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "api.example")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(7)
        .not_valid_before(not_after - timedelta(days=10))
        .not_valid_after(not_after)
        .sign(key, hashes.SHA256())
    )
    with tempfile.TemporaryDirectory() as d:
        cert_path, key_path = f"{d}/c.pem", f"{d}/k.pem"
        with open(cert_path, "wb") as f:
            f.write(cert.public_bytes(Encoding.PEM))
        with open(key_path, "wb") as f:
            f.write(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
        server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        server_ctx.load_cert_chain(cert_path, key_path)

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(r.read(100), 2.0)
        except Exception:
            pass
        w.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=server_ctx)
    try:
        port = srv.sockets[0].getsockname()[1]
        facts = await nps.socket_connector("127.0.0.1", port, "api.example", 2.0, use_tls=True, path="/")
    finally:
        srv.close()
        await srv.wait_closed()
    assert facts["tls_ok"] is False and facts["cert_expired"] is True
    assert facts["cert_not_after"] == not_after.isoformat() and facts.get("status") is None
