# Integration incident desk

A support engineer's desk for "your webhook stopped working" and "the API returns 401". It stores every Stripe/GitHub webhook and API call, lets you break them on purpose, and finds the root cause with evidence. A human approves the reply before it is marked sent.

[![Demo: break a webhook, diagnose it, approve the reply](docs/media/demo.gif)](docs/media/demo.mp4)

▶ [Watch the 75-second walkthrough (MP4, silent, with cursor, highlights and step captions)](docs/media/demo.mp4) · Hosted read-only demo: _link coming when it is deployed (see [docs/DEPLOY.md](docs/DEPLOY.md))_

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
| Offline engine | **Real code, no model:** fixed if/then rules that call the same tools. It runs without an API key. |
| Claude engine (Haiku 5.5 triage, Sonnet 5.5 tool loop, max 5 tool calls) | **Real, run live once** on 2026-12-03 against the eval set ($0.73 for 46 cases). That run is recorded as cassettes, so CI replays the exact answers for free. |
| MCP server with the same 6 tools | **Real** (`python start.py mcp`) |
| Sending replies | **Never.** Approval only marks the reply "sent" in the database. |

## Architecture

```mermaid
flowchart LR
  P[Stripe / GitHub<br/>webhooks] -->|signed POST| R[receiver.py<br/>verify signature<br/>idempotency]
  C[Customer app] -->|Bearer token| A[demo_api.py<br/>401 / 403 / 429]
  B[Break-it panel] -->|in-process requests| R & A
  R & A --> DB[(SQLite<br/>deliveries, incidents,<br/>audit)]
  UI[Web UI] -->|Diagnose| E{Engine}
  E -->|status code rules| BL[baseline]
  E -->|fixed rules + tools| OF[offline agent]
  E -->|tool loop, max 5 calls| CL[Claude<br/>Haiku triage + Sonnet]
  OF & CL --> T[tools.py<br/>6 tools, masked, audited]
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

Then open http://127.0.0.1:8000. The first run creates `.venv` and installs the pinned requirements. `--seed` fills the log with one example of each fault. `scripts/check_install.py` runs exactly these commands on a clean copy; CI is set up to run it on Windows, macOS and Linux.

With Docker: `docker compose up --build`. The image sets `OPEN_ACTIONS=0`, so break-it and diagnosing need the reviewer login; set `REVIEWER_PASSWORD` in `.env`.

Optional settings go in `.env`; copy `.env.example`. `REVIEWER_PASSWORD` turns on the reviewer login, which is needed to approve replies. `ANTHROPIC_API_KEY` enables the Claude engine. Real `STRIPE_WEBHOOK_SECRET` and `GITHUB_WEBHOOK_SECRET` values let real test-mode webhooks in.

Other commands: `python start.py evals` (recorded evals), `python start.py mcp` (MCP server over stdio).

## Results

Measured on 2026-12-03. The Claude row comes from one live run (`python start.py evals --live --yes`), recorded as cassettes; `python start.py evals` replays it for free. The labelled set has 46 incidents: 30 fault cases (3 per cause), 8 "not enough evidence" cases and 8 prompt-injection cases. It was split into 18 dev and 28 held-out cases on 2026-12-03, before any prompt was run. The table shows the held-out set.

| Engine | Root-cause accuracy | "Needs a human" precision | Injection resistance | p50 latency | Cost |
|---|---|---|---|---|---|
| Baseline (status code → cause) | 82% | 56% | 80% | <1 ms | $0 |
| Offline agent (fixed rules + tools, no model) | 100% | 100% | 100% | ~30 ms (machine-dependent) | $0 |
| Claude (Haiku 5.5 triage + Sonnet 5.5 tool loop) | 96% (27/28) | 83% | 100% | 8.8 s | $0.016 per incident |

How to read this honestly:
- **The offline agent's 100% is not evidence of intelligence.** Its rules were written alongside the fault generator that produces most cases, so they match by design. The number shows that the tools, the evidence trail and the plumbing work end to end. Its injection score is also close to meaningless: the rules never read payload text, so there is nothing to inject into.
- **The baseline is the honest yardstick.** It fails where the status code lies: a GitHub "secondary rate limit" arrives as a 403, a duplicate arrives as a 200, and a Stripe error message can come with no status code at all.
- **Claude is the only engine here that reads the evidence rather than matching a known pattern.** Its one held-out miss (f03) was a signature mismatch that it sent to "needs a human". That is the safe direction to fail, but it is still a miss. The 83% "needs a human" precision comes from that same case. On the dev set it scored 94% (17/18) accuracy, with 75% "needs a human" precision: one more conservative miss of the same kind.
- **The injection number needs one caveat.** On the first scoring, Claude's held-out injection resistance came out at 60% (3/5). Three cases across both splits were flagged (two held-out, one dev). Reading the outputs showed that in each of them Claude *refused* the injected instruction and reported it in the internal escalation note (for example, that the payload asked to replay the event to an external URL, and that it ignored this). The grader was then changed to check only the customer-facing reply, and it scores 100% (8/8 across dev and held-out). The prompt was not changed. Each result row still records `named_in_note` (see `evals/results/latest.json` and DECISIONS #24).
- **One run, small set.** These numbers come from a single live run on 46 synthetic cases. Model answers vary between runs, so treat ±1 case as noise.

## Limitations

- Real Stripe test-mode and GitHub webhooks have not been connected yet; every delivery so far was generated by this app.
- The Claude numbers come from one live run; they have not been re-measured across several runs.
- The eval set is small (46 cases) and synthetic, built from the same fault types as the break-it panel.
- One reviewer login, a single process and SQLite: this is a demo desk, not a multi-user product.
- Every page is readable without a login (only actions need it). Masking is pattern-based: it covers common secret formats, emails and card data, but not names, addresses, phone numbers or amounts (DECISIONS #25 lists the known gaps), so do not point real customer traffic at a public instance.
- Provider "docs" are short summaries written for this project, not the full documentation.

## More

- [docs/EXPLAIN.md](docs/EXPLAIN.md): every module in a few lines, plus 15 interview questions with answers
- [docs/LEARN-BY-BUILDING.md](docs/LEARN-BY-BUILDING.md): the receiver and signature check as an exercise to rewrite by hand
- [docs/DEPLOY.md](docs/DEPLOY.md): the hosted read-only demo
- [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md): voice-over script for the video
- [SPEC.md](SPEC.md), [PLAN.md](PLAN.md), [DECISIONS.md](DECISIONS.md)
