"""SQLite storage: deliveries, the event job queue (idempotency), orders, incidents and the audit log."""
import hashlib
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    provider TEXT NOT NULL,          -- stripe | github | demo_api | unknown
    kind TEXT NOT NULL,              -- webhook | api_call
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    headers_json TEXT NOT NULL,
    body BLOB NOT NULL,              -- raw bytes, needed to re-check the signature
    event_id TEXT,
    event_type TEXT,
    sig_ok INTEGER,                  -- 1 / 0 / NULL (not a signed endpoint)
    sig_reason TEXT,
    status_code INTEGER NOT NULL,
    response_body TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    replay_of INTEGER,
    note TEXT
);
-- The job queue: one row per event. The receiver acknowledges (200) once the row exists; a worker processes it.
-- queued -> processing (with a lease) -> done, or failed -> retried with backoff -> dead after the last attempt.
-- A crashed worker's lease expires and the job is taken again.
CREATE TABLE IF NOT EXISTS events (
    provider TEXT NOT NULL,
    event_id TEXT NOT NULL,
    delivery_id INTEGER,             -- the delivery that queued it (latest, if a failed event was re-sent)
    event_type TEXT,
    payload TEXT NOT NULL,
    state TEXT NOT NULL,             -- queued | processing | done | failed (retry due at not_before) | dead
    attempts INTEGER NOT NULL DEFAULT 0,  -- every claim ever: fences late results, never reset
    tries INTEGER NOT NULL DEFAULT 0,     -- claims since it was last (re)queued: drives the backoff and "dead"
    lease_until REAL,
    not_before REAL,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    body_sha256 TEXT,                -- hash of the signed body: dedupe across delivery ids, guard requeues
    PRIMARY KEY (provider, event_id)
);
CREATE INDEX IF NOT EXISTS events_by_state ON events (state, updated_at);
CREATE INDEX IF NOT EXISTS events_by_delivery ON events (delivery_id);
-- The handler's one real side effect, so "processed exactly once" can be checked.
CREATE TABLE IF NOT EXISTS orders (
    event_id TEXT PRIMARY KEY,
    payment_intent TEXT,
    amount INTEGER,
    currency TEXT,
    created_at TEXT NOT NULL
);
-- Demo faults, kept apart from the deliveries so no tool (and so no model) can read them.
CREATE TABLE IF NOT EXISTS injected_faults (
    provider TEXT NOT NULL,
    event_id TEXT NOT NULL,
    fault TEXT NOT NULL,
    PRIMARY KEY (provider, event_id)
);
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    delivery_id INTEGER,
    pasted_text TEXT,
    customer_message TEXT,
    engine TEXT,
    status TEXT NOT NULL DEFAULT 'open',   -- open | diagnosed | sent
    diagnosis_json TEXT,
    reply_final TEXT,
    approved_by TEXT,
    approved_at TEXT
);
-- Reviewer logins: the session cookie carries a nonce that must be listed here, so logging out revokes it.
CREATE TABLE IF NOT EXISTS reviewer_sessions (
    nonce TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);
