from desk.masking import mask


def test_masks_provider_tokens_and_secrets():
    text = ("key sk_test_51Habc123XYZ secret whsec_abcdef123456 gh ghp_abcdefghijklmnopqrstuvwxyz12 "
            "Authorization: Bearer eyJhbGciOi.payload.sig anthropic sk-ant-api03-abcdefgh")
    out = mask(text)
    for leaked in ["sk_test_51Habc123XYZ", "whsec_abcdef123456", "ghp_abcdefghij", "eyJhbGciOi", "sk-ant-api03"]:
        assert leaked not in out
    assert "Bearer [REDACTED_TOKEN]" in out


def test_masks_emails_and_card_fragments():
    out = mask('{"email": "jane.doe@example.com", "card": "4242 4242 4242 4242", "last4": "4242"}')
    assert "jane.doe" not in out and "[EMAIL]" in out
    assert "4242 4242" not in out and "[CARD]" in out
    assert '"last4": "[CARD_LAST4]"' in out


def test_keeps_ordinary_numbers_and_ids():
    text = '{"id": "evt_1PqR", "created": 1733212800123, "amount": 2000}'
    assert mask(text) == text


def test_empty_text():
    assert mask("") == ""


def test_masks_free_text_card_fragments_and_generic_credentials():
    text = ("Customer says card ending in 4242 failed, shown as **** 4242 and last4 4242. "
            "token: abc123xyz api_key=AKIAIOSFODNN7EXAMPLE password = hunter22 secret: s3cr3tvalue")
    out = mask(text)
    for leaked in ["ending in 4242", "**** 4242", "last4 4242", "abc123xyz", "AKIAIOSFODNN7EXAMPLE",
                   "hunter22", "s3cr3tvalue"]:
        assert leaked not in out, leaked


def test_masking_reaches_the_model_input_and_tool_results(app):
    import asyncio
    import json

    from desk.diagnose.claude_loop import incident_text
    from desk.diagnose.models import Incident
    from desk.tools import Toolbox
    secret_text = "card ending in 4242, api_key=AKIAIOSFODNN7EXAMPLE"
    text = incident_text(Incident(1, None, secret_text, secret_text))
    assert "4242" not in text and "AKIA" not in text
    did = app.state.db.add_delivery(
        provider="stripe", kind="webhook", method="POST", path="/webhooks/stripe", headers_json="{}",
        body=json.dumps({"note": secret_text}).encode(), status_code=400, response_body="{}", latency_ms=1.0)
    result = json.dumps(asyncio.run(Toolbox(app).run_tool("get_delivery", {"delivery_id": did})))
    assert "4242" not in result and "AKIA" not in result
