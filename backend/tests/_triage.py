"""Shared helpers for the triage-graph tests (not a test module)."""

from __future__ import annotations

import uuid
from typing import Any

from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.agent.state import TriageState
from p4desk.db.models import Provider
from p4desk.db.repositories import create_workspace, insert_delivery

KEY = Fernet.generate_key().decode()


async def make_delivery(
    s: AsyncSession,
    *,
    provider: Provider = Provider.github,
    signature_valid: bool = True,
    signature_reason: str | None = "ok",
    headers: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    http_status: int | None = 200,
) -> uuid.UUID:
    ws = await create_workspace(s, f"w{uuid.uuid4().hex[:6]}", {provider.value: "x"}, KEY)
    d = await insert_delivery(
        s,
        workspace_id=ws.id,
        provider=provider,
        external_delivery_id=f"evt_{uuid.uuid4().hex}",
        signature_valid=signature_valid,
        signature_reason=signature_reason,
        headers=headers or {},
        payload=payload or {"id": "x"},
        http_status=http_status,
    )
    assert d is not None
    await s.commit()
    return d.id


class FixedClassifier:
    """Fake classifier returning one verdict; counts calls."""

    def __init__(self, root_cause: str = "rate_limited", confidence: str = "high") -> None:
        self.verdict = {
            "root_cause": root_cause,
            "confidence": confidence,
            "evidence": [{"tool": "provider_inspector", "fact": "upstream status 429"}],
            "customer_reply": "Please slow down and retry after the Retry-After interval.",
            "escalation_note": "fake classifier",
        }
        self.calls = 0

    async def classify(self, state: TriageState) -> dict[str, Any]:
        self.calls += 1
        return dict(self.verdict)
