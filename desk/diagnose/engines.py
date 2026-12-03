"""Pick and run an engine. 'claude' runs live, records a cassette, or replays one (DESK_CASSETTES)."""
import os
from pathlib import Path

from desk.diagnose import baseline, lookup, offline
from desk.diagnose.claude_loop import ALL_TOOLS, ClaudeEngine, incident_text
from desk.diagnose.models import Diagnosis, Incident, needs_human
from desk.llm import CassetteMissing, RecordingClient, ReplayClient, cassette_key, make_client

ENGINES = ["baseline", "lookup", "offline", "claude"]


async def run_engine(name: str, incident: Incident, app, case_text: str | None = None) -> Diagnosis:
    if name == "baseline":
        return await baseline.diagnose(incident, app)
    if name == "lookup":
        return await lookup.diagnose(incident, app)
    if name == "offline":
        return await offline.diagnose(incident, app)
    if name != "claude":
        raise ValueError(f"unknown engine {name!r}")

    settings = app.state.settings
    case_text = case_text or incident_text(incident)
    key = cassette_key(case_text, settings, ALL_TOOLS)
    path = Path(settings.cassette_dir) / f"{key[:20]}.json"
    if settings.cassette_mode == "replay":
        try:
            client = ReplayClient(path, key)
            diagnosis = await ClaudeEngine(app, client).diagnose(incident)
            diagnosis.latency_ms = round(diagnosis.latency_ms + client.recorded_ms, 1)
            return diagnosis
        except CassetteMissing as exc:
            return needs_human("claude", ["a recorded live run for this case"], error=f"CassetteMissing: {exc}")
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return needs_human("claude", ["an ANTHROPIC_API_KEY in .env (or use the offline engine)"],
                           error="no API key configured")
    if settings.cassette_mode == "record":
        client = RecordingClient(make_client(settings))
        diagnosis = await ClaudeEngine(app, client).diagnose(incident)
        client.save(path, key, case_text)
        return diagnosis
    return await ClaudeEngine(app, make_client(settings)).diagnose(incident)
