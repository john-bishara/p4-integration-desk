"""Triage graph nodes. Each takes the state (plus injected deps) and returns a partial state update.

Event publishing, tracing spans and log lines are added by `graph._instrument`, so the node bodies stay pure
enough to unit-test. Payload text reaches the state only through `mask_secrets`.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from langgraph.types import interrupt
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.agent.causes import (
    DEFAULT_REPLY_URL_DOMAINS,
    check_reply,
    ground_evidence,
    normalise_verdict,
    verify_evidence,
)
from p4desk.agent.classifiers import CLASSIFIED_BY, Classifier
from p4desk.agent.confidence_gate import LLM_CLASSIFIERS, gate_decision, threshold_for, to_score
from p4desk.agent.mcp_client import Diagnostics
from p4desk.agent.state import TriageState
from p4desk.core.masking import mask_secrets
from p4desk.db.models import DeliveryStatus
from p4desk.db.repositories import get_delivery, set_delivery_status, upsert_resolution
from p4desk.mcp_servers.provider_inspector_server import safe_headers
from p4desk.rag.embedder import Embedder
from p4desk.rag.hybrid_rrf import hybrid_search

ERROR_SUMMARY_MAX = 300
CITATIONS_TOP = 3
EXCERPT_MAX = 600


def as_status(value: Any) -> int | None:
    """An HTTP status or None (same rule as the provider inspector: int, not bool, 100-599)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 599:
        return None
    return value


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)


def error_summary(payload: dict[str, Any]) -> str | None:
    parts = [f"{k}: {_text(payload[k])}" for k in ("error", "message") if payload.get(k) not in (None, "", {}, [])]
    if not parts:
        return None
    return mask_secrets("; ".join(parts))[:ERROR_SUMMARY_MAX]


GITHUB_SIGNATURE_HEADERS = ("x-hub-signature-256", "x-hub-signature")
GITHUB_HOOKSHOT_UA = "github-hookshot/"


def gate_signals(provider: str, headers: Any, payload: Any) -> dict[str, bool]:
    """Gate-only inputs for the GitHub 404 rule (confidence_gate, DECISIONS #66), from the raw stored headers and
    payload. Kept in their own state key, never in `facts`: the classifier's prompt must not change.

    - github_webhook: X-GitHub-Event AND a GitHub signature header AND a GitHub-Hookshot user agent (key presence;
      stored signature values are masked).
    - status_unparseable: `simulated_response_status` is present but not an HTTP status (extract then falls back
      to the ack status, so the upstream status is really unknown).
    - github_404_body: GitHub's REST error body for 404 (`message` "Not Found" or `status` "404", together with
      `documentation_url`).
    """
    h = {str(k).lower(): v for k, v in headers.items()} if isinstance(headers, dict) else {}
    p = payload if isinstance(payload, dict) else {}
    ua = h.get("user-agent")
    webhook = (
        provider == "github"
        and h.get("x-github-event") not in (None, "")
        and any(h.get(k) not in (None, "") for k in GITHUB_SIGNATURE_HEADERS)
        and isinstance(ua, str)
        and ua.lower().startswith(GITHUB_HOOKSHOT_UA)
    )
    not_found = isinstance(p.get("message"), str) and p["message"].strip().lower() == "not found"
    body_404 = "documentation_url" in p and (not_found or str(p.get("status")).strip() == "404")
    return {
        "github_webhook": bool(webhook),
        "status_unparseable": "simulated_response_status" in p and as_status(p["simulated_response_status"]) is None,
        "github_404_body": bool(body_404),
    }


async def extract(state: TriageState, *, session: AsyncSession) -> dict[str, Any]:
    d = await get_delivery(session, uuid.UUID(state["delivery_id"]))
    if d is None:
        raise LookupError("delivery not found")
    payload = d.payload if isinstance(d.payload, dict) else {}
    ack = as_status(d.http_status)
    simulated = as_status(payload.get("simulated_response_status"))
    facts: dict[str, Any] = {
        "provider": d.provider.value,
        "signature_valid": bool(d.signature_valid),
        "signature_reason": d.signature_reason,
        "ack_status": ack,
        "upstream_status": simulated if simulated is not None else ack,  # ruling R2
        "upstream_status_simulated": simulated is not None,
        "headers": safe_headers(d.headers if isinstance(d.headers, dict) else {}),
        "error_summary": error_summary(payload),
    }
    url = payload.get("endpoint_url")
    if isinstance(url, str) and not d.signature_valid:
        # Final review I-4: an unauthenticated post never chooses where the service sends a request.
        facts["endpoint_url_skipped"] = "unsigned"
    elif isinstance(url, str):
        masked = mask_secrets(url)[:2048]
        if masked == url:
            facts["endpoint_url"] = masked
        else:  # a URL carrying a secret is not probed; the masked form would be useless anyway
            facts["endpoint_url_skipped"] = "contained_secret"
    return {
        "facts": facts,
        "gate_signals": gate_signals(d.provider.value, d.headers, payload),
        "workspace_id": str(d.workspace_id),  # for the spend ledger only; not in `facts`, so not in the prompt
    }


