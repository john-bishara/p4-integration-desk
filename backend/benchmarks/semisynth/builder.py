"""Build one semi-synthetic case in a throwaway v1 app (benchmark-side only; no v1 file is changed).

A case's `setup` is a list of steps. Each step sends real requests into the same throwaway v1 app that v1's own
builder (`evals.run.build`) uses, and the v1 worker drains after every step, exactly as there:

- `{"gh_hook": {...}}`: a GitHub webhook with a real octokit example payload (`payload_ref`), optional field
  `patch`, signed with the app's secret (`secret`: "ok"), another secret ("wrong") or no signature header ("none").
  `reserialize: true` signs the compact JSON but sends it pretty-printed (body changed after signing). `path`,
  `delivery` (X-GitHub-Delivery), `fault` ("slow" / "crash", v1's demo fault header) and `repeat` are optional.
- `{"stripe_hook": {...}}`: a Stripe event wrapping a real Stripe fixture object (`payload_ref`) with a real event
  `type`; `secret` "ok" / "wrong", `ts_offset` (seconds added to the signing time), `path`, `fault`, `patch`,
  `repeat` as above.
- `{"gh_api": {...}}`: one call to a benchmark-side stub of a GitHub REST operation, mounted on the throwaway app
  for this case only. It answers `ok_before` times with 200 and then with the case's `status`, `body` and
  `headers`, and records each call as a delivery of kind `api_call` the way desk/demo_api.py records its calls.
- `{"api": {...}}` and `{"healthy": N}`: v1's own steps, run by `evals.run.build`.

Unknown step kinds raise (v1's builder silently skips them). Returns the id of the step marked `"target": true`,
else of the last step.
"""

from __future__ import annotations

import contextvars
import copy
import functools
import hashlib
import json
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.requests import Request  # module level: FastAPI resolves the stub's annotation here

from benchmarks.v1_adapter import close_case  # first: puts the repo root on sys.path for v1's packages

# isort: split
from desk.app import create_app
from desk.config import load_settings
from desk.diagnose.models import Incident
from desk.faults import ROTATED_OLD_SECRET
from desk.receiver import headers_for_storage
from desk.signatures import sign_github, sign_stripe
from desk.worker import drain
from evals.run import build as v1_build
from evals.run import eval_settings

FROZEN = Path(__file__).resolve().parent / "frozen"
CASES_FILE = FROZEN / "cases.jsonl"
PAYLOADS_FILE = FROZEN / "payloads.json"
FROZEN_V2 = Path(__file__).resolve().parent / "frozen_v2"
CASES_V2_FILE = FROZEN_V2 / "cases.jsonl"
PAYLOADS_V2_FILE = FROZEN_V2 / "payloads.json"
PAYLOAD_FILES = {"p4-semisynth-v1": PAYLOADS_FILE, "p4-semisynth-v2": PAYLOADS_V2_FILE}  # by a case's "dataset"
_ACTIVE_PAYLOADS: contextvars.ContextVar[Path] = contextvars.ContextVar("semisynth_payloads", default=PAYLOADS_FILE)
WRONG_GITHUB_SECRET = "gh-hook-secret-before-rotation"  # fake; only ever used to sign with the wrong key
STEP_KINDS = ("gh_hook", "stripe_hook", "gh_api", "api", "healthy")
GH_UA = "GitHub-Hookshot/7c1a2e9"
STRIPE_UA = "Stripe/1.0 (+https://stripe.com/docs/webhooks)"


def text_sha256(path: Path) -> str:
    """sha256 of a file's text (UTF-8, universal newlines), so a CRLF checkout hashes the same."""
    return hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()


def load_cases(path: Path = CASES_FILE) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@functools.cache
def payloads(path: Path = PAYLOADS_FILE) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _payload(ref: str) -> Any:
    return copy.deepcopy(payloads(_ACTIVE_PAYLOADS.get())[ref])


