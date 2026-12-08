"""Incidents API: list, detail, SSE trace stream and the human approval decision.

Every route is scoped to the caller's workspace (users.workspace_id); another workspace's incident is a 404.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterable
from typing import Annotated, Any, Literal

import anyio
import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field
from redis.exceptions import RedisError
from sqlalchemy import func, select, update

from p4desk.agent import events
from p4desk.agent.runner import NotAwaitingApproval
from p4desk.api.deps import CurrentUser, get_current_user, get_runner, require_roles
from p4desk.core import locks
from p4desk.core.enums import Role
from p4desk.core.masking import is_sensitive_header_name, mask_secrets
from p4desk.db.models import DeliveryStatus, IncidentResolution, WebhookDelivery

router = APIRouter(prefix="/api/v1/incidents")
log = structlog.get_logger(__name__)

DECISION_LOCK_TTL_S = locks.DECISION_LOCK_TTL_S
SSE_RETRY_MS = 3000
SSE_HEARTBEAT_S = 15.0
SSE_MAX_S = 300.0
SSE_SLOT_GRACE_S = 30.0
PUBSUB_CLOSE_TIMEOUT_S = 5.0
TERMINAL = (DeliveryStatus.resolved, DeliveryStatus.escalated, DeliveryStatus.failed, DeliveryStatus.healthy)

Viewer = Annotated[CurrentUser, Depends(get_current_user)]
Writer = Annotated[CurrentUser, Depends(require_roles(Role.admin, Role.engineer))]


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _parse_id(incident_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(incident_id)
    except ValueError:
        raise HTTPException(404, "not_found") from None


async def _owned(request: Request, incident_id: str, user: CurrentUser) -> WebhookDelivery:
    did = _parse_id(incident_id)
    async with request.app.state.sessionmaker() as s:
        d = await s.get(WebhookDelivery, did)
    if d is None or d.workspace_id != user.workspace_id:
        raise HTTPException(404, "not_found")
    return d


async def owned_incident(incident_id: str, request: Request, user: Viewer) -> WebhookDelivery:
    return await _owned(request, incident_id, user)


def _masked_value(name: str, value: Any) -> str:
    text = str(value)
    if is_sensitive_header_name(name) and text not in ("<present>", "<redacted>"):
        return "<redacted>"  # rows stored before L-7 still hold credential headers raw
    return mask_secrets(text)[:512]


def _masked_headers(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k).lower(): _masked_value(str(k), v) for k, v in raw.items() if not str(k).lower().startswith("x-p4-")}


_RESOLUTION_COLUMNS = (
    "root_cause_code", "confidence", "evidence_citations", "drafted_reply", "escalation_note",
    "decision", "decided_by", "decided_at", "approved_by", "approved_at",
)  # fmt: skip


def _resolution_view(f: dict[str, Any]) -> dict[str, Any]:
    """One shape for a stored resolution and for a pending proposal (same fields finalize writes)."""
    items = [i for i in (f.get("evidence_citations") or []) if isinstance(i, dict)]
    return {
        "root_cause": f.get("root_cause_code"),
        "confidence": f.get("confidence"),
        "citations": [i for i in items if "chunk_id" in i],
        "evidence": [i for i in items if "tool" in i],
        "drafted_reply": f.get("drafted_reply"),
        "escalation_note": f.get("escalation_note"),
        "decision": f.get("decision"),
        "decided_by": _str(f.get("decided_by")),
        "decided_at": _iso(f.get("decided_at")),
        "approved_by": _str(f.get("approved_by")),
        "approved_at": _iso(f.get("approved_at")),
    }


def _resolution(res: IncidentResolution | None) -> dict[str, Any] | None:
    if res is None:
        return None
    return _resolution_view({c: getattr(res, c) for c in _RESOLUTION_COLUMNS})


async def _proposal(request: Request, d: WebhookDelivery) -> dict[str, Any] | None:
    """While awaiting approval, the draft, verdict and evidence the approver is asked to approve, read from the
    graph thread waiting at the interrupt. None for any other status, or if it cannot be read."""
    if d.status is not DeliveryStatus.awaiting_approval:
        return None
    proposal = getattr(get_runner(request), "proposal", None)
    if proposal is None:
        return None
    try:
        fields = await proposal(d.id)
    except Exception as exc:
        log.warning("proposal_read_failed", delivery_id=str(d.id), error_type=type(exc).__name__)
        return None
    return _resolution_view(fields) if fields else None


@router.get("")
async def list_incidents(
    request: Request,
    user: Viewer,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    status: DeliveryStatus | None = None,
    include_healthy: bool = False,
) -> JSONResponse:
    """Newest first. Healthy deliveries (signed, no failure signal, never triaged) are not incidents, so the inbox
    leaves them out unless asked: `status=healthy` lists only them, `include_healthy=true` lists everything."""
    q = (
        select(WebhookDelivery, IncidentResolution)
        .outerjoin(IncidentResolution, IncidentResolution.delivery_id == WebhookDelivery.id)
        .where(WebhookDelivery.workspace_id == user.workspace_id)
        .order_by(WebhookDelivery.created_at.desc(), WebhookDelivery.id)
        .limit(limit)
    )
    if status is not None:
        q = q.where(WebhookDelivery.status == status)
    elif not include_healthy:
        q = q.where(WebhookDelivery.status != DeliveryStatus.healthy)
    async with request.app.state.sessionmaker() as s:
        rows = (await s.execute(q)).all()
    items = [
        {
            "id": str(d.id),
            "provider": d.provider.value,
            "status": d.status.value,
            "signature_valid": d.signature_valid,
            "root_cause": res.root_cause_code if res is not None else None,
            "confidence": res.confidence if res is not None else None,
            "created_at": _iso(d.created_at),
            "updated_at": _iso(d.updated_at),
        }
        for d, res in rows
    ]
    return JSONResponse({"items": items})


@router.get("/{incident_id}")
async def get_incident(request: Request, d: Annotated[WebhookDelivery, Depends(owned_incident)]) -> JSONResponse:
    async with request.app.state.sessionmaker() as s:
        res = (
            await s.execute(select(IncidentResolution).where(IncidentResolution.delivery_id == d.id))
        ).scalar_one_or_none()
    payload = d.payload if isinstance(d.payload, dict) else {}
    delivery = {
        "id": str(d.id),
        "provider": d.provider.value,
        "status": d.status.value,
        "external_delivery_id": d.external_delivery_id,
        "signature_valid": d.signature_valid,
        "signature_reason": d.signature_reason,
        "ack_status": d.http_status,
        "processing_ms": d.processing_ms,
        "headers": _masked_headers(d.headers),
        "simulated": payload.get("p4_simulated") is True,  # payload text itself is never returned
        "created_at": _iso(d.created_at),
        "updated_at": _iso(d.updated_at),
    }
    history = await events.history(request.app.state.redis, str(d.id))
    proposal = await _proposal(request, d)
    return JSONResponse({"delivery": delivery, "resolution": _resolution(res), "proposal": proposal, "events": history})


def sse_slots_key(user_id: uuid.UUID) -> str:
    return f"sse:streams:{user_id}"


async def sse_slot(request: Request, user: Viewer) -> str:
    """One of the user's `SSE_MAX_STREAMS_PER_USER` stream slots (I-6), else 429. A slot is a member of a Redis
    sorted set scored by its expiry, freed when the stream ends; a slot whose stream never started expires on its
    own after the stream's maximum duration. Redis down: 503, like the stream itself would fail."""
    settings = request.app.state.settings
    limit = int(getattr(settings, "sse_max_streams_per_user", 5))
    max_s = float(getattr(request.app.state, "sse_max_s", SSE_MAX_S))
    key = sse_slots_key(user.id)
    slot = uuid.uuid4().hex
    now = time.time()
    redis = request.app.state.redis
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, "-inf", now)
            pipe.zadd(key, {slot: now + max_s + SSE_SLOT_GRACE_S})
            pipe.zcard(key)
            pipe.expire(key, int(max_s + SSE_SLOT_GRACE_S) + 1)
            _, _, count, _ = await pipe.execute()
        if int(count) > limit:
            await redis.zrem(key, slot)
            raise HTTPException(429, "too_many_streams", headers={"Retry-After": "30"})
    except (RedisError, OSError) as exc:
        log.error("sse_slot_unavailable", error_type=type(exc).__name__)
        raise HTTPException(503, "stream_unavailable") from None
    return slot


