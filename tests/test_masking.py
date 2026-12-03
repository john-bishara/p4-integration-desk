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
