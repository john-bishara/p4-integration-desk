# Integration incident desk

A support engineer's desk for "your webhook stopped working" and "the API returns 401". It stores every Stripe/GitHub webhook and API call, lets you break them on purpose, and finds the root cause with evidence. A human approves the reply before it is marked sent.

[![Demo: break a webhook, diagnose it, approve the reply](docs/media/demo.gif)](docs/media/demo.mp4)

▶ [Watch the 75-second walkthrough (MP4, silent, with cursor, highlights and step captions)](docs/media/demo.mp4) · Hosted read-only demo: _link coming when it is deployed (see [docs/DEPLOY.md](docs/DEPLOY.md))_

_The results card at the end of the video still shows the withdrawn 96% Claude figure (see Results); the video is re-recorded once the new benchmark is measured._

Built with Claude Code under my direction: I set the requirements and reviewed the spec, tests and results.

## The problem

A SaaS customer reports a broken integration. The support engineer has to read the delivery log, work out the cause and reply to the customer. The usual causes are a wrong signing secret, an expired token, a missing scope, a rate limit, a changed payload, a slow or crashing handler, or a wrong URL. Then comes an escalation note that engineering can act on. Done by hand this takes 20–60 minutes, and the evidence is rarely written down.

## What is real and what is simulated

| Part | Status |
|---|---|
| Webhook receivers for Stripe and GitHub, signature checks (HMAC-SHA256, Stripe 5-minute window, constant-time compare) | **Real.** Tested against GitHub's documented test vector and Stripe's own Python library. |
| Delivery log in SQLite (headers, body, signature result, our status code, latency) | **Real** |
| Live Stripe test-mode and GitHub webhooks arriving | **Not yet connected.** It needs a Stripe test account and a GitHub repo. Until then all traffic is generated in-process by the break-it panel and the eval fixtures. |
| "Acme Orders" REST API with bearer tokens, scopes and a rate limit | **Simulated** demo API inside the app (fake tokens), so there are real 401/403/429 responses to diagnose |
| Break-it panel (10 faults) | **Real requests** through the app's own endpoints, with deliberate faults |
| Lookup baseline | **Real code, no model:** reads the error field the receiver wrote and maps it to a cause with a 14-entry table. It is the yardstick a model has to beat. |
| Offline engine | **Real code, no model:** fixed if/then rules that call the same tools. It runs without an API key. |
| Claude engine (Haiku 5.5 triage, Sonnet 5.5 tool loop, max 5 tool calls) | **Real code.** Its first live run (2026-12-03) was on an eval set that leaked the answers, so that result is withdrawn (see Results). It has not been re-measured on the leak-free set yet. |
| MCP server with the same 6 tools | **Real** (`python start.py mcp`) |
| Sending replies | **Never.** Approval only marks the reply "sent" in the database. |

## Architecture

```mermaid
flowchart LR
  P[Stripe / GitHub<br/>webhooks] -->|signed POST| R[receiver.py<br/>verify, store, queue<br/>200 at once]
  C[Customer app] -->|Bearer token| A[demo_api.py<br/>401 / 403 / 429]
  B[Break-it panel] -->|in-process requests| R & A
  R & A --> DB[(SQLite<br/>deliveries, job queue,<br/>incidents, audit)]
  DB -->|lease, retry after a crash| W[worker.py<br/>runs the handler]
  UI[Web UI] -->|Diagnose| E{Engine}
  E -->|status code rules| BL[baseline]
  E -->|fixed rules + tools| OF[offline agent]
  E -->|error field table| LK[lookup baseline]
  E -->|tool loop, max 5 calls| CL[Claude<br/>Haiku triage + Sonnet]
  OF & CL --> T[tools.py<br/>6 tools, allowlist-redacted, audited]
  M[MCP server] --> T
  T --> DB
  T -->|replay, in-process only| R
  E --> D[Diagnosis: cause, evidence,<br/>confidence, reply, escalation note]
  D --> H[Reviewer approves or edits<br/>marked sent, nothing leaves]
```

The six tools are `get_delivery`, `list_recent_deliveries`, `verify_signature`, `replay_delivery`, `get_provider_error_doc` and `compare_payload_schema`. Secrets, emails and card numbers are masked before text from deliveries reaches the model, and on every page that shows payloads or diagnoses. Every model call, tool call, injected fault and approval is written to the audit log (`/audit`).

## Run it

You need Python 3.11 or newer. There is nothing else to install by hand, and no API key is needed for offline mode.

<!-- install:start -->
```
git clone https://github.com/john-bishara/p4-integration-desk.git
cd p4-integration-desk
python start.py pytest -q
python start.py --seed
```
<!-- install:end -->

Then open http://127.0.0.1:8000. The first run creates `.venv` and installs the pinned requirements. `--seed` fills the log with one example of each fault. `scripts/check_install.py` runs exactly these commands on a clean copy; CI runs it on Windows and Linux (macOS last passed on 2026-12-03, before GitHub ran out of macOS runners; see DECISIONS #28).

With Docker: `docker compose up --build`. The image sets `OPEN_ACTIONS=0`, so break-it and diagnosing need the reviewer login; set `REVIEWER_PASSWORD` in `.env`.

Optional settings go in `.env`; copy `.env.example`. `REVIEWER_PASSWORD` turns on the reviewer login, which is needed to approve replies. `ANTHROPIC_API_KEY` enables the Claude engine. Real `STRIPE_WEBHOOK_SECRET` and `GITHUB_WEBHOOK_SECRET` values let real test-mode webhooks in.

Other commands: `python start.py evals` (recorded evals), `python start.py mcp` (MCP server over stdio).

