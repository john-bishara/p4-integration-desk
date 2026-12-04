"""The public "Try it" page: paste an error and get a diagnosis, or open a recorded benchmark incident.

Safety rules for a public page:
- Pasted text is diagnosed by the offline rules engine against a throwaway in-memory database, so it is never
  written to disk and is gone when the request ends. The engine's only tool is local provider notes.
- Nothing here fetches a URL a visitor typed: no tool makes outbound requests (replay only targets this
  app's own webhook paths, and the throwaway database has no deliveries).
- Benchmark incidents come from desk/showcase/heldout.json, built by replaying recorded live runs (no API call).
- Live Claude on pasted text is off unless TRY_LIVE_CLAUDE=1 and a key is set. It has a daily spend cap that
  is kept in the database and reserved before each call, plus a per-visitor daily limit.
"""
import asyncio
import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

from desk.db import Db
from desk.diagnose import offline
from desk.diagnose.models import Diagnosis, Incident, needs_human
from desk.masking import mask

MAX_PASTE_CHARS = 20_000           # longer pastes are refused, not cut, so the visitor knows
MAX_BODY_BYTES = 64 * 1024         # request bodies for the try-it forms (checked before parsing)
LIVE_RESERVE_USD = 0.30            # held per live call until its real cost is known (typical ~$0.02; a
                                   # long run with several Sonnet turns can approach this)
LIVE_TIMEOUT_S = 90.0
SHOWCASE = Path(__file__).resolve().parent / "showcase" / "heldout.json"

SAMPLES = {
    "Stripe signature error": "Stripe webhook delivery failed: 400 Bad Request\n"
                              '{"error": "No signatures found matching the expected signature for payload"}',
    "GitHub 403": "POST https://api.github.com/repos/acme/shop/issues -> 403\n"
                  '{"message": "You have exceeded a secondary rate limit. Please wait a few minutes before you try '
                  'again.", "documentation_url": "https://docs.github.com/rest/overview/rate-limits"}',
    "Expired API token": "GET /demo-api/v1/orders -> HTTP 401\n"
                         '{"error": "token_expired", "message": "The access token expired"}',
    "Something vague": "Hi, orders from yesterday never showed up in our system. Can you check?",
}


class PasteTooLong(ValueError):
    pass


def check_paste(text: str) -> str:
    text = (text or "").strip()
    if len(text) > MAX_PASTE_CHARS:
        raise PasteTooLong(f"Please paste at most {MAX_PASTE_CHARS:,} characters (this was {len(text):,}).")
    return text


def scratch_app(settings) -> SimpleNamespace:
    """Just enough of an app for the toolbox: settings plus an in-memory database that dies with the request."""
    return SimpleNamespace(state=SimpleNamespace(settings=settings, db=Db(":memory:")))


async def diagnose_paste(text: str, settings) -> Diagnosis:
    """Offline rules engine on masked pasted text. Nothing is stored beyond the request."""
    app = scratch_app(settings)
    try:
        return await offline.diagnose(Incident(id=None, pasted_text=mask(check_paste(text))), app)
    finally:
        app.state.db.conn.close()


# --- recorded benchmark incidents ------------------------------------------------------------------
@lru_cache(maxsize=1)
def showcase() -> dict:
    return json.loads(SHOWCASE.read_text(encoding="utf-8"))


def showcase_case(case_id: str) -> dict | None:
    return next((c for c in showcase()["cases"] if c["id"] == case_id), None)


# --- optional live Claude ---------------------------------------------------------------------------
def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class LiveBudget:
    """Daily spend cap kept in the database. A call first reserves LIVE_RESERVE_USD; afterwards the
    reservation is swapped for the real cost (or kept, if the cost is unknown because the call failed)."""

    def __init__(self, db: Db, cap_usd: float):
        self.db, self.cap = db, cap_usd
        db.execute("CREATE TABLE IF NOT EXISTS live_spend (day TEXT PRIMARY KEY, usd REAL NOT NULL, "
                   "calls INTEGER NOT NULL)")

    def spent(self, day: str | None = None) -> float:
        row = self.db.one("SELECT usd FROM live_spend WHERE day=?", (day or today(),))
        return row["usd"] if row else 0.0

    def reserve(self, day: str | None = None) -> bool:
        """Atomically add a reservation if it still fits under the cap."""
        day = day or today()
        self.db.execute("INSERT OR IGNORE INTO live_spend (day, usd, calls) VALUES (?, 0, 0)", (day,))
        cur = self.db.execute("UPDATE live_spend SET usd = usd + ?, calls = calls + 1 WHERE day=? AND usd + ? <= ?",
                              (LIVE_RESERVE_USD, day, LIVE_RESERVE_USD, self.cap))
        return cur.rowcount == 1

    def settle(self, actual_usd: float, day: str | None = None) -> None:
        """Swap one reservation for the real cost (callers pass at least the reservation when unsure)."""
        self.db.execute("UPDATE live_spend SET usd = MAX(0, usd - ? + ?) WHERE day=?",
                        (LIVE_RESERVE_USD, actual_usd, day or today()))


async def diagnose_paste_live(text: str, settings, budget: LiveBudget, client_factory) -> Diagnosis:
    """Claude on pasted text, inside the daily budget. client_factory(settings) returns an Anthropic client."""
    from desk.diagnose.claude_loop import ClaudeEngine  # imported here: the offline path never needs it

    text = mask(check_paste(text))
    day = today()
    if not budget.reserve(day):
        return needs_human("claude", ["today's live budget is used up; try the offline engine or a recorded "
                                      "incident"], error="daily_cap_reached")
    app = scratch_app(settings)
    engine = ClaudeEngine(app, client_factory(settings), use_triage=True)
    try:
        d = await asyncio.wait_for(engine.diagnose(Incident(id=None, pasted_text=text)), LIVE_TIMEOUT_S)
        budget.settle(d.usage.get("cost_usd", 0.0), day)
        return d
    except Exception as exc:  # timeout or failure: charge what was spent so far, at least the reservation
        budget.settle(max(LIVE_RESERVE_USD, engine.usage.get("cost_usd", 0.0)), day)
        d = needs_human("claude", ["a successful model run"], error=f"{type(exc).__name__}")
        d.usage = dict(engine.usage)
        return d
    finally:
        app.state.db.conn.close()
