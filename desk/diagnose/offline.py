"""Offline agent: the same tools the model uses, but fixed if/then rules instead of a model.

It needs no API key, so the demo works offline. It never reads free text in payloads, except the
pasted error text a support engineer gives it (keyword rules), and it stops after 5 tool calls.
"""
import json
import re
import time

from desk.diagnose.models import ROOT_CAUSES, Diagnosis, Incident, needs_human
from desk.tools import Toolbox

MAX_TOOL_CALLS = 5

# Keyword rules for pasted API errors, checked in order (first match wins).
PASTED_RULES: list[tuple[str, str]] = [
    (r"timestamp outside the tolerance|timestamp_too_old|too old", "timestamp_too_old"),
    (r"no signatures found matching|signature (?:verification failed|mismatch)|invalid signature",
     "signature_mismatch"),
    (r"rate limit|rate_limited|too many requests|\b429\b", "rate_limited"),
    (r"insufficient_scope|missing (?:the )?scope|resource not accessible|\b403\b", "insufficient_scope"),
    (r"token_expired|invalid_token|missing_token|bad credentials|unauthori[sz]ed|\b401\b",
     "auth_missing_or_expired"),
    (r"\b404\b|not found", "wrong_endpoint"),
]
PROVIDER_HINTS = [("stripe", "stripe"), ("github", "github"), ("demo-api", "demo_api"), ("acme", "demo_api")]


class _Run:
    """Collects tool calls and evidence for one diagnosis."""

    def __init__(self, toolbox: Toolbox, incident_id):
        self.toolbox, self.incident_id = toolbox, incident_id
        self.calls: list[dict] = []
        self.evidence: list[dict] = []

    async def call(self, name: str, **args) -> dict:
        if len(self.calls) >= MAX_TOOL_CALLS:
            return {"error": "tool budget used"}
        self.calls.append({"name": name, "args": args})
        return await self.toolbox.run_tool(name, args, self.incident_id)

    def note(self, tool: str, fact: str) -> None:
        self.evidence.append({"tool": tool, "fact": fact})


def _result(run: _Run, cause: str, confidence: str, checked: list[str], ruled_out: list[str]) -> Diagnosis:
    info = ROOT_CAUSES[cause]
    note = (f"Root cause: {info['label']} (confidence {confidence}).\n"
            f"Checked: {'; '.join(checked)}.\n"
            f"Ruled out: {'; '.join(ruled_out) or 'nothing'}.\n"
            f"Engineering: {info['engineering']}")
    return Diagnosis(root_cause=cause, confidence=confidence, evidence=run.evidence, customer_reply=info["reply"],
                     escalation_note=note, tool_calls=run.calls, engine="offline")


async def _diagnose_pasted(run: _Run, text: str) -> Diagnosis:
    lowered = text.lower()
    provider = next((p for hint, p in PROVIDER_HINTS if hint in lowered), None)
    for pattern, cause in PASTED_RULES:
        if re.search(pattern, lowered):
            run.note("pasted_text", f"error text matches the pattern for {cause}")
            code = re.search(r"\b([45]\d\d)\b", lowered)
            if provider:
                topic = code.group(1) if code else ("signature" if "signature" in cause else "retries")
                doc = await run.call("get_provider_error_doc", provider=provider, code=topic)
                if "text" in doc:
                    run.note("get_provider_error_doc", f"{provider} docs, topic {doc['topic']}")
            return _result(run, cause, "medium", ["pasted error text", "provider notes"],
                           ["webhook delivery problems (this is an API call error)"])
    return needs_human("offline", ["the HTTP status code and error body of the failed request",
                                   "the endpoint URL and the time of the request"], tool_calls=run.calls)


async def diagnose(incident: Incident, app) -> Diagnosis:
    started = time.perf_counter()
    run = _Run(Toolbox(app), incident.id)
    if incident.delivery_id is not None:
        d = await _diagnose_delivery(run, incident.delivery_id)
    elif (incident.pasted_text or "").strip():
        d = await _diagnose_pasted(run, incident.pasted_text)
    else:
        d = needs_human("offline", ["a delivery id or the pasted error message"])
    d.latency_ms = round((time.perf_counter() - started) * 1000, 2)
    return d


