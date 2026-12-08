from p4desk.core.security import VerifyResult, sign_github, sign_stripe, verify_github, verify_stripe

GH_SECRET = "It's a Secret to Everybody"
GH_BODY = b"Hello, World!"
GH_SIG = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
NOW = 1_800_000_000
SECRET = "whsec_test"
BODY = b'{"id": "evt_1"}'


def _hdr(t: int, body: bytes = BODY) -> str:
    return sign_stripe(body, SECRET, t)


def test_github_documented_vector() -> None:
    assert sign_github(GH_BODY, GH_SECRET) == GH_SIG
    assert verify_github(GH_BODY, GH_SIG, GH_SECRET) == VerifyResult(True, "ok")


def test_github_tampered_and_missing() -> None:
    assert verify_github(b"Hello, World?", GH_SIG, GH_SECRET).reason == "signature_mismatch"
    assert verify_github(GH_BODY, None, GH_SECRET).reason == "missing_header"
    assert verify_github(GH_BODY, "deadbeef", GH_SECRET).reason == "malformed_header"


def test_stripe_ok_and_boundaries() -> None:
    assert verify_stripe(BODY, _hdr(NOW), SECRET, NOW).ok
    assert verify_stripe(BODY, _hdr(NOW - 299), SECRET, NOW).ok
    assert verify_stripe(BODY, _hdr(NOW - 301), SECRET, NOW).reason == "timestamp_too_old"
    assert verify_stripe(BODY, _hdr(NOW + 301), SECRET, NOW).reason == "timestamp_in_future"


def test_stripe_missing_malformed_mismatch() -> None:
    assert verify_stripe(BODY, None, SECRET, NOW).reason == "missing_header"
    assert verify_stripe(BODY, "t=abc,v1=00", SECRET, NOW).reason == "malformed_header"
    assert verify_stripe(BODY, "v1=00", SECRET, NOW).reason == "malformed_header"
    assert verify_stripe(BODY, f"t={NOW}", SECRET, NOW).reason == "malformed_header"
    assert verify_stripe(b"other", _hdr(NOW), SECRET, NOW).reason == "signature_mismatch"
    assert verify_stripe(BODY, _hdr(NOW), "wrong", NOW).reason == "signature_mismatch"


def test_stripe_second_v1_matches() -> None:
    good = _hdr(NOW)
    sig = good.split("v1=")[1]
    header = f"t={NOW},v1={'0' * 64},v1={sig}"
    assert verify_stripe(BODY, header, SECRET, NOW).ok


def test_stripe_strict_timestamp_and_duplicates() -> None:
    sig = _hdr(NOW).split("v1=")[1]
    for t in ("1_800_000_000", "+1", "-1", " 5", "١٢"):
        assert verify_stripe(BODY, f"t={t},v1={sig}", SECRET, NOW).reason == "malformed_header"
    assert verify_stripe(BODY, f"t={NOW},t={NOW},v1={sig}", SECRET, NOW).reason == "malformed_header"
    assert verify_stripe(BODY, f"t={NOW},v1=", SECRET, NOW).reason == "signature_mismatch"
