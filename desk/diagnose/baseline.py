"""Baseline: map the HTTP status code to a cause. No tools beyond reading the code, no model."""
import re
import time

from desk.diagnose.models import ROOT_CAUSES, Diagnosis, Incident, needs_human

STATUS_TO_CAUSE = {400: "signature_mismatch", 401: "auth_missing_or_expired", 403: "insufficient_scope",
                   404: "wrong_endpoint", 422: "payload_schema_changed", 429: "rate_limited",
                   500: "handler_error", 504: "handler_timeout"}
_STATUS = re.compile(r"\b([45]\d\d)\b")


def status_code_for(incident: Incident, db) -> int | None:
    if incident.delivery_id is not None:
        d = db.get_delivery(incident.delivery_id)
        return d["status_code"] if d else None
    match = _STATUS.search(incident.pasted_text or "")
    return int(match.group(1)) if match else None


async def diagnose(incident: Incident, app) -> Diagnosis:
    started = time.perf_counter()
    code = status_code_for(incident, app.state.db)
    cause = STATUS_TO_CAUSE.get(code)
    if cause is None:
        d = needs_human("baseline", [f"no status code that maps to a cause (got {code})"])
    else:
        d = Diagnosis(root_cause=cause, confidence="medium", engine="baseline",
                      evidence=[{"tool": "status_code", "fact": f"HTTP {code}"}],
                      customer_reply=ROOT_CAUSES[cause]["reply"],
                      escalation_note=f"Baseline rule: status {code} -> {cause}. Nothing else was checked.")
    d.latency_ms = round((time.perf_counter() - started) * 1000, 2)
    return d
