"""Webhook outbox (DECISIONS #69): the durable write the gateway's 202 waits for when `WEBHOOK_OUTBOX_DIR` is set.

One SQLite file in WAL mode with `synchronous=FULL`, so a committed `put` has been fsync'd to the local disk. A single
writer thread owns the connection (the event loop never blocks on the fsync) and commits every `put` queued while
the previous commit ran in ONE transaction, so concurrent requests share one fsync (group commit). The entry holds
the whole row the gateway inserts, under the id the 202 announces, and is unique on (workspace, external id) while
pending. That is stricter than the `webhook_deliveries` key, which also has the provider (I-7): two providers' events
with one id only make the second `put` find a pending entry, and that request takes the synchronous insert instead.

Lifecycle: the gateway `put`s (fsync), inserts the row into Postgres with `synchronous_commit` off for that one
transaction, enqueues, answers. After the response, a synchronous commit that updates the row proves the async
commit is on Postgres' disk too, and the entry is `discard`ed. Anything still pending (API or Postgres crashed in
between) is re-inserted by `replay`, at start-up and periodically, with `ON CONFLICT DO NOTHING` under the same id,
so a drain that runs twice, or races the gateway's own insert, still leaves one row.

The file must live on a persistent disk local to the API process (a named volume in Compose): an entry on a disk
that is lost with the container is lost with it.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.db.models import DeliveryStatus, Provider, WebhookDelivery
from p4desk.db.repositories import DELIVERY_CONFLICT_KEY

log = structlog.get_logger(__name__)

OUTBOX_FILE = "webhook-outbox.sqlite3"
MAX_BATCH = 256
REPLAY_INTERVAL_S = 15.0  # how often a running API re-drains entries...
REPLAY_MIN_AGE_S = 30.0  # ...older than this (a normal entry is discarded within a commit's time of its 202)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    external_delivery_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    body TEXT NOT NULL,
    UNIQUE (workspace_id, external_delivery_id)
)
"""


@dataclass(frozen=True)
class OutboxEntry:
    id: uuid.UUID
    workspace_id: uuid.UUID
    provider: str
    external_delivery_id: str
    signature_valid: bool
    signature_reason: str | None
    headers: dict[str, str]
    payload: dict[str, Any]
    http_status: int
    correlation_id: str | None
    created_at: float = field(default_factory=time.time)

    def _body(self) -> str:
        return json.dumps(
            {
                "provider": self.provider,
                "signature_valid": self.signature_valid,
                "signature_reason": self.signature_reason,
                "headers": self.headers,
                "payload": self.payload,
                "http_status": self.http_status,
                "correlation_id": self.correlation_id,
            },
            ensure_ascii=False,
            allow_nan=False,
        )

    @classmethod
    def _from_row(cls, row: tuple[str, str, str, float, str]) -> OutboxEntry:
        id_, ws, ext, created_at, body = row
        b = json.loads(body)
        return cls(
            id=uuid.UUID(id_),
            workspace_id=uuid.UUID(ws),
            provider=b["provider"],
            external_delivery_id=ext,
            signature_valid=b["signature_valid"],
            signature_reason=b["signature_reason"],
            headers=b["headers"],
            payload=b["payload"],
            http_status=b["http_status"],
            correlation_id=b["correlation_id"],
            created_at=created_at,
        )


@dataclass
class _Op:
    kind: str  # "put" | "discard" | "pending"
    arg: Any
    loop: asyncio.AbstractEventLoop
    fut: asyncio.Future[Any]


def _resolve(fut: asyncio.Future[Any], result: Any = None, exc: BaseException | None = None) -> None:
    if fut.done():
        return
    if exc is not None:
        fut.set_exception(exc)
    else:
        fut.set_result(result)


