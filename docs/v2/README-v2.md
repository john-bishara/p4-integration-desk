# Integration incident desk, v2 (draft)

> v2 lives in `backend/` and was merged into `main` on 8 Dec 2026. The root [README](../../README.md) still describes v1, and it stays that way until John approves the swap (V2-RULES "Protect v1").

A webhook triage service that acknowledges signed Stripe/GitHub deliveries at once, then runs a LangGraph agent in a queue worker to find the root cause with runbook evidence, and waits for an engineer's approval before anything is marked resolved.

Built with Claude Code under my direction.

## What changed from v1

| | v1 (live) | v2 (this branch) |
|---|---|---|
| Ack path | Receiver verifies, stores in SQLite, queues in an SQLite table | FastAPI gateway: HMAC (Stripe also a 300 s timestamp window; GitHub signs no timestamp), Redis `SET NX` dedup, Postgres insert, ARQ job, `202` |
| Diagnosis | One engine call in a background task | LangGraph graph with a Postgres checkpointer: extract → hybrid RAG → read-only MCP diagnostics → classifier → confidence gate → `interrupt()` for approval |
| Retrieval | none | pgvector cosine + `simple` tsvector, fused with Reciprocal Rank Fusion (k=60), over 21 runbook chunks |
| Tools | 6 in-process tools | 2 isolated, read-only MCP servers (`net_probe`, `provider_inspector`), each a long-lived child process called over stdio; SSRF check after DNS resolution |
| Auth | One reviewer password | PyJWT bearer tokens, roles admin / engineer / viewer; viewer cannot decide |
| UI | Jinja pages + GitHub Pages demo | API only (no v2 UI yet; the React inbox was out of time scope) |

## Architecture

```mermaid
flowchart LR
  P[Stripe / GitHub<br/>signed POST] --> G[FastAPI gateway<br/>/api/v1/webhooks/provider/workspace]
  B[break-it endpoint<br/>simulated faults] -->|in-process, same path| G
  G -->|HMAC, Stripe 300 s window| G
  G -->|SET NX EX 86400| R[(Redis)]
  G -->|insert, UNIQUE key| PG[(Postgres 16<br/>+ pgvector)]
  G -->|202 + ARQ job id = delivery id| Q[ARQ worker]
  Q -->|signed, no failure signal| HL[healthy: not triaged]
  Q -->|otherwise| X[extract] --> RAG[hybrid RAG<br/>vector + tsvector, RRF]
  RAG --> D[MCP diagnostics<br/>net_probe, provider_inspector]
  D --> C[classifier<br/>rules, or Claude if live]
  C --> GATE{confidence >= 0.80<br/>and not needs_human?}
  GATE -->|no| ESC[escalated]
  GATE -->|yes| INT[interrupt: awaiting approval<br/>checkpoint in Postgres]
  INT -->|POST /incidents/id/decision<br/>JWT admin or engineer| FIN[finalize: resolved / escalated]
  Q -.node events.-> SSE[GET /incidents/id/stream<br/>SSE trace]
```

Confidence levels map to `high 0.9 / medium 0.7 / low 0.4`; anything below 0.80, and every `needs_human`, escalates. Approving only marks the reply approved in the database: v2 sends nothing to a customer.

## What is real and what is simulated

