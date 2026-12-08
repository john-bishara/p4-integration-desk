"""Webhook outbox (DECISIONS #69): the 202 waits for a local fsync'd SQLite entry, not for Postgres' WAL fsync.

The Postgres insert still happens before the 202 (so the worker, dedup and `RETURNING` behave as before) but commits
with `SET LOCAL synchronous_commit = off`; the outbox entry is discarded only after a later synchronous commit proves
the row reached Postgres' disk, and entries still pending are replayed (idempotently, same id) at start-up and
periodically.
"""

import asyncio
import sqlite3
import sys
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.api import outbox as ob
from p4desk.api.main import create_app
from p4desk.core.config import Settings
from p4desk.db.models import DeliveryStatus, WebhookDelivery
from p4desk.db.repositories import create_workspace
from tests.test_webhooks import STRIPE_SECRET, Env, FakeArq, FlakyArq, _count, _make_env, _stripe


def _entry(ws: uuid.UUID, ext: str = "evt_o", **kw: Any) -> ob.OutboxEntry:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": ws,
        "provider": "stripe",
        "external_delivery_id": ext,
        "signature_valid": True,
        "signature_reason": "ok",
        "headers": {"stripe-signature": "<present>"},
        "payload": {"id": ext, "amount": 1.5, "nested": {"a": [1, "x"]}},
        "http_status": 202,
        "correlation_id": "cid1",
        "created_at": time.time(),
    }
    fields.update(kw)
    return ob.OutboxEntry(**fields)


# ---------- the SQLite outbox on its own ----------


async def test_entry_survives_a_crash_and_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "o.sqlite3"
    box = ob.Outbox(path)
    await box.open()
    e = _entry(uuid.uuid4())
    assert await box.put(e) is True
    # "crash": the process goes without discarding (its directory lock goes with it); the next one finds the entry
    await box.close()
    box2 = ob.Outbox(path)
    await box2.open()
    try:
        assert await box2.pending() == [e]
    finally:
        await box2.close()


async def test_same_workspace_and_external_id_is_refused_while_pending(tmp_path: Path) -> None:
    box = ob.Outbox(tmp_path / "o.sqlite3")
    await box.open()
    try:
        ws = uuid.uuid4()
        first = _entry(ws, "evt_d")
        assert await box.put(first) is True
        assert await box.put(_entry(ws, "evt_d")) is False  # same (workspace, external id): already accepted
        assert await box.put(_entry(uuid.uuid4(), "evt_d")) is True  # other workspace: independent
        await box.discard(first.id)
        assert await box.put(_entry(ws, "evt_d")) is True  # once discarded, the key is free again
    finally:
        await box.close()


async def test_pending_respects_age_and_concurrent_puts_all_land(tmp_path: Path) -> None:
    box = ob.Outbox(tmp_path / "o.sqlite3")
    await box.open()
    try:
        ws = uuid.uuid4()
        old = _entry(ws, "evt_old", created_at=time.time() - 120)
        assert await box.put(old)
        results = await asyncio.gather(*(box.put(_entry(ws, f"evt_{i}")) for i in range(40)))
        assert all(results)
        assert [e.id for e in await box.pending(older_than_s=60)] == [old.id]
        assert len(await box.pending()) == 41
    finally:
        await box.close()