class Outbox:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._q: queue.SimpleQueue[_Op | None] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None

    async def open(self) -> None:
        """Create the file and start the writer thread. Raises if the file cannot be opened in WAL mode."""
        loop = asyncio.get_running_loop()
        ready: asyncio.Future[None] = loop.create_future()
        self._thread = threading.Thread(target=self._run, args=(loop, ready), name="webhook-outbox", daemon=True)
        self._thread.start()
        try:
            await ready
        except BaseException:
            self._thread.join(timeout=5)
            self._thread = None
            raise

    async def close(self) -> None:
        if self._thread is None:
            return
        self._q.put(None)
        await asyncio.to_thread(self._thread.join, 10)
        self._thread = None

    async def _submit(self, kind: str, arg: Any) -> Any:
        if self._thread is None:
            raise RuntimeError("outbox is not open")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._q.put(_Op(kind, arg, loop, fut))
        return await fut

    async def put(self, entry: OutboxEntry) -> bool:
        """Store and fsync. False (nothing written) if (workspace, external id) is already pending."""
        row = (str(entry.id), str(entry.workspace_id), entry.external_delivery_id, entry.created_at, entry._body())
        result: bool = await self._submit("put", row)  # serialised here: a bad entry never fails its batch-mates
        return result

    async def discard(self, entry_id: uuid.UUID) -> None:
        """Remove an entry. Not fsync'd: if the removal is lost in a crash, `replay` repeats a no-op."""
        await self._submit("discard", entry_id)

    async def pending(self, older_than_s: float = 0.0) -> list[OutboxEntry]:
        entries: list[OutboxEntry] = await self._submit("pending", older_than_s)
        return entries

    # ---- writer thread ----

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=10)
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            conn.close()
            raise OSError(f"outbox journal_mode is {mode}, not wal")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute(_SCHEMA)
        if hasattr(os, "O_DIRECTORY"):  # POSIX: make the new file's directory entries durable too
            dfd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        return conn

    def _run(self, loop: asyncio.AbstractEventLoop, ready: asyncio.Future[None]) -> None:
        try:
            conn = self._connect()
        except BaseException as exc:
            loop.call_soon_threadsafe(_resolve, ready, None, exc)
            return
        loop.call_soon_threadsafe(_resolve, ready)
        stop = False
        try:
            while not stop:
                first = self._q.get()
                if first is None:
                    break
                batch = [first]
                while len(batch) < MAX_BATCH:  # everything queued meanwhile shares this commit's fsync
                    try:
                        nxt = self._q.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        stop = True
                        break
                    batch.append(nxt)
                self._execute(conn, batch)
        finally:
            conn.close()

    def _execute(self, conn: sqlite3.Connection, batch: list[_Op]) -> None:
        durable = any(op.kind == "put" for op in batch)
        results: list[tuple[_Op, Any, BaseException | None]] = []
        try:
            # a batch of only discards/reads need not wait for the disk (a lost discard is replayed as a no-op)
            conn.execute(f"PRAGMA synchronous={'FULL' if durable else 'NORMAL'}")
            conn.execute("BEGIN IMMEDIATE")
            for op in batch:
                results.append((op, self._apply(conn, op), None))
            conn.execute("COMMIT")
        except BaseException as failure:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            results = [(op, None, failure) for op in batch]
        for op, result, exc in results:
            op.loop.call_soon_threadsafe(_resolve, op.fut, result, exc)

    @staticmethod
    def _apply(conn: sqlite3.Connection, op: _Op) -> Any:
        if op.kind == "put":
            cur = conn.execute(
                "INSERT OR IGNORE INTO outbox (id, workspace_id, external_delivery_id, created_at, body)"
                " VALUES (?, ?, ?, ?, ?)",
                op.arg,
            )
            return cur.rowcount == 1
        if op.kind == "discard":
            conn.execute("DELETE FROM outbox WHERE id = ?", (str(op.arg),))
            return None
        if op.kind == "pending":
            rows = conn.execute(
                "SELECT id, workspace_id, external_delivery_id, created_at, body FROM outbox"
                " WHERE created_at <= ? ORDER BY created_at",
                (time.time() - float(op.arg),),
            ).fetchall()
            return [OutboxEntry._from_row(r) for r in rows]
        raise ValueError(op.kind)


