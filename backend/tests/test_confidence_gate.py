"""Calibrated confidence gate (DECISIONS #56-#57, DESIGN §19) and the offline gate replay's held-out guard.

Pure units: no database, no Redis, no live call. Claude answers come from hand-made fake responses."""

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from benchmarks import gate_replay

from p4desk.agent import nodes
from p4desk.agent.classifiers import CLASSIFIED_BY, ClaudeClassifier, ReplayClient, UnsignedUsesRules
from p4desk.agent.confidence_gate import (
    CLAUDE,
    GITHUB_404_NOTE,
    gate,
    gate_decision,
    github_api_404_ambiguous,
    threshold_for,
)
from p4desk.agent.graph import GraphDeps
from p4desk.core.config import Settings

T, LLM_T = 0.80, 0.70
GH_API_404 = {"provider": "github", "upstream_status": 404, "headers": {"user-agent": "octokit-rest.js/21.0.2"}}
GH_HOOK_404 = {"provider": "github", "upstream_status": 404, "headers": {"x-github-event": "push"}}


def _verdict(cause: str, level: str, tools: tuple[str, ...] = ("delivery",)) -> dict[str, Any]:
    return {
        "root_cause": cause,
        "confidence": level,
        "evidence": [{"tool": t, "fact": f"fact from {t}"} for t in tools],
        "customer_reply": "reply",
        "escalation_note": "",
    }


def _route(classified_by: str | None, verdict: dict[str, Any], facts: dict[str, Any]) -> str:
    return gate_decision(verdict, threshold_for(classified_by, T, LLM_T), facts=facts).route


# ---------- gate units ----------


def test_claude_medium_approves() -> None:
    assert _route(CLAUDE, _verdict("rate_limited", "medium"), {}) == "approve"


def test_non_llm_medium_escalates() -> None:
    # baseline / lookup / offline / rules verdicts carry no stamp: they keep the 0.80 bar
    assert _route(None, _verdict("rate_limited", "medium"), {}) == "escalate"
    assert _route("rules", _verdict("rate_limited", "medium"), {}) == "escalate"
    assert _route(None, _verdict("rate_limited", "high"), {}) == "approve"


def test_low_never_approves() -> None:
    assert _route(CLAUDE, _verdict("rate_limited", "low"), {}) == "escalate"
    assert _route(CLAUDE, _verdict("rate_limited", "bogus"), {}) == "escalate"


@pytest.mark.parametrize("by", [CLAUDE, None])
def test_needs_human_escalates(by: str | None) -> None:
    assert _route(by, _verdict("needs_human", "high"), {}) == "escalate"


@pytest.mark.parametrize("by", [CLAUDE, None])
@pytest.mark.parametrize("level", ["medium", "high"])
def test_github_api_404_wrong_endpoint_escalates_for_every_classifier(by: str | None, level: str) -> None:
    verdict = _verdict("wrong_endpoint", level, ("delivery", "provider_inspector"))
    decision = gate_decision(verdict, threshold_for(by, T, LLM_T), facts=GH_API_404)
    assert decision.route == "escalate"
    assert decision.note == GITHUB_404_NOTE and "404 (not 403)" in GITHUB_404_NOTE


def test_non_404_wrong_endpoint_from_claude_at_medium_approves() -> None:
    # a GitHub webhook the receiver answered 404: not GitHub's API, the no-access rule does not apply
    assert _route(CLAUDE, _verdict("wrong_endpoint", "medium"), GH_HOOK_404) == "approve"
    # a GitHub API call with another status
    assert _route(CLAUDE, _verdict("wrong_endpoint", "medium"), {**GH_API_404, "upstream_status": 410}) == "approve"
    # Stripe, and no delivery status at all (pasted text)
    assert _route(CLAUDE, _verdict("wrong_endpoint", "medium"), {**GH_API_404, "provider": "stripe"}) == "approve"
    assert _route(CLAUDE, _verdict("wrong_endpoint", "medium"), {"provider": "github"}) == "approve"


def test_404_rule_is_narrow() -> None:
    # citations are the classifier's choice and never lift it; other causes on the same record are not touched
    assert github_api_404_ambiguous(_verdict("wrong_endpoint", "high", ("delivery", "net_probe")), GH_API_404)
    assert not github_api_404_ambiguous(_verdict("insufficient_scope", "high"), GH_API_404)
    assert gate(_verdict("wrong_endpoint", "high"), T) == "approve"  # no facts: the rule cannot fire


# ---------- graph wiring ----------


def _claude(cause: str, level: str) -> ClaudeClassifier:
    response = {
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_fake_gate",
                "name": "submit_diagnosis",
                "input": {**_verdict(cause, level, ("delivery",)), CLASSIFIED_BY: "spoofed"},
            }
        ],
    }
    return ClaudeClassifier(ReplayClient([response]), "claude-test")


def _state(facts: dict[str, Any]) -> dict[str, Any]:
    return {"delivery_id": str(uuid.uuid4()), "facts": facts, "diagnostics": {}, "citations": []}


