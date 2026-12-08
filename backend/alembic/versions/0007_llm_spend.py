"""llm_spend: the daily live-triage spend ledger (M-1), one row per (UTC day, scope)

Revision ID: 0007
Revises: 0006

scope is "global" or "ws:<workspace uuid>". `spent_usd` holds reservations (worst case, taken before a Claude call)
settled down to the metered cost afterwards.
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_spend",
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("scope", sa.String, primary_key=True),
        sa.Column("spent_usd", sa.Numeric(14, 6), nullable=False, server_default="0"),
        sa.Column("calls", sa.Integer, nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_table("llm_spend")
