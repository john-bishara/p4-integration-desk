"""DESIGN §11: no MCP server output may carry a fault name, demo-fault header, token name or x-p4-* header."""

from __future__ import annotations

import ipaddress
import json
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.db.models import Provider, Workspace
from p4desk.db.repositories import insert_delivery
from p4desk.mcp_servers import net_probe_server as nps
from p4desk.mcp_servers import provider_inspector_server as pis

FORBIDDEN = ("demo", "fault", "tok_", "x-p4-", "crash", "secret")


def _assert_clean(out: dict[str, Any]) -> None:
    blob = json.dumps(out).lower()
    for word in FORBIDDEN:
        assert word not in blob, f"{word!r} leaked: {blob}"


async def test_inspect_never_leaks_demo_fault_tokens_or_client_headers(db_session: AsyncSession) -> None:
    ws = Workspace(name="leak")
    db_session.add(ws)
    await db_session.flush()
    d = await insert_delivery(
        db_session,
        workspace_id=ws.id,
        provider=Provider.stripe,
        external_delivery_id="evt_leak",
        signature_valid=False,
        signature_reason="signature_mismatch",
        headers={
            "x-desk-demo-fault": "crash",
            "x-p4-claimed-delivery-id": "evt_claimed",
            "x-p4-fault": "x",
            "x-ratelimit-demo-fault": "1",
            "user-agent": "Stripe/1.0 (demo_tok_expired)",
            "x-oauth-scopes": "Fault-Injector",
            "retry-after": "tok_abc",
            "x-ratelimit-remaining": "0",
            "stripe-signature": "<present>",
            "authorization": "<present>",
            "x-secret-thing": "secret",
        },
        payload={
            "error": {"code": "demo_tok_expired", "message": "demo fault crash"},
            "simulated_response_status": 429,
        },
        http_status=401,
    )
    assert d is not None
    await db_session.commit()
    out = await pis.inspect(db_session, d.id)
    await db_session.rollback()
    _assert_clean(out)
    assert out["rate_limit"]["remaining"] == "0"  # allowlisted, clean value still flows
    assert out["user_agent"] is None and out["oauth"]["scopes"] is None and out["rate_limit"]["retry_after"] is None
    assert out["signature_header_present"] is True


async def test_inspect_ignores_non_int_simulated_status(db_session: AsyncSession) -> None:
    ws = Workspace(name="leak2")
    db_session.add(ws)
    await db_session.flush()
    d = await insert_delivery(
        db_session,
        workspace_id=ws.id,
        provider=Provider.github,
        external_delivery_id=uuid.uuid4().hex,
        signature_valid=True,
        headers={},
        payload={"simulated_response_status": "demo_fault_crash"},
        http_status=500,
    )
    assert d is not None
    await db_session.commit()
    out = await pis.inspect(db_session, d.id)
    await db_session.rollback()
    _assert_clean(out)
    assert out["upstream_status"] == 500


async def test_probe_output_never_leaks() -> None:
    async def connector(ip: str, port: int, server_hostname: str, timeout: float, *, use_tls: bool, path: str) -> dict:
        assert str(ipaddress.ip_address(ip)) == ip
        return {
            "tls_ok": False,
            "tls_error": "demo fault: tok_expired",
            "status": 302,
            "location": "https://x.example/demo_tok_expired?fault=crash",
            "error": "x-p4-fault crash",
        }

    out = await nps.probe("https://api.example/", resolver=lambda h, p: ["93.184.216.34"], connector=connector)
    _assert_clean(out)
    assert out["status"] == 302


async def test_probe_blocked_reason_never_leaks() -> None:
    out = await nps.probe("https://demo-fault.example/", resolver=lambda h, p: ["10.0.0.1"], connector=None)
    assert out["blocked"] is True
    _assert_clean(out)
