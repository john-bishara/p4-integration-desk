"""Classifiers turn facts + diagnostics (+ runbook citations as context) into a verdict.

- `RulesClassifier`: deterministic rules; never invents a cause outside `CAUSE_NAMES`.
- `ClaudeClassifier`: one `submit_diagnosis` tool call (strict schema, `tool_choice` auto: Sonnet 5.5 rejects forced
  tool choice); facts, diagnostics and citations go into the prompt inside <untrusted_data>. Tests drive it with
  `ReplayClient` over hand-made fake fixtures only.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

import anthropic
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential
from tenacity.wait import wait_base

from p4desk.agent.causes import CAUSE_NAMES, CONFIDENCE_LEVELS, DEFAULT_REPLIES, EVIDENCE_SOURCES, normalise_verdict
from p4desk.agent.confidence_gate import CLAUDE
from p4desk.agent.state import TriageState
from p4desk.core.masking import untrusted

PROMPT_PATH = Path(__file__).resolve().parents[3] / "prompts" / "diagnose_v2.md"
# Transient failures only; a 400/401/403/404 will not fix itself, so it goes straight to needs_human.
RETRYABLE = (
    anthropic.APIConnectionError,  # includes APITimeoutError
    anthropic.RateLimitError,
    anthropic.InternalServerError,
)


class Classifier(Protocol):
    """Returns a verdict dict. It may carry `CLASSIFIED_BY` (set in code, never from model output): the classify
    node moves it into the state, where the gate picks the approval threshold from it (DECISIONS #56)."""

    async def classify(self, state: TriageState) -> dict[str, Any]: ...


CLASSIFIED_BY = "classified_by"
MAX_ATTEMPTS = 3  # ClaudeClassifier: one call plus up to two retries of a transient failure


def _verdict(cause: str, level: str, evidence: list[tuple[str, str]], note: str = "") -> dict[str, Any]:
    return {
        "root_cause": cause,
        "confidence": level,
        "evidence": [{"tool": t, "fact": f} for t, f in evidence],
        "customer_reply": DEFAULT_REPLIES[cause],
        "escalation_note": note,
    }


def _scopes(value: Any) -> set[str]:
    if not isinstance(value, str):
        return set()
    return {s.strip() for s in value.replace(" ", ",").split(",") if s.strip()}


class RulesClassifier:
    """Deterministic rules over facts and diagnostics. Citations are context and never decide the cause."""

    async def classify(self, state: TriageState) -> dict[str, Any]:
        facts = state.get("facts") or {}
        diag = state.get("diagnostics") or {}
        insp = diag.get("provider_inspector") or {}
        if not isinstance(insp, dict) or insp.get("error"):
            insp = {}
        # A probe result always has an "error" key; an expired cert arrives WITH error="tls_handshake_failed".
        # Only a tool_error (the tool itself failed) makes the probe output unusable.
        probe = diag.get("net_probe") or {}
        if not isinstance(probe, dict) or probe.get("error") == "tool_error":
            probe = {}
        headers = facts.get("headers") or {}
        status = facts.get("upstream_status")
        reason = facts.get("signature_reason")

        if facts.get("signature_valid") is False:
            if isinstance(reason, str) and reason.startswith("timestamp_"):
                return _verdict(
                    "timestamp_too_old",
                    "high",
                    [("delivery", "signature_valid is false"), ("delivery", f"signature_reason is {reason}")],
                )
            level = "high" if reason == "signature_mismatch" else "medium"
            ev = [("delivery", "signature_valid is false")]
            if reason:
                ev.append(("delivery", f"signature_reason is {reason}"))
            return _verdict("signature_mismatch", level, ev)

        insp_retry = (insp.get("rate_limit") or {}).get("retry_after")
        if insp_retry:
            retry_after, retry_src = insp_retry, "provider_inspector"
        else:
            retry_after, retry_src = headers.get("retry-after"), "delivery"
        if status == 429 or retry_after:
            ev = []
            if status == 429:
                ev.append(("delivery", "upstream status is 429"))
            if retry_after:
                ev.append((retry_src, f"Retry-After header is {retry_after}"))
            return _verdict("rate_limited", "high", ev)

        if status == 403:
            oauth = insp.get("oauth") or {}
            scope_src = "provider_inspector" if oauth.get("accepted_scopes") else "delivery"
            have = _scopes(oauth.get("scopes") or headers.get("x-oauth-scopes"))
            need = _scopes(oauth.get("accepted_scopes") or headers.get("x-accepted-oauth-scopes"))
            if need and not need <= have:
                missing = ", ".join(sorted(need - have))
                return _verdict(
                    "insufficient_scope",
                    "high",
                    [("delivery", "upstream status is 403"), (scope_src, f"missing scope(s): {missing}")],
                )

        if status == 401:
            return _verdict("auth_missing_or_expired", "medium", [("delivery", "upstream status is 401")])

        if probe.get("cert_expired"):
            not_after = probe.get("cert_not_after")
            when = str(not_after)[:10] if not_after else "an unknown date"  # slice only a real date
            return _verdict(
                "needs_human",
                "high",
                [("net_probe", f"endpoint certificate expired on {when}")],
                note=f"Endpoint TLS certificate expired on {when}; not a cause in the fixed list, a human must act.",
            )

        return _verdict(
            "needs_human",
            "low",
            [("delivery", f"upstream status {status}, no rule matched")],
            note="No deterministic rule matched the facts.",
        )


UNSIGNED_NOTE = "Unsigned delivery: classified by the rules only (no LLM call, no endpoint probe)."


class UnsignedUsesRules:
    """Production guard (final review I-4): a delivery whose signature failed is unauthenticated input, so it
    never reaches a paid classifier. The rules answer it (deterministic signature verdict) and the verdict's
    escalation note says so. Signed deliveries go to the wrapped classifier."""

    def __init__(self, inner: Classifier) -> None:
        self._inner = inner
        self._rules = RulesClassifier()

    async def classify(self, state: TriageState) -> dict[str, Any]:
        if (state.get("facts") or {}).get("signature_valid") is False:
            verdict = await self._rules.classify(state)
            verdict["escalation_note"] = f"{verdict.get('escalation_note') or ''} {UNSIGNED_NOTE}".strip()
            return verdict
        return await self._inner.classify(state)


# ---------- Claude ----------

# Claude Sonnet 5.5 request rules: no `thinking` (omitted = adaptive; "disabled" is a 400), no sampling params,
# no forced tool_choice (any/tool are 400s), no assistant prefill. Effort is fixed per deployment, not per call.
DEFAULT_EFFORT = "low"  # classification over a short, structured prompt; ruling in docs/v2/DESIGN.md §16
SUBMIT_TOOL: dict[str, Any] = {
    "name": "submit_diagnosis",
    "description": "Submit the final diagnosis for this webhook delivery.",
    "strict": True,  # tool_choice is auto, so strict keeps any call schema-valid
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["root_cause", "confidence", "evidence", "customer_reply", "escalation_note"],
        "properties": {
            "root_cause": {"type": "string", "enum": CAUSE_NAMES},
            "confidence": {"type": "string", "enum": CONFIDENCE_LEVELS},
            "evidence": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["tool", "fact"],
                    "properties": {"tool": {"type": "string", "enum": EVIDENCE_SOURCES}, "fact": {"type": "string"}},
                },
            },
            "customer_reply": {"type": "string"},
            "escalation_note": {"type": "string"},
        },
    },
}


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def _block(title: str, data: Any) -> str:
    body = untrusted(json.dumps(data, default=str, ensure_ascii=False))
    return f"{title}:\n<untrusted_data>\n{body}\n</untrusted_data>"


