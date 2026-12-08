"""Mirror rule v2 (`--mirror v2`): claude_v2 sees what v1's read-only tools show, and nothing that leaks the
injected fault or the demo token names. Mocked client only: no network, $0. Only dev-split cases are used."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

# Strings that would reveal how a case was built (DECISIONS #27): the fault header, the faults table, the demo
# token values and fingerprints, and fault names that are not also real receiver error codes or cause names.
FORBIDDEN = [
    "x-desk-demo-fault",
    "injected_fault",
    "acme_k3v9q2",
    "acme_p8x1m4",
    "acme_t5r7w0",
    "acme_zz0000",
    "key_fp",
    "demo_tok",
    "wrong_secret",
    "stale_timestamp",
    "handler_crash",
    "slow_handler",
    "changed_payload",
    "missing_scope",
    '"crash"',
    '"slow"',
]
LEAK_CASES = ["v2-021", "v2-030", "v2-032", "v2-035", "v2-065", "v2-091", "v2-097", "v2-104"]  # dev split only


def _dev_case(case_id: str) -> dict[str, Any]:
    from benchmarks.run_benchmark import load_cases

    case = next(c for c in load_cases() if c["id"] == case_id)
    assert case["split"] == "dev"
    return case


async def _records(case_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    from benchmarks.v1_adapter import build_case, close_case, mirror_delivery, receiver_records

    app, incident, _ = await build_case(_dev_case(case_id))
    try:
        return await receiver_records(app, incident), mirror_delivery(app, incident)
    finally:
        close_case(app)


# ---------- switch and recorded rule ----------


def test_mirror_defaults_to_v1_and_v2_needs_claude_v2() -> None:
    from benchmarks import run_benchmark

    assert run_benchmark.parse_args(["--engines", "offline"]).mirror == "v1"
    with pytest.raises(SystemExit):  # v1 engines read v1's store themselves: v2 would change nothing for them
        run_benchmark.parse_args(["--engines", "offline", "--mirror", "v2"])
    args = run_benchmark.parse_args(["--engines", "claude_v2", "--live", "--max-cost-usd", "1", "--mirror", "v2"])
    assert args.mirror == "v2"


def test_mirror_rule_text_per_mirror() -> None:
    from benchmarks import v1_adapter

    v1 = v1_adapter.mirror_rule("v1")
    assert v1 == (v1_adapter.__doc__ or "").strip()  # the 8 Dec rule text, unchanged
    v2 = v1_adapter.mirror_rule("v2")
    assert v2.startswith(v1) and "receiver_records" in v2 and "Mirror rule v2" in v2
    with pytest.raises(ValueError):
        v1_adapter.mirror_rule("v3")


# ---------- what receiver_records holds ----------


async def test_delivery_backed_records_carry_job_state_and_drop_raw_columns() -> None:
    records, mirror = await _records("v2-104")
    assert mirror["mirror_kind"] == "webhook"
    d = records["get_delivery"]
    assert d["processing"]["state"] == "failed" and d["processing"]["last_error"].startswith("KeyError")
    assert not {"note", "body", "headers"} & set(d)
    assert records["compare_payload_schema"]["matches_contract"] is True
    assert records["same_event_id_delivery_ids"] == [d["id"]]
    assert all("note" not in r for r in records["recent_problems_on_path"])
    assert records["incident"]["customer_message"]


async def test_api_call_records_carry_the_response_body() -> None:
    records, mirror = await _records("v2-035")
    assert mirror["mirror_kind"] == "api_call"
    d = records["get_delivery"]
    assert d["status_code"] == 403 and "insufficient_scope" in d["response_body"]
    assert "compare_payload_schema" not in records  # not a webhook


async def test_no_delivery_records_show_each_providers_problems() -> None:
    records, mirror = await _records("v2-091")
    assert mirror["mirror_kind"] == "none"
    by = records["recent_problems_by_provider"]
    assert set(by) == {"stripe", "github", "demo_api"}
    newest = by["stripe"]["newest_problem"]["get_delivery"]
    assert "duplicate_ignored" in newest["response_body"]
    assert by["github"]["deliveries"] == [] and "newest_problem" not in by["github"]


async def test_full_pasted_text_reaches_records_although_error_summary_cuts_it() -> None:
    from p4desk.agent.nodes import error_summary

    records, mirror = await _records("v2-021")
    assert mirror["mirror_kind"] == "pasted_text"
    decisive = "Timestamp outside the tolerance zone"
    assert decisive in records["incident"]["pasted_text"]
    assert decisive not in (error_summary(mirror["payload"]) or "")  # the 300-char summary loses the last line


# ---------- grounding: why the prompt says to cite receiver records as "delivery" ----------


def test_r16_keeps_delivery_citations_and_drops_unknown_sources() -> None:
    from p4desk.agent.causes import EVIDENCE_SOURCES, ground_evidence

    assert "receiver_records" not in EVIDENCE_SOURCES  # strict tool enum: the model can only say "delivery"
    v = {"root_cause": "handler_error", "confidence": "medium", "escalation_note": ""}
    kept = ground_evidence({**v, "evidence": [{"tool": "delivery", "fact": "job failed: KeyError"}]}, {})
    assert kept["root_cause"] == "handler_error"
    dropped = ground_evidence({**v, "evidence": [{"tool": "receiver_records", "fact": "job failed"}]}, {})
    assert dropped["root_cause"] == "needs_human"


# ---------- end to end: the whole request, fake client ----------


class _GroundedFake:
    """Records every request; answers handler_error citing "delivery" (as the v2 prompt tells the model)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        block = SimpleNamespace(
            type="tool_use",
            name="submit_diagnosis",
            input={
                "root_cause": "handler_error",
                "confidence": "medium",
                "evidence": [{"tool": "delivery", "fact": "receiver_records: the job failed after the 200"}],
                "customer_reply": "The handler failed.",
                "escalation_note": "fake",
            },
        )
        return SimpleNamespace(
            stop_reason="tool_use", content=[block], usage=SimpleNamespace(input_tokens=10, output_tokens=1)
        )


