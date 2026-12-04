# Integration incident desk – Implementation Plan

> Execution: native (Claude implements each task in this session, test first), then the `reviewer` and `tester`
> agents, `/code-review` and `/security-review` over the whole tree. Tick tasks as they finish.

**Goal:** a small FastAPI desk that receives Stripe/GitHub webhooks, lets you break them, and diagnoses failures
with a bounded tool loop and a human-approved reply.

**Architecture:** one Python package `desk/` (flat layout): `signatures` → `receiver` (stores deliveries in SQLite
via `db`) → `tools` (6 read/replay tools over the DB) → three engines in `diagnose/` (baseline, offline agent,
Claude loop) → `web` (Jinja2 UI). `mcp_server` exposes `tools`. `evals/run.py` drives the engines over fixtures.

**Tech stack:** Python ≥ 3.11, FastAPI, uvicorn, Jinja2, python-multipart, itsdangerous, httpx, anthropic, mcp;
dev: pytest, stripe (oracle only), playwright (demo recording only).

**Spec:** `SPEC.md`. Decisions: `DECISIONS.md`.

## Global constraints
- Fixed root causes (DECISIONS #8); max 5 investigative tool calls per incident.
- Models from env: `DESK_TRIAGE_MODEL=claude-haiku-5-5`, `DESK_DIAGNOSE_MODEL=claude-sonnet-5-5`.
- Stripe tolerance 300 s; HMAC-SHA256; `hmac.compare_digest` everywhere.
- Replay only in-process to `/webhooks/stripe` and `/webhooks/github`.
- No personal data, Windows paths or secrets in tracked files. Prompts live in `prompts/`.

## Review focus (inputs no AC names, each pinned by a test in its task)
1. Non-UTF-8 / empty / huge (> 1 MB) webhook bodies → 400/413, stored, no crash (Task 2).
2. Malformed `Stripe-Signature` header (`t=abc`, missing `v1`, several `v1`) → reject cleanly, accept if any `v1` matches (Task 1).
3. Diagnosing a delivery id that does not exist → "needs a human", not a 500 (Task 4/5).
4. Claude returns an invalid cause / no `submit_diagnosis` / API down → "needs a human" with the error (Task 6).
5. Double-click on Approve → one `sent` record, one audit row (Task 8).

---

### Task 1: Signature verification (AC A) – marker `handwritten`
**Files:** `desk/signatures.py`, `tests/test_signatures.py`
**Produces:** `verify_github(body: bytes, header: str|None, secret: str) -> SigResult`;
`verify_stripe(body: bytes, header: str|None, secret: str, now: int|None=None, tolerance=300) -> SigResult`;
`sign_github(body, secret) -> str`; `sign_stripe(body, secret, ts) -> str`. `SigResult(ok: bool, reason: str)` with
reasons `ok|missing_header|malformed_header|mismatch|timestamp_too_old`.
- [x] Tests: GitHub documented vector passes; Stripe header from `stripe.WebhookSignature` oracle round-trips both ways; tampered body, wrong secret, missing/malformed header, ts 301 s old → rejected with the right reason; any matching `v1` accepted; source uses `compare_digest`.
- [x] Implement, run `pytest tests/test_signatures.py`.

### Task 2: DB, receiver, demo API (AC A, C, D, review focus 1)
**Files:** `desk/config.py`, `desk/db.py`, `desk/masking.py`, `desk/receiver.py`, `desk/demo_api.py`, `desk/app.py`,
`desk/schemas/*.json`, `tests/test_receiver.py`, `tests/test_demo_api.py`, `tests/test_masking.py`
**Produces:** `db.connect(path) -> sqlite3.Connection`, tables `deliveries`, `processed_events`, `incidents`,
`audit`; `db.audit(conn, actor, action, input_id, detail, result)`; `create_app(settings) -> FastAPI`;
`masking.mask(text) -> str`.
- [x] Tests: valid signed delivery → 200 stored with sig result + latency; wrong secret → 401 stored; duplicate event id → 200 `duplicate` and processed once; demo faults slow → 504, crash → 500, changed field → 422; unknown path → 404 stored; demo API missing/expired token 401, missing scope 403, rate limit 429; masking hides `sk_test_…`, `whsec_…`, `ghp_…`, `Bearer …`, emails, card numbers.
- [x] Implement and pass.

### Task 3: Break-it faults (AC E)
**Files:** `desk/faults.py`, `tests/test_faults.py`
**Produces:** `FAULTS: dict[str, str]` (9 faults) and `async inject(app, fault: str) -> int` (delivery id), sent
in-process through the real receiver.
- [x] Test: each fault produces a delivery with the expected status code.

### Task 4: Tools + replay (AC C, D)
**Files:** `desk/tools.py`, `desk/provider_docs/*.md`, `tests/test_tools.py`
**Produces:** `Toolbox(conn, app)` with `get_delivery(id)`, `list_recent_deliveries(endpoint, limit=10)`,
`verify_signature(id)`, `replay_delivery(id)`, `get_provider_error_doc(provider, code)`,
`compare_payload_schema(id)`; `TOOL_SPECS` (JSON schemas); `run_tool(name, args) -> dict` (audited, masked).
- [x] Tests: replay allow-list rejects any other path; replay of a processed event is idempotent; every tool call writes an audit row; unknown id → `{"error": ...}`.

### Task 5: Engines – baseline + offline agent (AC B)
**Files:** `desk/diagnose/models.py`, `desk/diagnose/baseline.py`, `desk/diagnose/offline.py`, `tests/test_engines.py`
**Produces:** `Diagnosis` dataclass (root_cause, evidence[list], confidence, customer_reply, escalation_note,
missing_info, tool_calls, usage, latency_ms, engine); `diagnose(incident, toolbox) -> Diagnosis` per engine.
- [x] Tests: offline agent ≤ 5 tool calls, cites tool results as evidence, needs_human when no delivery.

### Task 6: Claude tool loop + recordings (AC B, D, error + safety ACs)
**Files:** `desk/diagnose/claude_loop.py`, `desk/llm.py`, `prompts/diagnose_system.md`, `prompts/triage_system.md`,
`tests/test_claude_loop.py`
**Produces:** `ClaudeEngine(client, settings, cassette=None)`; cassette record/replay JSON.
- [x] Tests (fake client): loop stops at 5 tool calls then forces `submit_diagnosis`; invalid cause / API error → needs_human; masked text only reaches the client; every model call audited with tokens.

### Task 7: MCP server (spec item 3)
**Files:** `desk/mcp_server.py`, `tests/test_mcp_server.py`
- [x] Test: server lists exactly the 6 tools and a call returns JSON.

### Task 8: Web UI + login + read-only demo + rate limit (AC D, E, G, safety)
**Files:** `desk/web.py`, `desk/templates/*.html`, `desk/static/style.css`, `tests/test_web.py`
- [x] Tests: pages render; approve needs login; double approve → one sent; read-only mode blocks POST (403) and rate-limits (429).

### Task 9: Evals (AC B)
**Files:** `evals/cases.jsonl` (≥ 43), `evals/split.json`, `evals/run.py`, `evals/results/*.json`, `tests/test_evals.py`
- [x] Tests: case counts per category, split recorded, run.py exits 0 and writes metrics.

### Task 10: Run anywhere (AC F, G, J)
**Files:** `start.py`, `requirements*.txt`, `pyproject.toml`, `Dockerfile`, `compose.yaml`, `fly.toml`,
`scripts/check_install.py`, `.github/workflows/ci.yml`, `.env.example`
- [x] `python scripts/check_install.py` passes from a clean clone.

### Task 11: Docs + demo media (AC H, I)
**Files:** `README.md`, `docs/EXPLAIN.md`, `docs/LEARN-BY-BUILDING.md`, `docs/DEPLOY.md`, `docs/DEMO_SCRIPT.md`,
`scripts/record_demo.py`, `docs/media/demo.mp4`, `docs/media/demo.gif`
- [x] Video 60–90 s, GIF < 8 MB, README claims match code.

### Task 12: Verification and ship
- [x] local checks green, tester READY, reviewer APPROVED, /code-review + /security-review clean.
- [ ] git init → commit → public repo → PR → CI green → merge → report.

## Upgrade round 2 (2026-12-03), one PR each (SPEC §10)
- [x] **R2-1 Leak removal + lookup baseline (AC K, L).** Fault registry by event id, header not stored, neutral
  tokens with fingerprints, realistic crash, `desk/diagnose/lookup.py`, `tests/test_no_leaks.py`, old run archived.
- [x] **R2-2 Reliability (AC P, Q, R, S).** Ack-then-queue worker with leases, crash/restart and burst tests,
  background diagnosis jobs, allowlist redaction, `DEMO_FAULTS` off by default, CI green.
- [x] **R2-3 Harder benchmark + 3 live runs (AC M, N, O).** New generator and cases, scenario split committed
  before the first live call, run index in the cassette key, spend stop, Claude gate in CI, README numbers, demo re-record.
- [ ] **R2-4 Real network faults (AC T).** Outbound sender, failing local endpoints, auto-disable, `probe_endpoint`, curl repro.
- [ ] **R2-5 Broken-receiver lab (AC U).** Express, Next.js and PHP receivers with one bug each, fixes, client report.
- [ ] **R2-6 Alerts (AC V).** Failure-spike and silence alerts to a mock Slack.
- [x] **R2-8 Static Pages demo (AC W2).** `site/`, `scripts/build_site.py`, Pyodide parity test, `pages.yml`.
- [x] **R2-7 Public try-it demo (AC W).** `/try` page, showcase built from recorded run 1, live mode off with a
  daily cap, Hugging Face Space config in `deploy/huggingface/`, DEPLOY steps for John.
