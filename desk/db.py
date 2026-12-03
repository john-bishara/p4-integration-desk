"""SQLite storage: deliveries, processed events (idempotency), incidents and the audit log."""
import json
import sqlite3
import threading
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
CREATE TABLE IF NOT EXISTS processed_events (
    provider TEXT NOT NULL,
    event_id TEXT NOT NULL,
    delivery_id INTEGER NOT NULL,
    processed_at TEXT NOT NULL,
    PRIMARY KEY (provider, event_id)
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


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Db:
    """One shared connection guarded by a lock: simple and safe for a single-process app."""

    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)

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
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self.execute(f"INSERT INTO deliveries ({cols}) VALUES ({marks})", tuple(row.values()))
        return int(cur.lastrowid)

    def get_delivery(self, delivery_id: int) -> dict | None:
        return self.one("SELECT * FROM deliveries WHERE id = ?", (delivery_id,))

    def mark_processed(self, provider: str, event_id: str, delivery_id: int) -> bool:
        """Insert the event as processed. Returns False if it was already processed."""
        try:
            self.execute(
                "INSERT INTO processed_events (provider, event_id, delivery_id, processed_at) VALUES (?,?,?,?)",
                (provider, event_id, delivery_id, now_iso()),
            )
            return True
        except sqlite3.IntegrityError:
            return False

    def register_fault(self, provider: str, event_id: str, fault: str) -> None:
        self.execute("INSERT OR REPLACE INTO injected_faults (provider, event_id, fault) VALUES (?,?,?)",
                     (provider, event_id, fault))

    def injected_fault(self, provider: str, event_id: str) -> str | None:
        row = self.one("SELECT fault FROM injected_faults WHERE provider=? AND event_id=?", (provider, event_id))
        return row["fault"] if row else None

    def is_processed(self, provider: str, event_id: str) -> bool:
        return self.one("SELECT 1 AS x FROM processed_events WHERE provider=? AND event_id=?",
                        (provider, event_id)) is not None