async def _run(monkeypatch: pytest.MonkeyPatch, migrated: str, out: Path, mirror: str) -> tuple[Any, dict[str, Any]]:
    from benchmarks import run_benchmark

    cases = [_dev_case(cid) for cid in LEAK_CASES]
    monkeypatch.setattr(run_benchmark, "load_cases", lambda: cases)
    fake = _GroundedFake()
    await run_benchmark.main_async(
        ["--engines", "claude_v2", "--runs", "1", "--embedder", "fake", "--live", "--max-cost-usd", "1.0",
         "--database-url", migrated, "--out", str(out), "--mirror", mirror],
        anthropic_client=fake,
    )  # fmt: skip
    return fake, json.loads(out.read_text(encoding="utf-8"))


async def test_mirror_v2_request_has_records_and_no_fault_or_token_names(
    _migrated: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmarks import v1_adapter

    fake, report = await _run(monkeypatch, _migrated, tmp_path / "v2.json", "v2")
    assert report["mirror"] == "v2" and report["mirror_rule"] == v1_adapter.mirror_rule("v2")
    for kw in fake.calls:  # the recorded sha is that of the system text the model actually gets
        assert report["prompt_sha256"] == hashlib.sha256(kw["system"].encode("utf-8")).hexdigest()
    assert len(fake.calls) >= 6
    for kw in fake.calls:
        whole = kw["system"] + json.dumps(kw["tools"]) + kw["messages"][0]["content"]
        for s in FORBIDDEN:
            assert s.lower() not in whole.lower(), s
        for cid in LEAK_CASES:
            assert cid not in whole
        diag = kw["messages"][0]["content"].split("Diagnostics:", 1)[1].split("</untrusted_data>", 1)[0]
        records = json.loads(diag.split("<untrusted_data>", 1)[1])["receiver_records"]
        assert set(records["incident"]) == {"customer_message", "pasted_text"}
    called = [r for r in report["rows"] if r["llm_called"]]
    assert called and all(r["predicted"] == "handler_error" for r in called)  # R16 kept the "delivery" citation


async def test_mirror_v1_request_is_unchanged(_migrated: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchmarks import v1_adapter

    fake, report = await _run(monkeypatch, _migrated, tmp_path / "v1.json", "v1")
    assert report["mirror"] == "v1" and report["mirror_rule"] == v1_adapter.mirror_rule("v1")
    for kw in fake.calls:
        user = kw["messages"][0]["content"]
        assert "receiver_records" not in user
    for case in (_dev_case(cid) for cid in LEAK_CASES):
        message = case["incident"].get("customer_message") or "<no customer message>"
        assert all(message not in kw["messages"][0]["content"] for kw in fake.calls)
