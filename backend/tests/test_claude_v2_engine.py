"""claude_v2 work: Sonnet 5.5 request shape, refusal handling, two compose-run fixes, and the paid benchmark
engine's guard rails (live flag, cost meter, cap abort). Everything here is mocked: no network, $0."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import StdioServerParameters

from p4desk.agent.classifiers import (
    DEFAULT_EFFORT,
    ClaudeClassifier,
    ReplayClient,
    RulesClassifier,
)
from p4desk.agent.mcp_client import DiagnosticsClient

FIXTURES = Path(__file__).parent / "fixtures" / "claude_v2"


def _state(facts: dict[str, Any], diagnostics: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"delivery_id": str(uuid.uuid4()), "facts": facts, "diagnostics": diagnostics or {}, "citations": []}


# ---------- request shape (Sonnet 5.5 rules) ----------


async def test_claude_request_kwargs_follow_sonnet_5_5_rules() -> None:
    client = ReplayClient.from_file(FIXTURES / "rate_limited_high.json")
    await ClaudeClassifier(client, "claude-sonnet-5-5").classify(_state({"provider": "github"}))  # type: ignore[arg-type]
    kw = client.calls[0]
    assert kw["model"] == "claude-sonnet-5-5"
    assert kw["tool_choice"] == {"type": "auto"}  # forced any/tool is a 400 on Sonnet 5.5
    assert kw["tools"][0]["name"] == "submit_diagnosis" and kw["tools"][0]["strict"] is True
    assert kw["output_config"] == {"effort": DEFAULT_EFFORT}
    assert DEFAULT_EFFORT in ("low", "medium")
    for banned in ("thinking", "temperature", "top_p", "top_k"):  # disabled thinking / sampling params are 400s
        assert banned not in kw
    assert [m["role"] for m in kw["messages"]] == ["user"]  # no assistant prefill
    assert set(kw) == {"model", "max_tokens", "system", "tools", "tool_choice", "output_config", "messages"}


def _resp(stop_reason: str, content: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"stop_reason": stop_reason, "content": content or []}


async def test_refusal_is_needs_human_with_reason() -> None:
    client = ReplayClient([_resp("refusal")])
    clf = ClaudeClassifier(client, "claude-sonnet-5-5")
    v = await clf.classify(_state({"provider": "github"}))  # type: ignore[arg-type]
    assert v["root_cause"] == "needs_human" and v["confidence"] == "low"
    assert "refus" in v["escalation_note"].lower()
    assert clf.last_outcome == "refusal"


async def test_no_tool_call_and_max_tokens_are_distinguishable() -> None:
    clf = ClaudeClassifier(ReplayClient([_resp("end_turn", [{"type": "text", "text": "hi"}])]), "m")
    v = await clf.classify(_state({}))  # type: ignore[arg-type]
    assert v["root_cause"] == "needs_human" and clf.last_outcome == "no_submit_diagnosis"
    clf = ClaudeClassifier(ReplayClient([_resp("max_tokens")]), "m")
    await clf.classify(_state({}))  # type: ignore[arg-type]
    assert clf.last_outcome == "max_tokens"
    clf = ClaudeClassifier(ReplayClient.from_file(FIXTURES / "rate_limited_high.json"), "m")
    await clf.classify(_state({}))  # type: ignore[arg-type]
    assert clf.last_outcome == "ok"


# ---------- compose-run fix 1: unknown cert date ----------


async def test_expired_cert_without_date_keeps_whole_phrase() -> None:
    probe = {"error": "tls_handshake_failed", "cert_expired": True, "cert_not_after": None}
    v = await RulesClassifier().classify(_state({"signature_valid": True}, {"net_probe": probe}))  # type: ignore[arg-type]
    assert "expired on an unknown date" in v["evidence"][0]["fact"]
    assert "an unknown date" in v["escalation_note"]


async def test_expired_cert_with_date_is_sliced_to_day() -> None:
    probe = {"error": "tls_handshake_failed", "cert_expired": True, "cert_not_after": "2026-11-30T12:00:00+00:00"}
    v = await RulesClassifier().classify(_state({"signature_valid": True}, {"net_probe": probe}))  # type: ignore[arg-type]
    assert v["evidence"][0]["fact"] == "endpoint certificate expired on 2026-11-30"


# ---------- compose-run fix 2: MCP startup hang is bounded ----------


async def test_mcp_child_that_hangs_at_startup_becomes_tool_error() -> None:
    client = DiagnosticsClient(timeout_s=1.5)
    hang = StdioServerParameters(command=sys.executable, args=["-c", "import time; time.sleep(60)"])
    client._params = lambda server: hang  # type: ignore[method-assign]
    started = time.perf_counter()
    try:
        out = await client.call("net_probe", "probe_endpoint", {"url": "https://example.invalid"})
    finally:
        await client.aclose()
    elapsed = time.perf_counter() - started
    assert out == {"error": "tool_error", "error_type": "TimeoutError"}
    assert elapsed < 15, elapsed


# ---------- benchmark engine: guards and cost meter (pure) ----------


def test_claude_v2_refuses_without_live() -> None:
    from benchmarks import run_benchmark

    with pytest.raises(SystemExit):
        run_benchmark.parse_args(["--engines", "claude_v2", "--max-cost-usd", "1"])


def test_claude_v2_refuses_without_cap() -> None:
    from benchmarks import run_benchmark

    with pytest.raises(SystemExit):  # default cap is 0: nothing spends by accident
        run_benchmark.parse_args(["--engines", "claude_v2", "--live"])
    assert run_benchmark.parse_args(["--engines", "offline"]).max_cost_usd == 0.0


def test_cost_from_usage_uses_sonnet_5_5_prices() -> None:
    from benchmarks.cost_meter import cost_usd

    usage = SimpleNamespace(
        input_tokens=1_000_000, output_tokens=1_000_000, cache_creation_input_tokens=1_000_000,
        cache_read_input_tokens=1_000_000,
    )  # fmt: skip
    assert cost_usd(usage) == pytest.approx(2.0 + 10.0 + 2.5 + 0.10)
    assert cost_usd(SimpleNamespace(input_tokens=0, output_tokens=0)) == 0.0  # cache fields may be None/absent


class FakeAnthropic:
    """Records kwargs; answers with a canned submit_diagnosis and a fixed usage."""

    def __init__(self, usage: dict[str, int], stop_reason: str = "tool_use") -> None:
        self.calls: list[dict[str, Any]] = []
        self.usage = usage
        self.stop_reason = stop_reason
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        data = json.loads((FIXTURES / "rate_limited_high.json").read_text(encoding="utf-8"))["responses"][0]
        data["stop_reason"] = self.stop_reason
        if self.stop_reason == "refusal":
            data["content"] = []
        return SimpleNamespace(
            stop_reason=data["stop_reason"],
            content=[SimpleNamespace(**b) for b in data["content"]],
            usage=SimpleNamespace(**self.usage),
        )


async def test_meter_records_usage_and_aborts_before_exceeding_cap() -> None:
    from benchmarks.cost_meter import CostCapReached, MeteredClient

    fake = FakeAnthropic({"input_tokens": 2000, "output_tokens": 500})
    per_call = 2000 * 2e-6 + 500 * 10e-6  # 0.009
    meter = MeteredClient(fake, cap_usd=0.05, max_call_estimate=lambda kw: 0.02)
    kwargs = {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "x"}]}
    await meter.messages.create(**kwargs)
    await meter.messages.create(**kwargs)
    assert meter.spent_usd == pytest.approx(2 * per_call)
    await meter.messages.create(**kwargs)  # 0.018 + 0.02 <= 0.05
    await meter.messages.create(**kwargs)  # 0.027 + 0.02 <= 0.05
    with pytest.raises(CostCapReached):  # 0.036 + 0.02 > 0.05: refused before the call
        await meter.messages.create(**kwargs)
    assert len(fake.calls) == 4
    assert meter.spent_usd <= 0.05
    assert len(fake.calls) == len(meter.records)
    rec = meter.records[0]
    assert rec["input_tokens"] == 2000 and rec["output_tokens"] == 500 and rec["cost_usd"] == pytest.approx(per_call)
    assert rec["stop_reason"] == "tool_use"


async def test_meter_charges_failed_attempt_at_estimate() -> None:
    from benchmarks.cost_meter import MeteredClient

    class Boom:
        def __init__(self) -> None:
            self.messages = self

        async def create(self, **kwargs: Any) -> Any:
            raise TimeoutError

    meter = MeteredClient(Boom(), cap_usd=1.0, max_call_estimate=lambda kw: 0.03)
    with pytest.raises(TimeoutError):
        await meter.messages.create(model="m", max_tokens=1, messages=[])
    assert meter.spent_usd == pytest.approx(0.03)  # unknown billing counts against the cap at the worst case
    assert meter.records[0]["error"] == "TimeoutError" and meter.records[0]["usage_unknown"] is True


def test_max_call_estimate_covers_input_bytes_and_max_tokens() -> None:
    from benchmarks.cost_meter import max_call_estimate

    kw = {
        "model": "m",
        "max_tokens": 2048,
        "system": "s" * 4000,
        "tools": [],
        "messages": [{"role": "user", "content": "ü" * 1000}],
    }
    est = max_call_estimate(kw)
    assert est >= 2048 * 10e-6 + 4000 * 2e-6 / 4  # at least output cap + a char-per-4 input guess
    assert est < 0.06


def test_key_is_read_from_repo_env_only_when_live(tmp_path: Path) -> None:
    from benchmarks import run_benchmark

    env = tmp_path / ".env"
    env.write_text("OTHER=1\nANTHROPIC_API_KEY=sk-test-not-real\n", encoding="utf-8")
    assert run_benchmark.read_api_key(env) == "sk-test-not-real"
    env.write_text("ANTHROPIC_API_KEY=\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        run_benchmark.read_api_key(env)


# ---------- benchmark engine end to end (fake client, test Postgres) ----------


async def test_claude_v2_engine_end_to_end_with_fake_client(clean_db: str, tmp_path: Path, capsys: Any) -> None:
    from benchmarks import run_benchmark

    fake = FakeAnthropic({"input_tokens": 3000, "output_tokens": 400, "cache_read_input_tokens": 0})
    out = tmp_path / "c.json"
    code = await run_benchmark.main_async(
        ["--engines", "claude_v2", "--runs", "1", "--embedder", "fake", "--limit", "6", "--live",
         "--max-cost-usd", "1.0", "--database-url", clean_db, "--out", str(out)],
        anthropic_client=fake,
    )  # fmt: skip
    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    rows = report["rows"]
    assert len(rows) == 6 and report["aborted_at_cap"] is False
    llm_rows = [r for r in rows if r["llm_called"]]
    assert llm_rows and len(llm_rows) == len(fake.calls)  # unsigned cases are rules-only, no call
    for r in rows:
        assert r["engine"] == "claude_v2" and "cost_usd" in r and "llm_calls" in r
    for kw in fake.calls:
        user = kw["messages"][0]["content"]
        for case in run_benchmark.load_cases()[:6]:  # nothing case-identifying reaches the model
            assert (
                case["id"] not in user
                and (case["incident"].get("customer_message") or "<no customer message>") not in user
            )
        assert kw["model"] == "claude-sonnet-5-5" and kw["tool_choice"] == {"type": "auto"}
    cost = report["cost"]
    assert cost["calls"] == len(fake.calls)
    assert cost["input_tokens"] == 3000 * len(fake.calls)
    assert cost["total_usd"] == pytest.approx(len(fake.calls) * (3000 * 2e-6 + 400 * 10e-6))
    assert cost["model"] == "claude-sonnet-5-5" and cost["effort"] in ("low", "medium")
    assert "sk-" not in capsys.readouterr().out


async def test_claude_v2_aborts_at_cap_and_writes_partial(clean_db: str, tmp_path: Path) -> None:
    from benchmarks import run_benchmark

    fake = FakeAnthropic({"input_tokens": 3000, "output_tokens": 400})
    out = tmp_path / "c.json"
    await run_benchmark.main_async(
        ["--engines", "claude_v2", "--runs", "1", "--embedder", "fake", "--limit", "12", "--live",
         "--max-cost-usd", "0.03", "--database-url", clean_db, "--out", str(out)],
        anthropic_client=fake,
    )  # fmt: skip
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["aborted_at_cap"] is True
    assert len(report["rows"]) < 12
    assert report["cost"]["total_usd"] <= 0.03


async def test_claude_v2_refusal_is_an_error_row(clean_db: str, tmp_path: Path) -> None:
    from benchmarks import run_benchmark

    fake = FakeAnthropic({"input_tokens": 100, "output_tokens": 5}, stop_reason="refusal")
    out = tmp_path / "c.json"
    await run_benchmark.main_async(
        ["--engines", "claude_v2", "--runs", "1", "--embedder", "fake", "--limit", "6", "--live",
         "--max-cost-usd", "1.0", "--database-url", clean_db, "--out", str(out)],
        anthropic_client=fake,
    )  # fmt: skip
    rows = json.loads(out.read_text(encoding="utf-8"))["rows"]
    called = [r for r in rows if r["llm_called"]]
    assert called and all(r["error"] == "refusal" and r["correct"] is False for r in called)


def test_asyncio_timeout_available() -> None:
    assert hasattr(asyncio, "timeout")


async def test_each_case_has_its_own_workspace_so_cases_cannot_see_each_other(clean_db: str, tmp_path: Path) -> None:
    """Controller ruling: one workspace per case. With a shared workspace the inspector's last_valid_delivery_at
    showed the previous benchmark case's delivery (order-dependent input that is not a fact about the case)."""
    from benchmarks import run_benchmark

    fake = FakeAnthropic({"input_tokens": 10, "output_tokens": 1})
    await run_benchmark.main_async(
        ["--engines", "claude_v2", "--runs", "1", "--embedder", "fake", "--limit", "10", "--live",
         "--max-cost-usd", "1.0", "--database-url", clean_db, "--out", str(tmp_path / "w.json")],
        anthropic_client=fake,
    )  # fmt: skip
    assert len(fake.calls) >= 2  # at least two signed cases reached the model
    for kw in fake.calls:
        diag = kw["messages"][0]["content"].split("Diagnostics:", 1)[1].split("</untrusted_data>", 1)[0]
        inspector = json.loads(diag.split("<untrusted_data>", 1)[1])["provider_inspector"]
        assert inspector["last_valid_delivery_at"] is None, inspector