| Part | Status |
|---|---|
| Webhook gateway (HMAC-SHA256, constant-time compare, 1 MB cap; 300 s timestamp window for Stripe only, since GitHub signatures carry no timestamp) | **Real**, tested |
| Dedup (Redis `SET NX EX 86400` plus a Postgres unique key that still holds if Redis is flushed) | **Real**, tested |
| ARQ worker, LangGraph graph, Postgres checkpointer, resume after a worker restart | **Real**, tested (`test_hitl_resume`) |
| Hybrid RAG over the runbooks | **Real**. The runbooks are short notes written for this project; post-mortems in the corpus are synthetic and labelled so |
| MCP servers | **Real**, read-only, stdio. The worker keeps one long-lived child process per server, started on first use and stopped at shutdown: the probe child gets only the MCP SDK's allow-listed environment (no app secrets), the inspector child only `DATABASE_URL`. Tests and the benchmark call the same functions in-process. SSRF guard tested with mocked DNS |
| Break-it endpoint (invalid Stripe secret, missing GitHub repo scope, 429 burst with `Retry-After`, expired TLS certificate) | **Simulated.** Correctly signed (or deliberately mis-signed) requests sent in-process through the real gateway. The 403 and 429 are simulated statuses stored in the payload (`p4_simulated: true`), not real provider responses. The TLS case makes one real outbound probe to the public test site `expired.badssl.com` |
| Live Stripe test-mode / GitHub webhooks | **Not connected** |
| Claude classifier | **Real, measured live in the benchmark** (see Results). Off unless `LLM_MODE=live` and a key is set |
| Langfuse tracing | **Optional, off by default.** The self-host Compose profile has never been started |
| Slack approvals, hosting, LiteLLM fallback | **Not built** (need John's accounts or money) |

## Run it

Verified end-to-end under Compose on 8 Dec 2026 at commit 8a1a0c9 (throwaway project and generated test secrets): all four services healthy, seed, login, all four break-it scenarios accepted by the gateway (the mis-signed Stripe one with 401, the others with 202), a GitHub missing-scope delivery triaged to `insufficient_scope` (confidence 0.9), approved and `resolved`, and the login throttle answering 429 with `Retry-After`. You need Docker and a `.env` at the repo root with two values. John sets these in `.env` himself; nothing in the repo writes them:

- `JWT_SECRET`: 32 or more characters.
- `FERNET_KEY`: a Fernet key, for example from `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.

Without them the API and the worker refuse to start and log which variable is wrong (never its value). The public built-in `JWT_SECRET` default is refused too. Only the test suite (`APP_ENV=test`) starts without them, and then `/healthz` reports `"config": false` with status 503.

```
docker compose -f docker-compose.yml up -d --build --wait
docker compose -f docker-compose.yml exec api python -m p4desk.cli seed
docker compose -f docker-compose.yml exec api cat /app/.seed-credentials.local.json
```

`seed` creates the demo workspace (random webhook secrets), an admin, an engineer and a viewer, and indexes the runbooks. It prints only the path of the credentials file, never the values.

```
TOKEN=$(curl -s -X POST http://127.0.0.1:8080/api/v1/auth/token \
  -d email=engineer@demo.p4desk.test -d password=<engineer password from the credentials file> | jq -r .access_token)

curl -s -X POST http://127.0.0.1:8080/api/v1/demo/break-it \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "github_missing_repo_scope"}'

curl -N http://127.0.0.1:8080/api/v1/incidents/<delivery_id>/stream -H "Authorization: Bearer $TOKEN"

# while it is awaiting_approval, "proposal" holds the draft reply, cause, confidence, citations and evidence
curl -s http://127.0.0.1:8080/api/v1/incidents/<delivery_id> -H "Authorization: Bearer $TOKEN"

curl -s -X POST http://127.0.0.1:8080/api/v1/incidents/<delivery_id>/decision \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{"action": "approve"}'
```

Tests: `cd backend && uv sync && uv run python -m pytest -q` (Postgres and Redis come from testcontainers, or from the URLs in `backend/.env.test.example`).

## Results

Run on 7 Dec 2026 with `backend/benchmarks/run_benchmark.py`; every figure in the block below comes from `backend/benchmarks/results/2026-12-07-baseline-lookup-offline-claude_v1_replay.json`.

<!-- v2-measured:start -->
**The benchmark is synthetic: 130 cases written for this project** (v1's frozen set, byte-identical to tag `v1.0`): 81 English and 49 German, split by scenario into 61 dev and 69 held-out cases. 4 engines × 3 runs = 1,560 graph runs, 0 error rows, $0 spent.

What this run measures. The classifier inside the v2 graph is one of v1's engines, so accuracy is v1's by construction (a read-only comparison with v1's `evals/results/latest.json`, in the Task 11 run notes, found every engine and run matching v1 on all 130 cases). What is new is everything around it: the confidence gate, the hybrid retrieval and the graph itself. The cases are built by v1's own scenario builder and mirrored into one v2 delivery row each, so these numbers are the v2 graph on top of v1's data layer, not v2's own Postgres store end to end. v1 evidence is relabelled as `delivery` evidence, so the R16 evidence-grounding rule never fires here; it is covered by unit tests only.

CI below is the Wilson 95 percent interval, as stored in the JSON. Values are means over 3 runs; a range in brackets means the runs differed.

| Engine | Split (cases) | Root-cause accuracy (CI) | Auto-approved | Precision of auto-approved | Escalated |
|---|---|---|---|---|---|
| Offline rules | held-out (69) | v1's offline result, 76.8% (65.6%–85.2%), reproduced case for case | 46.4% | 100.0% | 53.6% |
| Offline rules | all (130) | 72.3% (64.1%–79.3%) | 46.9% | 100.0% | 53.1% |
| Lookup | held-out (69) | 68.1% (56.4%–77.9%) | 0.0% | n/a | 100.0% |
| Baseline | held-out (69) | 55.1% (43.4%–66.3%) | 0.0% | n/a | 100.0% |
| claude_v1_replay, v1 parity via replay (no new paid run) | held-out (69) | 91.8% (runs 91.3%–92.8%; CI 82.9%–96.3%), v1 parity via replay (no new paid run) | 54.1% (52.2%–56.5%) | 100.0% | 45.9% |

- **Gate.** Baseline and lookup never answer `high`: they give `medium` (0.7) when they name a cause and `low` (0.4) for `needs_human`, both below the 0.80 gate, so they escalate everything. The offline engine auto-approved 32 of 69 held-out cases in each run, and all 32 had the right cause; the other 37 went to a human.
- **claude_v1_replay** is labelled in the JSON "v1 parity (replayed v1 recordings, not a v2 measurement)": v1's recorded Claude answers replayed inside the v2 graph, v1 parity via replay (no new paid run). Its graph latency is replay time, not Claude latency, so it is not quoted here.
- **RAG hit@3** (a chunk from the correct cause's runbook in the top 3; the 19 `needs_human` cases have no runbook and are excluded): 66.7% of 111 cases overall, 68.4% of 57 held-out, 64.8% of 54 dev. Retrieval does not depend on the engine, so it is the same for all four. That average hides a split by what the case gives retrieval to work with:

  | What the case has (`mirror_kind`) | All (hits / cases) | Held-out |
  |---|---|---|
  | a Stripe/GitHub webhook delivery | 32 / 44 | 18 / 25 |
  | an API-call delivery | 17 / 17 | 7 / 7 |
  | pasted error text only | 17 / 22 | 10 / 13 |
  | no delivery and no pasted text | 8 / 28 | 4 / 12 |

  In the last row the retrieval query is close to empty (in effect only the fallback provider name), so a hit there is mostly luck. Retrieval is strong when there is a delivery or error text, and that is where it is used.
- **Graph latency** (wall-clock per case, includes the local query embedding; the mean of the 3 per-run p50s, all 130 cases): offline 54.8 ms, lookup 72.4 ms, baseline 79.2 ms. Baseline ran first and offline third, so the drop is mostly warm-up and run order, not engine cost.
<!-- v2-measured:end -->

After this run, one sentence in `runbooks/rate_limited.md` was reworded (DESIGN §14). The full benchmark was re-run on 8 Dec 2026 with the same settings (fastembed, 4 engines × 3 runs): all 1,560 of 1,560 rows were identical on predicted cause, confidence, route, RAG hit@3 and correctness, so the accuracy, gate and retrieval figures above still hold. Latency was not compared. That re-run's JSON was not committed.

Intervals for the gate and retrieval rates, computed from the counts in the same JSON (the file stores only the accuracy intervals): offline auto-approve precision 32/32 held-out, Wilson 95% CI 89.3–100%; offline held-out auto-approve rate 32/69, CI 35.1–58.0%; RAG hit@3 74/111 overall, CI 57.5–74.7%, and 39/57 held-out, CI 55.5–79.0%. With 32 approvals, "100% precision" means "no wrong approval seen, true rate likely above about 89%", not "never wrong".

### Compared with v1

v1's README reports, on the same 69 held-out cases (3 Dec 2026): Claude 91.8% (mean of 3 live runs; $9.91 was the cost of all 4 of v1's live runs, including a no-triage ablation run), which the table above reproduces as v1 parity via replay (no new paid run); and offline rules 76.8%. The v2 graph reproduces both, case for case, because it runs the same engines.

### Claude v2 (live, 8 Dec 2026)

`claude-sonnet-5-5` (effort `low`) as the classifier inside the v2 graph, with the retrieved runbook excerpts in its prompt. Every figure in the block below comes from `backend/benchmarks/results/2026-12-08-claude_v2-3runs.json`: 3 runs × 130 cases, 348 paid calls, 0 errors, $3.757476 (the 14 cases with a failed signature are answered by the rules without a call, as in production).

<!-- v2-claude-measured:start -->
| Engine | Split (cases) | Root-cause accuracy (CI) | Auto-approved | Precision of auto-approved | Escalated |
|---|---|---|---|---|---|
| claude_v2 | held-out (69) | 55.6% (runs 55.1%–56.5%; CI 43.9%–66.7%) | 8.7% | 100.0% | 91.3% |
| claude_v2 | all (130) | 47.2% (runs 46.9%–47.7%; CI 38.8%–55.7%) | 8.0% | 100.0% | 92.0% |
<!-- v2-claude-measured:end -->

**This is a poor result, and it is reported as measured.** On the same 69 held-out cases, claude_v2 is below the offline rules (76.8%) and level with the baseline (55.1%). v1's Claude scored 91.8% on them, v1 parity via replay (no new paid run).

Why, from the per-case rows (DESIGN §16): claude_v2 answered `needs_human` on about 86 of 130 cases, and when it named a cause it was right 43 of 44 times (run 1; 44 of 45 in run 3). It is not a format or scoring problem: every call returned a valid answer. Of run 1's 68 wrong abstentions, 52 come from the harness: the v1 engines read v1's own delivery store with v1 tools, while claude_v2 sees only the one mirrored v2 row, which (by a rule fixed before any result) carries no job errors, response body or delivery history; 28 of those cases had no delivery or text at all. The other 16 are a real weakness of the model or the v2 prompt: the row held pasted error text or an API-call record, and the model still abstained (for example a pasted "429 Too Many Requests" stack trace). Which of prompt, effort `low` or the confidence rule drives that was not isolated. So the comparison is not like for like, and part of the gap is v2's own. A fairer run needs the job and history facts in the v2 row, and would be a new, separately labelled paid run. The prompt was not changed after seeing these numbers.

What does hold: in every run, every auto-approved claude_v2 answer was correct (8, 13 and 10 approvals, of 130), so the gate let no wrong answer through. That is a small sample, not proof that it never errs.

### Claude v2 with fair evidence (live, 8 Dec 2026)

The run above starved the model of evidence, so it was run again with two changes: `--mirror v2` gives claude_v2 what v1's own read-only tools return for the incident (job state and error, response body, payload-schema check, recent problem deliveries, the customer message and the full pasted text), and one prompt edit written from dev cases only (commit to a cause when one fact names it; repeated facts and customer text never count toward `high`). Every figure in the block below comes from `backend/benchmarks/results/2026-12-08-claude_v2-mirror2-3runs.json`: 3 runs × 130 cases, 348 paid calls, 0 errors, $4.589612.

<!-- v2-claude-fair-measured:start -->
| Engine | Split (cases) | Root-cause accuracy (CI) | Auto-approved | Precision of auto-approved | Escalated |
|---|---|---|---|---|---|
| claude_v2, fair evidence | held-out (69) | 97.1% (runs 95.7%–98.6%; CI 90.0%–99.2%) | 19.3% | 100.0% | 80.7% |
| claude_v2, fair evidence | all (130) | 96.4% (runs 95.4%–97.7%; CI 91.6%–98.5%) | 20.2% | 100.0% | 79.8% |
<!-- v2-claude-fair-measured:end -->

On the same 69 held-out cases that is above the offline rules (76.8%) and v1's Claude (91.8%, v1 parity via replay (no new paid run)). Read it with these limits:

- **Post hoc.** The analysis that led to this rerun read all 130 cases of the first run, held-out included, and John approved an exception to two rules (the mirror was fixed before results; nothing is tuned toward a number). So this is not a clean held-out result. Both Claude v2 numbers stay in this README.
- **Two changes at once.** Evidence and prompt changed together, so the gain cannot be split between them.
- **Checked against shortcuts.** In 35 of 130 cases the evidence contains the label's own word (a real receiver error code, which v1's engines see too). Held-out accuracy is about the same with it (96.1%) and without it (97.4%). By evidence kind, the weakest is cases with no delivery and no pasted text, where it trails v1 replay (52 of 57 case-runs against 57 of 57); for those it also sees more than v1's Claude did (recent problem deliveries for all three providers). Details in DESIGN §17.
- **Not v2 production.** v2's own gateway does not record job state, response bodies or pasted text, so this measures the classifier given v1-style receiver records.
- **The gate held.** 79 auto-approvals over 3 runs, all correct; it still escalates about 80% of cases.

### Semi-synthetic benchmark p4-semisynth-v1 (8 Dec 2026)

A second, larger benchmark: 300 English cases (140 dev / 160 held-out), each built from real MIT-licensed provider material (GitHub webhook examples from octokit/webhooks, Stripe fixtures and event types from stripe/openapi, GitHub REST operations from github/rest-api-description) plus exactly one injected fault. The split is by source unit, so held-out shares no event type, Stripe resource, REST tag or message template with dev. It is **semi-synthetic**: the payloads and error formats are real, the incidents and customer messages are composed. Nothing was tuned on it: the claude_v2 prompt (sha256 `b6ba5be8...`) and `--mirror v2` were frozen before the dataset existed, and the cases were frozen before any engine ran (DECISIONS #50).

Free engines, 3 runs each, from `backend/benchmarks/results/2026-12-08-semisynth-free.json`:

<!-- v2-semisynth-free-measured:start -->
| Engine | Split (cases) | Root-cause accuracy (CI) | Auto-approved | Precision of auto-approved | Escalated |
|---|---|---|---|---|---|
| offline (rules) | held-out (160) | 79.4% (CI 72.5%–84.9%) | 61.9% | 100.0% | 38.1% |
| lookup | held-out (160) | 76.9% (CI 69.8%–82.8%) | 0.0% | n/a | 100.0% |
| baseline | held-out (160) | 53.1% (CI 45.4%–60.7%) | 0.0% | n/a | 100.0% |
<!-- v2-semisynth-free-measured:end -->

Live claude_v2 (`--mirror v2`), from `backend/benchmarks/results/2026-12-08-semisynth-claude_v2-3runs.json`. That file is marked `complete: false`: runs 1 and 2 finished with 0 errors, but run 3 hit a network outage (13 cases ended in `APIConnectionError` and are scored as wrong) and then stopped at its per-run cost cap after 259 of 300 cases. All three runs are shown; run 3 is partial.

<!-- v2-semisynth-claude-measured:start -->
| Run | Split (cases) | Root-cause accuracy (CI) | Auto-approved | Precision of auto-approved | Escalated |
|---|---|---|---|---|---|
| claude_v2 run 1 | held-out (160) | 96.9% (CI 92.9%–98.7%) | 28.1% | 100.0% | 71.9% |
| claude_v2 run 2 | held-out (160) | 96.3% (CI 92.1%–98.3%) | 27.5% | 100.0% | 72.5% |
| claude_v2 run 3, **partial** | held-out (143 of 160) | 91.6% (CI 85.9%–95.1%), 8 outage errors scored wrong | 30.1% | 100.0% | 69.9% |
| claude_v2 run 1 | all (300) | 97.3% (CI 94.8%–98.6%) | 30.7% | 100.0% | 69.3% |
| claude_v2 run 2 | all (300) | 97.0% (CI 94.4%–98.4%) | 31.7% | 100.0% | 68.3% |
| claude_v2 run 3, **partial** | all (259 of 300) | 92.7% (CI 88.8%–95.3%), 13 outage errors scored wrong | 32.4% | 100.0% | 67.6% |
<!-- v2-semisynth-claude-measured:end -->

The file's own 3-run aggregate, with run 3 as it stands, is 94.9% held-out (runs 91.6%–96.9%). Without the 8 outage errors, run 3 got 131 of 135 held-out cases right; that figure is not used as a result.

Run 3 was then rerun once in full (John approved, $3.248612), with the same cases, prompt, mirror, model and effort, from `backend/benchmarks/results/2026-12-08-semisynth-claude_v2-run3-rerun.json`. The partial run 3 above stays on record.

<!-- v2-semisynth-rerun-measured:start -->
| Run | Split (cases) | Root-cause accuracy (CI) | Auto-approved | Precision of auto-approved | Escalated |
|---|---|---|---|---|---|
| claude_v2 run 3, clean rerun | held-out (160) | 96.3% (CI 92.1%–98.3%) | 30.0% | 100.0% | 70.0% |
| claude_v2 run 3, clean rerun | all (300) | 97.0% (CI 94.4%–98.4%) | 32.7% | 100.0% | 67.3% |
<!-- v2-semisynth-rerun-measured:end -->

So the three complete runs scored 155, 154 and 154 of 160 held-out cases (96.9%, 96.3%, 96.3%). Read it with these limits:

- **Clean held-out, unlike the 130-case fair-evidence result.** No prompt or harness change was made after seeing any semi-synthetic result.
- **Against the free engines:** on the same 160 held-out cases, all three complete Claude runs are above the offline rules (79.4%, CI 72.5%–84.9%); the intervals do not overlap.
- **Where it misses (runs 1–3, excluding outage errors, 23 case-runs):** 14 GitHub REST errors that should go to a human were named `wrong_endpoint`, and 9 pasted signature or timestamp errors were sent to a human instead of named. None of them was auto-approved.
- **The gate held.** 271 auto-approvals over the three original runs and 98 in the rerun, all correct; it still escalates about 70% of cases.
- **Cost:** $10.800155 for the three original runs, metered, an upper bound: the meter books each failed connection attempt at its worst-case estimate ($1.63 on the error rows). The token counts give about $9.08.

### Calibrated gate on a fresh held-out set p4-semisynth-v2 (8 Dec 2026)

The results above escalate about 70% of cases even though claude_v2 is right about 97% of the time. On dev rows only, almost every escalation was a correct answer at `medium` confidence, just under the 0.80 gate, and every wrong `medium` answer was one pattern: a GitHub REST call answering 404, read as `wrong_endpoint` (GitHub also answers 404 when a token cannot see a resource). So the gate was recalibrated from dev rows only (DECISIONS #56, #57, DESIGN §19): verdicts from the live Claude classifier approve at `medium` (0.70); the rules engines keep 0.80; and a `wrong_endpoint` verdict resting on a GitHub API 404 is never auto-approved. The prompt (sha256 `b6ba5be8...`) and evidence are unchanged.

Because the earlier held-out rows had been read, the new gate was measured on a fresh held-out set, p4-semisynth-v2: 182 cases built the same way from MIT-licensed provider material, sharing no source unit (event type, Stripe resource, REST tag or message template) with p4-semisynth-v1, frozen before any engine ran, and never read by the agents that designed the gate. It is semi-synthetic, has 10 of the 11 labels (`payload_schema_changed` could not be built from unused material) and leans more on GitHub API cases than v1.

Free engines, 3 runs each, from `backend/benchmarks/results/2026-12-08-semisynth2-free.json` (same commit):

<!-- v2-semisynth2-free-measured:start -->
| Engine | Split (cases) | Root-cause accuracy (CI) | Auto-approved | Precision of auto-approved | Escalated |
|---|---|---|---|---|---|
| offline (rules) | held-out (182) | 74.7% (CI 67.9%–80.5%) | 54.9% | 100.0% | 45.1% |
| lookup | held-out (182) | 70.3% (CI 63.3%–76.5%) | 0.0% | n/a | 100.0% |
| baseline | held-out (182) | 50.5% (CI 43.3%–57.7%) | 0.0% | n/a | 100.0% |
<!-- v2-semisynth2-free-measured:end -->

Live claude_v2 with the calibrated gate, from `backend/benchmarks/results/2026-12-08-semisynth2-claude_v2-3runs.json` (3 runs × 182 cases, 453 paid calls, 0 errors, $5.82255):

<!-- v2-semisynth2-claude-measured:start -->
| Run | Split (cases) | Root-cause accuracy (CI) | Auto-approved | Precision of auto-approved | Escalated |
|---|---|---|---|---|---|
| claude_v2 run 1 | held-out (182) | 97.3% (CI 93.7%–98.8%) | 79.1% | 100.0% | 20.9% |
| claude_v2 run 2 | held-out (182) | 97.3% (CI 93.7%–98.8%) | 79.1% | 100.0% | 20.9% |
| claude_v2 run 3 | held-out (182) | 97.8% (CI 94.5%–99.1%) | 79.7% | 100.0% | 20.3% |
<!-- v2-semisynth2-claude-measured:end -->

Read it with these limits:

- **Auto-approval went from about 30% to about 79%** with no wrong approval: 433 of 433 over the three runs (144 or 145 per run; with 144 of 144 correct, the 95% Wilson interval for precision is 97.4%–100%).
- **Post hoc relative to the earlier results.** The gate change was designed after reading results that included the p4-semisynth-v1 held-out rows; only the fresh set is a clean test of it, and every earlier number above stays as measured with the old gate.
- **One setup.** The calibration holds for `claude-sonnet-5-5`, effort low, this prompt; a model or prompt change means re-checking it on dev rows.
- **Semi-synthetic, smaller label set**, as stated above.
- **Gate version.** The measured run used the gate at commit 6f39f5d. The GitHub-404 rule was hardened later (DECISIONS #66: a webhook needs the event header, a signature header and GitHub's Hookshot user agent; an unparseable status or GitHub's 404 error body also counts). That change only escalates more, so it cannot lower precision. A post-hoc check (labelled so: the rule was written after these results were seen) that rebuilds the mirrored delivery of each of the 433 recorded approvals finds 0 that it would now escalate.

### Gateway ack latency

**The p95 < 50 ms target holds only with the webhook outbox on (`WEBHOOK_OUTBOX_DIR`) on a local disk faster than Postgres' WAL disk. The default configuration (outbox off, as in `docker-compose.yml`) did not meet it on this host in any recorded run.** `test_ack_latency_p95_under_50ms` asserts the target with the outbox on; `test_ack_latency_default_path_regression_bound` measures the default path the same way and asserts only p95 < 5,000 ms, a regression bound about 1.75x the worst recorded outbox-off p95 (2,843 ms). (The recorded *off* column below came from the 50 ms test run with `P4_TEST_OUTBOX=0`; that test now skips in that mode, and the default-path test takes the same measurement.)

`uv run python -m pytest -m perf -q` (50 signed Stripe webhooks sent one after another; the timer runs from receipt to just before the 202, with a stub queue, so the arq enqueue, about 2.5 ms p50 against local Redis, is not in it). The test's target is p95 under 50 ms.

**What the 202 waits for now (DECISIONS #69).** With `WEBHOOK_OUTBOX_DIR` set, the 202 waits for one fsync of a local SQLite outbox (WAL, `synchronous=FULL`) instead of Postgres' commit fsync. The row is still inserted before the 202, in a transaction that alone has `synchronous_commit` off. The outbox entry is deleted only after a later synchronous commit shows the row is on Postgres' disk, and pending entries are replayed (same id, idempotent) at start-up and every 15 s. So a 2xx still survives a crash of the API process and of Postgres or its host, provided the outbox directory is on persistent storage local to the API. The test suite runs with the outbox on, in pytest's per-test temp directory; `P4_TEST_OUTBOX=0` runs it on the old path. Unset (the default, and `docker-compose.yml`), nothing changes. Why the gain exists on this host: Docker Desktop's disk, and so Postgres' WAL, is on a 7,200 rpm HDD (about 26-29 ms per commit fsync), while pytest's temp directory is on the C: SATA SSD (SQLite `synchronous=FULL` insert p50 3.6 ms, p95 19 ms, measured with nothing else of ours running). It is a faster disk in the durability path, not less durability. Two options were measured and rejected: Redis with `appendfsync always` (SET p50 204 ms on the same Docker disk), and group commit, which cannot help this test because it sends one request at a time.

**Measured 8 Dec 2026**, Windows 11 dev machine (8 cores), Postgres 16 and Redis 7 in Docker Desktop containers, separate test database. Other projects' test suites and databases were running on the same host the whole time (CPU often at 100, disk queues of 3-7 on both disks), so the absolute figures are far worse than the 38-47 ms p50 measured earlier the same day. Three arms were interleaved run by run: *before* = commit b36b240, *on* = this change with the outbox on, *off* = this change with `P4_TEST_OUTBOX=0`. p50 / p95 in ms per run:

| Window | before | on (outbox) | off |
|---|---|---|---|
| A (busiest; 6 runs, 18:04-18:18) | 257/520, 200/413, 230/511, 277/722, 207/482, 328/2868 | 48/184, 72/308, 36/165, 15/45, 25/175, 17/48 | 240/1179, 187/549, 205/2843, 338/798, 349/981, 390/924 |
| B (quieter; 5 runs, 18:42-18:47) | 63/123, 115/252, 81/253, 90/193, 50/125 | 13/29, 11/27, 15/33, 12/37, 15/67 | 107/235, 170/443, 103/290, 48/244, 219/1204 |
| C (after the review fixes, 3 runs, 19:14-19:17) | 100/160, 114/318, 73/151 | 13/30, 18/36, 18/43 | 86/246, 48/295, 110/193 |

The target was met in 9 of 14 runs with the outbox on, at p95 27-48 ms in those: two in window A (p95 45 and 48 ms), four in window B (the four whose CPU at start was 52 or less; the fifth started at 89) and all three in window C (at 75-85 CPU). It was met in none of the 28 runs without the outbox (14 before, 14 off). Window C was run after two review fixes (DECISIONS #69: replay's flush barrier, and no 202 on another request's pending entry), which do not touch the path a normal post takes. A per-step profile under load (60 posts, 100 CPU) put the outbox put at p50 9.5 ms, p95 88 ms and the now asynchronous Postgres commit at p50 0.9 ms. So what is left in the tail is the fsync and thread scheduling on a saturated host, not Postgres. An earlier interleave (6 runs, 17:49-18:03) overlapped our own Docker image build and is not used for the table; it showed the same ordering (outbox on p50 16-59 ms, before 213-386 ms). The extra concurrent test (`test_ack_latency_under_concurrent_load_report`, 10 in flight, informational) gave outbox on p50 93 / 136 / 101 ms, p95 281 / 322 / 301 ms against off p50 755 / 238 / 218 ms, p95 908 / 329 / 391 ms, under the same load.

**Linux under Compose, same host.** This was a throwaway stack (images of b36b240 and of this change; a generated `.env` outside the repo; no worker). Each run was 50 sequential posts from inside the API container, read from the stored `processing_ms`, with the real arq enqueue in the path. 5 interleaved runs, 18:32-18:39, p50/p95 in ms: before 262/838, 365/770, 352/655, 646/1256, 424/1385; outbox on (named volume) 302/507, 511/1267, 495/1036, 414/896, 301/679; off 212/404, 263/573, 505/1275, 360/877, 430/1374. No arm meets the target, and the outbox brings no clear gain there. As expected: the outbox volume sits on the same saturated HDD as Postgres (a raw fsync in a container there measured 76 ms p50). That is why the outbox stays opt-in. On a Linux host with a fast local disk, Postgres' commit fsync is itself a few ms; that case is not measured.

## Limitations

- The benchmark is synthetic, written for this project. The offline, lookup, baseline and replay rows measure v1's engines through the v2 graph. The first claude_v2 result is a live v2 measurement on thinner evidence than the v1 engines get; the fair-evidence result is post hoc (see above). The 300-case p4-semisynth-v1 benchmark uses real provider payloads and error formats, but its incidents and messages are composed, so it is semi-synthetic, not real traffic.
- The break-it channels are simulated. No real Stripe or GitHub traffic has reached v2.
- The login throttle on `POST /api/v1/auth/token` keys its per-IP counter on the client address uvicorn reports. Behind a reverse proxy, set `FORWARDED_ALLOW_IPS` in `.env` to the proxy's address or network (uvicorn's own setting, passed into the containers by Compose) so it takes the client from `X-Forwarded-For`; left unset, every user behind the proxy shares one bucket (default 20 failures per 900 s), and one client can lock that shared bucket. Failures are also counted per (e-mail, client address) (default 5 per 900 s): a guesser locks out only their own address for that account, not the real user's (DECISIONS #73). A per-e-mail backstop across all addresses (`LOGIN_MAX_FAILURES_PER_EMAIL_ANY_IP`, default 50 per 900 s) still lets someone with many addresses, or everyone behind a proxy without `FORWARDED_ALLOW_IPS`, lock a known account out for one window. Over any limit the route answers 429 `too_many_attempts` with `Retry-After` and does not check the password. Only failed checks count (refused retries and successes give their hits back), and a success clears that address's counter for the e-mail. If Redis is down, the route fails closed with 503 `throttle_unavailable`, so nobody can log in.
- Posts with an invalid signature are stored (for diagnosis) and triaged, but at most 60 per 60 s per (workspace, provider) by default (`WEBHOOK_INVALID_SIG_LIMIT`, `WEBHOOK_INVALID_SIG_WINDOW_S`). Past that they get 429 `rate_limited` with `Retry-After` and are neither stored nor enqueued; correctly signed posts are never limited. Under the limit each post still costs one retrieval embedding and one `provider_inspector` call. A body over 8 KB (`UNSIGNED_BODY_MAX_BYTES`) is stored as its first 8 KB, masked, with its original size and a note; the rest is not kept. The worker deletes unsigned rows older than `UNSIGNED_RETENTION_DAYS` (7) and past the newest `UNSIGNED_RETENTION_MAX_ROWS` (10,000) once their triage is over, hourly (DECISIONS #72), so at the default limit storage is bounded by about 60 x 8 KB per minute per (workspace, provider) for a week. They never trigger a probe of a URL from their payload and never reach Claude (the rules classify them, and the verdict says so). The counter is per workspace, so a flood also hides a genuine misconfigured-secret post that arrives in the same window. If Redis is down, invalid posts get 503 `rate_limit_unavailable` (fail closed).
- After a webhook secret is rotated, the old secret keeps verifying for up to `WEBHOOK_SECRET_CACHE_TTL_S` (30 s) in each API process that had cached it; the new secret works on its first post. Set it to 0 to rotate with no window. There is no rotation endpoint to hook an invalidation to.
- With the webhook outbox on (`WEBHOOK_OUTBOX_DIR`, DECISIONS #69, #81), the API's own disk is part of the durability promise. The directory must be persistent and local, never tmpfs or a container's own filesystem. Under Compose any non-empty `WEBHOOK_OUTBOX_DIR` turns it on in the `outbox` named volume (`/var/lib/p4desk/outbox`), so entries survive `down`/`up` and rebuilds. One API process per directory: the outbox takes an OS lock on it at start-up, and a second process (`uvicorn --workers N`, two replicas on one volume) refuses to start. The file is created 0600 (POSIX) with `secure_delete` on (deleted entries can linger in the WAL until a checkpoint). An entry whose replay keeps failing for a reason of its own (a constraint or data error; never a database outage) is moved after `WEBHOOK_OUTBOX_MAX_ATTEMPTS` (40, about 10 minutes) failed replays to the `outbox_dead` table of the same file with an ERROR log (`outbox_entry_dead_lettered`); it keeps its payload there until someone deletes it. An entry on a replica destroyed with its disk before replay is lost. Payloads sit briefly at rest there. A row the worker already saw can vanish if Postgres crashes before flushing it; replay re-inserts it and it is triaged again. It only helps where the outbox disk's fsync is cheaper than the database commit, so it is off by default.
- GitHub signs no timestamp and does not sign `X-GitHub-Delivery`. The gateway therefore also deduplicates signed GitHub posts on the SHA-256 of the body for 24 h (`GITHUB_BODY_DEDUPE`, DECISIONS #71): a captured body replayed with fresh delivery ids is answered `duplicate` and not triaged again. Two consequences: a genuine GitHub redelivery that arrives with a new delivery id and an identical body within 24 h is also a duplicate (GitHub's manual "Redeliver" resends the same body); and the same body replayed after 24 h is accepted as new, where only the live-triage cost controls below limit what it can cost. The 300 s replay window covers Stripe only. This is inherent to GitHub's scheme.
- Live triage cost controls (`LLM_MODE=live`; DECISIONS #71). Before a signed delivery goes to Claude, the worst case of all three attempts is reserved under a daily cap kept in Postgres (`llm_spend`), for all workspaces together (`LLM_DAILY_CAP_USD`, default $5) and per workspace (`LLM_WORKSPACE_DAILY_CAP_USD`, $2), then settled down to the metered cost; and at most `LLM_RATE_LIMIT` (20) Claude calls per (workspace, provider) per `LLM_RATE_WINDOW_S` (60 s). Over a cap or the limit, or if Postgres or Redis cannot be reached, the delivery is not sent to Claude: it is filed `needs_human`, never put up for approval, and its note says why and what the rules alone suggest. Prices are kept per model id in code (`agent/spend.py` `PRICES`, Sonnet 5.5's list prices); an `ANTHROPIC_MODEL` with no row there is never called: every delivery goes to a human with a note saying the model is unpriced (DECISIONS #79). Add the model's row before switching to it. The Anthropic console's own spend limit (the owner's account) stays the hard backstop.
- Draft replies and evidence from Claude are checked before the gate (DECISIONS #74). Each evidence fact Claude cites must quote a value from the facts or diagnostics it was shown (a number, an identifier, a reason code, or a phrase of a value); unverifiable items are dropped and the confidence is set to low, so the verdict escalates. This is a heuristic: it shows a fact cites something the model saw, not that the claim is true, and text an attacker put in a signed payload is "something the model saw". A draft reply containing a link outside `REPLY_URL_ALLOWED_DOMAINS` (Stripe, GitHub, GitHub Status), or longer than 2,000 characters (cut to that), is flagged and never put up for approval; the link is left in place for the reviewer to see. A link is a URL with a scheme, a bare host name under any top-level label, a bare IPv4 or IPv6 address, or a defanged form (`evil[.]com`, `hxxp://`); the only dotted names let through end in a word that is not a top-level domain (an event action such as `invoice.paid`, a code file extension, a payload field such as `data.object.amount`), and an allowed domain matches exactly or as a parent domain (DECISIONS #80). A link obfuscated in other ways (spelled out, split across lines, homoglyphs) can still be missed. A reply that points the customer at your own receiver is flagged too unless its host is in the list: add it. A fresh free run of the frozen benchmark differs from the recorded one for this reason on case v2-085 with v1's replayed engine (same cause, escalated instead of approved): 1 of 520 rows in one run, 3 of 1,560 over the three recorded runs (DECISIONS #74). The recorded `claude_v2` runs keep no reply text, so their exposure to this cannot be checked. Any future UI must render drafts as plain text.
- Healthy deliveries are not triaged. Before the triage graph, the worker runs a rules check (`backend/src/p4desk/worker/healthy.py`): a delivery with a valid signature (which for Stripe includes the 300 s timestamp window) and none of the known failure signals (no upstream or simulated status >= 400, no unparseable simulated status, no payload `error`/`message`/`errors`/`detail`/`error_description`, no payload int `status`/`status_code` >= 400, no Retry-After, no exhausted rate limit, no missing OAuth scope, no `endpoint_url` to probe) gets the terminal status `healthy` and a two-event trace, and never reaches retrieval, the diagnostic tools or Claude. `GET /incidents` leaves `healthy` rows out by default (`?status=healthy` lists only them, `?include_healthy=true` lists everything). The check is a list of known signals (DECISIONS #58, #67), not proof of health: a failure it does not know about (an error-body shape not on the list, or a correctly delivered event the customer's handler silently mishandles) is filed as healthy and skips triage, where Claude, which reads the whole payload, might have escalated it. Provider event types (`invoice.payment_failed`) are not a signal. `HEALTHY_SHORT_CIRCUIT=0` (environment or `.env`) turns it off. The benchmark drives the graph directly, not the worker, so its results are unaffected.
- `GET /incidents` shows `root_cause` only once an incident is finalized; while it awaits approval, the detail route's `proposal` carries the draft.
- The diagnostic tools run as MCP stdio child processes, one long-lived child per server per worker (DECISIONS #61): started on a server's first call, reused by every later call (concurrent jobs share it), stopped at worker shutdown. A child that dies or a call that times out is discarded and the call retried once on a fresh child; concurrent calls that arrive while a child starts wait for that one start-up, and share one fresh child on a retry. `backend/scripts/measure_mcp_latency.py` times `DiagnosticsClient.call` 20 times per server per mode. On the Windows 11 dev machine (Python 3.12, Postgres in local Docker, a benchmark run and other work on the host), two runs on 8 Dec 2026: a fresh client's first call (spawn, initialize, call; roughly what every call cost before this change, which also timed the child's exit), `provider_inspector` p50 2,150 / 2,336 ms, p95 2,551 / 2,727 ms and `net_probe` p50 2,721 / 1,948 ms, p95 3,372 / 2,109 ms; later calls on the open session `provider_inspector` p50 15.7 / 17.6 ms, p95 39.1 / 77.6 ms and `net_probe` p50 1.8 / 2.2 ms, p95 2.4 / 2.4 ms. (Before the change, two runs gave per-call p50 1,756-1,891 ms and 1,361-1,460 ms on a less loaded host.) So a worker pays the start-up (about 2 s per server on this host, mostly importing `mcp`) once per server after it starts or after a child dies, not per delivery. The `net_probe` figure uses a URL the SSRF guard refuses before connecting, so a real probe adds DNS, TCP and TLS time. Linux under Compose was not measured. Start-up and each request have their own 20 s timeout, a failed attempt is retried once, and each call has one overall deadline (`MCP_CALL_DEADLINE_S`, default 30 s; DECISIONS #63) covering the wait for a start-up, the start-up, the request and the retry, so a stuck server holds a delivery for at most 30 s per server however many deliveries hit it at once (before #63, waiters queued behind each other's start-ups and could be held for minutes). Stopping the stuck child (about 2 s) happens in the background. Two stuck servers (60 s) plus a classifier that uses all three of its attempts can still reach the worker's 240 s triage timeout, which fails that job try and leaves it to arq's retry (or `failed` on the last try). DNS in the probe child runs on 8 dedicated threads; if resolver threads stuck on unresponsive nameservers fill them, the probe answers `dns_busy` at once instead of a misleading `dns_timeout` (DECISIONS #65). The children are no longer one-per-call, so one probe child serves many deliveries in turn; it still holds no app secrets.
- Three failure windows that earlier versions disclosed are closed, each with a test that failed before the fix (DECISIONS #60): the reconciler now clears a finished job's kept arq result before re-enqueueing, if that result records a success or a transient start error (at most 3 times per delivery per 24 h; any other failure, such as a job that killed its worker on every try, marks the row `failed`, DECISIONS #64), so a row left `triaging` by an API that died mid-decision is triaged again instead of marked `failed`, and a row whose job died at start no longer waits an hour; a database or Redis error while a job starts is an arq retry; and a job claims a row only if no `decision:{id}` lock is held and writes its result only if nothing touched the row since its claim, so a leftover or reconciler job can no longer put a row being decided back to `awaiting_approval`. What remains: that protection relies on the 60 s decision lock, so a resume that took longer than 60 s could still meet a job that started after the lock expired (a resume only runs the approval and `finalize` nodes, with no tool or model call); and a row whose arq job still exists when it is stuck in `triaging` for 6 minutes is still marked `failed` (the job, if it ever runs, can still move it on).
- The SSE trace needs an `Authorization: Bearer` header. A browser `EventSource` cannot send one, so a browser client has to use fetch streaming. Tokens are kept out of URLs on purpose.
- Compose needs `JWT_SECRET` (32+ characters) and `FERNET_KEY` in `.env`, which John sets himself; without them the API and the worker refuse to start. It also needs `POSTGRES_PASSWORD`, `REDIS_PASSWORD` and `INSPECTOR_DB_PASSWORD` (Compose refuses to start without them; `migrate` refuses the old default `p4`). An existing `pgdata` volume keeps the password it was created with: set `POSTGRES_PASSWORD` to that, or change it in Postgres first. Each container gets only the settings it needs (DECISIONS #75); the worker still receives `JWT_SECRET` and `FERNET_KEY`, because it refuses to start without them, though it uses neither.
- Tokens carry `iss`, `aud` and the user's `token_version`; `POST /api/v1/auth/logout` and `python -m p4desk.cli set-password` bump the version, which revokes every token of that user, on every device (DECISIONS #73). There are no refresh tokens: a stolen token that is not revoked works for its TTL (`JWT_TTL_S`, 3,600 s). An SSE stream already open when the user logs out keeps running until it ends (at most 300 s). Each user may hold 5 open streams (`SSE_MAX_STREAMS_PER_USER`).
- The provider-inspector child connects as a role that can only `SELECT webhook_deliveries` (`INSPECTOR_DATABASE_URL`, created by `python -m p4desk.cli ensure-inspector-role`, which Compose's `migrate` runs) and never reads `.env` (DECISIONS #75). Outside `APP_ENV=dev`/`test` without that URL, the inspector is off and its evidence is missing from every triage; it never falls back to the application's read-write role there. `/docs`, `/redoc` and `/openapi.json` are served only with `APP_ENV=dev` or `test`. The probe connects only to ports 80, 443, 8080 and 8443 (`NET_PROBE_ALLOWED_PORTS`). Every response carries `nosniff`, a deny-all CSP with `frame-ancestors 'none'`, `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer`, and every `/api/` response `Cache-Control: no-store`.
- The fastembed model is downloaded on first use from the Hugging Face hub, at whatever revision is current then: fastembed 0.9.1 has no revision parameter (it asks the hub for the latest commit). The download is cached in the `fastembed-cache` volume; set `HF_HUB_OFFLINE=1` once the cache is filled and vetted, and fastembed then loads only the cached files. Base images are pinned by digest.
- Langfuse is optional and off by default; its Compose profile has never been started.
- One provider enum (`stripe`, `github`). Benchmark cases from v1's demo API or with no delivery are mirrored under a documented fallback provider (`github`).
- No v2 UI; the API is the product surface for now.
