"""Edge cases from the code review: body limits without Content-Length, cancelled handlers, SQLite errors."""
import asyncio
import json
import sqlite3
import time

import pytest

from desk import receiver
from desk.db import Db
from desk.signatures import sign_stripe
from tests.conftest import STRIPE_SECRET, stripe_event


def chunks(total: int, size: int = 64_000):
    sent = 0
    while sent < total:
        n = min(size, total - sent)
        sent += n
        yield b"x" * n


def test_chunked_body_over_limit_is_rejected_without_reading_it_all(client, app):
    r = client.post("/webhooks/stripe", content=chunks(receiver.MAX_BODY_BYTES * 3),
                    headers={"Stripe-Signature": "t=1,v1=abc"})
    assert r.status_code == 413
    d = app.state.db.one("SELECT * FROM deliveries ORDER BY id DESC LIMIT 1")
    assert len(bytes(d["body"])) <= 1000


def test_chunked_post_to_unknown_path_is_capped(client, app):
    r = client.post("/webhook/strpe", content=chunks(receiver.MAX_BODY_BYTES * 3))
    assert r.status_code == 404
    d = app.state.db.one("SELECT * FROM deliveries ORDER BY id DESC LIMIT 1")
    assert len(bytes(d["body"])) <= receiver.MAX_BODY_BYTES


def test_cancelled_handler_releases_the_idempotency_claim(app, monkeypatch):
    async def cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(receiver, "handle_event", cancelled)
    import httpx

    async def send():
        body = json.dumps(stripe_event("evt_cancel")).encode()
        headers = {"Stripe-Signature": sign_stripe(body, STRIPE_SECRET, int(time.time()))}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            with pytest.raises(BaseException):
                await c.post("/webhooks/stripe", content=body, headers=headers)

    asyncio.run(send())
    assert not app.state.db.is_processed("stripe", "evt_cancel")


def test_failed_insert_does_not_leave_a_transaction_open(tmp_path):
    db = Db(str(tmp_path / "d.db"))
    assert db.mark_processed("stripe", "evt_1", 1)
    assert not db.mark_processed("stripe", "evt_1", 1)
    assert not db.conn.in_transaction
    other = sqlite3.connect(str(tmp_path / "d.db"), timeout=0.2)
    other.execute("INSERT INTO audit (ts, actor, action) VALUES ('t', 'x', 'y')")
    other.commit()


def test_verify_signature_tool_survives_non_ascii_timestamp(app):
    from desk.tools import Toolbox
    body = json.dumps(stripe_event()).encode()
    did = app.state.db.add_delivery(
        provider="stripe", kind="webhook", method="POST", path="/webhooks/stripe",
        headers_json=json.dumps({"stripe-signature": "t=²,v1=abc"}), body=body, status_code=400,
        response_body="{}", latency_ms=1.0)
    result = asyncio.run(Toolbox(app).run_tool("verify_signature", {"delivery_id": did}))
    assert "error" not in result and result["result"] == "malformed_header"


def test_concurrent_replays_respect_the_limit(app):
    from desk.tools import MAX_REPLAYS_PER_DELIVERY, Toolbox
    body = json.dumps(stripe_event("evt_replay_race")).encode()
    headers = {"stripe-signature": sign_stripe(body, STRIPE_SECRET, int(time.time()))}
    did = app.state.db.add_delivery(
        provider="stripe", kind="webhook", method="POST", path="/webhooks/stripe",
        headers_json=json.dumps(headers), body=body, status_code=200, response_body="{}", latency_ms=1.0,
        sig_ok=1, sig_reason="ok")

    async def many():
        box = Toolbox(app)
        return await asyncio.gather(*[box.run_tool("replay_delivery", {"delivery_id": did}) for _ in range(6)])

    asyncio.run(many())
    n = app.state.db.one("SELECT COUNT(*) AS n FROM deliveries WHERE replay_of=?", (did,))["n"]
    assert n == MAX_REPLAYS_PER_DELIVERY


def test_web_module_import_is_not_optional():
    import inspect

    from desk import app as app_module
    assert "except ImportError" not in inspect.getsource(app_module)


def test_odd_event_types_never_build_a_schema_path():
    from desk.payload_schema import required_fields
    assert required_fields("stripe", "../../../etc/passwd") == required_fields("stripe", "unknown.event")