@router.get("/{incident_id}/stream", response_class=EventSourceResponse)
async def stream_incident(
    request: Request,
    d: Annotated[WebhookDelivery, Depends(owned_incident)],
    user: Viewer,
    slot: Annotated[str, Depends(sse_slot)],
) -> AsyncIterable[ServerSentEvent]:
    """Replay the event history, then follow live events until `finalize` or the max duration.

    Subscribes before reading the history so nothing published in between is lost; a live message that was
    already replayed is skipped. Holds one of the caller's stream slots (`sse_slot`) until it ends.
    """
    redis = request.app.state.redis
    did = str(d.id)
    heartbeat_s = float(getattr(request.app.state, "sse_heartbeat_s", SSE_HEARTBEAT_S))
    max_s = float(getattr(request.app.state, "sse_max_s", SSE_MAX_S))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_s
    pubsub = redis.pubsub()
    try:
        await pubsub.subscribe(events.channel(did))
        yield ServerSentEvent(comment="incident trace", retry=SSE_RETRY_MS)
        seen: set[bytes] = set()
        history = await redis.lrange(events.log_key(did), 0, -1)
        for raw in history:
            seen.add(raw)
            event = json.loads(raw)
            yield ServerSentEvent(event="node", data=event)
            if event.get("node") == "finalize":
                return
        if not history and d.status in TERMINAL:
            return  # nothing recorded and nothing more will come
        next_beat = loop.time() + heartbeat_s
        while (now := loop.time()) < deadline:
            wait = max(min(next_beat, deadline) - now, 0.01)
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=wait)
            if msg is not None and msg.get("type") == "message" and msg["data"] not in seen:
                event = json.loads(msg["data"])
                yield ServerSentEvent(event="node", data=event)
                if event.get("node") == "finalize":
                    return
            if loop.time() >= next_beat:
                yield ServerSentEvent(comment="heartbeat")
                next_beat = loop.time() + heartbeat_s
    finally:
        # A client disconnect cancels this generator (often inside get_message); shield the teardown so the
        # pubsub connection is always returned to the pool. aclose() drops the subscription with the socket.
        with anyio.move_on_after(PUBSUB_CLOSE_TIMEOUT_S, shield=True):
            try:
                await pubsub.aclose()
            except Exception as exc:
                log.warning("sse_pubsub_close_failed", error_type=type(exc).__name__)
            try:
                await redis.zrem(sse_slots_key(user.id), slot)
            except Exception as exc:  # the slot expires on its own
                log.warning("sse_slot_release_failed", error_type=type(exc).__name__)


