"""Tools and replay (criteria C, D)."""
import asyncio

import pytest

from desk.faults import inject, send_healthy
from desk.tools import TOOL_NAMES, TOOL_SPECS, Toolbox


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def tb(app):
    return Toolbox(app)


def test_six_tools_with_strict_schemas():
    assert TOOL_NAMES == ["get_delivery", "list_recent_deliveries", "verify_signature", "replay_delivery",
                          "get_provider_error_doc", "compare_payload_schema"]
    for spec in TOOL_SPECS:
        schema = spec["input_schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])


def test_get_delivery_is_masked(app, tb):
    did = run(inject(app, "changed_payload"))
    out = run(tb.run_tool("get_delivery", {"delivery_id": did}))
    assert out["status_code"] == 422
    # receipt_email is not on the allowlist, so the whole value is hidden (stricter than the [EMAIL] mask)
    assert "customer@example.com" not in out["body"] and '"receipt_email": "[hidden: ' in out["body"]


def test_verify_signature_distinguishes_mismatch_and_old_timestamp(app, tb):
    wrong = run(inject(app, "wrong_secret"))
    stale = run(inject(app, "stale_timestamp"))
    assert run(tb.run_tool("verify_signature", {"delivery_id": wrong}))["result"] == "mismatch"
    out = run(tb.run_tool("verify_signature", {"delivery_id": stale}))
    assert out["result"] == "timestamp_too_old" and out["signature_age_at_receipt_s"] >= 600


def test_replay_goes_only_to_own_receiver_and_is_idempotent(app, tb):
    did = run(inject(app, "duplicate_delivery"))
    out = run(tb.run_tool("replay_delivery", {"delivery_id": did}))
    assert out["sent_to"] == "/webhooks/stripe"
    assert out["response"] == {"status": "duplicate_ignored"}
    event_id = app.state.db.get_delivery(did)["event_id"]
    assert app.state.db.one("SELECT attempts FROM events WHERE event_id=?", (event_id,))["attempts"] == 1
    assert app.state.db.get_delivery(out["new_delivery_id"])["replay_of"] == did


def test_replay_of_wrong_endpoint_goes_to_the_correct_receiver(app, tb):
    did = run(inject(app, "wrong_endpoint"))
    out = run(tb.run_tool("replay_delivery", {"delivery_id": did}))
    assert out["original_path"] == "/webhook/stripe" and out["sent_to"] == "/webhooks/stripe"
    assert out["status_code"] == 200


def test_replay_refuses_api_calls_and_unknown_providers(app, tb):
    did = run(inject(app, "token_expired"))
    assert run(tb.run_tool("replay_delivery", {"delivery_id": did}))["error"] == "replay_not_allowed"


def test_replay_limit(app, tb):
    did = run(inject(app, "handler_crash"))
    for _ in range(3):
        out = run(tb.run_tool("replay_delivery", {"delivery_id": did}))
        assert out["status_code"] == 200 and out["processing"]["state"] == "failed"  # same bug, same failure
    assert run(tb.run_tool("replay_delivery", {"delivery_id": did}))["error"] == "replay_limit_reached"


def test_compare_payload_schema(app, tb):
    did = run(inject(app, "changed_payload"))
    out = run(tb.run_tool("compare_payload_schema", {"delivery_id": did}))
    assert out["missing"] == ["data.object.amount"] and "amount_cents" in out["unexpected"]


def test_provider_docs_lookup(tb):
    assert "scope" in run(tb.run_tool("get_provider_error_doc", {"provider": "demo_api", "code": "403"}))["text"]
    assert run(tb.run_tool("get_provider_error_doc", {"provider": "stripe", "code": "signature"}))["topic"]
    assert "error" in run(tb.run_tool("get_provider_error_doc", {"provider": "../etc", "code": "401"}))


def test_unknown_ids_and_tools_return_errors_and_are_audited(app, tb):
    assert "error" in run(tb.run_tool("get_delivery", {"delivery_id": 9999}, incident_id=5))
    assert "error" in run(tb.run_tool("rm_rf", {}, incident_id=5))
    assert "error" in run(tb.run_tool("get_delivery", {"bogus": 1}, incident_id=5))
    rows = app.state.db.all("SELECT * FROM audit WHERE input_id='5'")
    assert [r["action"] for r in rows] == ["tool:get_delivery", "tool:rm_rf", "tool:get_delivery"]


def test_forged_404_delivery_is_never_replayed_or_processed(app, client):
    """Reviewer finding: an unsigned POST to a wrong path must not become a processed, re-signed event."""
    import json as _json
    body = _json.dumps({"id": "evt_forged", "type": "payment_intent.succeeded", "data": {"object": {
        "id": "pi_x", "amount": 1, "currency": "eur", "status": "succeeded"}}}).encode()
    r = client.post("/webhook/stripe", content=body, headers={"Stripe-Signature": "junk"})
    did = int(r.headers["X-Desk-Delivery-Id"])
    out = run(Toolbox(app).run_tool("replay_delivery", {"delivery_id": did}))
    assert out["error"] == "replay_not_allowed" and "signature" in out["reason"]
    assert not app.state.db.is_processed("stripe", "evt_forged")


def test_signature_failures_are_not_replayed(app, tb):
    for fault in ("wrong_secret", "stale_timestamp"):
        did = run(inject(app, fault))
        assert run(tb.run_tool("replay_delivery", {"delivery_id": did}))["error"] == "replay_not_allowed"


def test_replayed_delivery_is_marked_as_resigned(app, tb):
    did = run(inject(app, "handler_crash"))
    out = run(tb.run_tool("replay_delivery", {"delivery_id": did}))
    assert app.state.db.get_delivery(out["new_delivery_id"])["note"] == "resigned_replay"


def test_tool_exceptions_become_error_results(app, tb, monkeypatch):
    async def boom(**kw):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(tb, "get_delivery", boom)
    assert "RuntimeError" in run(tb.run_tool("get_delivery", {"delivery_id": 1}))["error"]


def test_list_recent_can_keep_only_problems(app, tb):
    bad = run(inject(app, "wrong_secret"))
    for _ in range(12):  # a noisy log pushes the failure out of the newest 10
        run(send_healthy(app))
    everything = run(tb.run_tool("list_recent_deliveries", {"endpoint": "stripe", "problems_only": False}))
    problems = run(tb.run_tool("list_recent_deliveries", {"endpoint": "stripe", "problems_only": True}))
    assert bad not in [r["id"] for r in everything["deliveries"]]
    assert [r["id"] for r in problems["deliveries"]] == [bad]
