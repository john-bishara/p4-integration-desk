"""delivery_status gains 'healthy' (worker short-circuit for signed deliveries with no failure signal)

Revision ID: 0004
Revises: 0003

Downgrade: Postgres cannot drop an enum value, so downgrade first moves any `healthy` row back to `escalated`
(what such a delivery ended as before the short-circuit existed, after triage) and recreates the type without it.
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_OLD = ("queued", "triaging", "awaiting_approval", "escalated", "resolved", "failed")


def upgrade() -> None:
    # Allowed inside a transaction on PG >= 12; the new value is not used in this transaction.
    op.execute("ALTER TYPE delivery_status ADD VALUE IF NOT EXISTS 'healthy'")


def downgrade() -> None:
    op.execute("UPDATE webhook_deliveries SET status = 'escalated' WHERE status = 'healthy'")
    op.execute("ALTER TYPE delivery_status RENAME TO delivery_status_old")
    values = ", ".join(f"'{v}'" for v in _OLD)
    op.execute(f"CREATE TYPE delivery_status AS ENUM ({values})")
    op.execute("ALTER TABLE webhook_deliveries ALTER COLUMN status DROP DEFAULT")
    op.execute(
        "ALTER TABLE webhook_deliveries ALTER COLUMN status TYPE delivery_status USING status::text::delivery_status"
    )
    op.execute("ALTER TABLE webhook_deliveries ALTER COLUMN status SET DEFAULT 'queued'")
    op.execute("DROP TYPE delivery_status_old")