class DecisionIn(BaseModel):
    action: Literal["approve", "reject"]
    edited_reply: str | None = Field(default=None, max_length=20_000)


async def _move_status(
    request: Request, did: uuid.UUID, ws: uuid.UUID, to: DeliveryStatus, frm: DeliveryStatus
) -> bool:
    """Conditional status change in its own committed transaction (UPDATE ... WHERE status=frm RETURNING)."""
    async with request.app.state.sessionmaker() as s:
        stmt = (
            update(WebhookDelivery)
            .where(WebhookDelivery.id == did, WebhookDelivery.workspace_id == ws, WebhookDelivery.status == frm)
            .values(status=to, updated_at=func.now())
            .returning(WebhookDelivery.id)
        )
        moved = (await s.execute(stmt)).scalar_one_or_none() is not None
        await s.commit()
    return moved


@router.post("/{incident_id}/decision")
async def decide(
    incident_id: str,
    body: DecisionIn,
    request: Request,
    user: Writer,
    runner: Annotated[Any, Depends(get_runner)],
) -> JSONResponse:
    d = await _owned(request, incident_id, user)
    if d.status is not DeliveryStatus.awaiting_approval:
        raise HTTPException(409, "not_awaiting_approval")
    redis = request.app.state.redis
    lock_key, token = locks.decision_lock_key(d.id), uuid.uuid4().hex
    if not await redis.set(lock_key, token, nx=True, ex=DECISION_LOCK_TTL_S):
        raise HTTPException(409, "decision_in_progress")
    try:
        # DB guard: only one request can move the row out of awaiting_approval, even if the lock was lost.
        if not await _move_status(
            request, d.id, user.workspace_id, DeliveryStatus.triaging, DeliveryStatus.awaiting_approval
        ):
            raise HTTPException(409, "not_awaiting_approval")
        decision = {"action": body.action, "edited_reply": body.edited_reply, "user_id": str(user.id)}
        try:
            status: DeliveryStatus = await runner.resume(d.id, decision)
        except Exception as exc:
            return await _after_failed_resume(request, runner, d.id, user.workspace_id, exc)
        log.info(
            "decision_applied", delivery_id=str(d.id), action=body.action, user_id=str(user.id), status=status.value
        )
        return JSONResponse({"id": str(d.id), "status": DeliveryStatus(status).value})
    finally:
        try:
            await redis.eval(_RELEASE_LUA, 1, lock_key, token)  # atomic compare-and-delete
        except Exception as exc:
            log.warning("decision_lock_release_failed", error_type=type(exc).__name__)