def apply_patch(doc: Any, patch: dict[str, Any] | None) -> Any:
    """`{"remove": ["a.b"], "rename": [["a.b", "c"]]}`: drop a dotted field, or move it to a new key name."""
    for dotted in (patch or {}).get("remove", []):
        *parents, leaf = dotted.split(".")
        node = doc
        for key in parents:
            node = node[key]
        del node[leaf]
    for dotted, new_name in (patch or {}).get("rename", []):
        *parents, leaf = dotted.split(".")
        node = doc
        for key in parents:
            node = node[key]
        node[new_name] = node.pop(leaf)
    return doc


def stripe_event(opt: dict[str, Any]) -> dict[str, Any]:
    obj = apply_patch({"data": {"object": _payload(opt["payload_ref"])}}, opt.get("patch"))["data"]["object"]
    return {
        "id": opt["event_id"], "object": "event", "api_version": opt.get("api_version"), "created": opt["created"],
        "data": {"object": obj}, "livemode": False, "pending_webhooks": 1,
        "request": {"id": None, "idempotency_key": None}, "type": opt["type"],
    }  # fmt: skip


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://desk.internal", timeout=30)


def _delivery_id(r: httpx.Response) -> int:
    return int(r.headers["X-Desk-Delivery-Id"])


async def _gh_hook(app: Any, c: httpx.AsyncClient, opt: dict[str, Any]) -> int:
    payload = apply_patch(_payload(opt["payload_ref"]), opt.get("patch"))
    signed = json.dumps(payload).encode()
    body = json.dumps(payload, indent=2).encode() if opt.get("reserialize") else signed
    secret = {"ok": app.state.settings.github_secret, "wrong": WRONG_GITHUB_SECRET, "none": None}[opt["secret"]]
    headers = {"Content-Type": "application/json", "User-Agent": GH_UA, "X-GitHub-Event": opt["event"],
               "X-GitHub-Delivery": opt["delivery"], "X-GitHub-Hook-ID": str(opt.get("hook_id", 4211987))}  # fmt: skip
    if secret is not None:
        headers["X-Hub-Signature-256"] = sign_github(signed, secret)
    if opt.get("fault"):
        headers["X-Desk-Demo-Fault"] = opt["fault"]
    return _delivery_id(await c.post(opt.get("path", "/webhooks/github"), content=body, headers=headers))


async def _stripe_hook(app: Any, c: httpx.AsyncClient, opt: dict[str, Any]) -> int:
    body = json.dumps(stripe_event(opt)).encode()
    secret = {"ok": app.state.settings.stripe_secret, "wrong": ROTATED_OLD_SECRET}[opt["secret"]]
    headers = {
        "Content-Type": "application/json",
        "User-Agent": STRIPE_UA,
        "Stripe-Signature": sign_stripe(body, secret, int(time.time()) + int(opt.get("ts_offset", 0))),
    }
    if opt.get("fault"):
        headers["X-Desk-Demo-Fault"] = opt["fault"]
    return _delivery_id(await c.post(opt.get("path", "/webhooks/stripe"), content=body, headers=headers))


def _mount_gh_api(app: Any, opt: dict[str, Any]) -> None:
    """Mount the stub for this one operation ahead of every other route (the app has a catch-all POST)."""
    calls = {"n": 0}

    async def stub(request: Request) -> JSONResponse:
        started = time.perf_counter()
        calls["n"] += 1
        if calls["n"] <= int(opt.get("ok_before", 0)):
            status, body = 200, opt.get("ok_body", [])
            headers = {k: str(v) for k, v in (opt.get("ok_headers") or [{}])[calls["n"] - 1].items()}
        else:
            status, body = int(opt["status"]), opt["body"]
            headers = {k: str(v) for k, v in (opt.get("headers") or {}).items()}
        stored = {**body, "_headers": headers} if isinstance(body, dict) else {"items": len(body), "_headers": headers}
        delivery_id = app.state.db.add_delivery(
            provider="github", kind="api_call", method=request.method, path=request.url.path,
            headers_json=json.dumps(headers_for_storage(request)), body=b"", status_code=status,
            response_body=json.dumps(stored), latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )  # fmt: skip
        return JSONResponse(body, status_code=status, headers={**headers, "X-Desk-Delivery-Id": str(delivery_id)})

    app.router.routes.insert(0, APIRoute(opt["path"], stub, methods=[opt["method"]]))


