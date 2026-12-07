import uuid

import pytest

from learning.ex12_dedup_key import dedup_key

WS = uuid.UUID("00000000-0000-0000-0000-00000000000A")


def test_dedup_key() -> None:
    assert dedup_key(WS, "Stripe", "evt_1") == "dedup:00000000-0000-0000-0000-00000000000a:stripe:evt_1"
    assert dedup_key(WS, "github", "AbC-1") == "dedup:00000000-0000-0000-0000-00000000000a:github:AbC-1"
    for provider, ext in [("paypal", "x"), ("stripe", "  "), ("github", "a" * 256)]:
        with pytest.raises(ValueError):
            dedup_key(WS, provider, ext)
