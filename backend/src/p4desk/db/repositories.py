import uuid
from collections.abc import Collection
from typing import Any

from cryptography.fernet import Fernet
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.core.enums import Role
from p4desk.db.models import DeliveryStatus, IncidentResolution, Provider, User, WebhookDelivery, Workspace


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
        .on_conflict_do_nothing(index_elements=["workspace_id", "external_delivery_id"])
        .returning(WebhookDelivery.id)
    )
    new_id = (await s.execute(stmt)).scalar_one_or_none()
    if new_id is None:
        return None
    return await s.get(WebhookDelivery, new_id, populate_existing=True)


async def insert_delivery_id(s: AsyncSession, **fields: Any) -> uuid.UUID | None:
    """Like `insert_delivery` but returns only the new id (no reload: one round trip fewer on the ack path).
    None on a (workspace_id, external_delivery_id) conflict."""
    fields.setdefault("id", uuid.uuid4())
    stmt = (
        pg_insert(WebhookDelivery)
        .values(**fields)
        .on_conflict_do_nothing(index_elements=["workspace_id", "external_delivery_id"])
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
