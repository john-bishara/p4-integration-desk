import inspect

from learning.ex05_setnx_dedup import claim_delivery


def test_claim_delivery_is_implemented() -> None:
    assert "NotImplementedError" not in inspect.getsource(claim_delivery)
