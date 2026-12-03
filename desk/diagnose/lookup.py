"""Lookup baseline: read the error code our own receiver (or the Acme API) wrote, and map it to a cause.

No model and no tools. It exists to keep the benchmark honest: when the app has already written the answer
into the response, a 14-entry table gets it right, and a model only earns its cost on cases this table cannot
solve (pasted text without an error code, misleading customer claims, noisy logs).
"""
import json
import time

from desk.diagnose.models import ROOT_CAUSES, Diagnosis, Incident, needs_human

ERROR_TO_CAUSE = {
    "signature_mismatch": "signature_mismatch",
    "signature_missing_header": "signature_mismatch",
    "signature_malformed_header": "signature_mismatch",
    "signature_timestamp_too_old": "timestamp_too_old",
    "payload_schema_mismatch": "payload_schema_changed",
    "job_timeout": "handler_timeout",
    "job_exception": "handler_error",
    "not_found": "wrong_endpoint",
    "missing_token": "auth_missing_or_expired",
    "invalid_token": "auth_missing_or_expired",
    "token_expired": "auth_missing_or_expired",
    "insufficient_scope": "insufficient_scope",
    "rate_limited": "rate_limited",
    "duplicate_ignored": "duplicate_delivery",
}


def error_code_for(incident: Incident, db) -> str | None:
    """The receiver's own error (or status) field for a delivery; for pasted text, the first known code in it."""
    if incident.delivery_id is not None:
        d = db.get_delivery(incident.delivery_id)
        if not d:
            return None
        try:
            response = json.loads(d["response_body"] or "{}")
        except ValueError:
            return None
        code = response.get("error") or response.get("status")
        job = db.job(d["provider"], d["event_id"]) if d["kind"] == "webhook" else None
        if code == "queued" and job and job["state"] in ("failed", "dead"):  # the error the worker recorded after the 200
            return "job_timeout" if (job["last_error"] or "").startswith("TimeoutError") else "job_exception"
        return code
    text = (incident.pasted_text or "").lower()
    return next((code for code in ERROR_TO_CAUSE if code in text), None)


async def diagnose(incident: Incident, app) -> Diagnosis:
    started = time.perf_counter()
    code = error_code_for(incident, app.state.db)
    cause = ERROR_TO_CAUSE.get(code or "")
    if cause is None:
        d = needs_human("lookup", [f"no known error code in the record (got {code!r})"])
    else:
        d = Diagnosis(root_cause=cause, confidence="medium", engine="lookup",
                      evidence=[{"tool": "error_code", "fact": f"error field: {code}"}],
                      customer_reply=ROOT_CAUSES[cause]["reply"],
                      escalation_note=f"Lookup rule: error {code} -> {cause}. Nothing else was checked.")
    d.latency_ms = round((time.perf_counter() - started) * 1000, 2)
    return d
