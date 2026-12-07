"""POST /api/v1/demo/break-it: send simulated, correctly shaped failing webhooks through the real gateway.

Runs in-process (httpx ASGITransport against this same app) for the workspace named "demo", so every request
takes the production path: signature check, dedup, store, enqueue. The gateway strips client `x-p4-*` headers,
so a simulated delivery is labelled in its payload (`"p4_simulated": true`); the provider inspector never returns
payload text, so the label cannot leak into the diagnosis.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from typing import Annotated, Any, Literal

import httpx
import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select

from p4desk.api.deps import CurrentUser, require_roles
from p4desk.core.enums import Role
from p4desk.core.security import sign_github, sign_stripe
from p4desk.db.models import Provider, Workspace
from p4desk.db.repositories import get_workspace_secret

router = APIRouter(prefix="/api/v1/demo")
log = structlog.get_logger(__name__)

DEMO_WORKSPACE = "demo"
RATE_LIMIT_S = 5
BURST = 5
EXPIRED_TLS_URL = "https://expired.badssl.com/"  # public test site whose certificate is deliberately expired

Scenario = Literal[
    "invalid_stripe_secret", "github_missing_repo_scope", "rate_limit_429_burst", "expired_tls_certificate"
]
Writer = Annotated[CurrentUser, Depends(require_roles(Role.admin, Role.engineer))]


class BreakItIn(BaseModel):
    scenario: Scenario


def _evt() -> str:
    return f"evt_breakit_{uuid.uuid4().hex}"


def _stripe(payload: dict[str, Any], secret: str, extra: dict[str, str] | None = None) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "Stripe-Signature": sign_stripe(raw, secret, int(time.time()))}
    return raw, headers | (extra or {})


def _requests(scenario: str, secret_for: dict[Provider, str | None]) -> list[tuple[Provider, bytes, dict[str, str]]]:
    def need(p: Provider) -> str:
        s = secret_for.get(p)
        if s is None:
            raise HTTPException(409, f"demo workspace has no {p.value} secret")
        return s

    base = {"type": "invoice.payment_failed", "p4_simulated": True}
    if scenario == "invalid_stripe_secret":
        need(Provider.stripe)
        wrong = f"whsec_wrong_{secrets.token_hex(8)}"  # not the workspace secret: the gateway must reject it
        return [(Provider.stripe, *_stripe({"id": _evt(), **base}, wrong))]
    if scenario == "github_missing_repo_scope":
        payload = {
            "action": "opened",
            "simulated_response_status": 403,
            "message": "Resource not accessible by integration",
            "p4_simulated": True,
        }
        raw = json.dumps(payload).encode()
        headers = {
            "Content-Type": "application/json",
            "X-GitHub-Event": "issues",
            "X-GitHub-Delivery": str(uuid.uuid4()),
            "X-Hub-Signature-256": sign_github(raw, need(Provider.github)),
            "X-Accepted-OAuth-Scopes": "repo",
            "X-OAuth-Scopes": "read:org",
        }
        return [(Provider.github, raw, headers)]
    if scenario == "rate_limit_429_burst":
        secret = need(Provider.stripe)
        return [
            (Provider.stripe, *_stripe({"id": _evt(), **base, "simulated_response_status": 429}, secret,
                                       {"Retry-After": "30"}))
            for _ in range(BURST)
        ]  # fmt: skip
    # expired_tls_certificate: a valid, signed delivery pointing at an endpoint with an expired certificate
    payload = {"id": _evt(), **base, "endpoint_url": EXPIRED_TLS_URL}
    return [(Provider.stripe, *_stripe(payload, need(Provider.stripe)))]


@router.post("/break-it")
async def break_it(body: BreakItIn, request: Request, user: Writer) -> JSONResponse:
    settings = request.app.state.settings
    async with request.app.state.sessionmaker() as s:
        ws = (
            await s.execute(
                select(Workspace).where(Workspace.name == DEMO_WORKSPACE).order_by(Workspace.created_at).limit(1)
            )
        ).scalar_one_or_none()
        if ws is None:
            raise HTTPException(404, "demo_workspace_missing")
        if ws.id != user.workspace_id:
            raise HTTPException(403, "break_it_is_demo_only")
        if settings.fernet_key is None:
            raise HTTPException(500, "server_misconfigured")
        secret_for = {p: await get_workspace_secret(s, ws.id, p, settings.fernet_key) for p in Provider}

    planned = _requests(body.scenario, secret_for)  # a 409 (missing secret) does not burn the rate-limit slot
    redis = request.app.state.redis
    if not await redis.set(f"breakit:{user.id}", "1", nx=True, ex=RATE_LIMIT_S):
        raise HTTPException(429, "slow_down", headers={"Retry-After": str(RATE_LIMIT_S)})

    delivery_ids: list[str] = []
    responses: list[dict[str, Any]] = []
    transport = httpx.ASGITransport(app=request.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://p4-break-it") as client:
        for provider, raw, headers in planned:
            r = await client.post(f"/api/v1/webhooks/{provider.value}/{ws.id}", content=raw, headers=headers)
            data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            responses.append({"status_code": r.status_code, "body": data})
            if isinstance(data.get("delivery_id"), str):
                delivery_ids.append(data["delivery_id"])
    log.info("break_it", scenario=body.scenario, user_id=str(user.id), deliveries=len(delivery_ids))
    ok = len(delivery_ids) == len(planned)
    return JSONResponse(
        {"scenario": body.scenario, "simulated": True, "delivery_ids": delivery_ids, "responses": responses},
        status_code=200 if ok else 502,
    )
