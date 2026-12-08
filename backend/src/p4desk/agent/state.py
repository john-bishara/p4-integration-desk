"""Triage graph state. Checkpointed to Postgres and reloaded by a fresh process: plain JSON values only."""

from typing import Any, Literal, TypedDict


class TriageState(TypedDict, total=False):
    delivery_id: str
    correlation_id: str
    workspace_id: str  # set by extract; the live-triage spend ledger charges it (never shown to the classifier)
    facts: dict[str, Any]
    gate_signals: dict[str, Any]  # gate-only inputs (nodes.gate_signals); never shown to the classifier
    query: str
    citations: list[dict[str, Any]]  # chunk_id, doc_title, cause, score (+ excerpt: our own runbook text)
    diagnostics: dict[str, Any]
    verdict: dict[str, Any]  # root_cause, confidence, evidence, customer_reply, escalation_note
    classified_by: str | None  # set in code by the classifier ("claude"); None: rules or unstamped
    reply_flags: list[str]  # draft-reply checks that failed (L-13); any flag keeps the verdict out of approval
    confidence: float
    route: Literal["escalate", "approve"]
    decision: dict[str, Any] | None
    final_status: str
