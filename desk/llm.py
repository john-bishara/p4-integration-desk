"""Claude client setup, prices and cassettes (record a live run, replay it later without an API key)."""
import hashlib
import json
import time
from pathlib import Path

import anthropic
from anthropic.types import Message

from desk.config import ROOT, Settings

PROMPT_DIR = ROOT / "prompts"

# USD per million tokens (input, output, cache read, cache write). Source: Anthropic pricing as cached on
# 2026-11-03. Update here if prices change.
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}


def load_prompt(name: str) -> str:
    return (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8")


def make_client(settings: Settings) -> anthropic.AsyncAnthropic:
    """Real client: timeout per request, automatic retries with exponential back-off (SDK built-in)."""
    return anthropic.AsyncAnthropic(timeout=settings.llm_timeout_s, max_retries=settings.llm_max_retries)


def cost_usd(model: str, usage: dict) -> float:
    p_in, p_out, p_read, p_write = PRICES.get(model, (0, 0, 0, 0))
    return round((usage.get("input_tokens", 0) * p_in + usage.get("output_tokens", 0) * p_out
                  + (usage.get("cache_read_input_tokens") or 0) * p_read
                  + (usage.get("cache_creation_input_tokens") or 0) * p_write) / 1_000_000, 6)


class CassetteMissing(Exception):
    """No recording for this exact prompt + tools + case. Run a live --record run first."""


EVAL_VERSION = 2  # bump when what the tools return changes, so old recordings cannot replay against it


def cassette_key(case_text: str, settings: Settings, tool_specs: list[dict], run: int = 1,
                 variant: str = "claude") -> str:
    """Hash of everything that decides the model's answer, plus the run number (each run has its own recording)."""
    material = json.dumps({
        "prompts": [load_prompt("triage_system"), load_prompt("diagnose_system")],
        "tools": tool_specs, "models": [settings.triage_model, settings.diagnose_model], "case": case_text,
        "run": run, "variant": variant, "eval_version": EVAL_VERSION,
    }, sort_keys=True)
    return hashlib.sha256(material.encode()).hexdigest()


class _Messages:
    def __init__(self, owner):
        self.owner = owner

    async def create(self, **kwargs) -> Message:
        return await self.owner._create(**kwargs)


class RecordingClient:
    """Wraps the real client and keeps every response so it can be saved as a cassette."""

    def __init__(self, inner: anthropic.AsyncAnthropic):
        self.inner, self.calls, self.messages = inner, [], _Messages(self)

    async def _create(self, **kwargs) -> Message:
        started = time.perf_counter()
        response = await self.inner.messages.create(**kwargs)
        self.calls.append({"ms": round((time.perf_counter() - started) * 1000, 1),
                           "response": response.model_dump(mode="json")})
        return response

    def save(self, path: Path, key: str, case_text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"key": key, "case": case_text[:200], "calls": self.calls}, indent=1),
                        encoding="utf-8")


def recorded_cost(cassette_dir: Path) -> float:
    """Total cost of every recorded live call under cassette_dir (for the spend cap)."""
    total = 0.0
    for path in Path(cassette_dir).rglob("*.json"):
        for call in json.loads(path.read_text(encoding="utf-8")).get("calls", []):
            response = call["response"]
            total += cost_usd(response.get("model", ""), response.get("usage") or {})
    return round(total, 4)


class ReplayClient:
    """Returns recorded responses in order. Fails loudly if the recording is missing or stale."""

    def __init__(self, path: Path, key: str):
        if not path.exists():
            raise CassetteMissing(f"no cassette {path.name}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("key") != key:
            raise CassetteMissing(f"stale cassette {path.name}: prompts, tools or case changed")
        self.calls = [(c["ms"], Message.model_validate(c["response"])) for c in data["calls"]]
        self.recorded_ms = 0.0  # model latency of the original live run, added to the replayed latency
        self.messages = _Messages(self)

    async def _create(self, **kwargs) -> Message:
        if not self.calls:
            raise CassetteMissing("cassette exhausted: the replay asked for more model calls than were recorded")
        ms, message = self.calls.pop(0)
        self.recorded_ms += ms
        return message
