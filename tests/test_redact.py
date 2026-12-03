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


def test_sensitive_keys_are_redacted_whatever_the_value_type():
    out = json.loads(redact_body(json.dumps({"cvc": 123, "card": {"number": "4242424242424242", "exp_year": 2030},
                                              "api_key": None})))
    assert out["cvc"] == "[REDACTED]" and out["api_key"] == "[REDACTED]"
    assert "4242" not in json.dumps(out)


def test_urls_keep_only_scheme_host_and_path_shape():
    out = json.loads(redact_body(json.dumps({
        "url": "https://user:pw@shop.example.com:8443/hooks/stripe?token=abc#frag",
        "receipt_url": "https://pay.example.com/receipts/rcpt_Kz8f2Lq9Xw3Vb7Nm1Pq5Rs6Tu0Yz",
        "html_url": "not a url"})))
    assert out["url"] == "https://shop.example.com:8443/hooks/stripe?[hidden query]"
    assert out["receipt_url"] == "https://pay.example.com/receipts/[hidden]"
    assert out["html_url"].startswith("[hidden: ")


def test_name_is_shown_for_repositories_but_hidden_for_people():
    out = json.loads(redact_body(json.dumps({"repository": {"name": "shop-api"},
                                              "billing_details": {"name": "Erika Mustermann"}})))
    assert out["repository"]["name"] == "shop-api"
    assert "Erika" not in json.dumps(out)


def test_everything_under_metadata_is_hidden():
    out = json.loads(redact_body(json.dumps({"metadata": {"order_ref": "A-1", "loyalty_no": 99887766,
                                                          "nested": {"note": "call +49 151 2345678"}}})))
    assert "99887766" not in json.dumps(out) and "2345678" not in json.dumps(out)
    assert set(out["metadata"]) == {"order_ref", "loyalty_no", "nested"}  # key names stay visible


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
