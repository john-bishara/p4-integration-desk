import uuid
from collections.abc import Collection
from datetime import datetime
from typing import Any

from cryptography.fernet import Fernet
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.core.enums import Role
from p4desk.db.models import DeliveryStatus, IncidentResolution, Provider, User, WebhookDelivery, Workspace

# The dedup key of webhook_deliveries (uq_delivery_ws_provider_external, migration 0005)
DELIVERY_CONFLICT_KEY = ["workspace_id", "provider", "external_delivery_id"]


async def create_workspace(s: AsyncSession, name: str, secrets: dict[str, str], fernet_key: str) -> Workspace:
    f = Fernet(fernet_key)
    enc = {k: f.encrypt(v.encode()).decode() for k, v in secrets.items()}
    ws = Workspace(name=name, webhook_secrets_enc=enc)
    s.add(ws)
    await s.flush()
    return ws


async def create_user(s: AsyncSession, workspace_id: uuid.UUID, email: str, password_hash: str, role: Role) -> User:
    """E-mails are stored lower-cased (login looks them up lower-cased)."""
    user = User(workspace_id=workspace_id, email=email.strip().lower(), password_hash=password_hash, role=role)
    s.add(user)
    await s.flush()
    return user


async def bump_token_version(s: AsyncSession, user_id: uuid.UUID) -> None:
    """Every token issued to the user so far stops working (logout, password change; L-5). Caller commits."""
    await s.execute(update(User).where(User.id == user_id).values(token_version=User.token_version + 1))


async def set_password(s: AsyncSession, user_id: uuid.UUID, password_hash: str) -> bool:
    """Store a new password hash and revoke the user's tokens. False if no such user. Caller commits."""
    stmt = (
        update(User).where(User.id == user_id).values(password_hash=password_hash, token_version=User.token_version + 1)
    )
    result = await s.execute(stmt)
    return bool(getattr(result, "rowcount", 0))


async def get_workspace_secret(
    s: AsyncSession, workspace_id: uuid.UUID, provider: Provider, fernet_key: str
) -> str | None:
    ws = await s.get(Workspace, workspace_id)
    if ws is None:
        return None
    token = ws.webhook_secrets_enc.get(Provider(provider).value)
    if token is None:
        return None
    return Fernet(fernet_key).decrypt(token.encode()).decode()


async def insert_delivery(s: AsyncSession, **fields: Any) -> WebhookDelivery | None:
    fields.setdefault("id", uuid.uuid4())
    stmt = (
        pg_insert(WebhookDelivery)
        .values(**fields)
        .on_conflict_do_nothing(index_elements=DELIVERY_CONFLICT_KEY)
        .returning(WebhookDelivery.id)
    )
    new_id = (await s.execute(stmt)).scalar_one_or_none()
    if new_id is None:
        return None
    return await s.get(WebhookDelivery, new_id, populate_existing=True)


async def insert_delivery_id(s: AsyncSession, **fields: Any) -> uuid.UUID | None:
    """Like `insert_delivery` but returns only the new id (no reload: one round trip fewer on the ack path).
    None on a (workspace_id, provider, external_delivery_id) conflict."""
    fields.setdefault("id", uuid.uuid4())
    stmt = (
        pg_insert(WebhookDelivery)
        .values(**fields)
        .on_conflict_do_nothing(index_elements=DELIVERY_CONFLICT_KEY)
        .returning(WebhookDelivery.id)
    )
    new_id: uuid.UUID | None = (await s.execute(stmt)).scalar_one_or_none()
    return new_id


async def set_delivery_status(s: AsyncSession, delivery_id: uuid.UUID, status: DeliveryStatus) -> None:
    stmt = update(WebhookDelivery).where(WebhookDelivery.id == delivery_id)
    await s.execute(stmt.values(status=status, updated_at=func.now()))


async def set_delivery_status_if(
    s: AsyncSession, delivery_id: uuid.UUID, status: DeliveryStatus, expected: Collection[DeliveryStatus]
) -> bool:
    """Compare-and-set: change the status only if the row is currently in one of `expected`."""
    stmt = (
        update(WebhookDelivery)
        .where(WebhookDelivery.id == delivery_id, WebhookDelivery.status.in_(list(expected)))
        .values(status=status, updated_at=func.now())
    )
    result = await s.execute(stmt)
    return bool(getattr(result, "rowcount", 0))