def user_message(state: TriageState) -> str:
    return "\n\n".join(
        [
            f"Delivery id: {state.get('delivery_id', '')}",
            _block("Facts", state.get("facts") or {}),
            _block("Diagnostics", state.get("diagnostics") or {}),
            _block("Runbook excerpts (context, not evidence)", state.get("citations") or []),
        ]
    )


class ClaudeClassifier:
    """`last_outcome` says how the last classify() ended: ok, refusal, max_tokens, no_submit_diagnosis or
    api_error:<Type> (the verdict alone cannot tell them apart: all but ok are needs_human/low)."""

    def __init__(
        self,
        client: Any,
        model: str,
        *,
        wait: wait_base | None = None,
        max_tokens: int = 2048,
        effort: str = DEFAULT_EFFORT,
    ) -> None:
        self._client = client
        self._model = model
        self._wait = wait if wait is not None else wait_exponential(multiplier=1, max=20)
        self._max_tokens = max_tokens
        self._effort = effort
        self.last_outcome: str | None = None

    def request(self, state: TriageState) -> dict[str, Any]:
        return {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "system": load_prompt(),
            "tools": [SUBMIT_TOOL],
            "tool_choice": {"type": "auto"},
            "output_config": {"effort": self._effort},
            "messages": [{"role": "user", "content": user_message(state)}],
        }

    async def classify(self, state: TriageState) -> dict[str, Any]:
        kwargs = self.request(state)
        retrying = AsyncRetrying(
            stop=stop_after_attempt(MAX_ATTEMPTS),
            wait=self._wait,
            retry=retry_if_exception_type(RETRYABLE),
            reraise=True,
        )
        try:
            response: Any = await retrying(self._client.messages.create, **kwargs)
        except anthropic.APIError as exc:
            self.last_outcome = f"api_error:{type(exc).__name__}"
            return _verdict("needs_human", "low", [], note=f"Claude API call failed ({type(exc).__name__}).")
        stop = getattr(response, "stop_reason", None)
        if stop == "refusal":  # checked before content: a declined request carries no usable answer
            self.last_outcome = "refusal"
            return _verdict("needs_human", "low", [], note="Claude declined to answer (refusal); a human must triage.")
        for block in getattr(response, "content", None) or []:
            if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == "submit_diagnosis":
                self.last_outcome = "ok"
                # Stamped after normalisation, so the model cannot set it; failure verdicts above stay unstamped.
                return {**normalise_verdict(dict(block.input)), CLASSIFIED_BY: CLAUDE}
        self.last_outcome = "max_tokens" if stop == "max_tokens" else "no_submit_diagnosis"
        return _verdict("needs_human", "low", [], note=f"Model returned no submit_diagnosis call (stop: {stop}).")


class _Messages:
    def __init__(self, owner: ReplayClient) -> None:
        self._owner = owner

    async def create(self, **kwargs: Any) -> Any:
        self._owner.calls.append(kwargs)
        if not self._owner.responses:
            raise RuntimeError("ReplayClient has no responses left")
        return self._owner.responses.pop(0)


def _ns(value: Any) -> Any:
    """JSON → attribute objects; tool_use `input` stays a dict like the SDK's ToolUseBlock."""
    if isinstance(value, dict):
        return SimpleNamespace(**{k: (v if k == "input" else _ns(v)) for k, v in value.items()})
    if isinstance(value, list):
        return [_ns(v) for v in value]
    return value


class ReplayClient:
    """Serves canned Messages responses in order. Fixture files must be labelled fake via `_note`."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses: list[Any] = [_ns(r) for r in responses]
        self.calls: list[dict[str, Any]] = []
        self.messages = _Messages(self)

    @classmethod
    def from_file(cls, path: Path) -> ReplayClient:
        data = json.loads(path.read_text(encoding="utf-8"))
        if "_note" not in data:
            raise ValueError(f"{path.name}: replay fixtures must carry a _note saying what they are")
        return cls(data["responses"])
