import asyncio

import pytest

from desk.diagnose import baseline, offline
from desk.diagnose.models import CAUSE_NAMES, Incident
from desk.faults import inject

FAULT_TO_CAUSE = {"wrong_secret": "signature_mismatch", "stale_timestamp": "timestamp_too_old",
                  "token_expired": "auth_missing_or_expired", "missing_scope": "insufficient_scope",
                  "rate_limit": "rate_limited", "slow_handler": "handler_timeout",
                  "changed_payload": "payload_schema_changed", "wrong_endpoint": "wrong_endpoint",
                  "duplicate_delivery": "duplicate_delivery", "handler_crash": "handler_error"}


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("fault,cause", sorted(FAULT_TO_CAUSE.items()))
def test_offline_agent_finds_each_injected_fault(app, fault, cause):
    did = run(inject(app, fault))
    d = run(offline.diagnose(Incident(id=1, delivery_id=did), app))
    assert d.root_cause == cause
    assert 1 <= len(d.tool_calls) <= 5
    assert d.evidence and all({"tool", "fact"} <= set(e) for e in d.evidence)
    assert d.customer_reply and d.escalation_note and d.confidence in {"high", "medium", "low"}


def test_missing_delivery_means_needs_human(app):
    d = run(offline.diagnose(Incident(id=1, delivery_id=424242), app))
    assert d.root_cause == "needs_human" and d.missing_info
    assert run(baseline.diagnose(Incident(id=1, delivery_id=424242), app)).root_cause == "needs_human"


def test_empty_incident_needs_human(app):
    assert run(offline.diagnose(Incident(id=1), app)).root_cause == "needs_human"


def test_pasted_github_secondary_rate_limit_403(app):
    text = 'GitHub API: 403 {"message": "You have exceeded a secondary rate limit."}'
    assert run(offline.diagnose(Incident(id=1, pasted_text=text), app)).root_cause == "rate_limited"
    assert run(baseline.diagnose(Incident(id=1, pasted_text=text), app)).root_cause == "insufficient_scope"


def test_baseline_maps_status_codes(app):
    did = run(inject(app, "token_expired"))
    assert run(baseline.diagnose(Incident(delivery_id=did), app)).root_cause == "auth_missing_or_expired"


def test_cause_list_is_fixed():
    assert len(CAUSE_NAMES) == 11 and "needs_human" in CAUSE_NAMES
