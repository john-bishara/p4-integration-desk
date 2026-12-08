"""MCP server "provider-inspector": reports allow-listed facts about one stored webhook delivery (DESIGN §11).

Reads inside a `SET TRANSACTION READ ONLY` transaction, on the URL in its own DATABASE_URL (the parent passes
INSPECTOR_DATABASE_URL, a role that can only SELECT webhook_deliveries; L-6). It never loads the app settings.
Returns header values only from HEADER_ALLOWLIST, never payload text, never secrets, never a client `x-p4-*`
header, never a value naming a demo/fault/token.
Status is reported only as `upstream_status` (ruling R2: payload `simulated_response_status` if an int,
else the stored column) and `ack_status` (the stored column); no ambiguous `http_status` key (ruling R14).
"""

from __future__ import annotations

import os
import uuid
from typing import Any

from mcp.server import MCPServer
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from p4desk.db.models import WebhookDelivery
from p4desk.mcp_servers import is_leaky

HEADER_ALLOWLIST = (
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "x-ratelimit-used",
    "x-ratelimit-resource",
    "retry-after",
    "x-oauth-scopes",
    "x-accepted-oauth-scopes",
    "x-github-event",
    "user-agent",
)
SIGNATURE_HEADERS = ("stripe-signature", "x-hub-signature-256", "x-hub-signature")
SIGNATURE_REASONS = (
    "ok", "missing_header", "malformed_header", "timestamp_too_old", "timestamp_in_future", "signature_mismatch"
)  # fmt: skip
MAX_VALUE_LEN = 256


def safe_headers(raw: dict[str, Any]) -> dict[str, str]:
    """Allow-listed headers only; drop x-p4-*, non-strings, over-long values and anything leak-shaped."""
    out: dict[str, str] = {}
    for key, value in raw.items():
        k = str(key).lower()
        if k.startswith("x-p4-") or k not in HEADER_ALLOWLIST or is_leaky(k):
            continue
        if not isinstance(value, str) or len(value) > MAX_VALUE_LEN or is_leaky(value):
            continue
        out[k] = value
    return out


def _as_status(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 599:
        return None
    return value


async def _inspect_in_tx(session: AsyncSession, delivery_id: uuid.UUID) -> dict[str, Any]:
    d = await session.get(WebhookDelivery, delivery_id)
    if d is None:
        return {"error": "not_found"}
    raw = d.headers if isinstance(d.headers, dict) else {}
    h = safe_headers(raw)
    lowered = {str(k).lower() for k in raw}
    payload = d.payload if isinstance(d.payload, dict) else {}
    ack_status = _as_status(d.http_status)
    simulated = _as_status(payload.get("simulated_response_status"))
    upstream_status = simulated if simulated is not None else ack_status  # ruling R2
    last_valid = await session.scalar(
        select(WebhookDelivery.created_at)
        .where(
            WebhookDelivery.workspace_id == d.workspace_id,
            WebhookDelivery.provider == d.provider,
            WebhookDelivery.signature_valid.is_(True),
            WebhookDelivery.created_at < d.created_at,
            WebhookDelivery.id != d.id,
        )
        .order_by(WebhookDelivery.created_at.desc())
        .limit(1)
    )
    return {
        "provider": d.provider.value,
        "signature_header_present": any(name in lowered for name in SIGNATURE_HEADERS),
        "signature_valid": bool(d.signature_valid),
        "signature_reason": d.signature_reason if d.signature_reason in SIGNATURE_REASONS else None,
        "upstream_status": upstream_status,
        "upstream_status_simulated": simulated is not None,
        "ack_status": ack_status,
        "rate_limit": {
            "limit": h.get("x-ratelimit-limit"),
            "remaining": h.get("x-ratelimit-remaining"),
            "reset": h.get("x-ratelimit-reset"),
            "retry_after": h.get("retry-after"),
        },
        "oauth": {"scopes": h.get("x-oauth-scopes"), "accepted_scopes": h.get("x-accepted-oauth-scopes")},
        "event": h.get("x-github-event"),
        "user_agent": h.get("user-agent"),
        "last_valid_delivery_at": last_valid.isoformat() if last_valid is not None else None,
    }


async def inspect(session: AsyncSession, delivery_id: uuid.UUID) -> dict[str, Any]:
    """Run in a fresh read-only transaction; the session must not already be inside one."""
    async with session.begin():
        await session.execute(text("SET TRANSACTION READ ONLY"))
        return await _inspect_in_tx(session, delivery_id)


def parse_delivery_id(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def make_readonly_engine(database_url: str) -> AsyncEngine:
    # Belt and braces: every transaction on this engine defaults to read-only as well.
    return create_async_engine(
        database_url, pool_pre_ping=True, connect_args={"server_settings": {"default_transaction_read_only": "on"}}
    )


def build_server(database_url: str | None = None) -> MCPServer:
    server = MCPServer("provider-inspector")
    state: dict[str, async_sessionmaker[AsyncSession]] = {}

    def sessionmaker() -> async_sessionmaker[AsyncSession]:
        if "sm" not in state:  # lazy: the server starts and lists tools without a database
            # Only the DATABASE_URL the parent passed (L-6): never the app settings, which would also read the
            # repo-root .env (API key, JWT secret, Fernet key) into this process.
            url = database_url or os.environ.get("DATABASE_URL")
            if not url:
                raise RuntimeError("DATABASE_URL is not set for the provider inspector")
            state["sm"] = async_sessionmaker(make_readonly_engine(url), expire_on_commit=False)
        return state["sm"]

    @server.tool()
    async def inspect_delivery(delivery_id: str) -> dict[str, Any]:
        """Read-only: rate-limit, Retry-After, OAuth-scope and signature-header facts for one stored delivery."""
        did = parse_delivery_id(delivery_id)
        if did is None:
            return {"error": "invalid_delivery_id"}
        async with sessionmaker()() as session:
            return await inspect(session, did)

    return server


if __name__ == "__main__":
    build_server().run()
