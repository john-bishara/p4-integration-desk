"""Webhook gateway: verify -> Redis SETNX dedup -> store -> enqueue -> 202.

Store = one durable write before the 202. With `WEBHOOK_OUTBOX_DIR` set (DECISIONS #69) that write is a local fsync'd
outbox entry (`api/outbox.py`) and the Postgres insert commits with `synchronous_commit` off for that one transaction;
a synchronous commit after the response confirms the row and discards the entry, and pending entries are replayed.
Unset, the insert's own synchronous commit is the durable write, as before.

Headers are stored with signature headers as `<present>` and any credential-named header (`authorization`, `cookie`,
`x-api-key`, `proxy-authorization`, ...) as `<redacted>` (L-7). Unsigned bodies are stored cut to
`unsigned_body_max_bytes` (8 KB; M-2) and the worker deletes them after `unsigned_retention_days`.

GitHub signs only the body: a signed GitHub body already accepted in the last 24 h under another `X-GitHub-Delivery`
is answered `duplicate` (L-2 / M-1; `GITHUB_BODY_DEDUPE=0` turns it off).

Posts whose signature fails are still stored and triaged (for diagnosis), but only up to
`webhook_invalid_sig_limit` per `webhook_invalid_sig_window_s` per (workspace, provider): past that they get 429
`rate_limited` with Retry-After and are neither stored nor enqueued. Valid posts never touch that counter. If Redis
cannot be reached for the count, an invalid post gets 503 `rate_limit_unavailable` (fail closed).
"""

import hashlib
import json
import math
import re
import time
import uuid
from collections.abc import Awaitable
from typing import Annotated, Any

import structlog
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.background import BackgroundTask

from p4desk.api.deps import get_arq, get_redis, get_session, get_settings_dep
from p4desk.api.outbox import Outbox, OutboxEntry
from p4desk.core import ops_settings, ratelimit
from p4desk.core.config import Settings
from p4desk.core.logging import bind_correlation_id
from p4desk.core.masking import is_sensitive_header_name, mask_secrets
from p4desk.core.security import VerifyResult, verify_github, verify_stripe
from p4desk.db.models import Provider, WebhookDelivery
from p4desk.db.repositories import get_workspace_secret, insert_delivery_id

router = APIRouter(prefix="/api/v1/webhooks")
log = structlog.get_logger(__name__)

_CID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_BODY = 1_048_576
DEDUP_TTL_S = 86400
_SIGNATURE_HEADERS = {"stripe-signature", "x-hub-signature-256", "x-hub-signature"}
_SECRET_HEADERS = {"authorization", "cookie"}


class _TooLarge(Exception):
    pass


SECRET_CACHE_MAX = 4096
SECRET_CACHE_SWEEP_S = 1.0  # expired entries are swept on access at most this often (a sweep is O(entries))
_Cache = dict[tuple[uuid.UUID, Provider], tuple[str, float]]


