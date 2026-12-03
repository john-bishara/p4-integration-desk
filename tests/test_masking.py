import json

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


@pytest.mark.parametrize("text, leaked", [
    ('access_token = "AT_live_9f8e7d6c5b4a"', "9f8e7d6c5b4a"),
    ("client_secret: 'CS_q1w2e3r4t5y6'", "q1w2e3r4t5y6"),
    ('api_key="AKIAIOSFODNN7EXAMPLE"', "AKIAIOSFODNN7EXAMPLE"),
    ('token: "abcdef123456"', "abcdef123456"),
    ('password: "correct horse battery staple"', "horse battery"),
    ("last_4=4242", "4242"),
    ("last_4: 4242", "4242"),
    ("last-4 4242", "4242"),
])
def test_quoted_values_and_last4_variants(text, leaked):
    assert leaked not in mask(text)


@pytest.mark.parametrize("text", ["401: token expired", "Basic authentication required", "invalid token provided",
                                  'WWW-Authenticate: Bearer error=\\"invalid_token\\"'])
def test_plain_words_after_token_or_basic_are_kept(text):
    assert mask(text) == text


def test_expired_token_evidence_survives_masking(app, client):
    import asyncio

    from desk.tools import Toolbox
    r = client.get("/demo-api/v1/orders", headers={"Authorization": "Bearer demo_tok_expired"})
    box = Toolbox(app)
    delivery = asyncio.run(box.run_tool("get_delivery", {"delivery_id": int(r.headers["X-Desk-Delivery-Id"])}))
    assert "expired" in delivery["response_body"]
    doc = asyncio.run(box.run_tool("get_provider_error_doc", {"provider": "demo_api", "code": "401"}))
    assert "[REDACTED" not in doc["text"]


@pytest.mark.parametrize("text", ["*" * 5000 + "x", "x" * 5000 + " ", "1-" * 2500, "ending" + " " * 5000,
                                  "a-" * 5000 + "token", "*" * 60])
def test_masking_is_fast_on_hostile_input(text):
    import time
    started = time.perf_counter()
    mask(text)
    assert time.perf_counter() - started < 1.0


def test_card_masks_still_work_after_the_speed_fix():
    assert "4242" not in mask("**** **** **** 4242")
    assert "4242" not in mask("xxxx-xxxx-4242")


def test_delivery_page_with_markdown_divider_is_fast(client):
    import json
    import time
    body = json.dumps({"issue": {"body": "*" * 60 + " notes"}}).encode()
    r = client.post("/webhooks/stripe", content=body, headers={"Stripe-Signature": "t=1,v1=abc"})
    started = time.perf_counter()
    assert client.get(f"/deliveries/{r.headers['X-Desk-Delivery-Id']}").status_code == 200
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize("unit", ["xx ", "** ", "**-", "x xx ", "* ** "])
def test_separated_mask_groups_are_linear(unit):
    import time
    started = time.perf_counter()
    mask(unit * 17000)
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize("text", ["Amex **** 4242", "* **** 4242", "x xxxx-4242", "**** **** **** 4242"])
def test_masked_card_groups_still_hide_last4(text):
    assert "4242" not in mask(text)


def test_short_basic_credentials_are_masked_but_words_are_not():
    assert "dXNlcjpwYXNz" not in mask("Authorization: Basic dXNlcjpwYXNz")
    assert mask("Basic authentication required") == "Basic authentication required"


def test_secret_across_the_display_cut_is_not_half_shown(app, client):
    import asyncio
    import json

    from desk import web
    from desk.tools import MAX_BODY_CHARS, Toolbox
    for limit in (MAX_BODY_CHARS, web.MAX_SHOWN_CHARS):
        pad = "a" * (limit - 5)
        body = json.dumps({"p": pad, "k": "sk_test_51Habc123XYZ"}).encode()
        r = client.post("/webhooks/stripe", content=body, headers={"Stripe-Signature": "t=1,v1=abc"})
        did = int(r.headers["X-Desk-Delivery-Id"])
        result = asyncio.run(Toolbox(app).run_tool("get_delivery", {"delivery_id": did}))
        assert "sk_test_51" not in result["body"]
        assert "sk_test_51" not in client.get(f"/deliveries/{did}").text


def _stream(data: bytes, size: int = 65536):
    """A generator body: httpx sends it chunked, without Content-Length, so the receiver must read it."""
    for i in range(0, len(data), size):
        yield data[i:i + size]


