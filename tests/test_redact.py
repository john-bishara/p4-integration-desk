"""Allowlist redaction (AC R): unknown fields are hidden without needing a new regex."""
import asyncio
import json

from desk.redact import redact_body
from desk.tools import Toolbox
from tests.conftest import stripe_event


def test_a_new_secret_format_in_an_unknown_field_is_hidden():
    body = json.dumps({"id": "evt_1", "data": {"object": {"id": "pi_1", "amount": 4900,
                                                           "zz_partner_ref": "zq9-NEWFORMAT-77aa-secretish"}}})
    out = redact_body(body)
    assert "NEWFORMAT" not in out and "[hidden: 28 chars, #" in out
    assert '"amount": 4900' in out and '"id": "pi_1"' in out  # structural fields stay readable


def test_free_text_is_shown_but_masked_and_names_stay_visible():
    out = json.loads(redact_body(json.dumps({"description": "mail me at a@example.com", "amount_cents": 4900,
                                              "client_secret": "pi_1_secret_abc"})))
    assert out["description"] == "mail me at [EMAIL]"
    assert out["amount_cents"] == 4900  # a renamed field is still visible as evidence
    assert out["client_secret"] == "[REDACTED]"


def test_equal_hidden_values_have_equal_hashes():
    out = json.loads(redact_body(json.dumps({"a": "same-value", "b": "same-value", "c": "other"})))
    assert out["a"] == out["b"] != out["c"]


def test_non_json_falls_back_to_the_masker():
    assert redact_body("token=abcdef123456 from a@example.com") == "token=[REDACTED] from [EMAIL]"


def test_get_delivery_and_delivery_page_use_it(app, client):
    from tests.test_queue import _signed
    body, headers = _signed(stripe_event("evt_red", zz_vendor_blob="opaque-value-123"))
    client.post("/webhooks/stripe", content=body, headers=headers)
    did = app.state.db.one("SELECT id FROM deliveries WHERE event_id='evt_red'")["id"]
    out = asyncio.run(Toolbox(app).run_tool("get_delivery", {"delivery_id": did}))
    assert "opaque-value-123" not in out["body"] and "[hidden: 16 chars" in out["body"]
    assert "opaque-value-123" not in client.get(f"/deliveries/{did}").text
