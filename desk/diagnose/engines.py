"""Pick and run an engine. 'claude' runs live, records a cassette, or replays one (DESK_CASSETTES)."""
import json
import os
from pathlib import Path

from desk.diagnose import baseline, lookup, offline
from desk.diagnose.claude_loop import ALL_TOOLS, ClaudeEngine, incident_text
from desk.diagnose.models import Diagnosis, Incident, needs_human
from desk.llm import CassetteMissing, RecordingClient, ReplayClient, cassette_key, make_client
from desk.spend import priced, today

ENGINES = ["baseline", "lookup", "offline", "claude"]
CLAUDE_VARIANTS = {"claude": True, "claude_notriage": False}  # name -> use the Haiku triage call


def _recorded(path: Path, key: str) -> bool:
    """A recording for exactly this key exists (so a resumed live run does not pay for it again)."""
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("key") == key
    except (OSError, ValueError):
        return False


async def run_engine(name: str, incident: Incident, app, case_text: str | None = None, run: int = 1,
                     web: bool = False) -> Diagnosis:
    """web=True: a desk incident. DESK_CASSETTES=record then only replays what is already recorded; it never makes
    an uncapped live recording run (that is the evals CLI's path, with its own --max-spend; branch review L-2)."""
    if name == "baseline":
        return await baseline.diagnose(incident, app)
    if name == "lookup":
        return await lookup.diagnose(incident, app)
    if name == "offline":
        return await offline.diagnose(incident, app)
    if name not in CLAUDE_VARIANTS:
        raise ValueError(f"unknown engine {name!r}")

    settings = app.state.settings
    triage = CLAUDE_VARIANTS[name]
    case_text = case_text or incident_text(incident)
    key = cassette_key(case_text, settings, ALL_TOOLS, run=run, variant=name)
    path = Path(settings.cassette_dir) / f"{name}-run{run}" / f"{key[:20]}.json"
    if settings.cassette_mode == "replay" or (settings.cassette_mode == "record" and _recorded(path, key)):
        try:
            client = ReplayClient(path, key)
            diagnosis = await ClaudeEngine(app, client, use_triage=triage, tools=ALL_TOOLS).diagnose(incident)
            diagnosis.latency_ms = round(diagnosis.latency_ms + client.recorded_ms, 1)
            return diagnosis
        except CassetteMissing as exc:
            return needs_human("claude", ["a recorded live run for this case"], error=f"CassetteMissing: {exc}")
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return needs_human("claude", ["an ANTHROPIC_API_KEY in .env (or use the offline engine)"],
                           error="no API key configured")
    if settings.cassette_mode == "record" and web:
        return needs_human("claude", ["a recorded run for this case, or DESK_CASSETTES=off for a capped live run"],
                           error="recording_refused")
    if settings.cassette_mode == "record":  # the paid eval recording path (evals/run.py --live, own --max-spend)
        client = RecordingClient(make_client(settings))
        diagnosis = await ClaudeEngine(app, client, use_triage=triage, tools=ALL_TOOLS).diagnose(incident)
        api_failed = bool(diagnosis.error) and diagnosis.error.split(":")[0].endswith("Error")
        if not api_failed:  # a failed API call is not a model answer; leave it unrecorded so a re-run retries it
            client.save(path, key, case_text)
        return diagnosis
    return await live_run(app, incident, triage)


async def live_run(app, incident: Incident, triage: bool) -> Diagnosis:
    """A live run on the desk: a free slot, then a reservation under the daily cap, then the run, which the
    engine keeps under the reserved amount (M-5). The reservation is swapped for the real cost afterwards."""
    settings = app.state.settings
    slots, budget = getattr(app.state, "claude_slots", None), getattr(app.state, "claude_budget", None)
    if slots is None or budget is None:
        raise RuntimeError("live Claude runs need the app's spend controls (create_app sets them)")
    if not priced(settings.triage_model, settings.diagnose_model):
        return needs_human("claude", ["a model with a known price in desk/llm.py (the spend cap needs it)"],
                           error="unpriced_model")
    if not slots.take():
        return needs_human("claude", ["a free moment: other live runs are in progress; try again shortly"],
                           error="busy")
    try:
        day = today()
        if not budget.reserve(day):
            return needs_human("claude", ["today's live Claude budget is used up (CLAUDE_DAILY_CAP_USD); use the "
                                          "offline engine"], error="daily_cap_reached")
        engine = ClaudeEngine(app, make_client(settings), use_triage=triage, spend_limit_usd=budget.reserve_usd)
        try:
            diagnosis = await engine.diagnose(incident)
        except BaseException:  # cancelled or crashed: keep what was spent, at least the reservation
            budget.settle(max(budget.reserve_usd, engine.usage.get("cost_usd", 0.0)), day)
            raise
        budget.settle(engine.usage.get("cost_usd", 0.0), day)
        return diagnosis
    finally:
        slots.give_back()