-- Login attempts per client key, kept across restarts (the throttle used to live in memory).
CREATE TABLE IF NOT EXISTS login_attempts (
    client TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS login_attempts_by_client ON login_attempts (client, ts);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,       -- system | model | tool | reviewer | demo
    action TEXT NOT NULL,
    input_id TEXT,
    detail TEXT,
    result TEXT
);
"""


# Providers whose event id is a header outside the signature (GitHub's X-GitHub-Delivery): the signed body is
# what proves an event, so it is deduped by body hash too and never swapped on a requeue (L-2).
BODY_GUARDED_PROVIDERS = {"github"}
DELIVERY_COLUMNS = frozenset({
    "received_at", "provider", "kind", "method", "path", "headers_json", "body", "event_id", "event_type", "sig_ok",
    "sig_reason", "status_code", "response_body", "latency_ms", "replay_of", "note"})


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Db:
    """One shared connection guarded by a lock: simple and safe for a single-process app."""

    PRUNE_EVERY = 500  # check retention once per this many stored deliveries

    def __init__(self, path: str, max_deliveries: int | None = None, body_dedupe: bool = True,
                 max_audit_rows: int | None = None):
        self.max_deliveries = max_deliveries
        self.max_audit_rows = max_audit_rows
        self.body_dedupe = body_dedupe  # off only where a store is built on purpose (the semisynth benchmark builder)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            if path != ":memory:":
                # WAL + NORMAL: a commit no longer waits for a full disk flush (still crash-safe for the database;
                # the last commits before a power cut may be lost). Without it a burst spends its time in fsync.
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """Columns added after the first release: CREATE TABLE IF NOT EXISTS does not add them to an old file."""
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(events)")}
        if "body_sha256" not in columns:
            self.conn.execute("ALTER TABLE events ADD COLUMN body_sha256 TEXT")
        self.conn.execute("CREATE INDEX IF NOT EXISTS events_by_body ON events (provider, body_sha256)")
        self.conn.commit()

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            try:
                cur = self.conn.execute(sql, params)
            except Exception:
                self.conn.rollback()  # never leave a transaction (and its write lock) open
                raise
            self.conn.commit()
            return cur

    def one(self, sql: str, params: tuple = ()) -> dict | None:
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, params: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # --- audit -----------------------------------------------------------
    def audit(self, actor: str, action: str, input_id: object = None, detail: object = None,
              result: object = None) -> None:
        def text(v):
            return v if v is None or isinstance(v, str) else json.dumps(v, default=str)
        self.execute(
            "INSERT INTO audit (ts, actor, action, input_id, detail, result) VALUES (?,?,?,?,?,?)",
            (now_iso(), actor, action, None if input_id is None else str(input_id), text(detail), text(result)),
        )

    # --- deliveries ------------------------------------------------------
    def add_delivery(self, **row) -> int:
        row.setdefault("received_at", now_iso())
        unknown = set(row) - DELIVERY_COLUMNS
        if unknown:  # column names go into the SQL text, so only the table's own columns are accepted
            raise ValueError(f"unknown deliveries column(s): {sorted(unknown)}")
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self.execute(f"INSERT INTO deliveries ({cols}) VALUES ({marks})", tuple(row.values()))  # nosec B608
        new_id = int(cur.lastrowid)
        if new_id % self.PRUNE_EVERY == 0:
            if self.max_deliveries:
                self.prune_deliveries(self.max_deliveries)
            if self.max_audit_rows:
                self.prune_audit(self.max_audit_rows)
        return new_id

    def prune_deliveries(self, keep: int) -> int:
        """Retention: delete deliveries older than the newest `keep`, except any an event, an incident or a
        replay still points to. Returns how many deliveries went. Their audit rows stay (branch review L-6): unsigned
        traffic must not be able to erase the record of a forged signature; the audit table has its own cap."""
        cur = self.execute(
            "DELETE FROM deliveries WHERE id <= (SELECT MAX(id) FROM deliveries) - ? "
            "AND id NOT IN (SELECT delivery_id FROM events WHERE delivery_id IS NOT NULL) "
            "AND id NOT IN (SELECT delivery_id FROM incidents WHERE delivery_id IS NOT NULL) "
            "AND id NOT IN (SELECT replay_of FROM deliveries WHERE replay_of IS NOT NULL)", (keep,))
        return cur.rowcount

    def prune_audit(self, keep: int) -> int:
        """Retention of the audit table (DESK_MAX_AUDIT_ROWS, far above DESK_MAX_DELIVERIES): only the oldest rows
        past the newest `keep` go. Returns how many went."""
        cur = self.execute("DELETE FROM audit WHERE id <= (SELECT MAX(id) FROM audit) - ?", (keep,))
        return cur.rowcount

    def get_delivery(self, delivery_id: int) -> dict | None:
        return self.one("SELECT * FROM deliveries WHERE id = ?", (delivery_id,))

    # --- job queue -------------------------------------------------------
    def enqueue(self, provider: str, event_id: str, event_type: str | None, payload: str) -> str:
        """Returns 'queued' (new), 'requeued' (it had failed: a re-send or replay gives it a fresh go) or
        'duplicate' (already queued, running or done; or the same signed body already arrived under another id,
        since GitHub's delivery id is not covered by the signature; or, for GitHub, a different body under a failed
        id)."""
        body_sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        guarded = provider in BODY_GUARDED_PROVIDERS
        with self.lock:
            try:
                twin = guarded and self.body_dedupe and self.conn.execute(
                    "SELECT 1 FROM events WHERE provider=? AND body_sha256=? AND event_id != ? LIMIT 1",
                    (provider, body_sha, event_id)).fetchone()
                if twin:
                    return "duplicate"
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO events (provider, event_id, event_type, payload, state, updated_at, "
                    "body_sha256) VALUES (?,?,?,?, 'queued', ?, ?)",
                    (provider, event_id, event_type, payload, now_iso(), body_sha))
                if cur.rowcount:
                    outcome = "queued"
                else:  # guarded: only a failed or dead job is put back, never one another worker is running.
                    # Where the id is not signed (GitHub), only with the body it already had, so a captured signed
                    # body cannot take over another event; a Stripe body signs its own id, so a re-send may differ.
                    cur = self.conn.execute(
                        "UPDATE events SET state='queued', payload=?, last_error=NULL, not_before=NULL, tries=0, "
                        "updated_at=?, body_sha256=? WHERE provider=? AND event_id=? AND state IN ('failed', 'dead') "
                        "AND (? = 0 OR payload = ?)",
                        (payload, now_iso(), body_sha, provider, event_id, int(guarded), payload))
                    outcome = "requeued" if cur.rowcount else "duplicate"
                self.conn.commit()
                return outcome
            except Exception:
                self.conn.rollback()
                raise

    def claim_next(self, lease_s: float, now: float | None = None) -> dict | None:
        """Take the oldest job that is queued, due for a retry, or whose worker's lease ran out (it crashed).
        One UPDATE ... RETURNING statement, so two workers (even in two processes) cannot claim the same job."""
        now = time.time() if now is None else now
        with self.lock:
            try:
                row = self.conn.execute(
                    "UPDATE events SET state='processing', attempts=attempts+1, tries=tries+1, lease_until=?, updated_at=? "
                    "WHERE rowid = (SELECT rowid FROM events WHERE state='queued' "
                    "OR (state='failed' AND not_before <= ?) OR (state='processing' AND lease_until < ?) "
                    "ORDER BY updated_at LIMIT 1) RETURNING *", (now + lease_s, now_iso(), now, now)).fetchone()
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
        return dict(row) if row else None

    def finish_job(self, job: dict, state: str, error: str | None = None, not_before: float | None = None) -> bool:
        """Record the result of one attempt. Fenced by the attempt number: a worker whose lease ran out and whose
        job was taken over cannot overwrite the newer attempt's result. Returns False if it was fenced off."""
        cur = self.execute(
            "UPDATE events SET state=?, last_error=?, not_before=?, lease_until=NULL, updated_at=? "
            "WHERE provider=? AND event_id=? AND attempts=? AND state='processing'",
            (state, error, not_before, now_iso(), job["provider"], job["event_id"], job["attempts"]))
        return bool(cur.rowcount)

    def job(self, provider: str, event_id: str | None) -> dict | None:
        if not event_id:
            return None
        return self.one("SELECT state, attempts, tries, last_error, not_before, delivery_id FROM events "
                        "WHERE provider=? AND event_id=?",
                        (provider, event_id))

    def is_processed(self, provider: str, event_id: str) -> bool:
        job = self.job(provider, event_id)
        return bool(job and job["state"] == "done")

    def register_fault(self, provider: str, event_id: str, fault: str) -> None:
        self.execute("INSERT OR REPLACE INTO injected_faults (provider, event_id, fault) VALUES (?,?,?)",
                     (provider, event_id, fault))

    def injected_fault(self, provider: str, event_id: str) -> str | None:
        row = self.one("SELECT fault FROM injected_faults WHERE provider=? AND event_id=?", (provider, event_id))
        return row["fault"] if row else None

