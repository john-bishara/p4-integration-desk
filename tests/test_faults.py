import asyncio

import pytest

from desk.faults import FAULTS, inject, send_healthy

EXPECTED = {"wrong_secret": 400, "stale_timestamp": 400, "token_expired": 401, "missing_scope": 403,
            "rate_limit": 429, "slow_handler": 200, "changed_payload": 422, "wrong_endpoint": 404,
            "duplicate_delivery": 200, "handler_crash": 200}
JOB_FAILS = {"slow_handler": "TimeoutError", "handler_crash": "KeyError"}  # acknowledged, then the job fails


def test_every_fault_has_an_expectation():
    assert set(FAULTS) == set(EXPECTED)


@pytest.mark.parametrize("fault", sorted(EXPECTED))
def test_fault_produces_expected_status(app, fault):
    delivery_id = asyncio.run(inject(app, fault))
    d = app.state.db.get_delivery(delivery_id)
    assert d["status_code"] == EXPECTED[fault]
    if fault in JOB_FAILS:
        job = app.state.db.job(d["provider"], d["event_id"])
        assert job["state"] == "failed" and job["last_error"].startswith(JOB_FAILS[fault])
    if fault == "duplicate_delivery":
        assert d["note"] == "duplicate"
    assert app.state.db.one("SELECT * FROM audit WHERE action='fault_injected'")["input_id"] == f"delivery:{delivery_id}"


def test_unknown_fault_rejected(app):
    with pytest.raises(ValueError):
        asyncio.run(inject(app, "nope"))


def test_healthy_deliveries_succeed(app):
    ids = asyncio.run(send_healthy(app))
    assert [app.state.db.get_delivery(i)["status_code"] for i in ids] == [200, 200, 200]
