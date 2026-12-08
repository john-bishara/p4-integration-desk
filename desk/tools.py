"""The six investigation tools. Used by the offline agent, the Claude loop and the MCP server.

Every call is written to the audit log. Every result is masked before anyone (model or screen) sees it.
"""
import json
import time
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import FastAPI

from desk.masking import is_sensitive_name, mask, mask_cut
from desk.payload_schema import missing_fields, required_fields, unexpected_top_fields
from desk.redact import redact_body
from desk.signatures import sign_github, sign_stripe, verify_github, verify_stripe

DOCS_DIR = Path(__file__).parent / "provider_docs"
REPLAY_TARGETS = {"stripe": "/webhooks/stripe", "github": "/webhooks/github"}  # the ONLY replay destinations
MAX_REPLAYS_PER_DELIVERY = 3
FORWARD_HEADERS = {"content-type", "user-agent", "x-github-event", "x-github-delivery"}
MAX_BODY_CHARS = 2500
_REPLAYS_IN_FLIGHT: dict[tuple[int, int], int] = {}  # (db, delivery) -> replays started but not stored yet
RECENT_DELIVERIES_SQL = (
    "SELECT d.id, d.received_at, d.path, d.provider, d.event_id, d.event_type, d.status_code, d.sig_reason, "
    "d.latency_ms, d.note, d.replay_of, e.state AS job_state, e.last_error AS job_error FROM deliveries d "
    "LEFT JOIN events e ON e.provider = d.provider AND e.event_id = d.event_id ")

TOOL_SPECS = [
    {"name": "get_delivery", "description": "Full record of one stored delivery or API call: path, headers, "
     "body (masked), signature result, our status code, response, latency, and what the queue worker did with "
     "the event afterwards (processing: state, attempts, last error).",
     "input_schema": {"type": "object", "properties": {"delivery_id": {"type": "integer"}},
                      "required": ["delivery_id"], "additionalProperties": False}},
    {"name": "list_recent_deliveries", "description": "The 10 most recent deliveries for an endpoint path "
     "(e.g. /webhooks/stripe) or a provider name (stripe, github, demo_api). Use it to see patterns. "
     "problems_only=true keeps only deliveries with a problem (HTTP status >= 400, a failed job, or a duplicate).",
     "input_schema": {"type": "object", "properties": {"endpoint": {"type": "string"},
                                                       "problems_only": {"type": "boolean"}},
                      "required": ["endpoint", "problems_only"], "additionalProperties": False}},
    {"name": "verify_signature", "description": "Re-check the stored signature of a webhook delivery with "
     "the currently configured secret, at the time it was received.",
     "input_schema": {"type": "object", "properties": {"delivery_id": {"type": "integer"}},
                      "required": ["delivery_id"], "additionalProperties": False}},
    {"name": "replay_delivery", "description": "Re-send a stored webhook to this app's own receiver for its "
     "provider, re-signed with the current secret. Only for deliveries whose original signature was valid. "
     "Idempotent: an already processed event is not processed again. Max 3 replays per delivery. Not available "
     "for API calls.",
     "input_schema": {"type": "object", "properties": {"delivery_id": {"type": "integer"}},
                      "required": ["delivery_id"], "additionalProperties": False}},
    {"name": "get_provider_error_doc", "description": "Short local notes about a provider's error or topic. "
     "provider: stripe | github | demo_api | desk. code: an HTTP status (401, 403, 404, 429, 500...) or a topic "
     "(signature, timestamp, retries, payload).",
     "input_schema": {"type": "object", "properties": {"provider": {"type": "string"}, "code": {"type": "string"}},
                      "required": ["provider", "code"], "additionalProperties": False}},
    {"name": "compare_payload_schema", "description": "Compare a webhook body with the fields our handler "
     "requires for that event type. Lists missing and unexpected fields.",
     "input_schema": {"type": "object", "properties": {"delivery_id": {"type": "integer"}},
                      "required": ["delivery_id"], "additionalProperties": False}},
]
TOOL_NAMES = [t["name"] for t in TOOL_SPECS]
# The Claude loop decides on its own which tools to call, from text that may carry injected instructions, so it
# only gets the tools that read. replay_delivery (a write) stays for people: the MCP server and the offline
# rules engine, whose steps are fixed in code (L-12).
HUMAN_ONLY_TOOLS = {"replay_delivery"}
AUTONOMOUS_TOOL_NAMES = [n for n in TOOL_NAMES if n not in HUMAN_ONLY_TOOLS]