def build_query(facts: dict[str, Any]) -> str:
    parts = [str(facts.get("provider") or "")]
    if facts.get("signature_valid") is False:
        parts.append("signature invalid")
        if facts.get("signature_reason"):
            parts.append(str(facts["signature_reason"]))
    if facts.get("upstream_status") is not None:
        parts.append(f"status {facts['upstream_status']}")
    parts.extend(f"{k} {v}" for k, v in (facts.get("headers") or {}).items() if k != "user-agent")
    if facts.get("error_summary"):
        parts.append(str(facts["error_summary"]))
    return " ".join(p for p in parts if p).strip()


class _PrecomputedEmbedder:
    """Hands hybrid_search a vector computed off the event loop."""

    def __init__(self, vec: list[float], dim: int) -> None:
        self._vec = vec
        self.dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vec for _ in texts]


async def retrieve(state: TriageState, *, session: AsyncSession, embedder: Embedder) -> dict[str, Any]:
    query = build_query(state.get("facts") or {})
    vec = (await asyncio.to_thread(embedder.embed, [query]))[0]  # real embedder is synchronous CPU work
    hits = await hybrid_search(session, _PrecomputedEmbedder(vec, embedder.dim), query, top_k=CITATIONS_TOP)
    citations = [
        {
            "chunk_id": h.chunk_id,
            "doc_title": h.doc_title,
            "cause": h.cause,
            "score": round(h.score, 6),
            "excerpt": h.content[:EXCERPT_MAX],
        }
        for h in hits[:CITATIONS_TOP]
    ]
    return {"query": query, "citations": citations}


async def diagnose_tools(state: TriageState, *, diagnostics: Diagnostics) -> dict[str, Any]:
    out: dict[str, Any] = {}
    errors: list[dict[str, str]] = []

    async def call(server: Any, tool: str, args: dict[str, Any]) -> None:
        try:
            result = await diagnostics.call(server, tool, args)
        except Exception as exc:  # recorded, never raised: diagnostics are optional evidence
            result = {"error": "tool_error", "error_type": type(exc).__name__}
        out[server] = result
        if isinstance(result, dict) and result.get("error"):  # probe results always carry "error" (None if ok)
            errors.append({"server": server, "error_type": str(result.get("error_type") or result["error"])})

    await call("provider_inspector", "inspect_delivery", {"delivery_id": state["delivery_id"]})
    url = (state.get("facts") or {}).get("endpoint_url")
    if isinstance(url, str):
        await call("net_probe", "probe_endpoint", {"url": url})
    out["errors"] = errors
    return {"diagnostics": out}


async def classify(
    state: TriageState,
    *,
    classifier: Classifier,
    reply_url_domains: tuple[str, ...] = DEFAULT_REPLY_URL_DOMAINS,
) -> dict[str, Any]:
    raw = await classifier.classify(state)
    stamp = raw.get(CLASSIFIED_BY)  # read, not popped: a wrapper may keep the raw dict for its own report
    verdict = normalise_verdict(raw)  # the verdict keeps its five keys; the stamp lives in the state
    diagnostics = state.get("diagnostics") or {}
    verdict = ground_evidence(verdict, diagnostics)
    if stamp in LLM_CLASSIFIERS:  # L-13: model-written evidence must quote a value the model was shown
        verdict = verify_evidence(verdict, {"facts": state.get("facts") or {}, "diagnostics": diagnostics})
    verdict, flags = check_reply(verdict, reply_url_domains)
    return {
        "verdict": verdict,
        "classified_by": stamp if isinstance(stamp, str) else None,
        "reply_flags": flags,
    }


