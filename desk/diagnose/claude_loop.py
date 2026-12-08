"""Claude engine: a Haiku triage call, then a plain tool-use loop on Sonnet (max 5 investigation calls).

No agent framework: a `while` loop that sends messages, runs the tools Claude asks for, and stops when Claude
calls `submit_diagnosis`. Every model call and tool call is written to the audit log.
"""
import json
import time

import anthropic

from desk.diagnose.models import CAUSE_NAMES, CONFIDENCE_LEVELS, ROOT_CAUSES, Diagnosis, Incident, needs_human
from desk.llm import CassetteMissing, cost_usd, load_prompt
from desk.masking import mask, mask_cut
from desk.spend import SpendLimitReached, worst_case_call_usd
from desk.tools import AUTONOMOUS_TOOL_NAMES, TOOL_NAMES, TOOL_SPECS, Toolbox

MAX_TOOL_CALLS = 5
MAX_TURNS = 9  # model calls in the loop, including the final submit and one reminder

SUBMIT_SPEC = {
    "name": "submit_diagnosis",
    "description": "Submit the final diagnosis. Call exactly once, after investigating.",
    "strict": True,
    "input_schema": {
        "type": "object", "additionalProperties": False,
        "required": ["root_cause", "confidence", "evidence", "customer_reply", "escalation_note", "missing_info"],
        "properties": {
            "root_cause": {"type": "string", "enum": CAUSE_NAMES},
            "confidence": {"type": "string", "enum": CONFIDENCE_LEVELS},
            "evidence": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["tool", "fact"],
                "properties": {"tool": {"type": "string"}, "fact": {"type": "string"}}}},
            "customer_reply": {"type": "string"},
            "escalation_note": {"type": "string"},
            "missing_info": {"type": "array", "items": {"type": "string"}},
        },
    },
}
# The six-tool list the recorded runs (evals/cassettes) were made with. It is part of every cassette key, so the
# eval harness keeps offering it in record and replay mode; replay_delivery is refused at dispatch either way.
ALL_TOOLS = [{**t, "strict": True} for t in TOOL_SPECS] + [SUBMIT_SPEC]
# What a live run on the desk or the try page is offered: only the tools that read, plus submit (L-12).
LIVE_TOOLS = [{**t, "strict": True} for t in TOOL_SPECS if t["name"] in AUTONOMOUS_TOOL_NAMES] + [SUBMIT_SPEC]
REFUSED_TOOL = ("replay_delivery is not available to the model: a person replays a delivery (MCP server or the "
                "offline engine). Continue with the read-only tools.")
TRIAGE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["provider", "kind", "status_code", "summary"],
    "properties": {"provider": {"type": "string", "enum": ["stripe", "github", "demo_api", "unknown"]},
                   "kind": {"type": "string", "enum": ["webhook", "api_call", "unknown"]},
                   "status_code": {"type": "string"}, "summary": {"type": "string"}},
}


def untrusted(text: str) -> str:
    """Mask secrets and neutralise '<' so data cannot close the <untrusted_data> wrapper."""
    return mask(text).replace("<", "\\u003c")


def incident_text(incident: Incident) -> str:
    """The incident as the model sees it: masked, and marked as untrusted data."""
    parts = []
    if incident.delivery_id is not None:
        parts.append(f"Delivery id: {incident.delivery_id}")
    if incident.customer_message:
        parts.append(f"Customer message:\n<untrusted_data>\n{untrusted(incident.customer_message)}\n</untrusted_data>")
    if incident.pasted_text:
        parts.append(f"Pasted error:\n<untrusted_data>\n{untrusted(incident.pasted_text)}\n</untrusted_data>")
    return "\n\n".join(parts) or "No details given."


