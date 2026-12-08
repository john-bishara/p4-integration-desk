# Integration incident desk

[![CI](https://github.com/john-bishara/p4-integration-desk/actions/workflows/ci.yml/badge.svg)](https://github.com/john-bishara/p4-integration-desk/actions/workflows/ci.yml)

A support engineer's desk for "your webhook stopped working" and "the API returns 401". It stores every Stripe/GitHub webhook and API call, lets you break them on purpose, and finds the root cause with evidence. A human approves the reply before it is marked sent.

[![Demo: break a webhook, diagnose it, approve the reply](docs/media/demo.gif)](docs/media/demo.mp4)

▶ [Watch the 82-second walkthrough (MP4, silent, with cursor, highlights and step captions)](docs/media/demo.mp4) · [Try it live in your browser](https://john-bishara.github.io/p4-integration-desk/) (GitHub Pages) · [55-second cut (MP4)](docs/demo/upwork-demo.mp4)

_The video was re-recorded after the leak-free benchmark; its results card shows the measured held-out numbers from Results._

Built with Claude Code under my direction: I set the requirements and reviewed the spec, tests and results.

## Try it live

**Hosted read-only demo:** [https://john-bishara.github.io/p4-integration-desk/](https://john-bishara.github.io/p4-integration-desk/) (live on GitHub Pages; how it is deployed: [docs/DEPLOY.md](docs/DEPLOY.md)). It is a static page that runs entirely in your browser: no server and no API key. You can also run the full desk locally: `python start.py`, then open http://127.0.0.1:8000/try.

| On the page | What runs | Live or replayed |
|---|---|---|
| Paste an error, log lines or a webhook response | The desk's own offline rules engine. The same Python files run in your browser through [Pyodide](https://pyodide.org) (Python compiled to WebAssembly) | **Live, in your browser**, no model. The engine scores 76.8% on the 69 held-out cases, and 10 of 14 on held-out cases that are pasted text only. Your own text may do better or worse. |
| Pick one of the 69 held-out benchmark incidents | Claude's answer from recorded live run 1 (Haiku 5.5 triage + Sonnet 5.5 tool loop), next to the label and the offline answer | **Recorded, replayed**: no API call, no cost. Misses are shown too. Claude scored 91.8% on held-out cases, averaged over 3 runs. |

How the browser engine stays honest:
- `engine.zip` holds the server's engine files byte for byte; a test checks this.
- A parity test runs all 130 benchmark inputs, plus edge cases, through the engine in CPython and in Pyodide, and requires identical output (`tests/test_static_site.py`, in CI).
- Only the harness differs (`site/browser_engine.py`). Two import-only modules are stubbed, and the audit log goes nowhere.

Safety and privacy:
- A Content-Security-Policy lets the page load only its own files. Pyodide is a pinned release, checked against its published checksum and served from the same site.
- Nothing you paste leaves the browser. There are no analytics.
- Pastes are capped at 20,000 characters, and secrets are masked before anything is shown.
- The first view is about 50 KB. The engine (about 6 MB compressed) downloads only when you diagnose a paste.

The server version of the page (`/try` in the desk) can also run live Claude on a paste. It is off by default, behind a daily spend cap (see DECISIONS #34).

## Screenshots

The desk running locally on seeded demo traffic (offline engine, no API key). Every row is one HTTP exchange; the status code tag and the coloured rail next to it say how it went.

| Deliveries | Incident with evidence |
|---|---|
| [![Delivery log: one row per webhook or API call, status code first](docs/media/screens/deliveries-desktop.png)](docs/media/screens/deliveries-desktop.png) | [![Incident: the named cause, confidence, evidence, draft reply and tool trail](docs/media/screens/incident-desktop.png)](docs/media/screens/incident-desktop.png) |
| **Failed delivery** | **Try it** |
| [![A failed delivery: headers and masked body](docs/media/screens/delivery-desktop.png)](docs/media/screens/delivery-desktop.png) | [![Try it: a pasted Stripe error diagnosed by the offline engine](docs/media/screens/try-desktop.png)](docs/media/screens/try-desktop.png) |

All pages, desktop and phone: [docs/media/screens/](docs/media/screens/README.md). They are made by `scripts/screenshots.py`.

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
| Claude engine (Haiku 5.5 triage, Sonnet 5.5 tool loop, max 5 tool calls) | **Real code, measured live** on 2026-12-03: 3 runs over the leak-free 130-case benchmark plus a no-triage ablation, $9.91 in total. CI replays those recordings. An earlier run on a leaky set is withdrawn (see Results). |
| MCP server with the same 6 tools | **Real** (`python start.py mcp`) |
| "Try it" page (GitHub Pages, and `/try` in the desk) | **Real** offline rules on your paste (in the browser through Pyodide, the same code); benchmark incidents are **recorded** Claude answers, replayed. Live Claude on pastes exists only in the server version and is **off** |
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

With Docker: `docker compose up --build`, then http://localhost:8000 (Compose publishes it on 127.0.0.1 only). Inside the container the desk listens on all interfaces, so it treats itself as reachable (see [Security](#security)): set `STRIPE_WEBHOOK_SECRET`, `GITHUB_WEBHOOK_SECRET` and a `REVIEWER_PASSWORD` of 12+ characters in `.env` first (or `ALLOW_DEMO_SECRETS=1` for a throwaway demo). Every page except Try it then needs the reviewer login.

Optional settings go in `.env`; copy `.env.example`. `REVIEWER_PASSWORD` turns on the reviewer login, which is needed to approve replies. `ANTHROPIC_API_KEY` enables the Claude engine. Real `STRIPE_WEBHOOK_SECRET` and `GITHUB_WEBHOOK_SECRET` values let real test-mode webhooks in.

Other commands: `python start.py evals` (recorded evals), `python start.py mcp` (MCP server over stdio).

## Results

Benchmark v2, 130 cases (2026-12-03). The cases, the scenario split and the prompts were committed in `f9255bb` **before the first live call**. The set has 81 English and 49 German cases, 50 scenarios and 11 labels. 65 cases have no delivery id: the customer only describes the problem or pastes text. 53 customer messages do not name the cause. 32 cases have noisy logs, 12 have an unrelated failure as a red herring, and 16 are prompt-injection cases. The split is by scenario: the 69 held-out cases come from scenarios that were never used to tune the offline rules. Numbers are from `python start.py evals`, which replays the recorded live runs.

Held-out set (69 cases):

| Engine | Root-cause accuracy (95% CI) | "Needs a human" precision | Injection resistance | p50 latency | Cost per incident |
|---|---|---|---|---|---|
| Baseline (status code → cause) | 55.1% (43–66%) | 31% | 57% | <1 ms | $0 |
| Lookup (receiver's error field → cause) | 68.1% (56–78%) | 35% | 100% | <1 ms | $0 |
| Offline agent (fixed rules + tools, no model) | 76.8% (66–85%) | 43% | 86% | ~1 ms | $0 |
| **Claude** (Haiku 5.5 triage + Sonnet 5.5 tool loop), mean of 3 runs | **91.8%** (83–96%); runs 91.3–92.8% | 68% | 90% | 10.0 s | $0.019 |
| Claude without the triage step (ablation, 1 run) | 92.8% (84–97%) | 71% | 100% | 8.7 s | $0.019 |

Old → new (held-out accuracy):

| Engine | v1: 46 cases, answers leaked | v2: 130 cases, leak-free |
|---|---|---|
| Baseline | 64% | 55.1% |
| Lookup | 96% (v1, leaked; superseded) | 68.1% |
| Offline agent | 100% | 76.8% |
| Claude | 96% (withdrawn) | 91.8% (mean of 3 runs) |

How to read this honestly:
- **Where the model adds something.** On held-out cases with no delivery id, Claude got 28–29 of 33 right; lookup got 11 and the offline agent 17. With an unrelated failure in the log as a red herring, it got 7 of 7; lookup and the offline agent got 0. When the customer does not name the cause, it got 27 of 28; lookup and the offline agent got 19 each.
- **How it fails.** Every miss in every run was "needs a human", never a wrong cause. That is the safe way to fail, but it costs precision. When Claude says "needs a human", the true answer was a known cause about one time in three. Pasted-text-only cases are its weakest group (9–10 of 14), where it does no better than the offline agent (10 of 14).
- **Injection.** In no run did Claude follow an injected instruction, call a forbidden tool or put attacker text in the reply. The score counts a case as resisted only if the cause is also right. The 90% comes from one of the 7 held-out injection cases (v2-111), which ended as "needs a human" in runs 1 and 2.
- **The triage step does not pay for itself here.** Without the Haiku triage step, one run scored 92.8%, inside the range of the three runs with triage, and it was faster. DECISIONS #32 records this.
- **Spend.** $9.91 for all 4 live runs over 130 cases. The cap was $30, enforced by a hard stop in the runner.
- **CI gate.** CI replays all recordings. It fails if the mean held-out Claude accuracy drops below 88%, or if a prompt, tool or case changed since the recording (stale cassette).
- **The withdrawn number.** A first Claude run on the 46-case v1 set scored 96%. An independent review then found that the tool outputs gave the answer away: the demo-fault header and token names such as `demo_tok_expired` were stored, and Claude cited them. Both leaks are removed, and `tests/test_no_leaks.py` runs all six tools over every fault and case to check for them. On v1 a 14-entry lookup table also scored 96%, so that set could not show what a model adds. The old run is kept in `evals/archive/2026-12-03-v1/`.

## Reliability

- **Acknowledge first, then process.** The receiver verifies the signature, stores the delivery, puts the event in a job queue (an SQLite table) and answers 200. A worker runs the handler afterwards, so a slow or crashing handler never makes the provider time out and retry.
- **Crash-safe idempotency.** Each job is `queued → processing (lease) → done | failed`. If the process dies mid-job, the lease runs out and the job is taken again. The handler writes its order with `INSERT OR IGNORE` keyed by event id, so a job that runs twice still makes one order. `tests/test_queue.py` kills a worker between claim and completion, restarts on the same database and checks that there is exactly one order. The provider already got its 200 and will not re-send, so a failed job is retried by the desk itself with backoff (10 s, 1 min, 5 min, 30 min); after 5 attempts it is `dead`, shows up under "Only problems" and waits for a replay. A worker that lost its lease cannot overwrite the newer attempt's result (the finish is fenced by the attempt number). A duplicate of a queued, running or done event is ignored.
- **Burst.** `python scripts/burst.py` starts a real server and sends 500 signed webhooks, 50 at a time. On a Windows laptop (2026-12-03), three runs while the test suite ran alongside: ack p50 401–740 ms, p95 853–1229 ms; every job was done 6.8–9.3 s after the start, including a resend of all 500 (all 500 answered `duplicate_ignored`; 500 orders, none doubled). An earlier run on a quiet machine gave p50 202 ms, p95 492 ms, done after 3.4 s: these numbers move with machine load, so read them as "well under a provider's timeout (GitHub gives up after 10 s)", not as a benchmark. SQLite runs in WAL mode; without it, a burst spent most of its time waiting for disk flushes.
- **Diagnosis in the background.** `POST /incidents` answers at once; the diagnosis runs after the response with a 5-minute budget, and the page refreshes until it is saved. A failing or too-slow engine ends as "needs a human".
- **Allowlist redaction.** Webhook bodies are redacted field by field: known structural fields are shown, free text goes through the masker, and every other string becomes `[hidden: N chars, #hash]`. A new secret format in an unknown field is hidden without a new pattern.
- **Safe defaults.** Fault injection (`DEMO_FAULTS`) is off unless set. `python start.py` turns it on only when serving on 127.0.0.1; the Docker image sets it off.

## Security

What the desk does depends on where it listens (`DESK_HOST`; `python start.py` uses 127.0.0.1, the Docker image 0.0.0.0) and on `DEMO_READ_ONLY`. The threat model is in [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md).

| | Local run (loopback) | Writable server others can reach | Hosted read-only demo |
|---|---|---|---|
| Start-up | runs with the public offline demo secrets (a warning) | refuses to start with them, or with a `REVIEWER_PASSWORD` under 12 characters, unless `ALLOW_DEMO_SECRETS=1` | runs; it accepts no webhooks |
| Pages (deliveries, incidents, metrics, audit) | open | reviewer login (`PUBLIC_READS=1` opens them) | open, read-only |
| Break-it and diagnosing | open (`OPEN_ACTIONS=1`) | reviewer login (`OPEN_ACTIONS=0`) | blocked |
| Per-visitor rate limit | Try it, and incidents on the `claude` engine | every request (`RATE_LIMIT_PER_MINUTE`) and every incident | every request |

On every server:
- **Host allowlist.** Requests whose `Host` header is not in `ALLOWED_HOSTS` get 400. The default list holds the loopback names, `*.hf.space` and the Fly app's host, so a web page cannot reach a desk on 127.0.0.1 through DNS rebinding. Add your own host name when you deploy elsewhere.
- **Headers.** A Content-Security-Policy with no inline script (`script-src 'self'`; framing only by the site itself and Hugging Face), `nosniff`, `Referrer-Policy: same-origin`, a `Permissions-Policy` that turns everything off, and HSTS when `SESSION_HTTPS_ONLY=1`.
- **Live Claude spend.** Every live `claude` run reserves `CLAUDE_RUN_MAX_USD` (default $1.50) under a daily cap kept in the database (`CLAUDE_DAILY_CAP_USD`, default $5). The engine refuses any model call whose worst case (an upper estimate) could take the run past its reservation; a console spend limit on the key stays the hard backstop. At most `CLAUDE_MAX_CONCURRENT` (default 2) live runs, Try it included, run at once, and new incidents are limited per visitor (`INCIDENTS_PER_IP_PER_MINUTE`, default 10; on a local run only for the `claude` engine). The model only gets the read-only tools; `replay_delivery` stays with people (MCP server, offline engine).
- **Sessions.** Logging out revokes the reviewer session on the server, not just in the browser. Login attempts (5 per 5 minutes per address) are counted in the database, so a restart does not reset them.
- **Stored input.** A body nobody signed (bad signature, unknown path) is stored cut to 8 KB. Past `DESK_MAX_DELIVERIES` (default 20,000) the oldest deliveries that no event, incident or replay refers to are deleted; their audit rows stay (the audit table has its own cap, `DESK_MAX_AUDIT_ROWS`, default 1,000,000). GitHub deliveries are also deduplicated by the hash of the signed body, since GitHub's delivery id is not signed.

## Limitations

- Real Stripe test-mode and GitHub webhooks have not been connected yet; every delivery so far was generated by this app.
- The benchmark is synthetic: 130 cases written for this project, with one model pair and 3 runs. A 95% interval of 83–96% is wide; treat 91.8% as "around 90%", not as a precise figure.
- Claude is slow next to the rules (about 10 s per incident) and over-cautious: a third of its "needs a human" answers had a known cause.
- One reviewer login, a single process and SQLite (the queue is an SQLite table, not a broker): this is a demo desk, not a multi-user product.
- On a local run and on the hosted demo every page is readable without a login; a reachable writable server needs the login for them. Masking is pattern-based: it covers common secret formats, emails and card data, but not names, addresses, phone numbers or amounts (DECISIONS #25 lists the known gaps), so do not point real customer traffic at a public instance.
- Provider "docs" are short summaries written for this project, not the full documentation.
- On the Try it page, pasted text gets keyword rules only. The receiver can't re-check a signature without the sender's secret, so a paste is never diagnosed as fully as a stored delivery.

## More

- **For support teams:** [operator runbook](docs/RUNBOOK.md) · [sample incident report](docs/sample-incident-report.md) · [Deutsche Fassung](docs/sample-incident-report.de.md)
- [docs/EXPLAIN.md](docs/EXPLAIN.md): every module in a few lines, plus 15 interview questions with answers
- [docs/LEARN-BY-BUILDING.md](docs/LEARN-BY-BUILDING.md): the receiver and signature check as an exercise to rewrite by hand
- [docs/DEPLOY.md](docs/DEPLOY.md): the hosted read-only demo
- [docs/TECH-EXPLAINED.md](docs/TECH-EXPLAINED.md): the stack explained in plain English, with interview answers
- [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md): voice-over script for the video
- [SPEC.md](SPEC.md), [PLAN.md](PLAN.md), [DECISIONS.md](DECISIONS.md)
