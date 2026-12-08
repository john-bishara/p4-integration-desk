"""initial schema

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql as pg

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

PROVIDER = pg.ENUM("stripe", "github", name="provider", create_type=False)
STATUS = pg.ENUM(
    "queued",
    "triaging",
    "awaiting_approval",
    "escalated",
    "resolved",
    "failed",
    name="delivery_status",
    create_type=False,
)
ROLE = pg.ENUM("admin", "engineer", "viewer", name="role", create_type=False)


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    PROVIDER.create(op.get_bind(), checkfirst=True)
    STATUS.create(op.get_bind(), checkfirst=True)
    ROLE.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "workspaces",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String, nullable=False),
        sa.Column("webhook_secrets_enc", pg.JSONB, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "users",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", pg.UUID(as_uuid=True), sa.ForeignKey("workspaces.id"), nullable=False),
        sa.Column("email", sa.String, nullable=False, unique=True),
        sa.Column("password_hash", sa.String, nullable=False),
        sa.Column("role", ROLE, nullable=False),
    )
    op.create_table(
        "webhook_deliveries",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", pg.UUID(as_uuid=True), sa.ForeignKey("workspaces.id"), nullable=False),
        sa.Column("provider", PROVIDER, nullable=False),
        sa.Column("external_delivery_id", sa.String, nullable=False),
        sa.Column("signature_valid", sa.Boolean, nullable=False),
        sa.Column("signature_reason", sa.Text, nullable=True),
        sa.Column("headers", pg.JSONB, nullable=False, server_default="{}"),
        sa.Column("payload", pg.JSONB, nullable=False, server_default="{}"),
        sa.Column("http_status", sa.Integer, nullable=True),
        sa.Column("processing_ms", sa.Integer, nullable=True),
        sa.Column("status", STATUS, nullable=False, server_default="queued"),
        sa.Column("langfuse_trace_id", sa.String, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("workspace_id", "external_delivery_id", name="uq_delivery_ws_external"),
    )
    op.create_table(
        "runbook_chunks",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("provider", sa.String, nullable=False),
        sa.Column("doc_title", sa.String, nullable=False),
        sa.Column("cause", sa.String, nullable=True),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("embedding", Vector(384), nullable=False),
        sa.Column(
            "tsv",
            pg.TSVECTOR,
            sa.Computed("to_tsvector('simple', doc_title || ' ' || content)", persisted=True),
        ),
    )
    op.execute("CREATE INDEX ix_runbook_chunks_embedding ON runbook_chunks USING hnsw (embedding vector_cosine_ops)")
    op.execute("CREATE INDEX ix_runbook_chunks_tsv ON runbook_chunks USING gin (tsv)")
    op.create_table(
        "incident_resolutions",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "delivery_id", pg.UUID(as_uuid=True), sa.ForeignKey("webhook_deliveries.id"), nullable=False, unique=True
        ),
        sa.Column("root_cause_code", sa.String, nullable=False),
        sa.Column("confidence", sa.Float, nullable=False),
        sa.Column("evidence_citations", pg.JSONB, nullable=False, server_default="[]"),
        sa.Column("drafted_reply", sa.Text, nullable=False, server_default=""),
        sa.Column("escalation_note", sa.Text, nullable=True),
        sa.Column("decision", sa.String, nullable=True),
        sa.Column("approved_by", pg.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    for t in ("incident_resolutions", "runbook_chunks", "webhook_deliveries", "users", "workspaces"):
        op.drop_table(t)
    for e in ("role", "delivery_status", "provider"):
        op.execute(f"DROP TYPE IF EXISTS {e}")
