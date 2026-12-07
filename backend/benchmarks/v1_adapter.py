"""Bridge from v1's frozen benchmark to the v2 triage graph (DESIGN §8).

v1 is a dependency of the benchmark only. Each case's scenario is built by v1's own builder (`evals.run.build`):
real signed requests into a throwaway v1 app with its own SQLite file. The v1 engine then diagnoses the incident
from inside the v2 graph as its classifier.

Mirror rule (fixed before any result was seen; never tuned afterwards). `extract` reads a v2 delivery row from
Postgres, so every case gets exactly one row, built only from data the v1 app recorded or the incident carries,
never from the case label or anything derived from it:

- `mirror_kind`: "webhook" (v1 delivery from stripe/github), "api_call" (v1 delivery of the demo API or an
  unknown provider), "pasted_text" (no delivery, pasted error text), "none" (no delivery, no pasted text).
- provider: the v1 provider if it is stripe or github; otherwise `FALLBACK_PROVIDER` (github). The v2 provider
  enum has only stripe and github; the fallback is a documented deviation, not a fact about the case.
- signature_valid / signature_reason: v1 `sig_ok` (NULL counts as valid: not a signed endpoint) and v1
  `sig_reason` verbatim. No delivery: valid / NULL.
- headers: v1 `headers_json` (extract keeps only `safe_headers`). http_status: v1 `status_code` (no delivery: NULL).
- payload: `{"id", "type"}` from the v1 event id/type, plus `"message"` = the pasted error text when the incident
  has one. The v1 response body, job errors and injected faults are NOT copied.

Evidence mapping: v2's grounding rule (R16) keeps only evidence from "delivery" or a diagnostics tool. v1's
engines read v1's own delivery store with v1 tools, so each v1 evidence item becomes `tool="delivery"` with the
original v1 tool name kept in the fact (`"v1 get_delivery: ..."`). `V1Diagnostics` returns `{}`: v1 engines run
their own v1 tools.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from desk.app import create_app  # noqa: E402
from desk.config import load_settings  # noqa: E402
from desk.diagnose.engines import run_engine  # noqa: E402
from desk.diagnose.models import Diagnosis, Incident  # noqa: E402
from evals.run import build, eval_settings  # noqa: E402

from p4desk.agent.state import TriageState  # noqa: E402

FALLBACK_PROVIDER = "github"
V2_PROVIDERS = {"stripe", "github"}
# benchmark engine name -> (v1 engine name, cassette mode)
V1_ENGINE = {"baseline": "baseline", "lookup": "lookup", "offline": "offline", "claude_v1_replay": "claude"}


async def build_case(case: dict[str, Any], cassette_mode: str = "replay") -> tuple[Any, Incident, str]:
    """Build the case's scenario in a fresh v1 app (same steps as `evals.run.run_case`). Call `close_case` after."""
    tmp = tempfile.TemporaryDirectory()
    base = load_settings(env_file=None)  # never read the repo .env (it may hold an API key)
    app = create_app(eval_settings(base, str(Path(tmp.name) / "eval.db"), cassette_mode))
    app.state.bench_tmp = tmp
    try:
        target = await build(app, case["setup"])
    except BaseException:
        close_case(app)
        raise
    inc = case["incident"]
    delivery = target if inc.get("delivery") == "target" else inc.get("delivery")
    incident = Incident(
        id=1, delivery_id=delivery, pasted_text=inc.get("pasted_text"), customer_message=inc.get("customer_message")
    )
    case_text = json.dumps({k: case[k] for k in ("id", "setup", "incident")}, sort_keys=True)
    return app, incident, case_text


def close_case(app: Any) -> None:
    app.state.db.conn.close()
    tmp = getattr(app.state, "bench_tmp", None)
    if tmp is not None:
        tmp.cleanup()


def mirror_delivery(app: Any, incident: Incident) -> dict[str, Any]:
    """The v2 delivery row for this case, per the mirror rule in the module docstring."""
    row = app.state.db.get_delivery(incident.delivery_id) if incident.delivery_id is not None else None
    pasted = incident.pasted_text if (incident.pasted_text or "").strip() else None
    if row is None:
        payload: dict[str, Any] = {"message": pasted} if pasted else {}
        return {
            "mirror_kind": "pasted_text" if pasted else "none",
            "provider": FALLBACK_PROVIDER,
            "signature_valid": True,
            "signature_reason": None,
            "headers": {},
            "payload": payload,
            "http_status": None,
        }
    try:
        headers = json.loads(row["headers_json"] or "{}")
    except ValueError:
        headers = {}
    payload = {k: v for k, v in (("id", row["event_id"]), ("type", row["event_type"])) if v}
    if pasted:
        payload["message"] = pasted
    webhook = row["provider"] in V2_PROVIDERS and row["kind"] == "webhook"
    return {
        "mirror_kind": "webhook" if webhook else "api_call",
        "provider": row["provider"] if row["provider"] in V2_PROVIDERS else FALLBACK_PROVIDER,
        "signature_valid": row["sig_ok"] != 0,
        "signature_reason": row["sig_reason"],
        "headers": headers if isinstance(headers, dict) else {},
        "payload": payload,
        "http_status": row["status_code"],
    }


def to_verdict(d: Diagnosis) -> dict[str, Any]:
    """v1 Diagnosis -> v2 verdict dict (evidence mapped to the "delivery" source, v1 tool name kept)."""
    return {
        "root_cause": d.root_cause,
        "confidence": d.confidence,
        "evidence": [
            {"tool": "delivery", "fact": f"v1 {e.get('tool')}: {e.get('fact')}"}
            for e in d.evidence or []
            if isinstance(e, dict) and e.get("fact")
        ],
        "customer_reply": d.customer_reply,
        "escalation_note": d.escalation_note,
    }


class V1EngineClassifier:
    """`Classifier` that runs a v1 engine on the v1 scenario; keeps the raw v1 Diagnosis for the report."""

    def __init__(self, engine: str, app: Any, incident: Incident, case_text: str, run: int) -> None:
        if engine not in V1_ENGINE:
            raise ValueError(f"unknown benchmark engine {engine!r}")
        self.engine = engine
        self.app = app
        self.incident = incident
        self.case_text = case_text
        self.run = run
        self.diagnosis: Diagnosis | None = None

    async def classify(self, state: TriageState) -> dict[str, Any]:
        self.diagnosis = await run_engine(
            V1_ENGINE[self.engine], self.incident, self.app, case_text=self.case_text, run=self.run
        )
        return to_verdict(self.diagnosis)


class V1Diagnostics:
    """v1 engines run their own v1 tools, so the v2 diagnostics step returns nothing."""

    async def call(self, server: Any, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        return {}
