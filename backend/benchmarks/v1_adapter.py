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

MIRROR_RULE_V2_ADDENDUM = """\
Mirror rule v2 (`--mirror v2`, claude_v2 only; fixed and committed before any paid run under it). The v2
delivery row is built exactly as in rule v1. In addition the classifier sees one extra Diagnostics source,
`receiver_records`: the outputs of v1's own read-only tools (desk/tools.py, called through `Toolbox.run_tool`, so
masked exactly as v1 engines get them) over the case's throwaway v1 store, plus the incident text v1 engines are
given. The calls are fixed and never depend on the case label or setup:

- delivery-backed case: get_delivery(id); compare_payload_schema(id) when it is a stripe/github webhook;
  list_recent_deliveries(path, problems_only=true); and the ids of the deliveries in
  list_recent_deliveries(path, problems_only=false, limit=20) that carry the same event id.
- no delivery (pasted_text / none): list_recent_deliveries(p, problems_only=true) for p in stripe, github,
  demo_api, and for each provider's newest problem delivery the same get_delivery / compare_payload_schema.
- incident: `customer_message` and `pasted_text` in full (pasted text cut at 4000 characters).

Dropped from the tool outputs: `note` (a raw column v1's get_delivery echoes; DECISIONS #27), `body` (the
redacted payload; compare_payload_schema carries its structure) and `headers` (already in the facts as
`safe_headers`). Not called: replay_delivery (side effects), verify_signature (unsigned deliveries are answered by
the rules, so a classified delivery always re-checks "ok"), get_provider_error_doc (generic notes; the runbook
excerpts cover them). The injected_faults table is never read. Evidence from these records is cited as "delivery"
(the submit_diagnosis tool enum is strict); R16 keeps it."""

RECEIVER_PROVIDERS = ("stripe", "github", "demo_api")
PASTED_MAX = 4000
DROPPED_DELIVERY_FIELDS = ("note", "body", "headers")
DROPPED_ROW_FIELDS = ("note",)


def mirror_rule(mirror: str) -> str:
    """The rule text recorded in a results file for this mirror."""
    v1 = (__doc__ or "").strip()
    if mirror == "v1":
        return v1
    if mirror == "v2":
        return f"{v1}\n\n{MIRROR_RULE_V2_ADDENDUM}"
    raise ValueError(f"unknown mirror {mirror!r}")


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


# ---------- mirror rule v2: the receiving app's own records ----------


def _without(record: Any, fields: tuple[str, ...]) -> Any:
    return {k: v for k, v in record.items() if k not in fields} if isinstance(record, dict) else record


async def _delivery_records(tools: Any, delivery_id: int) -> dict[str, Any]:
    d = await tools.run_tool("get_delivery", {"delivery_id": delivery_id})
    out: dict[str, Any] = {"get_delivery": _without(d, DROPPED_DELIVERY_FIELDS)}
    if isinstance(d, dict) and d.get("kind") == "webhook" and d.get("provider") in V2_PROVIDERS:
        out["compare_payload_schema"] = await tools.run_tool("compare_payload_schema", {"delivery_id": delivery_id})
    return out


def _rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    rows = result.get("deliveries") if isinstance(result, dict) else None
    return [_without(r, DROPPED_ROW_FIELDS) for r in rows or [] if isinstance(r, dict)]


async def receiver_records(app: Any, incident: Incident) -> dict[str, Any]:
    """What v1's read-only tools show about this incident, per mirror rule v2 (`MIRROR_RULE_V2_ADDENDUM`)."""
    from desk.tools import Toolbox

    tools = Toolbox(app, actor="benchmark")
    pasted = (incident.pasted_text or "").strip()
    out: dict[str, Any] = {
        "incident": {
            "customer_message": (incident.customer_message or "").strip() or None,
            "pasted_text": pasted[:PASTED_MAX] or None,
        }
    }
    if incident.delivery_id is not None:
        rec = await _delivery_records(tools, incident.delivery_id)
        out.update(rec)
        d = rec["get_delivery"]
        path = d.get("path") if isinstance(d, dict) else None
        if isinstance(path, str):
            problems = await tools.run_tool("list_recent_deliveries", {"endpoint": path, "problems_only": True})
            out["recent_problems_on_path"] = _rows(problems)
            event_id = d.get("event_id")
            if event_id:
                recent = await tools.run_tool(
                    "list_recent_deliveries", {"endpoint": path, "problems_only": False, "limit": 20}
                )
                out["same_event_id_delivery_ids"] = [r["id"] for r in _rows(recent) if r.get("event_id") == event_id]
        return out
    recent_problems: dict[str, Any] = {}
    for provider in RECEIVER_PROVIDERS:
        problems = _rows(await tools.run_tool("list_recent_deliveries", {"endpoint": provider, "problems_only": True}))
        entry: dict[str, Any] = {"deliveries": problems}
        if problems and isinstance(problems[0].get("id"), int):
            entry["newest_problem"] = await _delivery_records(tools, problems[0]["id"])
        recent_problems[provider] = entry
    out["recent_problems_by_provider"] = recent_problems
    return out


class WithReceiverRecords:
    """Benchmark-side wrapper (mirror rule v2): the wrapped classifier sees `receiver_records` under Diagnostics.

    It sits inside `UnsignedUsesRules`, so an unsigned delivery is still answered by the rules with no call."""

    def __init__(self, inner: Any, records: dict[str, Any]) -> None:
        self._inner = inner
        self.records = records

    async def classify(self, state: TriageState) -> dict[str, Any]:
        diagnostics = {**(state.get("diagnostics") or {}), "receiver_records": self.records}
        return await self._inner.classify({**state, "diagnostics": diagnostics})  # type: ignore[typeddict-item]
