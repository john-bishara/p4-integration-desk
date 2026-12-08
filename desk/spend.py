"""Spend control for live Claude calls (M-5, L-14): a daily cap kept in the database, a per-run limit the
engine enforces before every model call, and a global limit on live runs at once.

How the three fit together: a run first takes a slot (at most `max_concurrent` live runs at once), then reserves
its per-run limit against today's cap. The engine refuses any model call whose worst case (every input byte as a
token at the dearest input price, plus max_tokens at the output price, plus a fixed allowance for framing) would
take the run past that limit, so a run stays within what it reserved (an upper estimate, not a billing guarantee:
the SDK's own retries of a failed request are not counted). Afterwards the reservation is swapped for the real
cost.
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
    """UTF-8 bytes of the strings sent. A token is at least one byte, so this bounds their tokens; JSON framing
    and message markers are covered by MESSAGE_OVERHEAD_TOKENS (an estimate)."""
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, dict):
        return sum(_size(k) + _size(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return sum(_size(v) for v in value)
    if hasattr(value, "model_dump"):  # SDK content blocks kept unchanged in the message history
        return _size(value.model_dump(mode="json"))
    return len(json.dumps(value, default=str).encode("utf-8"))


def priced(*models: str) -> bool:
    """Every model has a row in desk/llm.py PRICES. A live run with an unpriced model is refused: its cost
    would count as $0 and the caps would not bite."""
    return all(m in PRICES for m in models)


def worst_case_call_usd(model: str, request: dict) -> float:
    """Upper estimate of one messages.create call: every input byte as a token at the dearest input rate (cache
    writes cost more than plain input), plus every allowed output token. An unknown model is priced at the
    dearest row."""
    dearest = tuple(max(row[i] for row in PRICES.values()) for i in range(4))
    p_in, p_out, _p_read, p_write = PRICES.get(model, dearest)
    sent = {k: v for k, v in request.items() if k in ("system", "tools", "messages", "output_config")}
    tokens_in = _size(sent) + MESSAGE_OVERHEAD_TOKENS
    return (tokens_in * max(p_in, p_write) + int(request.get("max_tokens", 0)) * p_out) / 1_000_000


def _budget_sql(table: str) -> dict:
    """Literal SQL for one spend table (no table name is ever formatted into a query)."""
    if table == "live_spend":
        return {
            "create": "CREATE TABLE IF NOT EXISTS live_spend (day TEXT PRIMARY KEY, usd REAL NOT NULL, calls INTEGER NOT NULL)",
            "spent": "SELECT usd FROM live_spend WHERE day=?",
            "start": "INSERT OR IGNORE INTO live_spend (day, usd, calls) VALUES (?, 0, 0)",
            "reserve": "UPDATE live_spend SET usd = usd + ?, calls = calls + 1 WHERE day=? AND usd + ? <= ?",
            "settle": "UPDATE live_spend SET usd = MAX(0, usd - ? + ?) WHERE day=?",
        }
    if table == "engine_spend":
        return {
            "create": "CREATE TABLE IF NOT EXISTS engine_spend (day TEXT PRIMARY KEY, usd REAL NOT NULL, calls INTEGER NOT NULL)",
            "spent": "SELECT usd FROM engine_spend WHERE day=?",
            "start": "INSERT OR IGNORE INTO engine_spend (day, usd, calls) VALUES (?, 0, 0)",
            "reserve": "UPDATE engine_spend SET usd = usd + ?, calls = calls + 1 WHERE day=? AND usd + ? <= ?",
            "settle": "UPDATE engine_spend SET usd = MAX(0, usd - ? + ?) WHERE day=?",
        }
    raise ValueError(f"unknown spend table {table!r}")


class LiveBudget:
    """Daily spend cap kept in the database. A call first reserves `reserve_usd`; afterwards the reservation is
    swapped for the real cost (or kept, if the cost is unknown because the call failed). One table per pool:
    live_spend (the try page) and engine_spend (desk engine runs)."""

    def __init__(self, db: Db, cap_usd: float, reserve_usd: float, table: str = "live_spend"):
        self.sql = _budget_sql(table)
        self.db, self.cap, self.reserve_usd, self.table = db, cap_usd, reserve_usd, table
        db.execute(self.sql["create"])

    def spent(self, day: str | None = None) -> float:
        row = self.db.one(self.sql["spent"], (day or today(),))
        return row["usd"] if row else 0.0

    def reserve(self, day: str | None = None) -> bool:
        """Atomically add a reservation if it still fits under the cap."""
        day = day or today()
        self.db.execute(self.sql["start"], (day,))
        cur = self.db.execute(self.sql["reserve"], (self.reserve_usd, day, self.reserve_usd, self.cap))
        return cur.rowcount == 1

    def settle(self, actual_usd: float, day: str | None = None) -> None:
        """Swap one reservation for the real cost (callers pass at least the reservation when unsure)."""
        self.db.execute(self.sql["settle"], (self.reserve_usd, actual_usd, day or today()))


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
