import pytest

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


@pytest.mark.parametrize("text, leaked", [
    ('{"access_token": "atok_9f8e7d6c5b"}', "atok_9f8e7d6c5b"),
    ('{"refresh_token": "rtok_1a2b3c4d"}', "rtok_1a2b3c4d"),
    ('{"client_secret": "pi_3Abc_secret_XyZ123"}', "XyZ123"),
    ('webhook_secret=abcd1234efgh', "abcd1234efgh"),
    ('{"password": "correct horse battery"}', "horse battery"),
    ("Authorization: Basic dXNlcjpzM2NyZXRwYXNz", "dXNlcjpzM2NyZXRwYXNz"),
    ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJlX2hlcmU", "eyJzdWIiOiIxMjMifQ"),
    ("card ending 4242 declined", "4242"),
    ("last 4 digits: 4242", "4242"),
    ('{"last_4":"4242"}', "4242"),
])
def test_more_credential_and_card_shapes(text, leaked):
    assert leaked not in mask(text)


def test_no_false_positives_on_phones_and_auth_challenges():
    assert mask("call +49 151 12345678") == "call +49 151 12345678"
    assert mask('WWW-Authenticate: Bearer realm="acme"') == 'WWW-Authenticate: Bearer realm="acme"'


def test_sensitive_header_names_are_masked_in_tool_results(app, client):
    import asyncio

    from desk.tools import Toolbox
    r = client.post("/webhooks/github", content=b"{}", headers={"X-Api-Key": "AKIAIOSFODNN7EXAMPLE"})
    did = int(r.headers["X-Desk-Delivery-Id"])
    result = asyncio.run(Toolbox(app).run_tool("get_delivery", {"delivery_id": did}))
    assert "AKIAIOSFODNN7EXAMPLE" not in str(result)
