"""Webhook gateway: verify -> Redis SETNX dedup -> store -> enqueue -> 202."""

import json
import time
import uuid
from typing import Annotated, Any

import structlog
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.api.deps import get_arq, get_redis, get_session, get_settings_dep
from p4desk.core.config import Settings
from p4desk.core.logging import bind_correlation_id
from p4desk.core.security import VerifyResult, verify_github, verify_stripe
from p4desk.db.models import Provider
from p4desk.db.repositories import get_workspace_secret, insert_delivery

router = APIRouter(prefix="/api/v1/webhooks")
log = structlog.get_logger(__name__)

MAX_BODY = 1_048_576
DEDUP_TTL_S = 86400
_SIGNATURE_HEADERS = {"stripe-signature", "x-hub-signature-256", "x-hub-signature"}
_SECRET_HEADERS = {"authorization", "cookie"}


class _TooLarge(Exception):
    pass


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY:
        raise _TooLarge
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > MAX_BODY:
            raise _TooLarge
    return bytes(buf)


def _sanitise_headers(request: Request) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in request.headers.items():
        k = k.lower()
        if k in _SIGNATURE_HEADERS or k in _SECRET_HEADERS:
            out[k] = "<present>"
        else:
            out[k] = v
    return out


@router.post("/{provider}/{workspace_id}")
async def receive_webhook(
    provider: str,
    workspace_id: str,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings_dep)],
    redis: Annotated[Redis, Depends(get_redis)],
    arq: Annotated[Any, Depends(get_arq)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JSONResponse:
    started = time.perf_counter()
    if arq is None:
        return JSONResponse({"error": "queue_unavailable"}, status_code=503)
    cid = bind_correlation_id(request.headers.get("x-correlation-id"))

    def reply(status: int, body: dict[str, Any]) -> JSONResponse:
        return JSONResponse(body, status_code=status, headers={"X-Correlation-Id": cid})

    try:
        prov = Provider(provider)
        ws_id = uuid.UUID(workspace_id)
    except ValueError:
        return reply(404, {"error": "not_found"})
    if settings.fernet_key is None:
        log.error("fernet_key_missing")
        return reply(500, {"error": "server_misconfigured"})
    try:
        body = await _read_body(request)
    except _TooLarge:
        return reply(413, {"error": "payload_too_large"})

    try:
        secret = await get_workspace_secret(session, ws_id, prov, settings.fernet_key)
    except (InvalidToken, ValueError):
        log.error("secret_decrypt_failed", workspace_id=str(ws_id))
        return reply(500, {"error": "server_misconfigured"})
    if secret is None:
        return reply(404, {"error": "not_found"})

    result: VerifyResult
    if prov is Provider.stripe:
        result = verify_stripe(
            body, request.headers.get("stripe-signature"), secret, int(time.time()), settings.hmac_tolerance_s
        )
    else:
        result = verify_github(body, request.headers.get("x-hub-signature-256"), secret)

    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return reply(400, {"error": "invalid_json"})
    if not isinstance(payload, dict):
        return reply(400, {"error": "invalid_json"})

    if prov is Provider.stripe:
        ext = payload.get("id")
    else:
        ext = request.headers.get("x-github-delivery")
    if not isinstance(ext, str) or not ext:
        return reply(400, {"error": "missing_event_id"})

    key = f"dedup:{ws_id}:{prov.value}:{ext}"
    if not await redis.set(key, "1", nx=True, ex=DEDUP_TTL_S):
        return reply(202, {"status": "duplicate"})

    http_status = 202 if result.ok else 401
    processing_ms = int(round((time.perf_counter() - started) * 1000))
    try:
        delivery = await insert_delivery(
            session,
            workspace_id=ws_id,
            provider=prov,
            external_delivery_id=ext,
            signature_valid=result.ok,
            signature_reason=result.reason,
            headers=_sanitise_headers(request),
            payload=payload,
            http_status=http_status,
            processing_ms=processing_ms,
        )
        await session.commit()
    except Exception:
        await redis.delete(key)  # let the provider's retry through
        raise
    if delivery is None:
        return reply(202, {"status": "duplicate"})

    did = str(delivery.id)
    await arq.enqueue_job("triage_delivery", did, _job_id=did)
    log.info("webhook_accepted", delivery_id=did, provider=prov.value, signature_valid=result.ok)
    if result.ok:
        return reply(202, {"status": "queued", "delivery_id": did})
    return reply(401, {"error": result.reason, "delivery_id": did})
