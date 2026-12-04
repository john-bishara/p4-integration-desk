"""Run the desk's offline rules engine on pasted text, unchanged, in the browser (Pyodide) or in CPython.

The static "Try it" page loads this file and the desk's own engine files (desk/diagnose/offline.py, models.py,
desk/tools.py, masking.py and what they import) into Pyodide. Only the harness differs from the server:
- `fastapi` and `httpx` are imported by desk/tools.py for type hints and the replay tool. The pasted-text path
  never uses them, so they are replaced by stubs; the httpx stub refuses to make any connection.
- Tool calls are normally written to the audit table. Here the audit goes nowhere: nothing is stored.
tests/test_static_site.py checks that this gives the same answers in CPython and in Pyodide on all 130 cases.
"""
import json
import sys
import types
from types import SimpleNamespace

MAX_PASTE_CHARS = 20_000  # same cap as the server page (desk/tryit.py); a test keeps the two equal


def _install_stubs() -> None:
    fastapi = types.ModuleType("fastapi")
    fastapi.FastAPI = object
    httpx = types.ModuleType("httpx")

    class NoNetwork:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("the browser build makes no network requests")

    httpx.AsyncClient = httpx.ASGITransport = NoNetwork
    sys.modules["fastapi"], sys.modules["httpx"] = fastapi, httpx


class _NoStore:
    """Stands in for the database: the pasted-text path only writes audit lines, which go nowhere here."""

    def audit(self, *args, **kwargs) -> None:
        return None


async def diagnose(text: str) -> str:
    """Pasted text in, JSON out: {"masked": ..., "diagnosis": {...}} or {"error": ...}."""
    if "fastapi" not in sys.modules or getattr(sys.modules["fastapi"], "FastAPI", None) is not object:
        _install_stubs()
    from desk.config import Settings
    from desk.diagnose import offline
    from desk.diagnose.models import Incident
    from desk.masking import mask

    text = (text or "").strip()
    if not text:
        return json.dumps({"error": "Paste an error message, log lines or a webhook body first."})
    if len(text) > MAX_PASTE_CHARS:
        return json.dumps({"error": f"Please paste at most {MAX_PASTE_CHARS:,} characters (this was {len(text):,})."})
    masked = mask(text)
    app = SimpleNamespace(state=SimpleNamespace(db=_NoStore(), settings=Settings()))
    d = await offline.diagnose(Incident(id=None, pasted_text=masked), app)
    out = d.to_dict()
    out["latency_ms"] = 0.0  # timing differs by machine; keep the output comparable
    return json.dumps({"masked": masked, "diagnosis": out}, sort_keys=True)


if __name__ == "__main__":  # CPython reference run: python site/browser_engine.py inputs.json > outputs.json
    import asyncio

    _install_stubs()
    sys.path.insert(0, sys.argv[2] if len(sys.argv) > 2 else ".")
    inputs = json.loads(open(sys.argv[1], encoding="utf-8").read())
    print(json.dumps({k: json.loads(asyncio.run(diagnose(v))) for k, v in inputs.items()}, sort_keys=True))
