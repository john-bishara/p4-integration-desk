"""Pick and run an engine. 'claude' runs live, records a cassette, or replays one (DESK_CASSETTES)."""
import json
import os
from pathlib import Path

from desk.diagnose import baseline, lookup, offline
from desk.diagnose.claude_loop import ALL_TOOLS, ClaudeEngine, incident_text
from desk.diagnose.models import Diagnosis, Incident, needs_human
from desk.llm import CassetteMissing, RecordingClient, ReplayClient, cassette_key, make_client

ENGINES = ["baseline", "lookup", "offline", "claude"]
CLAUDE_VARIANTS = {"claude": True, "claude_notriage": False}  # name -> use the Haiku triage call


def _recorded(path: Path, key: str) -> bool:
    """A recording for exactly this key exists (so a resumed live run does not pay for it again)."""
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("key") == key
    except (OSError, ValueError):
        return False


async def run_engine(name: str, incident: Incident, app, case_text: str | None = None, run: int = 1) -> Diagnosis:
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
            diagnosis = await ClaudeEngine(app, client, use_triage=triage).diagnose(incident)
            diagnosis.latency_ms = round(diagnosis.latency_ms + client.recorded_ms, 1)
            return diagnosis
        except CassetteMissing as exc:
            return needs_human("claude", ["a recorded live run for this case"], error=f"CassetteMissing: {exc}")
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return needs_human("claude", ["an ANTHROPIC_API_KEY in .env (or use the offline engine)"],
                           error="no API key configured")
    if settings.cassette_mode == "record":
        client = RecordingClient(make_client(settings))
        diagnosis = await ClaudeEngine(app, client, use_triage=triage).diagnose(incident)
        api_failed = bool(diagnosis.error) and diagnosis.error.split(":")[0].endswith("Error")
        if not api_failed:  # a failed API call is not a model answer; leave it unrecorded so a re-run retries it
            client.save(path, key, case_text)
        return diagnosis
    return await ClaudeEngine(app, make_client(settings), use_triage=triage).diagnose(incident)
