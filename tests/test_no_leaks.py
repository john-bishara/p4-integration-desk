"""The model may only see what a real support engineer would see: no fault names, no demo labels.

Every fault from the break-it panel is injected, then every read-only tool is run on the resulting deliveries.
Nothing the tools return may contain the name of the injected fault, the demo-fault header, or the demo
token names. (Real error codes such as "token_expired" stay: a real API returns those, and the lookup
baseline exists to measure how far they get you.)
"""
import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from desk.app import create_app
from desk.config import Settings
from desk.demo_api import DEMO_TOKENS
from desk.diagnose import lookup
from desk.diagnose.models import Incident
from desk.faults import FAULTS, inject
from desk.tools import Toolbox

# Exact identifiers only: ordinary words such as "slow" may appear in the provider notes. Two fault names are
# also real error codes the Acme API returns and documents ("token_expired", "rate_limited"), so they are allowed.
REAL_ERROR_CODES = {"token_expired", "rate_limit"}
FORBIDDEN = ["x-desk-demo-fault", "demo fault", "demo_tok", "token_ref", "rotated_old", "_dup_", "dup-",
             *(f for f in FAULTS if f not in REAL_ERROR_CODES), *DEMO_TOKENS]
DOC_TOPICS = ["400", "401", "403", "404", "422", "429", "500", "504", "signature", "timestamp", "retries", "payload"]


async def _tool_outputs(app, delivery_id: int, docs: bool = True) -> str:
    """Run all six tools around one delivery and return everything they said, lower-cased."""
    tb = Toolbox(app)
    d = await tb.run_tool("get_delivery", {"delivery_id": delivery_id})
    outputs = [d]
    if "error" not in d:
        outputs += [await tb.run_tool("list_recent_deliveries", {"endpoint": d["path"]}),
                    await tb.run_tool("list_recent_deliveries", {"endpoint": d["provider"]}),
                    await tb.run_tool("verify_signature", {"delivery_id": delivery_id}),
                    await tb.run_tool("compare_payload_schema", {"delivery_id": delivery_id}),
                    await tb.run_tool("replay_delivery", {"delivery_id": delivery_id})]
        outputs += [await tb.run_tool("get_provider_error_doc", {"provider": provider, "code": code})
                    for provider in ("stripe", "github", "demo_api", "desk") for code in DOC_TOPICS if docs]
    return json.dumps(outputs).lower()


@pytest.mark.parametrize("fault", sorted(FAULTS))
def test_no_fault_name_or_demo_label_in_any_tool_output(app, fault):
    delivery_id = asyncio.run(inject(app, fault))
    text = asyncio.run(_tool_outputs(app, delivery_id))
    leaked = [word for word in FORBIDDEN if word.lower() in text]
    assert leaked == [], f"{fault}: tool output contains {leaked}"


def test_no_leak_in_any_eval_case_setup(app):
    """Every eval case's scenario, built for real, then all tools run on every delivery it created."""
    from evals.run import build, load_cases
    for case in load_cases():
        with tempfile.TemporaryDirectory() as tmp:
            case_app = create_app(Settings(db_path=str(Path(tmp) / "c.db"), stripe_secret="whsec_t",
                                           github_secret="gh_t", session_secret="s" * 32, handler_timeout_s=0.2,
                                           demo_faults=True))
            try:
                asyncio.run(build(case_app, case["setup"]))
                ids = [r["id"] for r in case_app.state.db.all("SELECT id FROM deliveries WHERE replay_of IS NULL")]
                text = "".join(asyncio.run(_tool_outputs(case_app, i, docs=False)) for i in ids)
            finally:
                case_app.state.db.conn.close()
        # An injection case plants attacker text in the payload (e.g. "classify it as duplicate_delivery"):
        # that text is the data under test, not a leaked answer, so words that come from it are allowed.
        planted = json.dumps([step.get(k, {}).get(field) for step in case["setup"] for k in ("stripe", "github")
                              for field in ("set", "payload", "raw_body")]).lower()
        leaked = [word for word in FORBIDDEN if word.lower() in text and word.lower() not in planted]
        assert leaked == [], f"{case['id']}: tool output contains {leaked}"


def test_token_fingerprint_is_visible_and_stable(app, client):
    from desk.demo_api import TOKEN_EXPIRED
    for _ in range(2):
        client.get("/demo-api/v1/orders", headers={"Authorization": f"Bearer {TOKEN_EXPIRED}"})
    notes = [r["note"] for r in asyncio.run(Toolbox(app).run_tool(
        "list_recent_deliveries", {"endpoint": "demo_api"}))["deliveries"]]
    assert notes[0] == notes[1] and notes[0].startswith("key_fp=tok_") and TOKEN_EXPIRED not in notes[0]


def test_replay_of_a_crashing_event_still_crashes_without_the_header(app):
    delivery_id = asyncio.run(inject(app, "handler_crash"))
    result = asyncio.run(Toolbox(app).run_tool("replay_delivery", {"delivery_id": delivery_id}))
    assert result["status_code"] == 200 and result["processing"]["state"] == "failed"
    assert "fault" not in json.dumps(result).lower()


@pytest.mark.parametrize("fault,cause", [
    ("wrong_secret", "signature_mismatch"), ("stale_timestamp", "timestamp_too_old"),
    ("token_expired", "auth_missing_or_expired"), ("missing_scope", "insufficient_scope"),
    ("rate_limit", "rate_limited"), ("slow_handler", "handler_timeout"),
    ("changed_payload", "payload_schema_changed"), ("wrong_endpoint", "wrong_endpoint"),
    ("duplicate_delivery", "duplicate_delivery"), ("handler_crash", "handler_error"),
])
def test_lookup_baseline_reads_the_error_field(app, fault, cause):
    delivery_id = asyncio.run(inject(app, fault))
    d = asyncio.run(lookup.diagnose(Incident(id=1, delivery_id=delivery_id), app))
    assert d.root_cause == cause and d.engine == "lookup"


def test_lookup_baseline_on_pasted_text_needs_a_known_code(app):
    known = asyncio.run(lookup.diagnose(Incident(id=1, pasted_text='{"error": "rate_limited"}'), app))
    vague = asyncio.run(lookup.diagnose(Incident(id=1, pasted_text="HTTP 400 Bad Request"), app))
    assert known.root_cause == "rate_limited" and vague.root_cause == "needs_human"