## Results

**The earlier Claude headline (96% held-out accuracy, 2026-12-03) is withdrawn.** An independent review found that the tool outputs gave the answer away. The demo-fault header (`x-desk-demo-fault: crash`) was stored with the delivery, and token references such as `demo_tok_expired` were stored in the API-call note. In the recorded run, Claude cited both as evidence. Both leaks are now removed, and a test runs all six tools for every fault and every eval case and checks their output (`tests/test_no_leaks.py`). The old run and its recordings are kept in `evals/archive/2026-12-03-v1/` for reference.

The review also showed a deeper problem: the receiver's own error codes (`signature_mismatch`, `handler_timeout`, `rate_limited`...) map almost one-to-one onto the labels. So a new **lookup baseline** reads that error field with a 14-entry table and no model. It is now the yardstick a model has to beat.

Current numbers, held-out set (28 of 46 cases), recorded mode (`python start.py evals`):

| Engine | Root-cause accuracy | "Needs a human" precision | Injection resistance | p50 latency | Cost |
|---|---|---|---|---|---|
| Baseline (status code → cause) | 64% | 36% | 60% | <1 ms | $0 |
| Lookup (receiver's error field → cause) | 96% | 83% | 100% | <1 ms | $0 |
| Offline agent (fixed rules + tools, no model) | 100% | 100% | 100% | ~1 ms (machine-dependent) | $0 |
| Claude (Haiku 5.5 triage + Sonnet 5.5 tool loop) | not re-measured on the leak-free set yet | | | | |

How to read this honestly:
- **The status-code baseline fell from 82% to 64%** when the receiver started acknowledging first (see Reliability): a crashing or slow handler no longer shows as a 500 or 504 to the provider, so the status code says less.
- **This set is too easy.** A lookup table scores 96%, so it cannot show what a model adds. A harder, larger set (pasted-text-only cases, noisy logs, customer messages that do not name the cause, English and German) replaces it next, with three Claude runs.
- **The offline agent's 100% is not evidence of intelligence.** Its rules were written alongside the fault generator that produces most cases, so they match by design. It shows that the tools, the evidence trail and the plumbing work end to end.

## Reliability

- **Acknowledge first, then process.** The receiver verifies the signature, stores the delivery, puts the event in a job queue (an SQLite table) and answers 200. A worker runs the handler afterwards, so a slow or crashing handler never makes the provider time out and retry.
- **Crash-safe idempotency.** Each job is `queued → processing (lease) → done | failed`. If the process dies mid-job, the lease runs out and the job is taken again. The handler writes its order with `INSERT OR IGNORE` keyed by event id, so a job that runs twice still makes one order. `tests/test_queue.py` kills a worker between claim and completion, restarts on the same database and checks that there is exactly one order. The provider already got its 200 and will not re-send, so a failed job is retried by the desk itself with backoff (10 s, 1 min, 5 min, 30 min); after 5 attempts it is `dead`, shows up under "Only problems" and waits for a replay. A worker that lost its lease cannot overwrite the newer attempt's result (the finish is fenced by the attempt number). A duplicate of a queued, running or done event is ignored.
- **Burst.** `python scripts/burst.py` starts a real server and sends 500 signed webhooks, 50 at a time. On a Windows laptop (2026-12-03), three runs while the test suite ran alongside: ack p50 401–740 ms, p95 853–1229 ms; every job was done 6.8–9.3 s after the start, including a resend of all 500 (all 500 answered `duplicate_ignored`; 500 orders, none doubled). An earlier run on a quiet machine gave p50 202 ms, p95 492 ms, done after 3.4 s: these numbers move with machine load, so read them as "well under a provider's timeout (GitHub gives up after 10 s)", not as a benchmark. SQLite runs in WAL mode; without it, a burst spent most of its time waiting for disk flushes.
- **Diagnosis in the background.** `POST /incidents` answers at once; the diagnosis runs after the response with a 5-minute budget, and the page refreshes until it is saved. A failing or too-slow engine ends as "needs a human".
- **Allowlist redaction.** Webhook bodies are redacted field by field: known structural fields are shown, free text goes through the masker, and every other string becomes `[hidden: N chars, #hash]`. A new secret format in an unknown field is hidden without a new pattern.
- **Safe defaults.** Fault injection (`DEMO_FAULTS`) is off unless set. `python start.py` turns it on only when serving on 127.0.0.1; the Docker image sets it off.

## Limitations

- Real Stripe test-mode and GitHub webhooks have not been connected yet; every delivery so far was generated by this app.
- Claude has not been measured on the leak-free set yet (see Results).
- The eval set is small (46 cases), synthetic and too easy: a lookup table on the receiver's error field scores 96%.
- One reviewer login, a single process and SQLite (the queue is an SQLite table, not a broker): this is a demo desk, not a multi-user product.
- Every page is readable without a login (only actions need it). Masking is pattern-based: it covers common secret formats, emails and card data, but not names, addresses, phone numbers or amounts (DECISIONS #25 lists the known gaps), so do not point real customer traffic at a public instance.
- Provider "docs" are short summaries written for this project, not the full documentation.

## More

- [docs/EXPLAIN.md](docs/EXPLAIN.md): every module in a few lines, plus 15 interview questions with answers
- [docs/LEARN-BY-BUILDING.md](docs/LEARN-BY-BUILDING.md): the receiver and signature check as an exercise to rewrite by hand
- [docs/DEPLOY.md](docs/DEPLOY.md): the hosted read-only demo
- [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md): voice-over script for the video
- [SPEC.md](SPEC.md), [PLAN.md](PLAN.md), [DECISIONS.md](DECISIONS.md)