async def _workspace_secret(
    request: Request, session: AsyncSession, ws_id: uuid.UUID, prov: Provider, fernet_key: str, *, fresh: bool = False
) -> tuple[str | None, bool]:
    """(secret, from_cache). Decrypted secrets are kept per app for `WEBHOOK_SECRET_CACHE_TTL_S` (default 30 s,
    0 = off) to save a DB round trip and a Fernet decrypt per post. Misses (unknown workspace or provider) are
    never cached, and expired entries are swept on access. `fresh=True` bypasses the cache and refreshes it (used
    when a cached secret fails to verify, so a NEW secret works on its first post). A cached secret that still
    verifies is not re-read: after a rotation the OLD secret keeps verifying in each process for up to the TTL.
    Raises InvalidToken/ValueError like `get_workspace_secret`."""
    ttl = ops_settings.webhook_secret_cache_ttl_s()
    cache: _Cache | None = getattr(request.app.state, "webhook_secret_cache", None)
    if cache is None:
        cache = {}
        request.app.state.webhook_secret_cache = cache
    key = (ws_id, prov)
    now = time.monotonic()
    if now >= getattr(request.app.state, "webhook_secret_cache_sweep_at", 0.0):  # expired secrets leave memory
        for k in [k for k, (_, exp) in cache.items() if exp <= now]:
            cache.pop(k, None)
        request.app.state.webhook_secret_cache_sweep_at = now + SECRET_CACHE_SWEEP_S
    if ttl > 0 and not fresh:
        hit = cache.get(key)
        if hit is not None and hit[1] > now:
            return hit[0], True
    secret = await get_workspace_secret(session, ws_id, prov, fernet_key)
    if secret is None or ttl <= 0:
        cache.pop(key, None)
        return secret, False
    if len(cache) >= SECRET_CACHE_MAX:
        for k in [k for k, (_, exp) in cache.items() if exp <= now] or list(cache)[: SECRET_CACHE_MAX // 2]:
            cache.pop(k, None)
    cache[key] = (secret, now + ttl)
    return secret, False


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
        if k.startswith("x-p4-"):
            continue
        if k in _SIGNATURE_HEADERS or k in _SECRET_HEADERS:
            out[k] = "<present>"
        elif is_sensitive_header_name(k):  # L-7: x-api-key, proxy-authorization, x-auth-token, ...
            out[k] = "<redacted>"
        else:
            out[k] = v
    return out


TRUNCATION_NOTE = "unsigned body cut for storage (M-2); the rest was not kept"


def stored_unsigned_payload(body: bytes, payload: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """What is stored for a post whose signature failed: the parsed payload when the body is at most `max_bytes`,
    else a stand-in with the first `max_bytes` bytes as masked text, the original size and a note (M-2)."""
    if max_bytes <= 0 or len(body) <= max_bytes:
        return payload
    head = body[:max_bytes].decode("utf-8", errors="replace").replace("\x00", "")
    return {
        "p4_truncated": True,
        "p4_original_bytes": len(body),
        "p4_note": TRUNCATION_NOTE,
        "head": mask_secrets(head),
    }


async def _record_processing_ms(
    sessionmaker: async_sessionmaker[AsyncSession],
    delivery_id: uuid.UUID,
    processing_ms: int,
    outbox: Outbox | None = None,
) -> None:
    """After the response. With the outbox on, this is also the confirmation: a synchronous commit that updated
    the row (rowcount 1) returns only once Postgres' WAL is flushed past it, so the earlier asynchronous insert is
    on disk and the outbox entry can go. Rowcount 0 (the row was lost) or an error leaves the entry for replay."""
    try:
        async with sessionmaker() as s:
            # updated_at kept explicitly (the column's onupdate would bump it): it is the worker's claim token
            # (DECISIONS #60), and this write lands after the 202, often after a job has claimed the row.
            stmt = update(WebhookDelivery).where(WebhookDelivery.id == delivery_id)
            res = await s.execute(stmt.values(processing_ms=processing_ms, updated_at=WebhookDelivery.updated_at))
            await s.commit()
        if outbox is not None and getattr(res, "rowcount", 0) == 1:
            await outbox.discard(delivery_id)
    except Exception as exc:
        log.warning("processing_ms_update_failed", error_type=type(exc).__name__)


async def _row_exists(session: AsyncSession, ws_id: uuid.UUID, prov: Provider, ext: str) -> bool:
    q = select(WebhookDelivery.id).where(
        WebhookDelivery.workspace_id == ws_id,
        WebhookDelivery.provider == prov,
        WebhookDelivery.external_delivery_id == ext,
    )
    return (await session.execute(q)).first() is not None


async def _delete_row(session: AsyncSession, delivery_id: uuid.UUID) -> None:
    await session.execute(delete(WebhookDelivery).where(WebhookDelivery.id == delivery_id))
    await session.commit()


async def _guarded(op: Awaitable[Any], name: str) -> None:
    try:
        await op
    except Exception as exc:
        log.error("cleanup_failed", step=name, error_type=type(exc).__name__)


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def _parse_float(text: str) -> float:
    f = float(text)
    if math.isinf(f):
        raise ValueError("float overflow")
    return f


def _has_nul(v: Any) -> bool:
    """True for strings Postgres JSONB/UTF-8 cannot store: NUL or lone surrogates."""
    if isinstance(v, str):
        if "\x00" in v:
            return True
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            return True
        return False
    if isinstance(v, dict):
        return any(_has_nul(k) or _has_nul(x) for k, x in v.items())
    if isinstance(v, list):
        return any(_has_nul(x) for x in v)
    return False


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
    supplied = request.headers.get("x-correlation-id")
    cid = bind_correlation_id(supplied if supplied and _CID_RE.fullmatch(supplied) else None)
    if arq is None:
        return JSONResponse({"error": "queue_unavailable"}, status_code=503, headers={"X-Correlation-Id": cid})

    def reply(
        status: int, body: dict[str, Any], bg: BackgroundTask | None = None, extra: dict[str, str] | None = None
    ) -> JSONResponse:
        return JSONResponse(body, status_code=status, headers={"X-Correlation-Id": cid, **(extra or {})}, background=bg)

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

    def verify(secret: str) -> VerifyResult:
        if prov is Provider.stripe:
            return verify_stripe(
                body, request.headers.get("stripe-signature"), secret, int(time.time()), settings.hmac_tolerance_s
            )
        return verify_github(body, request.headers.get("x-hub-signature-256"), secret)

    try:
        secret, cached = await _workspace_secret(request, session, ws_id, prov, settings.fernet_key)
        result = verify(secret) if secret is not None else None
        if result is not None and not result.ok and cached:  # maybe rotated since it was cached: re-read once
            secret, _ = await _workspace_secret(request, session, ws_id, prov, settings.fernet_key, fresh=True)
            result = verify(secret) if secret is not None else None
    except (InvalidToken, ValueError):
        log.error("secret_decrypt_failed", workspace_id=str(ws_id))
        return reply(500, {"error": "server_misconfigured"})
    if result is None:
        return reply(404, {"error": "not_found"})

    if not result.ok:  # valid posts never reach this counter
        window = settings.webhook_invalid_sig_window_s
        try:
            n, wait = await ratelimit.hit(redis, f"ratelimit:badsig:{ws_id}:{prov.value}", window)
        except (RedisError, OSError) as exc:
            log.error("badsig_rate_limit_unavailable", error_type=type(exc).__name__)
            return reply(503, {"error": "rate_limit_unavailable"})
        if n > settings.webhook_invalid_sig_limit:
            log.warning("badsig_rate_limited", workspace_id=str(ws_id), provider=prov.value)
            return reply(429, {"error": "rate_limited"}, extra={"Retry-After": str(wait)})

    try:
        payload = json.loads(body, parse_constant=_reject_constant, parse_float=_parse_float)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return reply(400, {"error": "invalid_json"})
    try:
        unsafe = not isinstance(payload, dict) or _has_nul(payload)
    except RecursionError:
        unsafe = True
    if unsafe:
        return reply(400, {"error": "invalid_json"})

    if prov is Provider.stripe:
        ext = payload.get("id")
    else:
        ext = request.headers.get("x-github-delivery")
    if not isinstance(ext, str) or not ext:
        return reply(400, {"error": "missing_event_id"})

    headers = _sanitise_headers(request)
    if not result.ok:
        payload = stored_unsigned_payload(body, payload, settings.unsigned_body_max_bytes)
    store_ext = ext
    key = f"dedup:{ws_id}:{prov.value}:{ext}"
    owns_key = False
    body_key: str | None = None
    if result.ok and prov is Provider.github and ops_settings.github_body_dedupe():
        body_key = f"dedupbody:{ws_id}:{prov.value}:{hashlib.sha256(body).hexdigest()}"
    owns_body_key = False
    done = False
    outbox: Outbox | None = getattr(request.app.state, "outbox", None)
    new_id = uuid.uuid4()  # chosen here so the outbox entry and the row share it
    delivery_id: uuid.UUID | None = new_id
    staged: uuid.UUID | None = None  # id of our outbox entry while it must go if we end without a 2xx

    async def unstage() -> None:
        nonlocal staged
        if outbox is not None and staged is not None:
            staged_id, staged = staged, None
            await _guarded(outbox.discard(staged_id), "outbox_discard")

    try:
        if result.ok:
            if await redis.set(key, "1", nx=True, ex=DEDUP_TTL_S):
                owns_key = True
            elif await _row_exists(session, ws_id, prov, ext):
                done = True
                return reply(202, {"status": "duplicate"})
            # else: stale key (failed compensation); fall through, ON CONFLICT still guards the race
            if body_key is not None:
                # The same signed body under another delivery id is a replay (only the body is signed). The key
                # holds the first delivery id; a post that repeats THAT id is left to the id dedup above.
                if await redis.set(body_key, ext, nx=True, ex=DEDUP_TTL_S):
                    owns_body_key = True
                else:
                    first = await redis.get(body_key)
                    first_ext = first.decode() if isinstance(first, bytes) else first
                    if first_ext != ext:
                        log.warning("github_body_replay", workspace_id=str(ws_id))
                        if owns_key:
                            owns_key = False
                            await _guarded(redis.delete(key), "dedup_release")
                        done = True
                        return reply(202, {"status": "duplicate"})
        else:
            # Unverified requests must never claim the real id (pre-claim attack): unique synthetic id, no SETNX.
            store_ext = f"unverified:{ext}:{uuid.uuid4().hex}"
            headers["x-p4-claimed-delivery-id"] = ext

        if outbox is not None:
            entry = OutboxEntry(
                id=new_id,
                workspace_id=ws_id,
                provider=prov.value,
                external_delivery_id=store_ext,
                signature_valid=result.ok,
                signature_reason=result.reason,
                headers=headers,
                payload=payload,
                http_status=202 if result.ok else 401,
                correlation_id=cid,
            )
            try:
                stored = await outbox.put(entry)  # returns once fsync'd: from here the delivery survives a crash
            except Exception as exc:
                log.error("outbox_write_failed", error_type=type(exc).__name__)
                return reply(503, {"error": "outbox_unavailable"})
            if stored:
                staged = entry.id
                # The outbox entry is the durable copy, so this one transaction need not wait for Postgres' WAL
                # fsync. SET LOCAL ends with the transaction; the pooled connection is back to synchronous commits.
                await session.execute(text("SET LOCAL synchronous_commit = off"))
            # else: the same (workspace, id) is pending in the outbox, possibly for a request still in flight that
            # may yet fail and discard it, so it is no ground for a 202. Fall back to the old path: a synchronous
            # insert, which waits on that request's row and answers `duplicate` only if a row really exists.
        try:
            delivery_id = await insert_delivery_id(
                session,
                id=new_id,
                workspace_id=ws_id,
                provider=prov,
                external_delivery_id=store_ext,
                signature_valid=result.ok,
                signature_reason=result.reason,
                headers=headers,
                payload=payload,
                http_status=202 if result.ok else 401,
                processing_ms=None,
            )
            await session.commit()
        except Exception:
            await _guarded(session.rollback(), "rollback")
            raise
        if delivery_id is None:
            done = True
            await unstage()  # the database already has this delivery
            return reply(202, {"status": "duplicate"})

        did = str(delivery_id)
        try:
            await arq.enqueue_job("triage_delivery", did, cid, _job_id=did)  # worker logs under the same cid
        except Exception as exc:
            log.error("enqueue_failed", delivery_id=did, error_type=type(exc).__name__)
            if owns_key:  # release the key first, then undo the row; each step guarded on its own
                owns_key = False
                await _guarded(redis.delete(key), "dedup_release")
            if owns_body_key and body_key is not None:
                owns_body_key = False
                await _guarded(redis.delete(body_key), "dedup_body_release")
            await _guarded(_delete_row(session, delivery_id), "row_cleanup")
            await unstage()  # a 503 must not be replayed into a row later
            return reply(503, {"error": "queue_unavailable"})
        done = True
    finally:
        if owns_key and not done:  # exception or cancellation before a durable outcome
            await _guarded(redis.delete(key), "dedup_release")
        if owns_body_key and body_key is not None and not done:
            await _guarded(redis.delete(body_key), "dedup_body_release")
        if not done:
            await unstage()

    # receipt -> just before the response; persisted by a background task after the ack is sent
    processing_ms = int(round((time.perf_counter() - started) * 1000))
    bg = BackgroundTask(_record_processing_ms, request.app.state.sessionmaker, delivery_id, processing_ms, outbox)
    log.info("webhook_accepted", delivery_id=did, provider=prov.value, signature_valid=result.ok)
    if result.ok:
        return reply(202, {"status": "queued", "delivery_id": did}, bg)
    return reply(401, {"error": result.reason, "delivery_id": did}, bg)