async def _gh_api(app: Any, c: httpx.AsyncClient, opt: dict[str, Any]) -> int:
    _mount_gh_api(app, opt)
    headers = {"Accept": "application/vnd.github+json", "User-Agent": opt.get("user_agent", "octokit-rest.js/21.0.2"),
               "X-GitHub-Api-Version": "2022-11-28"}  # fmt: skip
    if opt.get("auth", True):
        headers["Authorization"] = "Bearer " + opt.get("token_hint", "ghs_" + "0" * 36)
    last = 0
    for _ in range(int(opt.get("ok_before", 0)) + 1):
        last = _delivery_id(await c.request(opt["method"], opt["path"], headers=headers))
    return last


async def build(app: Any, setup: list[dict[str, Any]]) -> int | None:
    last: int | None = None
    marked: int | None = None
    async with _client(app) as c:
        for step in setup:
            kinds = [k for k in STEP_KINDS if k in step]
            if len(kinds) != 1:
                raise ValueError(f"semisynth step needs exactly one of {STEP_KINDS}: {sorted(step)}")
            kind = kinds[0]
            if kind in ("api", "healthy"):
                last = await v1_build(app, [step])
            else:
                opt = step[kind]
                for _ in range(max(1, int(opt.get("repeat", 1)))):
                    if kind == "gh_hook":
                        last = await _gh_hook(app, c, opt)
                    elif kind == "stripe_hook":
                        last = await _stripe_hook(app, c, opt)
                    else:
                        last = await _gh_api(app, c, opt)
                    await drain(app)
            await drain(app)
            if step.get("target"):
                marked = last
    return marked if marked is not None else last


async def build_case(case: dict[str, Any]) -> tuple[Any, Incident, str]:
    """Same contract as `v1_adapter.build_case`: (app, incident, case_text). Call `close_case(app)` after.

    case_text carries only the incident (v1's free engines ignore it; it is never shown to claude_v2)."""
    tmp = tempfile.TemporaryDirectory()
    base = load_settings(env_file=None)  # never read the repo .env
    settings = eval_settings(base, str(Path(tmp.name) / "eval.db"), "replay")
    # The frozen sets reuse a small corpus of GitHub example bodies under fresh delivery ids (noise plus target).
    # v1's later body-hash dedupe (security fix L-2) would turn such a target into a duplicate with no job, so the
    # builder keeps the store exactly as the frozen labels and the recorded results describe it.
    settings.github_body_dedupe = False
    app = create_app(settings)
    app.state.bench_tmp = tmp
    token = _ACTIVE_PAYLOADS.set(PAYLOAD_FILES[case.get("dataset", "p4-semisynth-v1")])
    try:
        target = await build(app, case["setup"])
    except BaseException:
        close_case(app)
        raise
    finally:
        _ACTIVE_PAYLOADS.reset(token)
    inc = case["incident"]
    delivery = target if inc.get("delivery") == "target" else inc.get("delivery")
    incident = Incident(
        id=1, delivery_id=delivery, pasted_text=inc.get("pasted_text"), customer_message=inc.get("customer_message")
    )
    return app, incident, json.dumps(inc, sort_keys=True)


def store_facts(app: Any, delivery_id: int | None) -> dict[str, Any]:
    """What the throwaway store recorded for the target delivery (used to check each recipe produced its fault)."""
    if delivery_id is None:
        return {}
    db = app.state.db
    d = db.get_delivery(delivery_id)
    job = db.job(d["provider"], d["event_id"]) if d["kind"] == "webhook" and d["event_id"] else None
    return {
        "status": d["status_code"],
        "sig_reason": d["sig_reason"],
        "kind": d["kind"],
        "note": d["note"],
        "job_state": job["state"] if job else None,
        "job_error": (job["last_error"] or "")[:40] if job else None,
    }