async def replay(
    outbox: Outbox,
    sessionmaker: async_sessionmaker[AsyncSession] | Callable[[], Any],
    arq: Any,
    *,
    older_than_s: float,
) -> int:
    """Re-insert pending entries into Postgres (idempotent: same id, `ON CONFLICT DO NOTHING`), wait for that
    commit (made to write WAL) to be flushed, re-enqueue a row that is still `queued` under the entry's own id,
    then discard the entry. An entry whose insert fails (Postgres down) stays for the next round. Returns how many
    rows it inserted."""
    inserted = 0
    for e in await outbox.pending(older_than_s):
        try:
            async with sessionmaker() as s:
                stmt = (
                    pg_insert(WebhookDelivery)
                    .values(
                        id=e.id,
                        workspace_id=e.workspace_id,
                        provider=Provider(e.provider),
                        external_delivery_id=e.external_delivery_id,
                        signature_valid=e.signature_valid,
                        signature_reason=e.signature_reason,
                        headers=e.headers,
                        payload=e.payload,
                        http_status=e.http_status,
                        processing_ms=None,
                    )
                    .on_conflict_do_nothing(index_elements=DELIVERY_CONFLICT_KEY)
                    .returning(WebhookDelivery.id)
                )
                new_id = (await s.execute(stmt)).scalar_one_or_none()
                row = (
                    await s.execute(
                        select(WebhookDelivery.id, WebhookDelivery.status).where(
                            WebhookDelivery.workspace_id == e.workspace_id,
                            WebhookDelivery.provider == Provider(e.provider),
                            WebhookDelivery.external_delivery_id == e.external_delivery_id,
                        )
                    )
                ).one()
                # Write the row (a no-op update still writes a new version to the WAL) so this synchronous COMMIT
                # waits for the WAL flush past it: the row, whether inserted now or by the gateway's asynchronous
                # commit earlier, is then on Postgres' disk. A transaction that writes nothing (ON CONFLICT DO
                # NOTHING that hit, or only taking an xid) commits WITHOUT a flush (measured: ~1 ms vs ~40 ms).
                # updated_at kept explicitly: it is the worker's claim token (DECISIONS #60).
                touch = update(WebhookDelivery).where(WebhookDelivery.id == row.id)
                await s.execute(touch.values(updated_at=WebhookDelivery.updated_at))
                await s.commit()
        except Exception as exc:
            log.warning("outbox_replay_failed", delivery_id=str(e.id), error_type=type(exc).__name__)
            continue
        if new_id is not None:
            inserted += 1
        if row.id != e.id:
            log.warning("outbox_replay_superseded", delivery_id=str(e.id), existing_id=str(row.id))
        elif row.status is DeliveryStatus.queued and arq is not None:
            try:  # same _job_id as the gateway: a job that still exists makes this a no-op
                await arq.enqueue_job("triage_delivery", str(e.id), e.correlation_id, _job_id=str(e.id))
            except Exception as exc:  # the row is durable and `queued`: the worker's reconciler re-enqueues it
                log.warning("outbox_replay_enqueue_failed", delivery_id=str(e.id), error_type=type(exc).__name__)
        await outbox.discard(e.id)
        if new_id is not None:
            log.info("outbox_replayed", delivery_id=str(e.id))
    return inserted


async def replay_forever(outbox: Outbox, app_state: Any) -> None:
    """Start-up drain of everything, then every REPLAY_INTERVAL_S of entries older than REPLAY_MIN_AGE_S (covers
    a Postgres crash that loses asynchronous commits while this API keeps running)."""
    older_than = 0.0
    while True:
        try:
            await replay(outbox, app_state.sessionmaker, getattr(app_state, "arq", None), older_than_s=older_than)
        except Exception as exc:
            log.error("outbox_replay_round_failed", error_type=type(exc).__name__)
        older_than = REPLAY_MIN_AGE_S
        await asyncio.sleep(REPLAY_INTERVAL_S)