def _straddling(prefix_edge: int) -> str:
    """A token that collapses when masked, then secrets that straddle `prefix_edge` in the raw text."""
    head = "Bearer " + "A1" * ((prefix_edge - 15) // 2) + " "
    return head + "4242 4242 4242 4242 sk_test_51Habc123XYZ jane.doe@example.com tail"


def test_oversized_body_stub_is_masked_before_the_cut(app, client):
    from desk.receiver import MAX_BODY_BYTES
    body = _straddling(2200).encode() + b" " * (MAX_BODY_BYTES + 10)
    r = client.post("/webhooks/stripe", content=_stream(body), headers={"Stripe-Signature": "t=1,v1=abc"})
    assert r.status_code == 413
    stored = bytes(app.state.db.get_delivery(int(r.headers["X-Desk-Delivery-Id"]))["body"]).decode()
    assert stored, "the stub must be stored, or this test checks nothing"
    assert "[REDACTED_TOKEN]" in stored
    for fragment in ("4242 424", "sk_test_", "jane.doe"):
        assert fragment not in stored


def test_pasted_text_is_masked_before_the_cut(app, client):
    from tests.test_web import csrf
    pad = "a" * 4990
    text = pad + " 4242 4242 4242 4242 sk_test_51Habc123XYZ"
    token = csrf(client)
    client.post("/incidents", data={"csrf": token, "pasted_text": text, "customer_message": text,
                                     "engine": "offline"})
    row = app.state.db.one("SELECT pasted_text, customer_message FROM incidents ORDER BY id DESC LIMIT 1")
    for value in row.values():
        assert "4242 4242" not in value and "sk_test_51" not in value


@pytest.mark.parametrize("text", ['bearer: abcd1234efgh', '"bearer": "abcd1234efgh"'])
def test_bearer_with_colon_is_masked(text):
    assert "abcd1234efgh" not in mask(text)


def test_collapsing_token_cannot_pull_unmasked_text_into_the_cut(app, client):
    from desk.masking import mask_cut
    from tests.test_web import csrf
    text = _straddling(10200)
    out = mask_cut(text, 5000)
    assert "[REDACTED_TOKEN]" in out
    for fragment in ("4242 424", "sk_test_", "jane.doe"):
        assert fragment not in out
    client.post("/incidents", data={"csrf": csrf(client), "pasted_text": text, "engine": "offline"})
    stored = app.state.db.one("SELECT pasted_text FROM incidents ORDER BY id DESC LIMIT 1")["pasted_text"]
    assert "[REDACTED_TOKEN]" in stored
    for fragment in ("4242 424", "sk_test_", "jane.doe"):
        assert fragment not in stored


def test_short_pass_key_is_masked():
    assert "hunter2" not in mask("db pass=hunter2 ok")
    assert mask("all tests passed") == "all tests passed"


@pytest.mark.parametrize("text, leaked", [
    ('{\\"password\\": \\"hunter2xyz\\"}', "hunter2xyz"),
    ('"payload": "{\\"api_key\\":\\"abcd1234efgh\\"}"', "abcd1234efgh"),
    ("Cookie: session=abc123def456", "abc123def456"),
    ("set-cookie: sid=abcdefgh12345", "abcdefgh12345"),
])
def test_escaped_json_and_cookie_credentials_are_masked(text, leaked):
    assert leaked not in mask(text)


@pytest.mark.parametrize("text", ["invoice period ending 2024", "error xx-1234 from upstream"])
def test_dates_and_codes_are_not_taken_for_card_fragments(text):
    assert mask(text) == text


def test_only_sensitive_name_segments_are_redacted():
    from desk.tools import mask_obj
    out = mask_obj({"author_association": "OWNER", "keyboard_layout": "us", "idempotency-key": "idem_1",
                    "x-api-key": "AKIAEXAMPLE", "client_secret": "abc", "x-auth-token": "t1"})
    assert out["author_association"] == "OWNER" and out["keyboard_layout"] == "us"
    assert out["idempotency-key"] == "idem_1"
    assert out["x-api-key"] == out["client_secret"] == out["x-auth-token"] == "[REDACTED]"


B = chr(92)  # a backslash, written this way so the cases below read as the raw text


@pytest.mark.parametrize("text, leaked", [
    ('{"password": "caf' + B + 'u00e9-hunter2"}', "hunter2"),
    ('{"password": "ab' + B + B + 'cd1234"}', "cd1234"),
    ("access_token=abc" + B + B + "def1234", "def1234"),
    ("{" + B + '"password' + B + '": ' + B + '"hun' + B + B + "ter2xyz" + B + '"}', "ter2xyz"),
    ('{"password": "it\'s-hunter2xyz"}', "hunter2xyz"),
    ('{"token": "ab' + B + '"cd1234"}', "cd1234"),
    (json.dumps({"payload": json.dumps({"password": 'ab"cd-hunter2'})}), "hunter2"),
    ("GET /x\nCookie: theme=dark; sid2=abc123def456\n", "abc123def456"),
    ("{" + B + '"api_key' + B + '":' + B + '"x' + B + "u0041bcd1234" + B + '"}', "bcd1234"),
    ("Cookie: theme=dark; session=abc123def456", "abc123def456"),
    ("PHPSESSID=abcdef123456", "abcdef123456"),
])
def test_credential_values_with_escapes_and_mixed_quotes_are_masked(text, leaked):
    assert leaked not in mask(text)


@pytest.mark.parametrize("name", ["accesstoken", "authtoken", "secretkey", "privatekey", "webhooksecret",
                                  "clientsecret", "jsessionid", "Authorization", "Set-Cookie"])
def test_run_together_sensitive_names_are_redacted(name):
    from desk.masking import is_sensitive_name
    assert is_sensitive_name(name)


@pytest.mark.parametrize("name", ["author", "author_association", "keyboard_layout", "Idempotency-Key"])
def test_harmless_names_stay_visible(name):
    from desk.masking import is_sensitive_name
    assert not is_sensitive_name(name)


def test_cookie_word_in_prose_or_json_keeps_the_rest_visible():
    out = mask('{"error": "invalid Cookie: header", "order": "ord_123", "status": 402}')
    assert "ord_123" in out and "402" in out


@pytest.mark.parametrize("name, sensitive", [("cookies", True), ("secrets", True), ("tokens", True),
                                             ("next_page_token", False), ("pageToken", False),
                                             ("authenticated", False), ("status", False), ("address", False)])
def test_plural_and_pagination_names(name, sensitive):
    from desk.masking import is_sensitive_name
    assert is_sensitive_name(name) is sensitive


def test_run_together_header_names_are_masked_in_tool_results_and_pages(app, client):
    import asyncio

    from desk.tools import Toolbox
    headers = {"X-AuthToken": "opaque-hdr-111", "X-Access-Token": "opaque-hdr-222", "X-Refreshtoken": "opaque-hdr-333"}
    did = int(client.post("/webhooks/github", content=b"{}", headers=headers).headers["X-Desk-Delivery-Id"])
    result = str(asyncio.run(Toolbox(app).run_tool("get_delivery", {"delivery_id": did})))
    page = client.get(f"/deliveries/{did}").text
    for secret in headers.values():
        assert secret not in result and secret not in page


@pytest.mark.parametrize("name", ["token2", "api_keys", "oauth", "OAuthToken", "refreshtoken", "x-authtoken"])
def test_digit_suffixed_and_oauth_names_are_sensitive(name):
    from desk.masking import is_sensitive_name
    assert is_sensitive_name(name)


@pytest.mark.parametrize("name, sensitive", [("db_pass", True), ("x-pass", True), ("page_access_token", True),
                                             ("pageAccessToken", True), ("page_secret", True),
                                             ("is_authenticated", False), ("nextPageToken", False)])
def test_pass_page_and_login_flag_names(name, sensitive):
    from desk.masking import is_sensitive_name
    assert is_sensitive_name(name) is sensitive


@pytest.mark.parametrize("obj, leaked", [
    ({"log": "line1\npassword=hunter2xyz"}, "hunter2xyz"),
    ({"log": "a\tapi_key: abcd1234efgh"}, "abcd1234efgh"),
    ({"raw": "GET /\r\nCookie: session=abc123def456"}, "abc123def456"),
])
def test_keys_after_escaped_newlines_in_stored_json_are_masked(obj, leaked):
    assert leaked not in mask(json.dumps(obj))


def test_value_ending_in_escaped_backslash_does_not_swallow_the_next_field():
    out = mask(json.dumps({"payload": json.dumps({"password": "x" + chr(92), "amount": 500})}))
    assert "amount" in out and "500" in out


@pytest.mark.parametrize("line, leaked", [('password: "hunter2xyz"', "hunter2xyz"),
                                          ('client_secret="s3cr3t-val" b', "s3cr3t-val")])
def test_plain_key_with_escaped_quoted_value_in_stored_json_is_masked(line, leaked):
    assert leaked not in mask(json.dumps({"log": line}))


@pytest.mark.parametrize("name", ["authenticated_token", "authenticated_session_token"])
def test_login_flag_exemption_does_not_hide_tokens(name):
    from desk.masking import is_sensitive_name
    assert is_sensitive_name(name)
