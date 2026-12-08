"""Spend control for live Claude calls (M-5, L-14): a daily cap kept in the database, a per-run limit the
engine enforces before every model call, and a global limit on live runs at once.

How the three fit together: a run first takes a slot (at most `max_concurrent` live runs at once), then reserves
its per-run limit against today's cap. The engine refuses any model call whose worst case (every input byte as a
token at the dearest input price, plus max_tokens at the output price) would take the run past that limit, so a
run can never cost more than it reserved. Afterwards the reservation is swapped for the real cost.
"""
import json
from datetime import datetime, timezone

from desk.db import Db
from desk.llm import PRICES

MESSAGE_OVERHEAD_TOKENS = 2000  # role markers, tool-use framing and the like, on top of the bytes sent


class SpendLimitReached(Exception):
    """The next model call could take this run past its per-run limit."""


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _size(value) -> int:
    """UTF-8 bytes of everything sent. A token is at least one byte, so this bounds the input tokens."""
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, dict):
        return sum(_size(k) + _size(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return sum(_size(v) for v in value)
    if hasattr(value, "model_dump"):  # SDK content blocks kept unchanged in the message history
        return _size(value.model_dump(mode="json"))
    return len(json.dumps(value, default=str).encode("utf-8"))


def worst_case_call_usd(model: str, request: dict) -> float:
    """Upper bound of one messages.create call: all input billed at the dearest input rate (cache writes cost
    more than plain input), plus every allowed output token."""
    p_in, p_out, _p_read, p_write = PRICES.get(model, (0, 0, 0, 0))
    sent = {k: v for k, v in request.items() if k in ("system", "tools", "messages", "output_config")}
    tokens_in = _size(sent) + MESSAGE_OVERHEAD_TOKENS
    return (tokens_in * max(p_in, p_write) + int(request.get("max_tokens", 0)) * p_out) / 1_000_000


class LiveBudget:
    """Daily spend cap kept in the database. A call first reserves `reserve_usd`; afterwards the reservation is
    swapped for the real cost (or kept, if the cost is unknown because the call failed). One table per pool."""

    TABLES = {"live_spend", "engine_spend"}

    def __init__(self, db: Db, cap_usd: float, reserve_usd: float, table: str = "live_spend"):
        if table not in self.TABLES:
            raise ValueError(f"unknown spend table {table!r}")
        self.db, self.cap, self.reserve_usd, self.table = db, cap_usd, reserve_usd, table
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} (day TEXT PRIMARY KEY, usd REAL NOT NULL, "  # nosec B608
                   "calls INTEGER NOT NULL)")

    def spent(self, day: str | None = None) -> float:
        row = self.db.one(f"SELECT usd FROM {self.table} WHERE day=?", (day or today(),))  # nosec B608
        return row["usd"] if row else 0.0

    def reserve(self, day: str | None = None) -> bool:
        """Atomically add a reservation if it still fits under the cap."""
        day = day or today()
        self.db.execute(f"INSERT OR IGNORE INTO {self.table} (day, usd, calls) VALUES (?, 0, 0)", (day,))  # nosec B608
        cur = self.db.execute(f"UPDATE {self.table} SET usd = usd + ?, calls = calls + 1 "  # nosec B608
                              "WHERE day=? AND usd + ? <= ?", (self.reserve_usd, day, self.reserve_usd, self.cap))
        return cur.rowcount == 1

    def settle(self, actual_usd: float, day: str | None = None) -> None:
        """Swap one reservation for the real cost (callers pass at least the reservation when unsure)."""
        self.db.execute(f"UPDATE {self.table} SET usd = MAX(0, usd - ? + ?) WHERE day=?",  # nosec B608
                        (self.reserve_usd, actual_usd, day or today()))


class Slots:
    """At most `limit` live Claude runs at once, process-wide. Never waits: a full house answers 'busy'."""

    def __init__(self, limit: int):
        self.limit, self.used = max(1, limit), 0

    def take(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True

    def give_back(self) -> None:
        self.used = max(0, self.used - 1)
