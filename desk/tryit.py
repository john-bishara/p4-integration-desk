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
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

from desk import spend
from desk.db import Db
from desk.diagnose import offline
from desk.diagnose.models import Diagnosis, Incident, needs_human
from desk.masking import mask
from desk.spend import today

MAX_PASTE_CHARS = 20_000           # longer pastes are refused, not cut, so the visitor knows
LIVE_RESERVE_USD = 0.30            # held per live call until its real cost is known (typical ~$0.02); also
                                   # the run's hard limit: the engine stops before a call could pass it
LIVE_TIMEOUT_S = 90.0
LIVE_MAX_TOKENS = 4096              # per model call on this path, so several calls fit in the reservation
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
class LiveBudget(spend.LiveBudget):
    """The try page's daily cap: each live call reserves LIVE_RESERVE_USD, which the engine also enforces as the
    run's hard limit, so concurrent calls cannot overshoot the cap (L-14)."""

    def __init__(self, db: Db, cap_usd: float):
        super().__init__(db, cap_usd, reserve_usd=LIVE_RESERVE_USD, table="live_spend")


async def diagnose_paste_live(text: str, settings, budget: LiveBudget, client_factory,
                              slots: spend.Slots | None = None) -> Diagnosis:
    """Claude on pasted text, inside the daily budget. client_factory(settings) returns an Anthropic client."""
    from desk.diagnose.claude_loop import ClaudeEngine  # imported here: the offline path never needs it

    text = mask(check_paste(text))
    if not spend.priced(settings.triage_model, settings.diagnose_model):
        return needs_human("claude", ["a model with a known price in desk/llm.py (the spend cap needs it)"],
                           error="unpriced_model")
    if slots is not None and not slots.take():
        return needs_human("claude", ["a free moment: other live runs are in progress; try again shortly"],
                           error="busy")
    try:
        return await _paste_live(text, settings, budget, client_factory, ClaudeEngine)
    finally:
        if slots is not None:
            slots.give_back()


async def _paste_live(text: str, settings, budget: LiveBudget, client_factory, engine_class) -> Diagnosis:
    day = today()
    if not budget.reserve(day):
        return needs_human("claude", ["today's live budget is used up; try the offline engine or a recorded "
                                      "incident"], error="daily_cap_reached")
    app = scratch_app(settings)
    engine = engine_class(app, client_factory(settings), use_triage=True, spend_limit_usd=LIVE_RESERVE_USD,
                          max_tokens=LIVE_MAX_TOKENS)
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
