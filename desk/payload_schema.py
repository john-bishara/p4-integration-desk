"""Tiny payload contract: each event type lists the dotted fields our handler needs."""
import json
import re
from pathlib import Path

SCHEMA_DIR = Path(__file__).parent / "schemas"
SAFE_NAME = re.compile(r"[a-z0-9_.]{1,80}")  # event types come from untrusted bodies: never build odd paths


def required_fields(provider: str, event_type: str | None) -> list[str]:
    if event_type is not None and not SAFE_NAME.fullmatch(event_type):
        event_type = "default"
    for name in (f"{provider}.{event_type}.json", f"{provider}.default.json"):
        path = SCHEMA_DIR / name
        if event_type is not None and path.exists():
            return json.loads(path.read_text(encoding="utf-8"))["required"]
    return []


def _has(payload: object, dotted: str) -> bool:
    node = payload
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return False
        node = node[key]
    return True


def missing_fields(provider: str, event_type: str | None, payload: object) -> list[str]:
    return [f for f in required_fields(provider, event_type) if not _has(payload, f)]


def unexpected_top_fields(provider: str, event_type: str | None, payload: object) -> list[str]:
    """Fields under data.object (Stripe) or top level (GitHub) that the contract does not mention."""
    known = {f.split(".")[-1] for f in required_fields(provider, event_type)}
    node = payload.get("data", {}).get("object", {}) if provider == "stripe" and isinstance(payload, dict) else payload
    if not isinstance(node, dict):
        return []
    return sorted(k for k in node if k not in known)[:20]
