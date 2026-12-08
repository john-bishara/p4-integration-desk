import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from p4desk.core.enums import Role


class Provider(StrEnum):
    stripe = "stripe"
    github = "github"


class DeliveryStatus(StrEnum):
    queued = "queued"
    triaging = "triaging"
    awaiting_approval = "awaiting_approval"
    escalated = "escalated"
    resolved = "resolved"
    failed = "failed"
    healthy = "healthy"  # signed, no failure signal: never triaged (worker short-circuit, migration 0004)


def _enum(e: type[StrEnum], name: str) -> pg.ENUM:
    return pg.ENUM(e, name=name, create_type=False, values_callable=lambda x: [m.value for m in x])


class Base(DeclarativeBase):
    pass


class Workspace(Base):
    __tablename__ = "workspaces"
    id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String)
    webhook_secrets_enc: Mapped[dict[str, str]] = mapped_column(pg.JSONB, default=dict, server_default=text("'{}'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    email: Mapped[str] = mapped_column(String, unique=True)
    password_hash: Mapped[str] = mapped_column(String)
    role: Mapped[Role] = mapped_column(_enum(Role, "role"))


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (UniqueConstraint("workspace_id", "external_delivery_id", name="uq_delivery_ws_external"),)
    id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"))
    provider: Mapped[Provider] = mapped_column(_enum(Provider, "provider"))
    external_delivery_id: Mapped[str] = mapped_column(String)
    signature_valid: Mapped[bool] = mapped_column(Boolean)
    signature_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    headers: Mapped[dict[str, Any]] = mapped_column(pg.JSONB, default=dict, server_default=text("'{}'"))
    payload: Mapped[dict[str, Any]] = mapped_column(pg.JSONB, default=dict, server_default=text("'{}'"))
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    processing_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[DeliveryStatus] = mapped_column(
        _enum(DeliveryStatus, "delivery_status"), default=DeliveryStatus.queued, server_default="queued"
    )
    langfuse_trace_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class RunbookChunk(Base):
    __tablename__ = "runbook_chunks"
    __table_args__ = (
        Index(
            "ix_runbook_chunks_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("ix_runbook_chunks_tsv", "tsv", postgresql_using="gin"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String)
    doc_title: Mapped[str] = mapped_column(String)
    cause: Mapped[str | None] = mapped_column(String, nullable=True)
    content: Mapped[str] = mapped_column(Text)
    embedding: Mapped[Any] = mapped_column(Vector(384))
    tsv: Mapped[Any] = mapped_column(
        pg.TSVECTOR, Computed("to_tsvector('simple', doc_title || ' ' || content)", persisted=True), nullable=True
    )


class IncidentResolution(Base):
    __tablename__ = "incident_resolutions"
    id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    delivery_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("webhook_deliveries.id"), unique=True)
    root_cause_code: Mapped[str] = mapped_column(String)
    confidence: Mapped[float] = mapped_column(Float)
    evidence_citations: Mapped[list[Any]] = mapped_column(pg.JSONB, default=list, server_default=text("'[]'"))
    drafted_reply: Mapped[str] = mapped_column(Text, default="", server_default="")
    escalation_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision: Mapped[str | None] = mapped_column(String, nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)  # approve or reject
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