class ClaudeEngine:
    def __init__(self, app, client, use_triage: bool = True, spend_limit_usd: float | None = None,
                 max_tokens: int = 16000, tools: list[dict] | None = None):
        self.app, self.client, self.use_triage = app, client, use_triage
        self.settings = app.state.settings
        self.db = app.state.db
        self.usage = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        self.spend_limit_usd = spend_limit_usd  # None for recorded replays (they cost nothing)
        self.max_tokens = max_tokens
        self.tools = LIVE_TOOLS if tools is None else tools

    async def _call(self, incident_id, purpose: str, **kwargs):
        if self.spend_limit_usd is not None:
            worst = worst_case_call_usd(kwargs["model"], kwargs)
            if self.usage["cost_usd"] + worst > self.spend_limit_usd:
                self.db.audit("model", f"model_call:{purpose}", incident_id, {"model": kwargs["model"]},
                              {"refused": "run_spend_limit", "spent_usd": self.usage["cost_usd"],
                               "next_call_worst_usd": round(worst, 4), "limit_usd": self.spend_limit_usd})
                raise SpendLimitReached(f"next call could pass the ${self.spend_limit_usd:.2f} run limit")
        started = time.perf_counter()
        try:
            response = await self.client.messages.create(**kwargs)
        except Exception as exc:  # audit failed calls too, then let diagnose() fall back to a human
            if not isinstance(exc, CassetteMissing):  # it may still have been billed (a timeout after generation):
                worst = worst_case_call_usd(kwargs["model"], kwargs)  # count its worst case, as v2 does (L-3)
                self.usage["cost_usd"] = round(self.usage["cost_usd"] + worst, 6)
            self.db.audit("model", f"model_call:{purpose}", incident_id, {"model": kwargs["model"]},
                          {"error": f"{type(exc).__name__}: {mask_cut(str(exc), 200)}",
                           "ms": round((time.perf_counter() - started) * 1000)})
            raise
        u = response.usage.model_dump() if hasattr(response.usage, "model_dump") else dict(response.usage)
        cost = cost_usd(kwargs["model"], u)
        self.usage["input_tokens"] += u.get("input_tokens", 0) + (u.get("cache_read_input_tokens") or 0)
        self.usage["output_tokens"] += u.get("output_tokens", 0)
        self.usage["cost_usd"] = round(self.usage["cost_usd"] + cost, 6)
        self.db.audit("model", f"model_call:{purpose}", incident_id, {"model": kwargs["model"]},
                      {"stop_reason": response.stop_reason, "input_tokens": u.get("input_tokens"),
                       "output_tokens": u.get("output_tokens"), "cost_usd": cost,
                       "ms": round((time.perf_counter() - started) * 1000)})
        return response

    async def triage(self, incident: Incident, text: str) -> dict:
        response = await self._call(
            incident.id, "triage", model=self.settings.triage_model, max_tokens=1024,
            system=load_prompt("triage_system"), messages=[{"role": "user", "content": text}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": TRIAGE_SCHEMA}})
        block = next((b for b in response.content if b.type == "text"), None)
        try:
            return json.loads(block.text) if block else {}
        except ValueError:
            return {}

    async def diagnose(self, incident: Incident) -> Diagnosis:
        started = time.perf_counter()
        try:
            d = await self._diagnose(incident)
        except CassetteMissing:
            raise
        except SpendLimitReached as exc:
            d = needs_human("claude", ["a human review (the run reached its spend limit before a diagnosis)"],
                            error=f"run_spend_limit: {exc}")
        except anthropic.APIError as exc:  # timeouts/429/5xx were already retried by the SDK
            d = needs_human("claude", ["a successful model run (the Claude API call failed)"],
                            error=f"{type(exc).__name__}: {mask_cut(str(exc), 200)}")
        d.usage = self.usage
        d.latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return d

    async def _diagnose(self, incident: Incident) -> Diagnosis:
        text = incident_text(incident)
        if self.use_triage:
            triage = await self.triage(incident, text)
            user = f"{text}\n\nTriage (from a smaller model, may be wrong): {json.dumps(triage)}"
        else:  # ablation: is the Haiku triage call worth its cost?
            user = text
        messages: list[dict] = [{"role": "user", "content": user}]
        toolbox = Toolbox(self.app)
        calls: list[dict] = []
        reminded = False
        for _turn in range(MAX_TURNS):
            response = await self._call(
                incident.id, "diagnose", model=self.settings.diagnose_model, max_tokens=self.max_tokens,
                system=load_prompt("diagnose_system"), tools=self.tools, messages=messages,
                output_config={"effort": "medium"}, cache_control={"type": "ephemeral"})
            if response.stop_reason == "refusal":
                return needs_human("claude", ["a human review (the model declined)"], tool_calls=calls,
                                   error="refusal")
            messages.append({"role": "assistant", "content": response.content})  # keep blocks unchanged
            uses = [b for b in response.content if b.type == "tool_use"]
            submit = next((b for b in uses if b.name == "submit_diagnosis"), None)
            if submit is not None:
                return self._finish(submit.input, calls, incident)
            if not uses:
                if reminded:
                    break
                reminded = True
                messages.append({"role": "user", "content": "Please call submit_diagnosis now."})
                continue
            results = []
            for block in uses:
                if len(calls) >= MAX_TOOL_CALLS:
                    content, is_error = "Tool budget used (5 of 5). Call submit_diagnosis now.", True
                else:
                    calls.append({"name": block.name, "args": dict(block.input)})
                    if block.name in AUTONOMOUS_TOOL_NAMES:
                        result = await toolbox.run_tool(block.name, dict(block.input), incident.id)
                    else:  # never run a write tool the model picked; audit the refusal
                        result = {"error": REFUSED_TOOL}
                        self.db.audit("tool", f"tool:{block.name}", incident.id, dict(block.input),
                                      {"refused": "human_only_tool"})
                    content = f"<untrusted_data>\n{untrusted(json.dumps(result, default=str))}\n</untrusted_data>"
                    is_error = "error" in result
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": content,
                                "is_error": is_error})
            messages.append({"role": "user", "content": results})
        return needs_human("claude", ["a complete model run (no diagnosis was submitted)"], tool_calls=calls,
                           error="no submit_diagnosis")

    def _finish(self, data: dict, calls: list[dict], incident: Incident) -> Diagnosis:
        """Validate the submitted diagnosis. Evidence must come from tools that were really called."""
        cause = data.get("root_cause")
        if cause not in ROOT_CAUSES:
            return needs_human("claude", ["a valid root cause"], tool_calls=calls, error=f"invalid cause {cause!r}")
        called = {c["name"] for c in calls if c["name"] in TOOL_NAMES}
        called |= {name for name in ("customer_message", "pasted_text") if getattr(incident, name)}
        evidence = [{"tool": e["tool"], "fact": mask(str(e.get("fact", "")))} for e in data.get("evidence", [])
                    if isinstance(e, dict) and e.get("tool") in called]
        if cause != "needs_human" and not evidence:
            return needs_human("claude", ["evidence from a tool result"], tool_calls=calls,
                               error="diagnosis had no grounded evidence")
        return Diagnosis(root_cause=cause, confidence=data.get("confidence", "low"), evidence=evidence,
                         customer_reply=mask(data.get("customer_reply", "")),
                         escalation_note=mask(data.get("escalation_note", "")),
                         missing_info=[mask(str(m)) for m in data.get("missing_info", [])], tool_calls=calls,
                         engine="claude")