async def test_claude_stamp_reaches_state_not_verdict() -> None:
    out = await nodes.classify(
        _state({"provider": "github", "signature_valid": True}), classifier=_claude("rate_limited", "medium")
    )  # type: ignore[arg-type]
    assert out["classified_by"] == CLAUDE  # set in code; the model's own key was overwritten
    assert set(out["verdict"]) == {"root_cause", "confidence", "evidence", "customer_reply", "escalation_note"}
    gated = await nodes.gate_node({**out, "facts": {}}, threshold=T, llm_threshold=LLM_T)  # type: ignore[arg-type]
    assert gated["route"] == "approve" and gated["confidence"] == 0.7


async def test_unsigned_delivery_answered_by_rules_keeps_the_rules_bar() -> None:
    state = _state({"provider": "github", "signature_valid": False, "signature_reason": "missing_header"})
    out = await nodes.classify(state, classifier=UnsignedUsesRules(_claude("rate_limited", "high")))  # type: ignore[arg-type]
    assert out["classified_by"] is None
    assert out["verdict"]["confidence"] == "medium"  # rules: signature_mismatch, medium
    gated = await nodes.gate_node({**state, **out}, threshold=T, llm_threshold=LLM_T)  # type: ignore[arg-type]
    assert gated["route"] == "escalate"


async def test_gate_node_github_404_escalates_with_note() -> None:
    state = {**_state(GH_API_404), "verdict": _verdict("wrong_endpoint", "medium"), "classified_by": CLAUDE}
    gated = await nodes.gate_node(state, threshold=T, llm_threshold=LLM_T)  # type: ignore[arg-type]
    assert gated["route"] == "escalate"
    assert gated["verdict"]["escalation_note"].startswith(GITHUB_404_NOTE)
    await nodes.escalate({**state, **gated})  # type: ignore[arg-type]


async def test_claude_failure_verdicts_are_unstamped() -> None:
    clf = ClaudeClassifier(ReplayClient([{"stop_reason": "end_turn", "content": []}]), "claude-test")
    assert CLASSIFIED_BY not in await clf.classify(_state({}))  # type: ignore[arg-type]


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_CONFIDENCE_THRESHOLD", raising=False)
    monkeypatch.delenv("CONFIDENCE_THRESHOLD", raising=False)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert (s.confidence_threshold, s.llm_confidence_threshold) == (0.80, 0.70)
    fields = GraphDeps.__dataclass_fields__
    assert (fields["threshold"].default, fields["llm_threshold"].default) == (0.80, 0.70)  # the benchmark's bars


# ---------- gate_replay ----------


def _results(tmp_path: Path) -> Path:
    def row(split: str, predicted: str, conf: float, correct: bool, route: str, **kw: Any) -> dict[str, Any]:
        base = {"case": "c", "split": split, "engine": "claude_v2", "run": 1, "predicted": predicted,
                "confidence": conf, "correct": correct, "route": route, "error": None, "mirror_kind": "webhook",
                "llm_outcome": "ok"}  # fmt: skip
        return {**base, **kw}

    rows = [
        row("dev", "rate_limited", 0.7, True, "escalate"),
        row("dev", "rate_limited", 0.9, True, "approve"),
        row("dev", "wrong_endpoint", 0.7, False, "escalate", mirror_kind="api_call"),
        row("dev", "rate_limited", 0.7, True, "escalate", engine="baseline", llm_outcome=None),
        row("heldout", "rate_limited", 0.7, True, "escalate"),
    ]
    path = tmp_path / "fake-results.json"
    path.write_text(json.dumps({"rows": rows}), encoding="utf-8")
    return path


def test_gate_replay_dev(tmp_path: Path) -> None:
    lines: list[str] = []
    assert gate_replay.main([str(_results(tmp_path)), "--split", "dev", "--json"], out=lines.append) == 0
    report = json.loads(lines[-1])
    assert report["post_hoc"] is False
    claude = report["reports"][0]["engines"]["claude_v2"]
    assert claude["old"]["approved"] == 1 and claude["old"]["route_mismatches_vs_recorded"] == 0
    assert (claude["threshold"]["approved"], claude["threshold"]["wrong_approvals"]) == (3, 1)
    assert (claude["threshold+404"]["approved"], claude["threshold+404"]["wrong_approvals"]) == (2, 0)
    assert claude["threshold+404"]["assumed_404"] == 1  # no case file for this dataset: status assumed 404
    assert report["reports"][0]["engines"]["baseline"]["threshold+404"]["approved"] == 0


@pytest.mark.parametrize("split", ["heldout", "all"])
def test_gate_replay_refuses_heldout_without_post_hoc(tmp_path: Path, split: str) -> None:
    lines: list[str] = []
    with pytest.raises(SystemExit) as exc:
        gate_replay.main([str(_results(tmp_path)), "--split", split], out=lines.append)
    assert exc.value.code == 2 and lines == []


def test_gate_replay_post_hoc_is_labelled(tmp_path: Path) -> None:
    lines: list[str] = []
    gate_replay.main([str(_results(tmp_path)), "--split", "heldout", "--post-hoc"], out=lines.append)
    assert lines[0].startswith("POST HOC")