async def test_open_fails_loudly_on_an_unusable_path(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(Exception):  # noqa: B017 - any OS/SQLite error: the API must refuse to start
        await ob.Outbox(blocker / "sub" / "o.sqlite3").open()


async def test_a_second_process_on_the_same_directory_refuses_to_start(tmp_path: Path) -> None:
    """Branch review L-8: the start-up drain replays every entry, so two API processes sharing one outbox directory
    would replay each other's in-flight entries. The directory is locked (an OS lock, gone with its process)."""
    first = ob.Outbox(tmp_path / ob.OUTBOX_FILE)
    await first.open()
    try:
        with pytest.raises(ob.OutboxLocked, match="one WEBHOOK_OUTBOX_DIR per API process"):
            await ob.Outbox(tmp_path / ob.OUTBOX_FILE).open()
    finally:
        await first.close()
    again = ob.Outbox(tmp_path / ob.OUTBOX_FILE)  # released on close (and when a process dies)
    await again.open()
    await again.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
async def test_outbox_file_is_private(tmp_path: Path) -> None:
    box = ob.Outbox(tmp_path / ob.OUTBOX_FILE)
    await box.open()
    try:
        assert await box.put(_entry(uuid.uuid4()))
        for path in tmp_path.iterdir():
            if path.name.startswith(ob.OUTBOX_FILE):
                assert path.stat().st_mode & 0o077 == 0, path.name
    finally:
        await box.close()


async def test_outbox_overwrites_what_it_deletes(tmp_path: Path) -> None:
    box = ob.Outbox(tmp_path / ob.OUTBOX_FILE)
    await box.open()
    try:
        assert await box.secure_delete() is True
    finally:
        await box.close()


async def test_an_old_outbox_file_gets_the_new_columns(tmp_path: Path) -> None:
    path = tmp_path / ob.OUTBOX_FILE
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE outbox (id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, external_delivery_id TEXT NOT NULL,"
        " created_at REAL NOT NULL, body TEXT NOT NULL, UNIQUE (workspace_id, external_delivery_id))"
    )
    conn.commit()
    conn.close()
    box = ob.Outbox(path)
    await box.open()
    try:
        e = _entry(uuid.uuid4())
        assert await box.put(e) and await box.pending() == [e]
    finally:
        await box.close()


async def test_an_undecodable_entry_is_dead_lettered_not_blocking_the_rest(tmp_path: Path) -> None:
    box = ob.Outbox(tmp_path / ob.OUTBOX_FILE)
    await box.open()
    good = _entry(uuid.uuid4(), "evt_good")
    try:
        assert await box.put(good)
        assert await box.put(_entry(uuid.uuid4(), "evt_bad"))
    finally:
        await box.close()
    conn = sqlite3.connect(tmp_path / ob.OUTBOX_FILE)
    conn.execute("UPDATE outbox SET body = 'not json' WHERE external_delivery_id = 'evt_bad'")
    conn.commit()
    conn.close()
    box = ob.Outbox(tmp_path / ob.OUTBOX_FILE)
    await box.open()
    try:
        assert await box.pending() == [good]
        assert [d["external_delivery_id"] for d in await box.dead_letters()] == ["evt_bad"]
    finally:
        await box.close()


# ---------- the gateway with the outbox on ----------


@pytest.fixture
async def oenv(
    pg_url: str, redis_url: str, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Env]:
    monkeypatch.setenv("WEBHOOK_OUTBOX_DIR", str(tmp_path / "outbox"))
    async for e in _make_env(pg_url, redis_url, db_session):
        yield e


def _box(env: Env) -> ob.Outbox:
    box = env.app.state.outbox
    assert isinstance(box, ob.Outbox)
    return box


async def test_outbox_is_on_and_emptied_once_the_row_is_durable(oenv: Env) -> None:
    raw, h = _stripe({"id": "evt_1"})
    r = await oenv.client.post(f"/api/v1/webhooks/stripe/{oenv.ws_id}", content=raw, headers=h)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    row = (await oenv.session.execute(select(WebhookDelivery))).scalar_one()
    assert str(row.id) == r.json()["delivery_id"] and row.processing_ms is not None
    assert await _box(oenv).pending() == []  # the background sync commit confirmed the row, so the entry went


async def test_ack_waits_for_the_outbox_write(oenv: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    box = _box(oenv)
    order: list[str] = []
    real_put, real_enqueue = box.put, oenv.arq.enqueue_job

    async def put(e: ob.OutboxEntry) -> bool:
        order.append("outbox")
        return await real_put(e)

    async def enqueue(*a: Any, **k: Any) -> object:
        order.append("enqueue")
        return await real_enqueue(*a, **k)

    monkeypatch.setattr(box, "put", put)
    monkeypatch.setattr(oenv.arq, "enqueue_job", enqueue)
    raw, h = _stripe({"id": "evt_w"})
    assert (await oenv.client.post(f"/api/v1/webhooks/stripe/{oenv.ws_id}", content=raw, headers=h)).status_code == 202
    assert order == ["outbox", "enqueue"]


async def test_outbox_write_failure_is_503_not_stored_and_retry_succeeds(
    oenv: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    box = _box(oenv)
    real_put = box.put
    calls = {"n": 0}

    async def failing_put(e: ob.OutboxEntry) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        return await real_put(e)

    monkeypatch.setattr(box, "put", failing_put)
    raw, h = _stripe({"id": "evt_f"})
    url = f"/api/v1/webhooks/stripe/{oenv.ws_id}"
    r1 = await oenv.client.post(url, content=raw, headers=h)
    assert r1.status_code == 503 and r1.json()["error"] == "outbox_unavailable"
    assert await _count(oenv.session) == 0 and oenv.arq.calls == []
    r2 = await oenv.client.post(url, content=raw, headers=h)  # the dedup key was released
    assert r2.status_code == 202 and r2.json()["status"] == "queued"
    assert await _count(oenv.session) == 1


async def test_enqueue_failure_discards_the_entry(oenv: Env) -> None:
    oenv.app.state.arq = FlakyArq()
    raw, h = _stripe({"id": "evt_q"})
    r = await oenv.client.post(f"/api/v1/webhooks/stripe/{oenv.ws_id}", content=raw, headers=h)
    assert r.status_code == 503 and r.json()["error"] == "queue_unavailable"
    assert await _count(oenv.session) == 0
    assert await _box(oenv).pending() == []  # a 503 must not be replayed into a row later


async def test_synchronous_commit_is_off_only_inside_the_insert(oenv: Env) -> None:
    raw, h = _stripe({"id": "evt_s"})
    assert (await oenv.client.post(f"/api/v1/webhooks/stripe/{oenv.ws_id}", content=raw, headers=h)).status_code == 202
    # SET LOCAL ends with its transaction: a pooled connection handed out next is back on synchronous commits
    async with oenv.app.state.sessionmaker() as s:
        assert (await s.execute(text("SHOW synchronous_commit"))).scalar_one() == "on"


async def test_crash_after_ack_before_confirm_is_replayed_exactly_once(
    oenv: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill after ack: the API died before the confirming commit and Postgres lost the async commit."""
    from p4desk.api.v1 import webhooks as w

    async def no_confirm(*a: Any, **k: Any) -> None:  # the process dies right after the 202
        return None

    monkeypatch.setattr(w, "_record_processing_ms", no_confirm)
    raw, h = _stripe({"id": "evt_k"})
    r = await oenv.client.post(f"/api/v1/webhooks/stripe/{oenv.ws_id}", content=raw, headers=h)
    assert r.status_code == 202
    did = uuid.UUID(r.json()["delivery_id"])
    await oenv.session.execute(delete(WebhookDelivery))  # Postgres crashed before flushing the async commit
    await oenv.session.commit()
    assert len(await _box(oenv).pending()) == 1

    arq = FakeArq()
    n = await ob.replay(_box(oenv), oenv.app.state.sessionmaker, arq, older_than_s=0)  # what start-up runs
    assert n == 1
    row = (await oenv.session.execute(select(WebhookDelivery))).scalar_one()
    assert row.id == did and row.status is DeliveryStatus.queued and row.external_delivery_id == "evt_k"
    assert row.signature_valid and row.payload == {"id": "evt_k"} and row.headers["stripe-signature"] == "<present>"
    assert arq.calls == [("triage_delivery", (str(did), r.headers["x-correlation-id"]), {"_job_id": str(did)})]
    assert await _box(oenv).pending() == []
    assert await ob.replay(_box(oenv), oenv.app.state.sessionmaker, arq, older_than_s=0) == 0
    assert await _count(oenv.session) == 1


async def test_replay_of_a_row_that_did_reach_postgres_is_idempotent(
    oenv: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash after the async commit reached disk but before the entry was discarded: replay adds nothing."""
    from p4desk.api.v1 import webhooks as w

    async def no_confirm(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(w, "_record_processing_ms", no_confirm)
    raw, h = _stripe({"id": "evt_i"})
    r = await oenv.client.post(f"/api/v1/webhooks/stripe/{oenv.ws_id}", content=raw, headers=h)
    did = uuid.UUID(r.json()["delivery_id"])
    await oenv.session.execute(
        WebhookDelivery.__table__.update().values(status=DeliveryStatus.triaging)  # a worker already claimed it
    )
    await oenv.session.commit()
    xmin_q = text("SELECT xmin::text FROM webhook_deliveries")
    before = (await oenv.session.execute(xmin_q)).scalar_one()
    await oenv.session.commit()
    arq = FakeArq()
    await ob.replay(_box(oenv), oenv.app.state.sessionmaker, arq, older_than_s=0)
    # The replay must WRITE the row (new version) so its synchronous commit waits for the WAL flush; a transaction
    # that only takes an xid (pg_current_xact_id) commits without flushing (measured: ~1 ms vs ~40 ms here).
    assert (await oenv.session.execute(xmin_q)).scalar_one() != before
    await oenv.session.commit()
    await ob.replay(_box(oenv), oenv.app.state.sessionmaker, arq, older_than_s=0)  # a duplicate drain is harmless
    oenv.session.expire_all()
    rows = (await oenv.session.execute(select(WebhookDelivery))).scalars().all()
    assert [(x.id, x.status) for x in rows] == [(did, DeliveryStatus.triaging)]  # not reset, not duplicated
    assert arq.calls == []  # only a row still `queued` under the entry's own id is re-enqueued
    assert await _box(oenv).pending() == []


async def test_replay_keeps_the_entry_while_postgres_is_down(oenv: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    box = _box(oenv)
    e = _entry(oenv.ws_id, "evt_down")
    assert await box.put(e)

    class DeadSessions:
        def __call__(self) -> Any:
            raise ConnectionRefusedError("postgres down")

    assert await ob.replay(box, DeadSessions(), FakeArq(), older_than_s=0) == 0  # type: ignore[arg-type]
    assert [x.id for x in await box.pending()] == [e.id]


async def test_postgres_outage_never_dead_letters_an_entry(oenv: Env, tmp_path: Path) -> None:
    """Connection failures are not the entry's fault: however long Postgres is down, the entry stays pending."""
    box = ob.Outbox(tmp_path / "other" / ob.OUTBOX_FILE, max_attempts=2)
    await box.open()
    try:
        e = _entry(oenv.ws_id, "evt_outage")
        assert await box.put(e)

        class DeadSessions:
            def __call__(self) -> Any:
                raise ConnectionRefusedError("postgres down")

        for _ in range(5):
            await ob.replay(box, DeadSessions(), FakeArq(), older_than_s=0)  # type: ignore[arg-type]
        assert [x.id for x in await box.pending()] == [e.id] and await box.dead_letters() == []
    finally:
        await box.close()


async def test_poison_entry_is_dead_lettered_after_n_failed_replays(oenv: Env, tmp_path: Path) -> None:
    """Branch review L-7: an entry whose replay can never succeed (here its workspace is gone: a foreign-key
    violation) is not retried forever. After `max_attempts` failed replays it moves to the dead-letter table with an
    ERROR log; it is never deleted silently, and the other entries go on."""
    box = ob.Outbox(tmp_path / "other" / ob.OUTBOX_FILE, max_attempts=3)
    await box.open()
    try:
        poison = _entry(uuid.uuid4(), "evt_poison")  # no such workspace
        good = _entry(oenv.ws_id, "evt_fine")
        assert await box.put(poison) and await box.put(good)
        sm = oenv.app.state.sessionmaker
        assert await ob.replay(box, sm, FakeArq(), older_than_s=0) == 1  # good one in; poison: attempt 1
        for _ in range(2):
            await ob.replay(box, sm, FakeArq(), older_than_s=0)
        assert await box.pending() == []
        dead = await box.dead_letters()
        assert [(d["id"], d["attempts"]) for d in dead] == [(str(poison.id), 3)]
        assert dead[0]["last_error"] == "IntegrityError"  # the type only: the message can quote payload values
    finally:
        await box.close()


def test_max_attempts_setting_has_a_ten_minute_default() -> None:
    assert Settings().webhook_outbox_max_attempts * ob.REPLAY_INTERVAL_S == 600


async def test_dedup_holds_across_outbox_and_database(oenv: Env) -> None:
    """Accepted (in the outbox) but not in Postgres: a resend is NOT answered from the entry (it may still be
    discarded by a request that fails), it is stored synchronously; the drain then adds nothing: one row, one job."""
    box = _box(oenv)
    e = _entry(oenv.ws_id, "evt_dd", payload={"id": "evt_dd"})
    assert await box.put(e)
    await oenv.redis.set(f"dedup:{oenv.ws_id}:stripe:evt_dd", "1")
    raw, h = _stripe({"id": "evt_dd"})
    url = f"/api/v1/webhooks/stripe/{oenv.ws_id}"
    r = await oenv.client.post(url, content=raw, headers=h)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    did = r.json()["delivery_id"]
    assert await _count(oenv.session) == 1 and len(oenv.arq.calls) == 1
    replay_arq = FakeArq()
    await ob.replay(box, oenv.app.state.sessionmaker, replay_arq, older_than_s=0)  # superseded: nothing added
    rows = (await oenv.session.execute(select(WebhookDelivery))).scalars().all()
    assert [str(x.id) for x in rows] == [did] and replay_arq.calls == []
    assert await box.pending() == []
    r = await oenv.client.post(url, content=raw, headers=h)  # and the database dedups the next resend
    assert r.status_code == 202 and r.json() == {"status": "duplicate"}
    assert await _count(oenv.session) == 1


async def test_concurrent_duplicate_is_not_acked_on_an_entry_that_is_then_discarded(
    oenv: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stages its entry, B (same event) arrives, then A's insert fails: B's 202 must still stand for a row."""
    from p4desk.api.v1 import webhooks as w

    real = w.insert_delivery_id
    a_staged, release_a = asyncio.Event(), asyncio.Event()
    calls = {"n": 0}

    async def insert(*a: Any, **k: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:  # request A: hold, then fail
            a_staged.set()
            await release_a.wait()
            raise RuntimeError("insert failed")
        return await real(*a, **k)

    monkeypatch.setattr(w, "insert_delivery_id", insert)
    raw, h = _stripe({"id": "evt_race"})
    url = f"/api/v1/webhooks/stripe/{oenv.ws_id}"

    async def post_a() -> int:
        try:
            return (await oenv.client.post(url, content=raw, headers=h)).status_code
        except RuntimeError:
            return 500

    task_a = asyncio.create_task(post_a())
    await a_staged.wait()
    task_b = asyncio.create_task(oenv.client.post(url, content=raw, headers=h))
    for _ in range(100):  # let B run as far as it can while A is held
        if task_b.done():
            break
        await asyncio.sleep(0.01)
    release_a.set()
    status_a, rb = await task_a, await task_b
    assert status_a >= 500
    assert rb.status_code == 202
    if rb.json()["status"] == "duplicate":
        pytest.fail("B was acked as a duplicate of A, whose entry was then discarded")
    assert await _count(oenv.session) == 1  # B's 2xx stands for a stored row


async def test_startup_replays_what_a_crashed_process_left(
    pg_url: str, redis_url: str, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outdir = tmp_path / "outbox"
    monkeypatch.setenv("WEBHOOK_OUTBOX_DIR", str(outdir))
    key = Fernet.generate_key().decode()
    ws = await create_workspace(db_session, "acme", {"stripe": STRIPE_SECRET}, key)
    await db_session.commit()
    crashed = ob.Outbox(outdir / ob.OUTBOX_FILE)
    await crashed.open()
    e = _entry(ws.id, "evt_boot")
    assert await crashed.put(e)
    await crashed.close()  # the old process is gone; its entry is on disk

    app = create_app(Settings(database_url=pg_url, redis_url=redis_url, fernet_key=key))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t"):
            for _ in range(100):
                if not await app.state.outbox.pending():
                    break
                await asyncio.sleep(0.05)
            assert await app.state.outbox.pending() == []
    rows = (await db_session.execute(select(WebhookDelivery))).scalars().all()
    assert [r.id for r in rows] == [e.id]


async def test_outbox_off_keeps_the_synchronous_path(
    pg_url: str, redis_url: str, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEBHOOK_OUTBOX_DIR", "")
    async for env in _make_env(pg_url, redis_url, db_session):
        assert env.app.state.outbox is None
        raw, h = _stripe({"id": "evt_off"})
        r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)
        assert r.status_code == 202 and r.json()["status"] == "queued"
        assert await _count(env.session) == 1