async def gate_node(state: TriageState, *, threshold: float, llm_threshold: float) -> dict[str, Any]:
    """Approval bar per classifier, plus the GitHub API 404 rule (confidence_gate; DECISIONS #56-#57)."""
    verdict = state["verdict"]
    bar = threshold_for(state.get("classified_by"), threshold, llm_threshold)
    # gate_signals missing (a state checkpointed before they existed) -> {}: the strict reading of the 404 rule
    decision = gate_decision(
        verdict,
        bar,
        facts=state.get("facts") or {},
        signals=state.get("gate_signals") or {},
        reply_flags=state.get("reply_flags") or (),
    )
    update: dict[str, Any] = {"confidence": to_score(str(verdict.get("confidence"))), "route": decision.route}
    if decision.note:
        note = f"{decision.note} {verdict.get('escalation_note') or ''}".strip()
        update["verdict"] = {**verdict, "escalation_note": note}
    return update


async def await_approval(state: TriageState) -> dict[str, Any]:
    # Nothing before interrupt(): on resume this node re-runs from the top.
    value = interrupt({"delivery_id": state["delivery_id"], "verdict": state["verdict"]})
    return {"decision": value}


async def escalate(state: TriageState) -> dict[str, Any]:
    verdict = dict(state["verdict"])
    if not verdict.get("escalation_note"):
        verdict["escalation_note"] = (
            f"Escalated by the confidence gate: {verdict.get('root_cause')} at confidence "
            f"{verdict.get('confidence')} is below the approval threshold or needs a human."
        )
    return {"verdict": verdict, "decision": None}


def resolution_fields(state: TriageState | dict[str, Any]) -> dict[str, Any]:
    """The incident_resolutions columns for this state, before any decision is applied. Shared by finalize and
    the approval preview (`TriageRunner.proposal`), so the approver sees exactly what finalize would store."""
    verdict = state["verdict"]
    return {
        "root_cause_code": verdict["root_cause"],
        "confidence": float(state.get("confidence", 0.0)),
        "evidence_citations": [
            {k: c.get(k) for k in ("chunk_id", "doc_title", "cause", "score")} for c in state.get("citations") or []
        ]
        + list(verdict.get("evidence") or []),
        "drafted_reply": verdict.get("customer_reply") or "",
        "escalation_note": verdict.get("escalation_note") or None,
        "decision": None,
        "approved_by": None,
        "approved_at": None,
        "decided_by": None,
        "decided_at": None,
    }


async def finalize(state: TriageState, *, session: AsyncSession) -> dict[str, Any]:
    did = uuid.UUID(state["delivery_id"])
    decision = state.get("decision") if state.get("route") == "approve" else None
    fields = resolution_fields(state)
    if decision is not None:  # who decided is recorded for approve AND reject
        fields.update(decided_by=uuid.UUID(str(decision["user_id"])), decided_at=datetime.now(UTC))
    status = DeliveryStatus.escalated
    if decision is not None and decision.get("action") == "approve":
        status = DeliveryStatus.resolved
        fields.update(
            decision="approve",
            approved_by=fields["decided_by"],
            approved_at=fields["decided_at"],
            drafted_reply=decision.get("edited_reply") or fields["drafted_reply"],
        )
    elif decision is not None:
        fields["decision"] = "reject"
        fields["escalation_note"] = f"{fields['escalation_note'] or ''} Draft rejected by a reviewer.".strip()
    await upsert_resolution(session, did, **fields)
    await set_delivery_status(session, did, status)
    await session.commit()
    return {"final_status": status.value}


def summarize(name: str, update: dict[str, Any]) -> str:
    """A short, payload-free event summary."""
    if name == "extract":
        f = update.get("facts") or {}
        return (
            f"provider={f.get('provider')} signature_valid={f.get('signature_valid')} "
            f"upstream={f.get('upstream_status')}"
        )
    if name == "retrieve":
        return "citations=" + ",".join(str(c.get("cause")) for c in update.get("citations") or [])
    if name == "diagnose_tools":
        d = update.get("diagnostics") or {}
        return f"tools={','.join(k for k in d if k != 'errors')} errors={len(d.get('errors') or [])}"
    if name == "classify":
        v = update.get("verdict") or {}
        return f"{v.get('root_cause')} ({v.get('confidence')})"
    if name == "gate_node":
        return f"route={update.get('route')} confidence={update.get('confidence')}"
    if name == "await_approval":
        return f"decision={(update.get('decision') or {}).get('action')}"
    if name == "finalize":
        return f"status={update.get('final_status')}"
    return name