def test_per_run_cap_limits_each_run(tmp_path: Path) -> None:
    from benchmarks import run_benchmark

    args = run_benchmark.parse_args(
        ["--engines", "claude_v2", "--live", "--max-cost-usd", "6.2", "--max-cost-usd-per-run", "3.5"]
    )
    assert args.max_cost_usd_per_run == 3.5
    assert run_benchmark.run_cap(total_cap=6.2, per_run=3.5, spent=0.0) == pytest.approx(3.5)
    assert run_benchmark.run_cap(total_cap=6.2, per_run=3.5, spent=4.0) == pytest.approx(6.2)
    assert run_benchmark.run_cap(total_cap=6.2, per_run=None, spent=1.0) == pytest.approx(6.2)


async def test_results_record_the_requested_caps(clean_db: str, tmp_path: Path) -> None:
    """cost.cap_usd is the meter's cap in force at write time (tightened per run); the caps the run was
    started with are recorded separately so a results file shows what was asked for."""
    from benchmarks import run_benchmark

    fake = FakeAnthropic({"input_tokens": 10, "output_tokens": 1})
    out = tmp_path / "caps.json"
    await run_benchmark.main_async(
        ["--engines", "claude_v2", "--runs", "1", "--embedder", "fake", "--limit", "3", "--live",
         "--max-cost-usd", "2.5", "--max-cost-usd-per-run", "1.5", "--database-url", clean_db, "--out", str(out)],
        anthropic_client=fake,
    )  # fmt: skip
    cost = json.loads(out.read_text(encoding="utf-8"))["cost"]
    assert cost["max_cost_usd"] == 2.5 and cost["max_cost_usd_per_run"] == 1.5
    assert "cap_usd" in cost  # old key kept

    out2 = tmp_path / "caps2.json"
    await run_benchmark.main_async(
        ["--engines", "claude_v2", "--runs", "1", "--embedder", "fake", "--limit", "3", "--live",
         "--max-cost-usd", "2.5", "--database-url", clean_db, "--out", str(out2)],
        anthropic_client=FakeAnthropic({"input_tokens": 10, "output_tokens": 1}),
    )  # fmt: skip
    cost2 = json.loads(out2.read_text(encoding="utf-8"))["cost"]
    assert cost2["max_cost_usd"] == 2.5 and cost2["max_cost_usd_per_run"] is None


