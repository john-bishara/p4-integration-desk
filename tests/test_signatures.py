"""Criterion A: signature verification for Stripe and GitHub.

Marked `handwritten`: John's learn-by-building exercise (docs/LEARN-BY-BUILDING.md).
"""
import inspect
import time

import pytest
import stripe

from desk import signatures
from desk.signatures import sign_github, sign_stripe, verify_github, verify_stripe

pytestmark = pytest.mark.handwritten

# GitHub's documented test vector ("Validating webhook deliveries", docs.github.com).
GH_SECRET = "It's a Secret to Everybody"
GH_BODY = b"Hello, World!"
GH_SIG = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"

ST_SECRET = "whsec_test_secret"
ST_BODY = b'{"id":"evt_1","type":"payment_intent.succeeded"}'


def test_github_documented_vector_verifies():
    assert verify_github(GH_BODY, GH_SIG, GH_SECRET).ok
    assert sign_github(GH_BODY, GH_SECRET) == GH_SIG


def test_github_rejects_tampered_body_wrong_secret_and_missing_header():
    assert verify_github(b"Hello, World?", GH_SIG, GH_SECRET).reason == "mismatch"
    assert verify_github(GH_BODY, GH_SIG, "wrong").reason == "mismatch"
    assert verify_github(GH_BODY, None, GH_SECRET).reason == "missing_header"
    assert verify_github(GH_BODY, "sha1=abc", GH_SECRET).reason == "malformed_header"


def test_stripe_header_matches_stripes_own_library():
    now = int(time.time())
    ours = sign_stripe(ST_BODY, ST_SECRET, now)
    # Stripe's library accepts our header ...
    stripe.WebhookSignature.verify_header(ST_BODY, ours, ST_SECRET, tolerance=300)
    # ... and we accept Stripe's header.
    theirs = stripe.WebhookSignature.generate_signature_header(ST_BODY.decode(), ST_SECRET, now)
    assert theirs == ours
    assert verify_stripe(ST_BODY, theirs, ST_SECRET, now=now).ok


def test_stripe_rejects_tampered_body_and_wrong_secret():
    now = int(time.time())
    header = sign_stripe(ST_BODY, ST_SECRET, now)
    assert verify_stripe(ST_BODY + b" ", header, ST_SECRET, now=now).reason == "mismatch"
    assert verify_stripe(ST_BODY, header, "whsec_other", now=now).reason == "mismatch"


def test_stripe_rejects_old_timestamp_but_accepts_inside_tolerance():
    now = 1_700_000_000
    assert verify_stripe(ST_BODY, sign_stripe(ST_BODY, ST_SECRET, now - 300), ST_SECRET, now=now).ok
    old = sign_stripe(ST_BODY, ST_SECRET, now - 301)
    assert verify_stripe(ST_BODY, old, ST_SECRET, now=now).reason == "timestamp_too_old"


def test_stripe_accepts_any_matching_v1_signature():
    now = int(time.time())
    good = sign_stripe(ST_BODY, ST_SECRET, now).split(",")[1]
    header = f"t={now},v1={'0' * 64},{good},v0=ignored"
    assert verify_stripe(ST_BODY, header, ST_SECRET, now=now).ok


@pytest.mark.parametrize("header", [None, "", "t=abc,v1=00", "v1=00", "t=1700000000", "garbage"])
def test_stripe_malformed_or_missing_headers_are_rejected_cleanly(header):
    result = verify_stripe(ST_BODY, header, ST_SECRET, now=1_700_000_000)
    assert not result.ok
    assert result.reason in {"missing_header", "malformed_header"}


def test_non_utf8_body_does_not_crash():
    body = b"\xff\xfe\x00bad"
    assert verify_github(body, sign_github(body, GH_SECRET), GH_SECRET).ok
    assert verify_stripe(body, sign_stripe(body, ST_SECRET, 1), ST_SECRET, now=1).ok


def test_comparison_is_constant_time():
    source = inspect.getsource(signatures)
    assert source.count("hmac.compare_digest(") >= 2
    assert "hexdigest() ==" not in source and "== expected" not in source
