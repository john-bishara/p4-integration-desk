"""Claude loop with a fake client: bounded tool calls, structured output, errors, masking, audit."""
import asyncio
import json

import anthropic
import httpx
import pytest
from anthropic.types import Message

from desk.diagnose.claude_loop import ClaudeEngine
from desk.diagnose.models import Incident
from desk.faults import inject


def msg(content, stop="tool_use", n=0):
    return Message.model_validate({
        "id": f"msg_{n}", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": content, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 20}})


def tool_use(name, args, n):
    return {"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": args}


TRIAGE = msg([{"type": "text", "text": json.dumps(
    {"provider": "stripe", "kind": "webhook", "status_code": "400", "summary": "sig fails"})}], stop="end_turn")


def submit(cause="signature_mismatch", tool="verify_signature"):
    return tool_use("submit_diagnosis", {
        "root_cause": cause, "confidence": "high", "evidence": [{"tool": tool, "fact": "mismatch"}],
        "customer_reply": "Please update the secret whsec_leaky_secret_123", "escalation_note": "checked sig",
        "missing_info": []}, 99)


class FakeClient:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []
        self.messages = self

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def run(coro):
    return asyncio.run(coro)


def test_happy_path_grounded_and_masked(app):
    did = run(inject(app, "wrong_secret"))
    client = FakeClient([TRIAGE, msg([tool_use("get_delivery", {"delivery_id": did}, 1)]),
                         msg([tool_use("verify_signature", {"delivery_id": did}, 2)]), msg([submit()])])
    d = run(ClaudeEngine(app, client).diagnose(Incident(id=3, delivery_id=did,
                                                         customer_message="mail me at bob@example.com")))
    assert d.root_cause == "signature_mismatch" and d.engine == "claude"
    assert [c["name"] for c in d.tool_calls] == ["get_delivery", "verify_signature"]
    assert "whsec_leaky" not in d.customer_reply
    assert "bob@example.com" not in json.dumps([r["messages"] for r in client.requests], default=str)
    assert client.requests[0]["model"] == "claude-haiku-5-5" and client.requests[1]["model"] == "claude-sonnet-5-5"
    assert all("tool_choice" not in r for r in client.requests)  # forced tool choice 400s on Sonnet 5.5
    actions = [r["action"] for r in app.state.db.all("SELECT action FROM audit WHERE input_id='3'")]
    assert actions.count("model_call:diagnose") == 3 and "model_call:triage" in actions
    assert "tool:verify_signature" in actions
    assert d.usage["input_tokens"] == 400 and d.usage["cost_usd"] > 0


def test_tool_budget_is_enforced(app):
    did = run(inject(app, "handler_crash"))
    many = [msg([tool_use("list_recent_deliveries", {"endpoint": "/webhooks/stripe"}, i)], n=i) for i in range(7)]
    client = FakeClient([TRIAGE, *many, msg([submit("handler_error", "list_recent_deliveries")])])
    d = run(ClaudeEngine(app, client).diagnose(Incident(id=4, delivery_id=did)))
    assert len(d.tool_calls) == 5
    assert app.state.db.one("SELECT COUNT(*) n FROM audit WHERE input_id='4' AND action LIKE 'tool:%'")["n"] == 5
    assert d.root_cause == "handler_error"


def test_ungrounded_evidence_becomes_needs_human(app):
    client = FakeClient([TRIAGE, msg([submit("signature_mismatch", "verify_signature")])])
    d = run(ClaudeEngine(app, client).diagnose(Incident(id=5, delivery_id=1)))
    assert d.root_cause == "needs_human" and "evidence" in d.error


def test_api_error_falls_back_to_needs_human(app):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    client = FakeClient([anthropic.APIConnectionError(request=request)])
    d = run(ClaudeEngine(app, client).diagnose(Incident(id=6, pasted_text="401")))
    assert d.root_cause == "needs_human" and "APIConnectionError" in d.error


def test_no_submit_after_reminder_is_needs_human(app):
    talk = msg([{"type": "text", "text": "I think it is fine."}], stop="end_turn")
    client = FakeClient([TRIAGE, talk, talk])
    d = run(ClaudeEngine(app, client).diagnose(Incident(id=7, pasted_text="it broke")))
    assert d.root_cause == "needs_human" and d.error == "no submit_diagnosis"


def test_refusal_is_needs_human(app):
    client = FakeClient([TRIAGE, msg([], stop="refusal")])
    assert run(ClaudeEngine(app, client).diagnose(Incident(id=8, pasted_text="x"))).error == "refusal"


def test_failed_model_call_is_audited(app):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    client = FakeClient([anthropic.APIConnectionError(request=request)])
    run(ClaudeEngine(app, client).diagnose(Incident(id=9, pasted_text="401")))
    rows = app.state.db.all("SELECT * FROM audit WHERE input_id='9' AND action='model_call:triage'")
    assert len(rows) == 1 and "APIConnectionError" in rows[0]["result"]