_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


async def _after_failed_resume(
    request: Request, runner: Any, did: uuid.UUID, ws: uuid.UUID, exc: Exception
) -> JSONResponse:
    """Ruling R17. Interrupt still pending: nothing was consumed, so restore awaiting_approval (from triaging only).
    Interrupt consumed (the decision is in the thread state): never restore, which would 409 forever; run the
    thread once to converge (finalize re-runs with the decision). If that fails too, the row becomes failed."""
    error_type = type(exc).__name__
    try:
        pending = bool(await runner.pending_approval(did))
    except Exception as check_exc:
        log.error("decision_pending_check_failed", delivery_id=str(did), error_type=type(check_exc).__name__)
        pending = False
    if pending:
        restored = await _move_status(request, did, ws, DeliveryStatus.awaiting_approval, DeliveryStatus.triaging)
        log.error("decision_resume_failed", delivery_id=str(did), error_type=error_type, restored=restored)
        if isinstance(exc, NotAwaitingApproval):
            raise HTTPException(409, "not_awaiting_approval")
        raise HTTPException(500, "resume_failed")
    try:
        status = DeliveryStatus(await runner.run_triage(did))
    except Exception as conv_exc:
        failed = await _move_status(request, did, ws, DeliveryStatus.failed, DeliveryStatus.triaging)
        log.error(
            "decision_converge_failed",
            delivery_id=str(did),
            error_type=error_type,
            converge_error_type=type(conv_exc).__name__,
            marked_failed=failed,
        )
        raise HTTPException(500, "resume_failed") from None
    log.warning("decision_converged_after_failure", delivery_id=str(did), error_type=error_type, status=status.value)
    if status is DeliveryStatus.awaiting_approval:
        # Final review M-5: the thread is still waiting, so this decision was NOT applied (the row is back in
        # awaiting_approval via run_triage, so the client can decide again). Never answer 200 here.
        await _move_status(request, did, ws, DeliveryStatus.awaiting_approval, DeliveryStatus.triaging)
        raise HTTPException(500, "resume_failed")
    if isinstance(exc, NotAwaitingApproval):  # this request's decision was not the one applied
        raise HTTPException(409, "not_awaiting_approval")
    return JSONResponse({"id": str(did), "status": status.value})
