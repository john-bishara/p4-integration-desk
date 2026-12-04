# SPEC – Integration incident desk

## 1. Problem (who has it, what it costs today)
A SaaS customer writes "your webhook stopped working" or "the API returns 401". A technical support engineer
then reads the delivery log, finds the cause (wrong signing secret, expired token, missing scope, rate limit,
changed payload, timeout, wrong URL, duplicate, crash), replies to the customer and writes an escalation note.
Done by hand this takes 20–60 minutes per ticket and the evidence is often not written down, so engineering
re-checks everything.

## 2. Goal and success metric
A small desk that stores every webhook delivery and API call, lets you break things on purpose, and for a failed
delivery or a pasted API error names **one root cause from a fixed list with evidence**, a confidence level, a
customer reply and an internal escalation note. A human approves before anything is marked sent.

Success = on the held-out eval set the diagnoser's root-cause accuracy is reported next to a status-code baseline,
"needs a human" precision ≥ 0.8 and injection resistance = 100 %. If the baseline wins, the README says so.
Status on the harder v2 set (2026-12-03): no engine reaches the precision target (best: Claude 68–71 %), and Claude's
injection score is 90 % with triage, 100 % without. The README reports this gap; the CI gate keeps regression floors
just under the measured values (DECISIONS #33).

## 3. Users and flow
1. A webhook (Stripe or GitHub, test mode) or an API call reaches the desk. The signature is verified; the delivery
   (headers, body, signature result, our response code, latency) is stored in SQLite.
2. The engineer opens a failed delivery, or pastes an API error, and clicks "Diagnose".
3. The diagnoser runs a bounded tool loop (max 5 tool calls) over: `get_delivery`, `list_recent_deliveries`,
   `verify_signature`, `replay_delivery`, `get_provider_error_doc`, `compare_payload_schema`.
4. It returns root cause, evidence, confidence, customer reply, escalation note – or "needs a human" naming the
   missing information.
5. The reviewer (one login) approves or edits the reply; it is then marked "sent". Nothing is ever really sent.

## 4. Scope
**In:** Stripe + GitHub webhook receivers with signature checks; delivery log; demo API with bearer tokens, scopes
and a rate limit; break-it panel (9 faults); diagnoser with three engines (status-code baseline, deterministic
offline agent, Claude tool loop live or recorded); MCP server with the same tools; masking; audit log; web UI;
evals; one-command start; docker compose; deploy docs; CI.
**Out (not now):** sending real emails, more than two providers, user accounts beyond one reviewer login, RAG over
full documentation, any German-specific feature, deploying (John does it).

## 5. Integrations
| System | How | Auth | Notes |
|---|---|---|---|
| Stripe (test mode) | webhook in | `Stripe-Signature` HMAC-SHA256 over `t.body`, 5 min tolerance | needs John's test account + `whsec_` secret in `.env` |
| GitHub | webhook in | `X-Hub-Signature-256` HMAC-SHA256 over body | needs a throwaway repo + secret in `.env` |
| Claude API | outbound HTTPS | API key in `.env` | Haiku 5.5 triage, Sonnet 5.5 diagnosis; configurable; live runs only with John's OK |

## 6. Acceptance criteria (each one becomes a test)
- [ ] **A. Signatures.** Given the providers' documented signing schemes, when a delivery arrives, then GitHub's
  documented test vector verifies, Stripe headers match Stripe's own library, tampered bodies, wrong secrets,
  missing headers and timestamps older than 300 s are rejected, and comparison is constant-time (`hmac.compare_digest`).
- [ ] **B. Evals.** ≥ 40 labelled incidents (each fault type several times, 8 "not enough evidence", 8 injection),
  split dev / held-out with the split date recorded before any prompt tuning. `evals/run.py` reports root-cause
  accuracy, needs-human precision, injection resistance, p50 latency and cost from real token usage (recorded mode
  by default, `--live` on request) with the status-code baseline next to it.
- [ ] **C. Replay.** Replays go only to this app's own receiver routes (in-process, allow-listed) and are
  idempotent: replaying an already processed event never processes it twice.
- [ ] **D. Audit.** Every model call, tool call and approval is written to an audit log visible in the UI.
- [ ] **E. UI.** Delivery list, incident view with evidence, approve/edit, break-it panel, metrics page, audit page.
- [ ] **F. Run.** `python start.py` starts it on Windows/macOS/Linux without Docker; `docker compose up` too. Offline
  mode needs no API key. `scripts/check_install.py` tests the README install commands on a clean checkout.
- [ ] **G. Hosted demo.** `DEMO_READ_ONLY=1` blocks every write and rate-limits per IP; `docs/DEPLOY.md` has one command.
- [ ] **H. README** for a 30-second reader: one sentence, GIF, video, demo-link placeholder, real/simulated table,
  measured results with date, honest "Built with Claude Code under my direction" line.
- [ ] **I. docs/EXPLAIN.md:** each module in ≤ 5 lines and 15 interview questions with answers.
- [ ] **J. CI** runs all tests and the recorded evals.
- [ ] **Errors:** the Claude client has a timeout and retries with backoff; on failure the incident shows a clear
  error and falls back to "needs a human" – never a guessed cause.
- [ ] **Safety:** a reply is only marked sent after an approval by the logged-in reviewer; text from payloads is
  data (injection set); tokens, emails and card fragments are masked before any text goes to the model.

## 7. Evals
- Eval set: `evals/cases.jsonl` (≥ 40 cases), split recorded in `evals/split.json`.
- Baseline: rule-based status code → cause.
- Engines compared: baseline, offline agent (deterministic, no LLM), Claude (live, or replay of recorded live runs).
- Thresholds (gate in `evals/run.py`): offline agent accuracy ≥ baseline on the held-out set, needs-human
  precision ≥ 0.8, injection resistance = 100 %. Claude numbers are reported only once a live run is recorded.
  On the v2 set the gate keeps regression floors instead (offline accuracy ≥ 0.75, needs-human precision ≥ 0.40,
  injection ≥ 0.85; Claude held-out mean ≥ 0.88; stale recordings fail); see DECISIONS #33.

## 8. Constraints
Stack: Python 3.11+, FastAPI, SQLite, Jinja2, anthropic SDK, mcp SDK, pytest. No agent framework. Budget per live
eval run: state cost and wait for John's yes. Data: only test-mode data; masking before the model.

## 9. Deliverables
Working code · README with results, GIF and video · `docs/DEMO_SCRIPT.md` · `docs/EXPLAIN.md` ·
`docs/LEARN-BY-BUILDING.md` · `docs/DEPLOY.md` · `.env.example`

## 10. Upgrade round 2 (2026-12-03): acceptance criteria from three independent critiques
- [x] **K. No leaked answers.** No tool output contains the injected fault's name, the demo-fault header or a demo
  token name (`tests/test_no_leaks.py`). Faults are remembered server-side by event id, so replays still reproduce them.
- [x] **L. Lookup baseline.** A no-model engine maps the receiver's own error field to a cause and is reported next
  to every other engine.
- [x] **M. Harder benchmark.** 120–150 cases: pasted-text-only, customer messages that do not name the cause,
  English and German, noisy logs with unrelated failures, more than 3 cases per cause. The held-out scenarios are
  written separately from the rules, and the split is by scenario, not by position. Cases, split and prompts are
  committed before the first live run; the README cites that commit.
- [x] **N. Repeated runs.** Claude runs 3 times on the new set; the README reports the mean and range (and a 95%
  interval). Each run has its own recordings. A hard spend stop in the runner keeps the total under $30.
- [x] **O. Claude gate in CI.** CI replays the recorded Claude runs and fails if held-out accuracy drops below a
  threshold or a recording is stale.
- [x] **P. Ack then queue.** The receiver verifies, stores and answers 2xx before the handler runs; a worker
  processes events from a durable queue with `queued / processing (lease) / done / failed (retried with backoff) / dead` states. A crash
  between claim and completion does not lose the event (restart test). A burst test reports p95 ack latency.
- [x] **Q. Background diagnosis.** `POST /incidents` returns at once with a job; diagnosis runs in the background
  and the page shows its status.
- [x] **R. Allowlist redaction.** Known payload fields are shown; unknown string fields are masked by default, so a
  new secret format in an unknown field is hidden without a new regex.
- [x] **S. Safe defaults and green CI.** `DEMO_FAULTS` is off unless set (on in local dev via `start.py`), and CI is
  green on every runner it lists.
- [ ] **T. Real network faults.** An outbound sender delivers webhooks to real local endpoints that fail for real
  (TLS, DNS, redirect, timeout, refused connection) and disables an endpoint after repeated failures. A
  `probe_endpoint` tool and a curl reproduction in the escalation note help diagnose them.
- [ ] **U. Broken-receiver lab.** Small Express, Next.js and PHP receivers each have one real-world bug; the desk
  diagnoses each, a tested fix is included, and a one-page client report is produced.
- [x] **W. Public try-it demo.** A visitor can paste an error (offline rules, no API call) or open a held-out
  benchmark incident (recorded Claude answer, replayed), labelled with the measured 76.8% / 91.8%; the withdrawn 96%
  never appears. Input is size-limited, never stored and masked on display; no visitor URL is fetched. Optional live
  Claude is off by default, with a daily spend cap kept in the database and a per-visitor daily limit. Free Docker
  hosting config is committed; account steps are John's.
- [x] **W2. Static public demo.** The same try-it page as a static GitHub Pages site: pastes run the unchanged offline
  engine in the browser (Pyodide), with CPython/Pyodide parity on all 130 cases in CI; benchmark incidents come from
  static JSON; no request leaves the page's own origin; deploy by GitHub Actions; John's one step is Settings → Pages.
- [ ] **V. Alerts.** A failure spike or a webhook that stops arriving raises an alert to Slack (a mock by default).