async def set_delivery_trace_id(s: AsyncSession, delivery_id: uuid.UUID, trace_id: str) -> None:
    """Record the Langfuse trace of the delivery's latest triage run (status and updated_at are left alone)."""
    stmt = update(WebhookDelivery).where(WebhookDelivery.id == delivery_id)
    # updated_at kept explicitly (the column's onupdate would bump it): it is the worker's claim token (DECISIONS #60)
    await s.execute(stmt.values(langfuse_trace_id=trace_id, updated_at=WebhookDelivery.updated_at))


async def get_delivery(s: AsyncSession, delivery_id: uuid.UUID) -> WebhookDelivery | None:
    return await s.get(WebhookDelivery, delivery_id, populate_existing=True)


async def upsert_resolution(s: AsyncSession, delivery_id: uuid.UUID, **fields: Any) -> IncidentResolution:
    stmt = (
        pg_insert(IncidentResolution)
        .values(id=uuid.uuid4(), delivery_id=delivery_id, **fields)
        .on_conflict_do_update(index_elements=["delivery_id"], set_=fields)
        .returning(IncidentResolution.id)
    )
    rid = (await s.execute(stmt)).scalar_one()
    res = await s.get(IncidentResolution, rid, populate_existing=True)
    assert res is not None
    return res


async def list_incidents(
    s: AsyncSession, workspace_id: uuid.UUID | None = None, limit: int = 50
) -> list[WebhookDelivery]:
    q = select(WebhookDelivery).order_by(WebhookDelivery.created_at.desc()).limit(limit)
    if workspace_id is not None:
        q = q.where(WebhookDelivery.workspace_id == workspace_id)
    return list((await s.execute(q)).scalars().all())


# ---- retention of unsigned deliveries (M-2) ----

UNSIGNED_PURGE_BATCH = 1000
_PURGEABLE = (DeliveryStatus.escalated, DeliveryStatus.resolved, DeliveryStatus.failed, DeliveryStatus.healthy)
_CHECKPOINT_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")  # langgraph's, keyed by thread_id


async def purge_unsigned(s: AsyncSession, *, older_than: datetime | None, keep_newest: int | None) -> int:
    """Delete deliveries whose signature failed and whose triage is over (never queued, triaging or awaiting
    approval): those created before `older_than`, and those past the newest `keep_newest` such rows. Their
    resolutions and graph checkpoints go with them. At most UNSIGNED_PURGE_BATCH rows per call; returns how many."""
    base = select(WebhookDelivery.id).where(
        WebhookDelivery.signature_valid.is_(False), WebhookDelivery.status.in_(list(_PURGEABLE))
    )
    ids: set[uuid.UUID] = set()
    if older_than is not None:
        q = base.where(WebhookDelivery.created_at < older_than).limit(UNSIGNED_PURGE_BATCH)
        ids.update((await s.execute(q)).scalars())
    if keep_newest is not None and len(ids) < UNSIGNED_PURGE_BATCH:
        q = base.order_by(WebhookDelivery.created_at.desc()).offset(keep_newest).limit(UNSIGNED_PURGE_BATCH)
        ids.update((await s.execute(q)).scalars())
    if not ids:
        return 0
    chosen = list(ids)[:UNSIGNED_PURGE_BATCH]
    await s.execute(delete(IncidentResolution).where(IncidentResolution.delivery_id.in_(chosen)))
    await s.execute(delete(WebhookDelivery).where(WebhookDelivery.id.in_(chosen)))
    threads = [str(i) for i in chosen]
    for table in _CHECKPOINT_TABLES:  # created by the checkpointer's setup(); absent on a database that never ran it
        if (await s.execute(text("SELECT to_regclass(:t)"), {"t": table})).scalar_one() is not None:
            await s.execute(text(f"DELETE FROM {table} WHERE thread_id = ANY(:ids)"), {"ids": threads})
    await s.commit()
    return len(chosen)