def _fail_replace(monkeypatch: pytest.MonkeyPatch, failures: int) -> dict[str, int]:
    import os

    from benchmarks import run_benchmark

    real = os.replace
    state = {"calls": 0}

    def flaky(src: Any, dst: Any) -> None:
        state["calls"] += 1
        if state["calls"] <= failures:
            raise PermissionError(13, "file is open in another process")
        real(src, dst)

    monkeypatch.setattr(run_benchmark.os, "replace", flaky)
    monkeypatch.setattr(run_benchmark, "REPLACE_BACKOFF_S", 0.0)
    return state


def test_write_report_retries_a_locked_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchmarks import run_benchmark

    state = _fail_replace(monkeypatch, failures=2)
    out = tmp_path / "r.json"
    run_benchmark._write_report(out, {"a": 1})
    assert json.loads(out.read_text(encoding="utf-8")) == {"a": 1}
    assert state["calls"] == 3


def test_write_report_gives_up_quietly_mid_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from benchmarks import run_benchmark

    _fail_replace(monkeypatch, failures=10_000)
    out = tmp_path / "r.json"
    assert run_benchmark._write_report(out, {"a": 1}) is None  # no raise: a paid run must survive
    assert not out.exists()
    assert "warning" in capsys.readouterr().out.lower()


def test_final_write_falls_back_to_a_sibling_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from benchmarks import run_benchmark

    _fail_replace(monkeypatch, failures=10_000)
    out = tmp_path / "r.json"
    written = run_benchmark._write_report(out, {"a": 2}, final=True)
    assert written is not None and written != out and written.parent == out.parent
    assert json.loads(written.read_text(encoding="utf-8")) == {"a": 2}
    assert str(written) in capsys.readouterr().out