async def _diagnose_delivery(run: _Run, delivery_id: int) -> Diagnosis:
    d = await run.call("get_delivery", delivery_id=delivery_id)
    if "error" in d:
        return needs_human("offline", [f"delivery {delivery_id} does not exist; the right delivery id or time"],
                           tool_calls=run.calls)
    code, path = d["status_code"], d["path"]
    response = json.loads(d["response_body"] or "{}")
    run.note("get_delivery", f"{d['method']} {path} -> HTTP {code} {response.get('error') or response.get('status')}")

    if code == 400 and d["signature_ok"] == 0:
        sig = await run.call("verify_signature", delivery_id=delivery_id)
        run.note("verify_signature", f"re-check with current secret: {sig.get('result')}")
        if sig.get("result") == "timestamp_too_old":
            run.note("verify_signature", f"signed {sig.get('signature_age_at_receipt_s')} s before it arrived")
            return _result(run, "timestamp_too_old", "high", ["delivery", "signature re-check"],
                           ["wrong secret (the HMAC matches)"])
        if sig.get("result") in {"mismatch", "missing_header", "malformed_header"}:
            recent = await run.call("list_recent_deliveries", endpoint=path)
            fails = sum(1 for r in recent.get("deliveries", []) if r["sig_reason"] == "mismatch")
            run.note("list_recent_deliveries", f"{fails} of the last {recent.get('count', 0)} deliveries to {path} "
                                               "failed the signature check")
            return _result(run, "signature_mismatch", "high", ["delivery", "signature re-check", "recent deliveries"],
                           ["payload change (body never parsed)", "handler error (never reached)"])
    if code in {401, 403, 429} and d["kind"] == "api_call":
        error = response.get("error", "")
        cause = {"token_expired": "auth_missing_or_expired", "invalid_token": "auth_missing_or_expired",
                 "missing_token": "auth_missing_or_expired", "insufficient_scope": "insufficient_scope",
                 "rate_limited": "rate_limited"}.get(error)
        if cause:
            doc = await run.call("get_provider_error_doc", provider="demo_api", code=str(code))
            run.note("get_provider_error_doc", f"demo_api {code}: {doc.get('topic', 'n/a')} notes confirm '{error}'")
            if cause == "rate_limited":
                recent = await run.call("list_recent_deliveries", endpoint=path)
                run.note("list_recent_deliveries", f"{recent.get('count', 0)} recent calls to {path}")
            return _result(run, cause, "high", ["API call record", "provider notes"],
                           ["webhook signature problems (this is an API call)"])
    if code == 404:
        replay = await run.call("replay_delivery", delivery_id=delivery_id)
        if replay.get("status_code") == 200:
            run.note("replay_delivery", f"same body sent to {replay['sent_to']} -> 200; original path was {path}")
            return _result(run, "wrong_endpoint", "high", ["delivery", "replay to the correct receiver"],
                           ["signature and payload problems (the replay succeeded)"])
        return _result(run, "wrong_endpoint", "medium", ["delivery"], [])
    if code == 422:
        schema = await run.call("compare_payload_schema", delivery_id=delivery_id)
        if schema.get("missing"):
            run.note("compare_payload_schema", f"missing {schema['missing']}; unexpected {schema['unexpected'][:5]}")
            return _result(run, "payload_schema_changed", "high", ["delivery", "payload contract"],
                           ["signature (valid)", "endpoint (correct)"])
    job = d.get("processing") or {}
    if code == 200 and job.get("state") in ("failed", "dead"):
        error = job.get("last_error") or ""
        run.note("get_delivery", f"acknowledged with 200, then the job failed after {job.get('attempts')} "
                                 f"attempt(s): {error[:80]}")
        if error.startswith("TimeoutError"):
            recent = await run.call("list_recent_deliveries", endpoint=path)
            slow = [r for r in recent.get("deliveries", []) if (r.get("job_error") or "").startswith("TimeoutError")]
            run.note("list_recent_deliveries", f"{len(slow)} recent jobs on {path} timed out")
            return _result(run, "handler_timeout", "high", ["delivery", "job state", "recent deliveries"],
                           ["signature (valid)", "payload (accepted)"])
        replay = await run.call("replay_delivery", delivery_id=delivery_id)
        again = (replay.get("processing") or {}).get("state")
        run.note("replay_delivery", f"replay -> job {again or replay.get('error')}")
        confidence = "high" if again in ("failed", "dead") else "medium"
        return _result(run, "handler_error", confidence, ["delivery", "job state", "replay"],
                       ["signature (valid)", "payload contract (accepted)"])
    if code == 200 and d.get("note") == "duplicate":
        recent = await run.call("list_recent_deliveries", endpoint=path)
        same = [r["id"] for r in recent.get("deliveries", []) if r["event_id"] == d["event_id"]]
        run.note("list_recent_deliveries", f"event {d['event_id']} appears in deliveries {same}; processed once")
        return _result(run, "duplicate_delivery", "high", ["delivery", "recent deliveries"], ["double processing"])
    return needs_human("offline", [f"delivery {delivery_id} returned HTTP {code} and no rule explains it; the "
                                   "customer's own request log or the provider's delivery log"],
                       tool_calls=run.calls, evidence=run.evidence)