def mask_obj(value):
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {k: "[REDACTED]" if isinstance(v, str) and v and is_sensitive_name(k)
                and not k.endswith(("_ok", "_reason")) else mask_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_obj(v) for v in value]
    return value


def _epoch(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


class Toolbox:
    def __init__(self, app: FastAPI, actor: str = "tool"):
        self.app = app
        self.db = app.state.db
        self.settings = app.state.settings
        self.actor = actor

    async def run_tool(self, name: str, args: dict, incident_id: int | None = None) -> dict:
        """Dispatch one tool call, audit it and return a masked result (errors come back as {'error': ...})."""
        started = time.perf_counter()
        try:
            if name not in TOOL_NAMES:
                raise ValueError(f"unknown tool {name!r}")
            result = await getattr(self, name)(**args)
        except Exception as exc:  # a failing tool must never crash the diagnosis
            result = {"error": f"{type(exc).__name__}: {mask_cut(str(exc), 200)}"}
        result = mask_obj(result)
        self.db.audit(self.actor, f"tool:{name}", incident_id, args,
                      {"ms": round((time.perf_counter() - started) * 1000, 1),
                       "summary": json.dumps(result, default=str)[:300]})
        return result

    # -- tools -------------------------------------------------------------
    async def get_delivery(self, delivery_id: int) -> dict:
        d = self.db.get_delivery(int(delivery_id))
        if not d:
            return {"error": f"delivery {delivery_id} not found"}
        # allowlist redaction (unknown fields hidden), before cutting: no half secrets
        body = redact_body(bytes(d["body"]).decode("utf-8", errors="replace"))
        return {
            "id": d["id"], "received_at": d["received_at"], "provider": d["provider"], "kind": d["kind"],
            "method": d["method"], "path": d["path"], "headers": json.loads(d["headers_json"]),
            "body": body[:MAX_BODY_CHARS] + (" …[truncated]" if len(body) > MAX_BODY_CHARS else ""),
            "event_id": d["event_id"], "event_type": d["event_type"], "signature_ok": d["sig_ok"],
            "signature_reason": d["sig_reason"], "status_code": d["status_code"],
            "response_body": d["response_body"], "latency_ms": d["latency_ms"], "note": d["note"],
            "replay_of": d["replay_of"],
            # what happened after the 200: the worker's job for this event (state, attempts, last error)
            "processing": self.db.job(d["provider"], d["event_id"]) if d["kind"] == "webhook" else None,
        }

    async def list_recent_deliveries(self, endpoint: str, problems_only: bool = False, limit: int = 10) -> dict:
        limit = max(1, min(int(limit), 20))
        column = "path" if endpoint.startswith("/") else "provider"
        problem = (" AND (d.status_code >= 400 OR e.state = 'failed' OR d.note = 'duplicate')"
                   if problems_only else "")
        # `column` is one of two literals and `problem` is a literal; the values are bound (bandit B608: false positive)
        where = f"WHERE d.{column} = ?{problem} ORDER BY d.id DESC LIMIT ?"  # nosec B608
        rows = self.db.all(RECENT_DELIVERIES_SQL + where, (endpoint, limit))
        return {"endpoint": endpoint, "problems_only": bool(problems_only), "count": len(rows), "deliveries": rows}

    async def verify_signature(self, delivery_id: int) -> dict:
        d = self.db.get_delivery(int(delivery_id))
        if not d:
            return {"error": f"delivery {delivery_id} not found"}
        if d["provider"] not in REPLAY_TARGETS or d["kind"] != "webhook":
            return {"error": "not a signed webhook delivery", "provider": d["provider"], "kind": d["kind"]}
        headers = json.loads(d["headers_json"])
        body = bytes(d["body"])
        received = _epoch(d["received_at"])
        if d["provider"] == "stripe":
            header = headers.get("stripe-signature")
            result = verify_stripe(body, header, self.settings.stripe_secret, now=received)
            out = {"provider": "stripe", "header_present": bool(header), "result": result.reason}
            if header and header.startswith("t="):
                ts = header.split(",")[0][2:]
                if ts.isascii() and ts.isdigit():
                    out["signature_age_at_receipt_s"] = received - int(ts)
            out["v1_signatures_in_header"] = (header or "").count("v1=")
            return out
        header = headers.get("x-hub-signature-256")
        result = verify_github(body, header, self.settings.github_secret)
        return {"provider": "github", "header_present": bool(header), "result": result.reason}

    async def replay_delivery(self, delivery_id: int) -> dict:
        d = self.db.get_delivery(int(delivery_id))
        if not d:
            return {"error": f"delivery {delivery_id} not found"}
        target = REPLAY_TARGETS.get(d["provider"])
        if d["kind"] != "webhook" or target is None:
            return {"error": "replay_not_allowed", "reason": "only Stripe/GitHub webhooks can be replayed, and only "
                    "to this app's own receiver"}
        original = await self.verify_signature(d["id"])
        if original.get("result") != "ok":
            return {"error": "replay_not_allowed", "reason": "the original signature was not valid when it arrived "
                    f"({original.get('result')}); only genuinely signed deliveries are replayed"}
        key = (id(self.db), d["id"])
        # Count and reserve with no await in between, so concurrent replays cannot pass the limit together.
        done = self.db.one("SELECT COUNT(*) AS n FROM deliveries WHERE replay_of = ?", (d["id"],))["n"]
        if done + _REPLAYS_IN_FLIGHT.get(key, 0) >= MAX_REPLAYS_PER_DELIVERY:
            return {"error": "replay_limit_reached", "replays": done}
        _REPLAYS_IN_FLIGHT[key] = _REPLAYS_IN_FLIGHT.get(key, 0) + 1
        try:
            return await self._send_replay(d, target)
        finally:
            _REPLAYS_IN_FLIGHT[key] -= 1
            if not _REPLAYS_IN_FLIGHT[key]:
                del _REPLAYS_IN_FLIGHT[key]

    async def _send_replay(self, d: dict, target: str) -> dict:
        body = bytes(d["body"])
        stored = json.loads(d["headers_json"])
        headers = {k: v for k, v in stored.items() if k in FORWARD_HEADERS}
        if d["provider"] == "stripe":
            headers["stripe-signature"] = sign_stripe(body, self.settings.stripe_secret, int(time.time()))
        else:
            headers["x-hub-signature-256"] = sign_github(body, self.settings.github_secret)
        transport = httpx.ASGITransport(app=self.app)  # in-process: can never reach another host
        async with httpx.AsyncClient(transport=transport, base_url="http://desk.internal", timeout=30) as client:
            response = await client.post(target, content=body, headers=headers)
        new_id = int(response.headers["X-Desk-Delivery-Id"])
        self.db.execute("UPDATE deliveries SET replay_of = ?, note = 'resigned_replay' WHERE id = ?",
                        (d["id"], new_id))
        return {"replayed_delivery_id": d["id"], "new_delivery_id": new_id, "sent_to": target,
                "original_path": d["path"], "status_code": response.status_code, "response": response.json(),
                "processing": self.db.job(d["provider"], d["event_id"]),
                "note": "re-signed with the current secret and a fresh timestamp; processing is the job after it"}

    async def get_provider_error_doc(self, provider: str, code: str) -> dict:
        provider = provider.strip().lower()
        path = DOCS_DIR / f"{provider}.md"
        if provider not in {"stripe", "github", "demo_api", "desk"} or not path.exists():
            return {"error": f"no local docs for provider {provider!r}", "available": ["stripe", "github",
                                                                                      "demo_api", "desk"]}
        text = path.read_text(encoding="utf-8")
        source = text.splitlines()[0]
        sections = {}
        for chunk in text.split("\n## ")[1:]:
            title, _, content = chunk.partition("\n")
            sections[title.strip()] = content.strip()
        code = str(code).strip().lower()
        for title, content in sections.items():
            if code == title.lower() or code in [t.strip() for t in title.lower().split("/")]:
                return {"provider": provider, "topic": title, "text": content, "source": source}
        if code[:1] in "45" and len(code) == 3 and f"{code[0]}xx/5xx" in sections:
            return {"provider": provider, "topic": "4xx/5xx", "text": sections["4xx/5xx"], "source": source}
        return {"error": f"no section {code!r}", "available_topics": list(sections)}

    async def compare_payload_schema(self, delivery_id: int) -> dict:
        d = self.db.get_delivery(int(delivery_id))
        if not d:
            return {"error": f"delivery {delivery_id} not found"}
        if d["kind"] != "webhook":
            return {"error": "not a webhook delivery"}
        try:
            payload = json.loads(bytes(d["body"]).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {"error": "body is not valid JSON"}
        event_type = d["event_type"] or (payload.get("type") if isinstance(payload, dict) else None)
        missing = missing_fields(d["provider"], event_type, payload)
        return {"event_type": event_type, "required": required_fields(d["provider"], event_type),
                "missing": missing, "unexpected": unexpected_top_fields(d["provider"], event_type, payload),
                "matches_contract": not missing}
