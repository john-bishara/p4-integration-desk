"""webhook_deliveries: the dedup key includes the provider (security review I-7)

Revision ID: 0005
Revises: 0004

Before: UNIQUE(workspace_id, external_delivery_id). A GitHub delivery whose `X-GitHub-Delivery` equals a later Stripe
event id made that Stripe event a silent "duplicate". The Redis dedup key already carried the provider.

Downgrade restores the old constraint; it fails if two providers now share an external id in one workspace.
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_delivery_ws_provider_external", "webhook_deliveries", ["workspace_id", "provider", "external_delivery_id"]
    )
    op.drop_constraint("uq_delivery_ws_external", "webhook_deliveries", type_="unique")


def downgrade() -> None:
    op.create_unique_constraint(
        "uq_delivery_ws_external", "webhook_deliveries", ["workspace_id", "external_delivery_id"]
    )
    op.drop_constraint("uq_delivery_ws_provider_external", "webhook_deliveries", type_="unique")
