"""Redis lock names shared by the API and the worker."""

import uuid

DECISION_LOCK_TTL_S = 60


def decision_lock_key(delivery_id: uuid.UUID | str) -> str:
    """Held by `POST /incidents/{id}/decision` while a decision is applied; the worker backs off while it exists."""
    return f"decision:{delivery_id}"
