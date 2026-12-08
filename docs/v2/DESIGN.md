# p4-integration-desk v2: design rulings

Written 7 Dec 2026, before the plan. `V2-RULES.md` wins over this file, and this file wins over `BLUEPRINT.md` where they differ.
Format: **Ruling:** what. Why. Cost if wrong.

Facts checked with Context7 on 7 Dec 2026: fastembed model list, Langfuse self-hosting requirements, LangGraph
`AsyncPostgresSaver` and `interrupt`/`Command(resume=...)`, ARQ `_job_id` uniqueness and `Worker(burst=True)`.

## 1. Layout: add `backend/` beside `desk/`, don't move v1
- **Ruling:** v2 lives in `backend/` with its own `pyproject.toml`, and its code in `backend/src/p4desk/` with the sub-packages from the blueprint (`core/`, `db/`, `rag/`, `mcp_servers/`, `agent/`, `worker/`, `api/v1/`). `desk/`, `evals/`, `site/`, `start.py` and the v1 tests stay exactly where they are, and all 327 v1 tests remain a standing gate.
- **Why:** moving `desk/` breaks the `engine.zip` byte-parity test, the Pyodide parity test, `start.py`, `scripts/check_install.py` and the README checks, all of which keep the live v1 demo honest. The blueprint asks for v1 paths to keep working until v2 replaces them. The extra `p4desk` package level avoids top-level module names like `core` and `db` that clash with other packages.
- **Cost if wrong:** two code trees for a while. Folding `desk/` into `backend/` later is a mechanical move.

## 2. Python and tooling
- **Ruling:** v2 uses Python 3.12 (as the blueprint and CI say) in its own uv environment, `backend/.venv`. v1's `.venv` (3.13) is left alone. ruff and mypy are configured for, and gate, `backend/src` and `backend/tests` only. v1 never had them configured, and retro-fitting them is not part of this upgrade.
- **Why:** a separate environment can't break the v1 one-command start.
- **Cost if wrong:** low. A later pass can extend ruff/mypy to `desk/`.

## 3. Database and drivers
- **Ruling:**
  - PostgreSQL 16 with pgvector, using the `pgvector/pgvector:pg16` image.
  - App tables use async SQLAlchemy 2.0 with `asyncpg`, and Alembic owns their schema.
  - The LangGraph checkpointer uses `psycopg` 3, which `langgraph-checkpoint-postgres` requires, and creates its own tables with `.setup()`. Alembic does not manage those tables.
  - On Windows, the tests switch to the selector event loop, because psycopg's async mode does not run on the Proactor loop. In Compose and CI everything runs on Linux.
- **Why:** these are the standard driver for each library. The two drivers share one database but not one pool.
- **Cost if wrong:** one extra connection pool. Switching the app to psycopg later is a URL change.
- **Amendment (Task 2, R1):** schema additions beyond the blueprint: `webhook_deliveries.signature_reason` (nullable TEXT), `runbook_chunks.cause`, `incident_resolutions.escalation_note` and `incident_resolutions.decision`.

## 4. Embedding model and dimension
- **Ruling:** `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` through fastembed (ONNX, CPU, no torch). Dimension **384**, so the column is `VECTOR(384)`. Tests and CI use a deterministic 384-dim hashing embedder (`FakeEmbedder`), so CI downloads nothing. Compose and the benchmark use the real model.
- **Why:** the benchmark is 81 EN and 49 DE cases, so the model has to be multilingual. Per fastembed's model list, this model covers about 50 languages, is apache-2.0 and is 0.22 GB. `bge-small-en` is English-only. `multilingual-e5-large` and `paraphrase-multilingual-mpnet` are 1 GB or more with 768/1024 dims, which is too heavy for a free laptop demo. Its 128-token limit is acceptable because runbook chunks are kept short (about 80–110 words).
- **Cost if wrong:** re-embed and change the column dimension with one Alembic migration. The corpus is small, so re-ingesting takes seconds.

## 5. Langfuse: optional, off by default
- **Ruling:** tracing goes through the Langfuse SDK only when `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_HOST` are set. Otherwise a no-op tracer is used and `correlation_id` goes to the structlog JSON logs. The self-hosted stack is an opt-in Compose profile (`--profile langfuse`). It is not part of the default `docker compose up`.
- **Why:** the Langfuse docs list minimum requirements for self-hosting v3: web and worker containers (2 CPU / 4 GiB each), Postgres, Redis, ClickHouse (2 CPU / 8 GiB) and S3/MinIO. That is roughly 25 GiB on paper, too much for the default demo on a laptop. Cloud has a free tier but needs John's account, so it waits on him.
- **Cost if wrong:** none for correctness, since traces are an add-on. Switching it on is three env vars.
- **Amendment (Task 12):** the `langfuse` Compose profile pins the v3 images (`langfuse/langfuse:3`, `langfuse/langfuse-worker:3`), while the current Langfuse docs show v4. The MinIO tag in that profile (`quay.io/minio/minio:RELEASE.2025-04-22T22-12-26Z`) was not verified: Docker Hub's `minio/minio` could not be pulled in Task 4. The profile has never been started. Before anyone uses it: check the v4 self-host docs, re-pin, and start it once.

## 6. Queue
- **Ruling:**
  - Redis 7 + ARQ.
  - The gateway dedups with `SET key NX EX 86400` on `dedup:{workspace}:{provider}:{delivery_id}`. Postgres keeps `UNIQUE(workspace_id, external_delivery_id)` as a second guard.
  - The job is enqueued with `_job_id=delivery uuid`, so a double enqueue is a no-op.
  - The worker is a Linux container (`arq p4desk.worker.arq_worker.WorkerSettings`). Tests run the worker in-process with `Worker(burst=True)`.
- **Why:**
  - SETNX answers a provider retry storm without touching Postgres.
  - The unique key still holds if Redis is flushed.
  - ARQ's worker relies on Unix signal handlers, so it runs in the container.
- **Cost if wrong:** a duplicate could slip through only if Redis is flushed and the DB insert races, and the unique key catches that case.

## 7. Confidence gate
- **Ruling:** v1 engines return `low | medium | high`. v2 maps these to floats `0.4 / 0.7 / 0.9`. Any diagnosis below **0.80**, and every `needs_human`, goes to `escalated` (a human must look). Only `high` can reach `awaiting_approval` with a drafted reply. Nothing is ever sent without an approval, either way.
- **Why:** the blueprint gate is a float threshold, and v1's levels are what the engines actually produce. Inventing finer scores would be false precision.
- **Cost if wrong:** the escalation rate changes. The benchmark reports engine accuracy and gate behaviour separately, so a bad mapping is visible, not hidden.
- **Amended 8 Dec 2026 (§19):** the production Claude classifier's verdicts approve at `medium` (0.70); every other classifier keeps 0.80, and a `wrong_endpoint` resting only on a GitHub API 404 never auto-approves.

## 8. How v1 benchmark cases map to v2
- **Ruling:**
  - `evals/cases.jsonl` and `evals/split.json` stay byte-identical to tag `v1.0`, and a test checks this: same 130 cases (81 EN / 49 DE), same scenario split (61 dev / 69 held-out).
  - `backend/benchmarks/run_benchmark.py` builds each case's scenario with v1's existing builder in `evals/run.py`, which sends real signed requests into a throwaway v1 app. It then runs the case through the **v2 LangGraph triage graph**: extract, hybrid-RAG retrieval, read-only diagnostics, classifier engine, confidence gate. It stops at the approval interrupt, because no human approves inside a benchmark.
  - Results go to `backend/benchmarks/results/`. `evals/results/latest.json` is never rewritten, because the showcase test and the stash depend on it.
  - Reported per engine and per split, 3 runs:
    - root-cause accuracy of the engine's verdict, same grader as v1;
    - gate outcome: escalated or auto-drafted, and precision of the auto-drafted ones;
    - RAG hit@3: does a chunk from the correct cause's runbook appear in the top 3;
    - latency.
- **Why:** the cases' setup steps are written against v1's receiver and SQLite store. Re-expressing them for v2's schema would rewrite the benchmark, which the rules forbid.
- **Cost if wrong:** the v2 number measures the v2 graph on top of v1's data layer, not v2's Postgres store. The README says so in one line.

## 9. Claude in the benchmark: replay is parity only, live v2 needs John
- **Ruling:**
  - The v2 graph can run the v1 Claude engine unchanged. Its recorded v1 cassettes then replay. That is reported only as a **v1-parity regression check**, never as a v2 number.
  - The v2 Claude variant (`claude_v2`) adds the RAG chunks to the prompt, so its cassette key differs and it needs a live run.
  - Estimate: v1 cost $0.019/incident, so 130 × 3 runs ≈ $7.40, about $2.50 per run. That is over the $2-per-run stop, so it waits for John's OK.
  - Until then `README-v2.md` says "Claude v2: not yet measured". The cassette key is never loosened to make old recordings replay.
  - Before any held-out live call, cases, split and prompts get a freeze commit, as v1 did with `f9255bb`.
- **Why:** honesty rules. A replayed v1 answer is not a v2 measurement.
- **Cost if wrong:** none. It only delays a number.

## 10. Runbook corpus (RAG)
- **Ruling:**
  - The corpus is short own-words runbook notes, one per root cause and provider (signature, timestamp, OAuth/401, scopes/403, 429, timeout, payload, 404, duplicates, handler error), built from v1's `desk/provider_docs/` plus new notes.
  - Synthetic post-mortems are labelled "synthetic" in their title.
  - Nothing is written from held-out scenarios: the notes describe causes, not cases.
  - Hybrid search: pgvector cosine top-k and `ts_rank` over a `simple`-config tsvector, fused with Reciprocal Rank Fusion (k=60).
- **Why:** the `simple` config keeps exact tokens such as `invalid_grant`, `401` and `X-Hub-Signature-256` unstemmed and works for EN and DE alike, which is the reason the blueprint asks for RRF.
- **Cost if wrong:** retrieval quality only. The hit@3 metric exposes it.

## 11. MCP diagnostic servers
- **Ruling:** two read-only stdio servers built with the official `mcp` SDK (FastMCP):
  - `net_probe_server`: DNS + TLS + HEAD probe. Every resolved IP is checked against the SSRF blocklist (10/8, 172.16/12, 192.168/16, 127/8, 169.254/16, ::1, fc00::/7, plus 0.0.0.0/8, 100.64/10, ::ffff-mapped forms) **after** DNS resolution. The connection is pinned to the checked IP, and redirects are not followed.
  - `provider_inspector_server`: reads stored delivery headers to report rate-limit headers, `Retry-After`, OAuth scope headers and signature-header presence.
  - Neither server can write. Neither returns the injected fault's name, a demo-fault header or a token name: the no-leak test is extended to both.
  - The agent calls them through an MCP client session (production: `DiagnosticsClient`, one long-lived stdio child process per server since DECISIONS #61, one per call before; tests and the benchmark: `InProcessDiagnostics`, the same core functions in-process).
- **Why:** this is the leak class that withdrew v1's 96%, and SSRF is the classic risk of a probe tool.
- **Cost if wrong:** a leak would inflate scores. The test is the guard.

## 12. Scope for this upgrade
- **In (the 6 steps plus what they need):**
  - Compose with api, arq-worker, postgres+pgvector and redis;
  - Alembic schema from the blueprint;
  - `POST /api/v1/webhooks/{provider}/{workspace_id}`: HMAC + ≤300 s timestamp check (Stripe; GitHub signatures carry no timestamp), SETNX dedup, 202;
  - ARQ worker running the LangGraph graph with `AsyncPostgresSaver` and an `interrupt()` before approval;
  - `POST /api/v1/incidents/{id}/decision`: PyJWT with roles admin/engineer/viewer; viewer cannot decide;
  - `GET /api/v1/incidents/{id}/stream`: SSE of node transitions;
  - `POST /api/v1/demo/break-it` with the 4 blueprint failures;
  - hybrid RRF retrieval, the two MCP servers, structlog JSON with `correlation_id`;
  - optional Langfuse, tenacity retries on LLM calls, the benchmark.
- **Minimal:** the incident inbox is a small React + TypeScript + Tailwind (Vite) page that lists incidents, shows the SSE trace and sends a decision. It is built only if time remains after the 6 steps. Until then the v1 Jinja UI stays the demo UI.
- **Deferred (listed in the final report):**
  - Slack approvals: needs John's Slack app;
  - LiteLLM fallback: optional and off, so not built;
  - hosting: costs money or needs accounts;
  - Langfuse cloud: John's account;
  - live Claude v2 run: John's OK on spend.
- **Why:** the done-gate is the 6-step sequence. Everything else is named instead of silently dropped.

## 13. Repo housekeeping
- **Ruling:**
  - The rules mention `docs/DECISIONS.md`, but this repo keeps `DECISIONS.md` at the root, so v2 entries are appended there, continuing at #37.
  - Learning exercises go in `learning/exNN_<topic>.py` with failing tests in `learning/tests/`. They are excluded from CI and from backend pytest via `testpaths`.
  - A spend ledger is kept in `docs/v2/SPEND.md`. Current total: $0.00.
- **Why:** one decisions log, and no build blocked by exercises.
- **Cost if wrong:** none.

## 14. Amendments from the build (rulings R2–R19, recorded in Task 12)
Format as above, shortened. R1 is in §3.
- **R2:** the extract node uses `upstream_status = payload.simulated_response_status or http_status`. `http_status` stays our own ack code; break-it's simulated 403/429 live in the payload, labelled simulated. Cost: one indirection.
- **R3, R6:** the backend pins fastapi, httpx, anthropic and mcp exactly as v1 does, plus Jinja2, python-multipart and itsdangerous, so v1 imports inside the benchmark. All other exact pins live in `backend/uv.lock`. Cost: v2 is tied to v1's pins until both move together.
- **R4:** the docs test checks only percentages between the `v2-measured` markers in `README-v2.md` against the results JSON; v1 figures quoted for comparison sit outside. Cost: none.
- **R5:** Windows Application Control blocks uv's exe shims, so tools run as `uv run python -m pytest|ruff|mypy`.
- **R7–R9 (gateway):** `processing_ms` runs through the enqueue. Invalid-signature deliveries never claim the dedup key or the real external id (stored as `unverified:{id}:{uuid}`). If the enqueue fails, the row and the dedup key are deleted and the gateway answers 503, so the provider's retry succeeds. Cost: an extra delete path.
- **R10:** a worker cron re-enqueues deliveries still `queued` after 60 s (same job id, idempotent). This closes the "row committed, job lost" hole.
- **R11, R12:** the ack-latency test is `@pytest.mark.perf` and deselected by default. Tests can reuse long-lived Postgres/Redis containers through `P4_TEST_*` URLs instead of testcontainers.
- **R13:** `webhook_deliveries.updated_at` (migration 0002) is updated on every status change. The reconciler uses it to recover stale `triaging` rows.
- **R14:** provider-inspector output has `upstream_status` and `ack_status` and no `http_status`. Diagnostics errors are `{"error": "tool_error", "error_type": ...}`.
- **R15:** `llm_mode=live` with a key selects Claude. `replay` falls back to the rules classifier, because no v2 cassettes exist.
- **R16:** a verdict's evidence must cite a tool that ran without error. A non-`needs_human` verdict with no grounded evidence becomes `needs_human`/low.
- **R17:** after a failed resume, the row goes back to `awaiting_approval` only if the graph still has a pending interrupt. Otherwise it converges through `run_triage` or is marked failed.
- **R18, R19:** the full benchmark ran against the long-lived test Postgres in a separate `p4bench` database, not Compose. `claude_v1_replay` runs in replay mode only: `ANTHROPIC_API_KEY` is unset and a missing cassette would be an error row. There were 0 error rows.
- **§8 deviations (Task 11):**
  - 65 of 130 cases have no v1 delivery, and the provider enum has only stripe and github. So each case gets one mirrored row under a documented rule, fixed before any result: demo-API, unknown and no-delivery cases use `github` as a fallback provider, and pasted text becomes `payload.message`.
  - v1 evidence is relabelled `delivery`, so R16 never fires for v1 engines in the benchmark. Only unit tests cover it.
  - Cost: retrieval for the 28 scored cases with neither a delivery nor text (38 cases have `mirror_kind` none; the other 10 are `needs_human` and not scored) is near-blind (8 of 28 hits), and the README says so.
- **§11 SSRF list (as built):** wider than written above. It also blocks 198.18.0.0/15, 255.255.255.255, multicast, reserved and unspecified addresses, fe80::/10, ::/128, and IPv4 addresses embedded in IPv6 (mapped, compatible, NAT64 64:ff9b::/96 and 64:ff9b:1::/48).
- **§12 scope (as built):** the React inbox was not built, so v2 is API-only. The SSE route needs a Bearer header, so a browser client must use fetch streaming rather than `EventSource`.
- **Runbook edit after measurement (Task 12):** in `runbooks/rate_limited.md`, the claim that an immediate retry "makes the limit window longer" became a hedged sentence. This changed the corpus after the 7 Dec benchmark run. The full benchmark was re-run on 8 Dec 2026 with the same settings (fastembed, 3 runs × 4 engines): all 1,560 of 1,560 rows were identical to the committed 7 Dec results on predicted cause, confidence, route, rag_hit_at_3 and correct. The committed JSON stands; the re-run's JSON was not committed.

## 15. Final review fix wave (8 Dec 2026)
Format as above, shortened.
- **I-2, MCP in production:** `default_deps` (worker and API) wires `DiagnosticsClient`, so the net probe runs in a child process with the MCP SDK's allow-listed environment (no DB URL, no `FERNET_KEY`, no API key), and the inspector child gets only `DATABASE_URL`. Checked inside the built image with the current `src` mounted: both children start under `/app/.venv/bin/python`, the probe blocks `127.0.0.1`, the inspector reads the database. Cost: one Python start per tool call (unmeasured in the worker; measured and reduced to one start per server per worker in §20, DECISIONS #61).
- **I-3, approver view:** while an incident awaits approval, `GET /incidents/{id}` returns `proposal`, read from the checkpointed thread through the runner and built by the same `resolution_fields()` that `finalize` writes. No provisional row is written, so the graph and the benchmark are unchanged. Cost: the list route shows `root_cause` only after finalize.
- **I-4, unsigned deliveries:** `extract` drops a payload `endpoint_url` when the signature failed (`endpoint_url_skipped: unsigned`), and production wraps every classifier in `UnsignedUsesRules`, so an unsigned delivery gets the deterministic rules verdict with a note, never a Claude call. The wrapper sits in `default_deps`, not in the graph, so the benchmark's v1 engines are untouched.
- **I-5, logs:** `configure_logging()` runs at API and worker startup (structlog JSON). The gateway passes its correlation id as the job's second argument; the worker binds it and the runner seeds a new thread with it (a thread's stored id still wins). Reconciler re-enqueues carry no id, so those threads get a fresh one.
- **M-1, secrets:** outside `APP_ENV=test`, the API lifespan and the worker's `on_startup` refuse to start when `JWT_SECRET` is the public default or under 32 characters, or `FERNET_KEY` is missing. `/healthz` reports `config`. John sets both in `.env` himself.
- **M-5:** a decision whose failed resume converges back to `awaiting_approval` answers 500 `resume_failed` (decision not applied), never 200.
- **M-8:** `FastEmbedder` loads its model under a lock.
- **Benchmark guard:** `--embedder fake` needs an explicit `--database-url`, or a default database whose name contains "test" or "bench", because ingest replaces every runbook chunk.
- **Disclosed, not changed (README Limitations):**
  - I-6: every healthy delivery ends `needs_human`/low and is escalated. Short-circuiting healthy deliveries is John's product call.
  - M-2: if the API dies mid-decision, the reconciler can mark the incident `failed` while arq still holds the finished job's result (3,600 s), and a `failed` incident cannot be decided.
  - M-3: a DB error at job start, before the retry handling, leaves the row `queued` for about an hour.
  - M-4: a late leftover or reconciler job during a decision can flip the row back to `awaiting_approval`; only the 60 s decision lock covers that window.
  - M-6: GitHub signatures carry no timestamp, so the 300 s replay window is Stripe-only.
  - M-7 (fixed 8 Dec 2026, DECISIONS #55): `webhook_deliveries.langfuse_trace_id` is now written from the top-level `triage` span when tracing is on.

## 16. Live claude_v2 engine (8 Dec 2026, after John's "Ok spend")
- **Ruling:** request shape for `claude-sonnet-5-5`: `tool_choice` auto with a `strict` `submit_diagnosis` tool (forced
  tool choice is a 400 on this model), no `thinking` (adaptive), no sampling params, `output_config.effort` **low**,
  fixed before the first paid call and not tuned afterwards. The server-side `fallbacks` parameter stays off.
- **Why:** classification over a short structured prompt; fallbacks would switch model and price mid-run and hide
  refusals, which are recorded as error rows instead.
- **Cost if wrong:** a lower-effort accuracy than the model can reach; changing effort is a new, separately labelled run.
- **Ruling:** the benchmark wires `claude_v2` like production (`UnsignedUsesRules`, `InProcessDiagnostics` over the
  mirrored row only), with a usage-priced hard cap (`--max-cost-usd`, default 0) checked before every attempt.
- **Ruling (controller, 8 Dec):** each benchmark case gets its own workspace (fixed in `2a9caff`). Before that, all
  cases of one run shared one workspace, so the inspector's `last_valid_delivery_at` showed the previous benchmark
  case's delivery time: order-dependent input, not a fact about the case, and seen only by `claude_v2`.
- **Superseded:** `backend/benchmarks/results/2026-12-08-claude_v2-run1.json` ($1.270026) ran with that leak. It is
  kept, carries a top-level `superseded` field and is never cited; the docs test refuses superseded files.
  v1 engines never call the inspector: a free 20-case, 4-engine check after the fix matched the 7 Dec rows 80/80.
- **Cost if wrong:** none for the v1 engines; run 1's money is spent on a number that is not used.
- **Measured (8 Dec, after the fix):** 3 clean runs, `backend/benchmarks/results/2026-12-08-claude_v2-3runs.json`,
  $3.757476, 348 calls, 0 errors. Accuracy 47.2% on all 130 (runs 46.9–47.7%), 55.6% on the 69 held-out
  (runs 55.1–56.5%, CI 43.9–66.7%). Auto-approve 8.7% held-out, precision 100%.
- **Reading:** claude_v2 abstains. In each run it answered `needs_human` on about 86 of 130 cases (19 are labelled
  that); 67–68 of its 68–69 wrong answers are that abstention, and when it named a cause it was right 43 of 44
  (run 3: 44 of 45). v1's Claude (91.8% held-out, different prompt, no RAG, its own tools) is not comparable to this
  as a v2 regression test. The abstentions are the model's own answers (run 1: all 86 came back from Claude as
  `needs_human`; the R16 evidence rule converted none). Nothing was tuned after seeing the numbers.
- **Cause (per-case evidence, run 1, no extra spend): two parts.** Run 1 had 69 wrong answers, 68 of them
  `needs_human`. 116 of 116 calls returned a valid `submit_diagnosis`, so it is not a format or scoring mismatch.
  By what the mirrored v2 row gave the model:

  | wrong abstentions (68) | what the row held |
  |---|---|
  | 28 | nothing: no delivery and no pasted text (`mirror_kind` none) |
  | 24 | a webhook row, for the four receiver-side labels (handler timeout 5, handler error 6, duplicate 6, payload schema 7) |
  | 16 | pasted error text (11) or an API-call record (5) |

  1. **Harness gap (52 of 68).** The v1 engines (offline, claude_v1_replay) read v1's own delivery store with v1
     tools; claude_v2 sees only the one mirrored v2 row, and the mirror rule (fixed before any result) copies no v1
     response body, job error or delivery history. For the first two rows of the table the evidence the label rests
     on is not in what claude_v2 is given. Per label, the four receiver-side causes:

     | label (cases) | claude_v2 correct / abstained | offline correct | v1 replay correct |
     |---|---|---|---|
     | handler_timeout (11) | 0 / 11 | 5 | 8 |
     | duplicate_delivery (11) | 1 / 10 | 6 | 11 |
     | handler_error (11) | 2 / 9 | 6 | 9 |
     | payload_schema_changed (11) | 2 / 9 | 7 | 9 |
     | the other 7 labels (86) | 56 / 47 (18 of them correctly `needs_human`) | 70 | 83 |

  2. **The model or prompt (16 of 68).** These rows had usable text, and it reaches the model (`error_summary`, the
     first 300 masked characters of the pasted text). Example: v2-055's pasted text is a Java stack trace starting
     `HttpClientErrorException$TooManyRequests: 429 Too Many Requests`, labelled `rate_limited`; claude_v2 answered
     `needs_human`. Not isolated: the prompt (`prompts/diagnose_v2.md`) is written for "one webhook delivery" and
     names delivery facts and tools as the evidence sources, effort is `low`, and confidence needs two agreeing facts
     for `high`. Any of these could drive it; testing them is a new paid run.

  So the headline number mixes a harness limit with a real model/prompt weakness on pasted-text incidents. A
  like-for-like comparison needs the mirror (or v2's own store) to carry job and history facts, which changes a
  rule fixed before results and would be a new, separately labelled paid run that needs the owner's approval.
- **Cap record:** the 3-run file predates the I-1 fix (`cfa41f2`), so its `cost.cap_usd` (6.005734) is the cap in
  force at the end of run 3, not the request. The run was started with `--max-cost-usd 6.20 --max-cost-usd-per-run
  3.50` (commit e889c32 message, SPEND.md).

## 17. Fair-evidence rerun of claude_v2 (8 Dec 2026, John approved in writing)
- **What changed (two things at once, so the gain cannot be split between them):** `--mirror v2` (`2f73805`) gives
  claude_v2 what v1's own read-only tools return for the incident (job state and last error, response body,
  replay link, payload-schema check, recent problem deliveries) plus the customer message and full pasted text, as
  `receiver_records`; and one prompt edit (`d4b40ea`, tightened in `1c8016b`) derived from dev rows only: commit to a
  cause when one fact names it, medium confidence; repeated copies of a fact and customer text never make `high`.
  The default (`--mirror v1`) is unchanged apart from the prompt; a free check reproduced 180 of 180 comparisons.
- **Exception to two standing rules, approved by John in writing:** the mirror rule was fixed before results, and the
  prompt was edited after a measured result. The diagnosis in §16 looked at all 130 run-1 rows, held-out included,
  so the new held-out number is **post hoc**, not a clean held-out result.
- **Measured:** `backend/benchmarks/results/2026-12-08-claude_v2-mirror2-3runs.json`, $4.589612, 348 calls, 0 errors.
  Held-out 97.1% (runs 95.7–98.6%, CI 90.0–99.2%); all 130: 96.4% (CI 91.6–98.5%). Gate: 13, 13 and 14 held-out
  auto-approvals (19.3%), all correct; 79 approvals over all runs and cases, none wrong.
- **Checks on the jump (free, per-case rows; counts are case-runs, 3 per case):**
  - Label word in the evidence: in 35 of 130 cases the receiver records contain the label's own word (a real
    receiver error code such as a response body naming the signature failure; v1 engines see the same). Held-out
    accuracy is 96.1% with it (49/51) and 97.4% without it (152/156), so the gain does not come from those cases.
  - By evidence kind, held-out: webhook 84/84, API call 24/24, pasted text 41/42 (v1 replay 28/42), no delivery and
    no text 52/57 (v1 replay 57/57: the one stratum where it trails).
  - No-delivery cases: claude_v2 sees recent problem deliveries for all three providers (up to 9 tool reads), more
    than v1 Claude, which chose its own provider within 5 tool calls. It does not depend on the label; disclosed.
- **Limits:** v2's own gateway does not record job state, response bodies, customer messages or pasted text, so this
  measures the classifier given v1-style receiver records, not what v2 production sees today. Effort `low`, model
  `claude-sonnet-5-5`, prompt sha256 `b6ba5be8...` (recorded in the results file).


## 18. claude_v2 on the semi-synthetic benchmark (8 Dec 2026, John approved in writing)
- **Setup:** p4-semisynth-v1 (DECISIONS #50; 300 cases, 140 dev / 160 held-out, split by source unit), `--mirror v2`,
  the §17 prompt (sha256 `b6ba5be8...`) unchanged, 3 runs, cap $13 total / $4.33 per run. Prompt, mirror and cases
  were all frozen before this run, so this is a clean held-out measurement.
- **Measured:** `backend/benchmarks/results/2026-12-08-semisynth-claude_v2-3runs.json` (`complete: false`,
  `aborted_at_cap: true`). Runs 1 and 2 finished with 0 errors: held-out 155/160 (96.9%) and 154/160 (96.3%); all
  300: 97.3% and 97.0%. Run 3 hit a network outage on ss-0247..ss-0259 (41 failed attempts; 13 cases scored as
  errors, all escalated), and because the meter books each failed attempt at its worst-case estimate, the per-run cap
  stopped it after 259 of 300 cases (131/143 held-out with errors scored wrong; 131/135 without them, not used as a
  result). The file's own aggregate is 94.9% held-out.
- **Gate:** 45, 44 and 43 held-out auto-approvals; 271 over all runs and cases, none wrong.
- **Misses (23 non-error case-runs):** 14 GitHub REST errors labelled `needs_human` were named `wrong_endpoint`
  (sources users, dependency-graph, secret-scanning, agent-merge, activity); 8 pasted signature mismatches and 1
  pasted stale timestamp were escalated as `needs_human`. All 23 were escalated, none auto-approved.
- **Free engines on the same held-out 160:** offline 79.4% (CI 72.5–84.9%), lookup 76.9%, baseline 53.1%.
- **Cost:** $10.800155 metered (upper bound; $1.63 of it is worst-case bookings on the error rows); about $9.08 from
  token counts. A clean run 3 would cost about $3.25 and needs John's typed OK.
- **Clean rerun of run 3 (John typed "Yes please"):** `backend/benchmarks/results/2026-12-08-semisynth-claude_v2-run3-rerun.json`,
  same cases, payloads, prompt, mirror, model and effort (checked by a docs test); 300 cases, 253 calls, 0 errors,
  $3.248612. Held-out 154/160 (96.3%), all 300: 97.0%; 48 held-out and 98 total auto-approvals, none wrong. The
  three complete runs are 155, 154 and 154 of 160 held-out. The partial run 3 stays in the first file.
- **Auto-approve rate (dev rows only, both datasets):** escalation is mostly over-abstention, not correct caution.
  On semi-synthetic dev (3 runs, non-error), 252 of 391 case-runs escalated; 221 of them named a cause at medium
  (0.7, under the 0.80 gate) and 216 of those were correct. On the 130-case fair-evidence dev rows, 115 of 115 such
  escalations were correct. Raising the approval rate means either a lower gate or a prompt that grants `high`
  more often; both trade the zero-wrong-approval record for volume, need new held-out cases (the current held-out
  rows have been read) and a paid run, and need the owner's approval. Nothing was changed.

## 19. Calibrated confidence gate (8 Dec 2026; DECISIONS #56-#57)
- **Problem:** at one 0.80 bar for every classifier, claude_v2 auto-approved about a third of dev case-runs while
  being right about 97% of the time; most escalations were correct `medium` answers (§18).
- **Ruling 1, threshold per classifier:** a verdict stamped `classified_by = "claude"` approves at
  `LLM_CONFIDENCE_THRESHOLD` (default 0.70, so `medium` approves); everything else stays at `CONFIDENCE_THRESHOLD`
  (0.80): the rules, unsigned deliveries (answered by the rules inside `UnsignedUsesRules`), Claude's own failure
  verdicts (refusal, API error, no tool call; all `needs_human` anyway), and the benchmark-only v1 engines. The
  stamp is added in code by `ClaudeClassifier` on its success path after normalisation, so model output cannot set
  it; `nodes.classify` moves it into the state (`classified_by`), and the verdict keeps its five keys.
  `needs_human` still always escalates.
- **Ruling 2, GitHub API 404 rule (every classifier):** GitHub's REST API answers 404, not 403, for resources the
  token cannot see, so a 404 from a GitHub API call cannot separate a wrong URL from missing access or a private
  resource. `wrong_endpoint` is never auto-approved when the delivery is provider `github`, its upstream status is
  404, and it carries no `x-github-event` header (GitHub sends one on every webhook delivery; a webhook that got a 404
  is the receiver's 404, where the rule does not apply). It reads delivery facts only: which tool a verdict cites
  is the classifier's choice, so citations never lift it. The gate escalates and prepends an escalation note
  saying why. Hardened after the measured run (DECISIONS #66, §20), stricter only: a webhook needs the event
  header, a GitHub signature header and a `GitHub-Hookshot/` user agent; an unparseable simulated status or
  GitHub's 404 error body also counts as a possible 404.
- **How it was chosen (dev rows only):** `backend/benchmarks/gate_replay.py` re-applies a gate variant to the rows
  of a results file offline. It refuses `--split heldout` or `all` without `--post-hoc` and labels such output
  "POST HOC". Dev, case-runs pooled over runs (auto-approve rate / precision of auto-approved):

  | results file (dev rows) | old gate | threshold only | threshold + 404 rule |
  |---|---|---|---|
  | semisynth claude_v2 3-runs (n=396) | 139 (35.1%) / 100% | 329 (83.1%) / 98.5% (5 wrong) | 324 (81.8%) / 100% |
  | semisynth claude_v2 run-3 rerun (n=140) | 50 (35.7%) / 100% | 118 (84.3%) / 98.3% (2 wrong) | 116 (82.9%) / 100% |
  | 130-case fair-evidence claude_v2 (n=183) | 39 (21.3%) / 100% | 145 (79.2%) / 100% | 145 (79.2%) / 100% |
  | free engines, both datasets | unchanged | unchanged | unchanged |

  All 7 wrong approvals under "threshold only" were `needs_human` cases (recipe `nh_gh_api_404`) answered
  `wrong_endpoint` at `medium`; the 404 rule removes exactly those. Free engines do not get the lower bar: on
  semi-synthetic dev, baseline's `medium` cause answers are 75% correct (216/288) and offline's 85% (33/39).
  The replay's 404 condition is a proxy (`mirror_kind == "api_call"` plus the case file's status), checked against
  the real delivery facts of the dev cases: GitHub webhooks carry `x-github-event` and a signature header; the
  `nh_gh_api_404` API calls carry neither.
- **Not measured:** no held-out number exists for this gate. The current held-out rows were read before it was
  designed, so a post-hoc replay on them is not a held-out measurement; a fair one needs fresh held-out cases and
  a paid claude_v2 run (the owner's approval). The calibration holds for this model (`claude-sonnet-5-5`), effort and
  `diagnose_v2.md` prompt; a change to any of them means re-checking dev rows before trusting `medium`.
- **Benchmark:** `run_benchmark` builds `GraphDeps` without thresholds, so it uses the dataclass defaults (0.80 /
  0.70) and its `route` column follows the new gate. Since commit 6f39f5d its results header records
  `llm_confidence_threshold` (0.70) next to `confidence_threshold` (0.80).

## 20. Operations fixes (8 Dec 2026; DECISIONS #58 onward)
- **Healthy-delivery short-circuit (DECISIONS #58):** `triage_delivery` loads the row and, only while it is
  `queued`, runs `worker/healthy.py:delivery_failure_signals`, a list of known failure signals (a deny-list, not
  proof of health). No known signal means a compare-and-set `queued ->
  healthy`, two trace events (`healthy_check`, then `finalize` with `status=healthy` so an SSE viewer stops) and
  return; the graph never runs, so no embedding, no MCP child process and no Claude call. The signals reuse the
  graph's own helpers read-only (`nodes.as_status`, `nodes.error_summary`) and mirror what `extract`, the provider
  inspector and the rules classifier act on: invalid signature or a reason other than `ok` (Stripe's timestamp
  window is part of verification), upstream/simulated status >= 400, a `simulated_response_status` that is not a
  status, payload `error`/`message`, and (DECISIONS #67) a non-empty payload `errors`/`detail`/`error_description`
  or a payload int `status`/`status_code` >= 400, `Retry-After`, `x-ratelimit-remaining: 0`, an accepted OAuth scope that the
  token lacks, a payload `endpoint_url` (only the probe can check it), a non-object payload. A test pins that all
  four break-it scenarios still go to triage and that what is called healthy is exactly what the rules escalate as
  `needs_human`/low. Claude reads the whole payload, so a failure shape not on the list is filed `healthy` where
  Claude might have escalated it; that is the cost. Rows already past `queued` (arq retry, reconciler) keep going
  through triage.
  `delivery_status` gains `healthy` (Alembic 0004; downgrade maps it to `escalated`). `GET /incidents` excludes
  `healthy` unless `status=healthy` or `include_healthy=true`; the detail and SSE routes treat it as terminal.
  Kill switch: `HEALTHY_SHORT_CIRCUIT=0` (`core/ops_settings.py`: the process environment first, read live, else
  `Settings`, so a repo-root `.env` works outside Compose too; DECISIONS #68).
  The benchmark (`run_benchmark.py`) builds `GraphDeps` and calls `graph.ainvoke` directly and never imports
  `p4desk.worker`, so measured results cannot change.
- **Ack latency (DECISIONS #59):** a per-step profile of the gateway (60 signed posts, stub queue) put the durable
  `COMMIT` at about 26 ms of a 34 ms p50; `pg_test_fsync` in the Docker container measures about 29 ms per
  `fdatasync`. Cut without touching durability: (1) the decrypted secret is cached on `app.state` per
  (workspace, provider) for `WEBHOOK_SECRET_CACHE_TTL_S` (default 30 s, 0 = off); misses are never cached, and a
  signature that fails against a cached secret is re-verified once against a fresh read, so a new secret works
  on its first post, but a cached secret that still verifies is not re-read: after a rotation the OLD secret keeps
  verifying for up to the TTL in each process that cached it (no rotation endpoint exists to invalidate on; set
  the TTL to 0 to rotate with no window). Expired entries are swept on access, at most once a second; (2) `insert_delivery_id` returns the id from `INSERT ... RETURNING` without reloading
  the row. Kept: the enqueue stays before the 202 (a real arq enqueue is about 2.5 ms p50 against local Redis and
  is not in the perf test, which uses a stub queue); moving it into a background task would turn a dead queue
  from a 503 the provider retries into a 202 that waits up to two minutes for the reconciler, for no measured
  gain. `synchronous_commit` stays on. Cost of the cache: a deleted workspace's secret can verify posts for up to
  30 s (their insert then fails on the foreign key and returns 500). (The durable write the 202 waits for is
  revisited in the next bullet, DECISIONS #69.)
- **Webhook outbox (DECISIONS #69):** the guarantee kept is unchanged: once the gateway answers 2xx, the delivery
  survives a crash of the API process and of Postgres or its host. What moved is which fsync the 202 waits for.
  - *Options measured on this host (8 Dec 2026)*. The perf test posts sequentially (one request at a time), so
    group commit, in the app or via Postgres `commit_delay`, cannot lower its latency: there is never a second
    commit to share an fsync with. Redis as the buffer (`appendonly yes`, `appendfsync always`, throwaway
    container): `SET` p50 204 ms, p95 837 ms. Raw fsync cost per 1 KB record, 200 writes each: Windows C: (SATA
    SSD) append+fsync p50 3.6 ms / p95 13.7 ms, SQLite WAL `synchronous=FULL` insert p50 3.6 / p95 18.9 ms;
    Windows E: (a 7,200 rpm HDD, WD10EZEX) 27.3 / 49.9 ms and 24.7 / 42.0 ms; inside a Linux container on a
    Docker named volume 76.5 / 245 ms and 75.0 / 185 ms. Docker Desktop's WSL data (Postgres' volume included)
    is on that E: HDD, which is why Postgres' commit fsync is ~26-29 ms here. So the only cheaper durable medium on
    this host is the C: SSD, reachable only from a process running on Windows.
  - *Design* (`api/outbox.py`, opt-in with `WEBHOOK_OUTBOX_DIR`; unset = the old path). After verify and the
    Redis dedup, the gateway writes the full row (client-chosen delivery id, sanitised headers, payload,
    correlation id) to a SQLite file in WAL mode with `synchronous=FULL`, unique on (workspace, external id) like
    the table. One writer thread owns the connection, so the event loop never blocks on the fsync, and commits
    every put queued meanwhile in one transaction (group commit for concurrent requests). Only then does the
    gateway insert into Postgres, with `SET LOCAL synchronous_commit = off` in that one transaction (never per
    session or globally: `SET LOCAL` ends with the transaction, and a test checks the pooled connection is back
    to `on`). The row therefore exists at the 202, so the worker, `ON CONFLICT ... RETURNING` duplicate
    detection, the enqueue before the 202 and its 503 compensation (which now also deletes the entry) all
    behave as before. After the response, the existing `processing_ms` update, a synchronous commit, is the
    confirmation: if it updated the row (rowcount 1), Postgres flushed WAL past it, so the earlier asynchronous
    insert is on disk and the entry is deleted. Rowcount 0 (Postgres lost the row) or an error leaves the entry.
    `replay` runs at start-up (everything) and every 15 s (entries older than 30 s, which covers a Postgres
    crash while the API keeps running): insert under the same id with `ON CONFLICT DO NOTHING`, then
    a no-op `UPDATE` of the row (`updated_at` kept) so the replay's synchronous commit has written WAL and so
    waits for the flush. A transaction that writes nothing (an `ON CONFLICT DO NOTHING` that hit, or one that
    only takes an xid with `pg_current_xact_id()`) commits without a flush: measured here, about 1.4 ms against
    42 ms for a one-row update; a test checks the replay leaves a new row version. Then re-enqueue under the same `_job_id` if
    the row is still `queued` with the entry's id, then delete the entry. A replay that fails (Postgres down)
    keeps the entry. Deletes are not fsync'd: a lost delete is replayed as a no-op. If the outbox write fails the
    gateway answers 503 `outbox_unavailable` and releases the dedup key; an unusable directory stops start-up.
  - *Dedup*. A put that hits a pending entry for the same (workspace, id) is NOT answered from it: that entry may
    belong to a request still in flight that can yet fail and discard it (a test holds request A between its
    put and its insert, sends B, then fails A). Such a request takes the old path instead, a synchronous insert,
    which waits on A's row and answers `duplicate` only if a row exists, else stores B's own row; replay then
    finds the (workspace, id) taken under another id, logs `outbox_replay_superseded` and adds nothing. Tests:
    kill after ack (entry pending, row lost) is replayed exactly once with the same id and enqueued once; a
    second drain is a no-op; replay of a row that already reached Postgres (and was claimed by a worker) neither
    duplicates nor resets it; Postgres down keeps the entry; dedup across outbox and database; start-up replays
    a dead process's file; outbox off keeps the synchronous path.
  - *Costs, stated*. The API host's disk is now in the durability path: the directory must be on persistent
    storage local to the API (the `outbox` named volume in Compose, never tmpfs or the container's own filesystem;
    one API process per directory, enforced by an OS lock at start-up; DECISIONS #81); an entry
    on a replica that is destroyed with its disk before replay is lost, and one on a replica that stops and
    never restarts waits for it. Payloads now also sit briefly at rest on the API's disk (normally for one
    commit's time; while Postgres is down, until it returns). A row is visible to the worker before Postgres has
    flushed it: if Postgres then crashes, the worker's job finds it missing or fails, replay re-inserts it as
    `queued` and the reconciler re-enqueues it (a re-run like the existing reconciler paths, so its tool calls
    can happen twice). Across two API processes with separate outbox files, the pending-entry dedup only covers
    each file; the Redis key and the table's unique constraint still cover the rest, except in the rare case
    where Postgres lost an async row while another process accepted the same event: replay then logs
    `outbox_replay_superseded` and the first 202's delivery id never materialises (the event is still triaged
    once, under the other id). It helps only where the outbox disk's fsync is cheaper than the database commit
    (this dev host; an API far from its database); on a Linux host whose Postgres has a fast local disk it adds an
    fsync and saves about one, so it stays opt-in and is not enabled in `docker-compose.yml`.
  - *Measured*: README-v2 "Gateway ack latency" (interleaved runs, Windows and Compose).
- **Reconciler and job ownership (DECISIONS #60):** three windows closed in `worker/arq_worker.py`, each
  reproduced by a test that failed first. (A, B) arq refuses `enqueue_job` while `arq:job:{id}` or the finished
  job's `arq:result:{id}` (kept 3600 s) exists; `_enqueue` now deletes the result when neither the job key nor the
  in-progress key exists and enqueues again, for `queued` and stuck `triaging` rows alike; a live job is never
  touched and still leads to the old "mark `failed`" for a stuck row. (B) the job-start block (load, healthy check,
  claim, lock check) turns `SQLAlchemyError`/`OSError`/`RedisError` into `Retry` while tries remain. (C) the claim
  is `UPDATE ... SET status='triaging', updated_at=now() WHERE status IN (queued, triaging, failed) RETURNING
  updated_at`; before committing it, the job checks `decision:{id}` and rolls back if held (`decide()` takes the
  lock before its own compare-and-set, and the claim's row lock blocks that compare-and-set until the job commits or
  rolls back, so the check cannot miss a decision), then retries after `DECISION_LOCK_TTL_S + 5` s or, on its last
  try, returns `decision_in_progress`. The job's closing write (its status, or `failed`) is a compare-and-set on
  `status='triaging' AND updated_at = token`, so any write since the claim wins: the graph's own status, a decision
  moving the row. `set_delivery_trace_id` now keeps `updated_at` explicitly (the column's `onupdate` used to bump it,
  against its docstring), so a trace-id write does not void the token. The lock name and TTL moved to
  `core/locks.py`, shared by the API and the worker; the 60 s TTL is unchanged. Later (DECISIONS #64): the kept
  result is cleared only if it records a success or one of the transient start errors (`START_ERRORS`, which the
  job re-raises on its last try); any other failure (arq's `max N retries exceeded` after each try killed the
  worker process, or another exception) marks the row `failed`, `queued` and `triaging` alike, so a poison
  delivery cannot loop. Re-enqueues that clear a result are capped at 3 per delivery per 24 h (Redis
  `reconcile:{id}`); past that the row is marked `failed`. The gateway's late `processing_ms` write keeps
  `updated_at` too (#68), so it cannot void a claim token.
- **Diagnostic tool latency (historical: measured before #61, superseded by the next bullet):**
  `backend/scripts/measure_mcp_latency.py` timed the then production path (`DiagnosticsClient.call`: one child
  process per call) against `InProcessDiagnostics`, refuses
  to time a `tool_error`, inserts and removes its own delivery row, and probes a URL the SSRF guard refuses (no
  network). Two runs of 20 calls per server on the Windows dev host: stdio p50 1.76-1.89 s (`provider_inspector`)
  and 1.36-1.46 s (`net_probe`) against about 7 ms and under 0.1 ms in-process; the child's import of `mcp` is
  most of it. That measurement led to the long-lived sessions below.
- **Long-lived MCP sessions (DECISIONS #61):** `DiagnosticsClient` now keeps one stdio child + initialized
  `ClientSession` per server, opened on the server's first call. Both `stdio_client` and `ClientSession` are anyio
  task groups, which must be exited by the task that entered them, so each session has an owner task that opens
  it and parks; `stop()` cancels the owner's anyio scope (not `Task.cancel()`, which can defeat the SDK's shielded
  process shutdown: close stdin, 2 s grace, kill the tree). Calls run from the jobs' own tasks; the SDK's
  dispatcher correlates requests by id on both sides, so one session carries concurrent calls (a test shows a
  fast call returning before a slow one). (The first version serialised opening with an `asyncio.Lock` per server;
  #63 replaced it, see the next bullet.) A
  spawn failure (`OSError`), a start-up or read timeout, or `MCPError` `CONNECTION_CLOSED`/`REQUEST_TIMEOUT`
  discards the session (only if it is still the current one, so concurrent failures cannot kill a replacement;
  stopped in the background) and retries the call once on a fresh child; a tool error or another protocol error
  is returned as before, without a retry. A read timeout reports `error_type: TimeoutError`, like a start-up
  timeout. `on_startup` stores the client in `ctx["diagnostics"]`, and `on_shutdown` awaits `aclose()`, which
  stops every child, including one still starting, before the engine is disposed; the API lifespan closes its
  runner's client too (its resume path never calls a tool). `_params` is unchanged: the probe child gets the SDK's
  allow-listed environment, the inspector child that plus `DATABASE_URL`, and a test reads both environments back
  from reused children. Tests run a fixture stdio server (`tests/fixtures/fake_mcp_server.py`) that reports its
  pid and can die or hang once, covering reuse, concurrency, a killed child, a child dying mid-call, a call
  timeout, `aclose()` and the worker hooks. Two runs of 20 calls per server per mode on the same Windows host
  (busier than before: a benchmark run was going): first call of a fresh client (roughly the old per-call cost, which also timed the exit) p50 2.15 / 2.34 s
  (`provider_inspector`) and 2.72 / 1.95 s (`net_probe`); later calls p50 15.7 / 17.6 ms, p95 39.1 / 77.6 ms and
  1.8 / 2.2 ms, p95 2.4 / 2.4 ms. The benchmark uses `InProcessDiagnostics` (`run_benchmark.py`), so its results
  cannot change. Costs: the probe child now serves many deliveries in turn instead of one (it still holds no
  secrets). The worst case this first version documented (60 s per server, 80 s if start-up also hangs) held for
  one caller only: under concurrency each waiter on the open lock ran its own start-up, so it grew with the number
  of concurrent deliveries (final review: 6-10 s for 5 callers at a 1 s timeout). Fixed by #63, next bullet.
- **One deadline per MCP call, shared start-up (DECISIONS #63):** `DiagnosticsClient._attempt` runs the whole call
  (waiting for a start-up, the start-up, the request, the single retry) under one `asyncio.timeout_at` deadline,
  `MCP_CALL_DEADLINE_S` (default 30 s, `core/ops_settings.py`); each request's read timeout is clamped to the
  time left. There is no open lock: `_holder()` publishes a new `_StdioSession` before any await, so callers that
  arrive while it starts await the same `wait_ready()`; its start-up is bounded on the session itself (a watchdog
  stops it after `timeout_s`, 20 s, and wakes the waiters with `TimeoutError` at once while the child is killed in
  the background), so one caller's deadline never kills a start-up others share. On a retryable failure the
  session is discarded and the retry opens (or joins) one fresh session. If the deadline expires mid-request, the
  child is discarded (it is stuck); if it expires while waiting for a start-up, the start-up is left to its own
  bound. Result: a stuck server holds any one delivery at most 30 s per server whatever the concurrency; two
  stuck servers (the tools run one after the other, 60 s) plus a classifier that uses all three of its attempts
  can still reach the 240 s `TRIAGE_TIMEOUT_S` (that job try fails and arq retries it). Tests use the fixture
  server and a child that hangs at start-up: 5 concurrent calls end by the 2 s test deadline with one spawn, and
  with a 1 s start-up timeout all 5 retry on one fresh child (two spawns) and end together.
- **Bounded DNS in the probe child (DECISIONS #65):** `net_probe_server.probe` resolves on `DNS_POOL`, an
  8-thread executor with its own in-flight count: a slot is held until the resolver thread actually returns (the
  5 s `wait_for` abandons the await, not the thread), and with every slot taken `submit` refuses and the probe
  answers `{"error": "dns_busy"}` at once, so stuck threads from blackholed hosts cannot turn every later probe
  into a false `dns_timeout`. The rules classifier treats it like any probe error (no verdict from it).
- **GitHub 404 rule hardened (DECISIONS #66):** `nodes.gate_signals` derives three booleans from the raw stored
  headers and payload in `extract`: `github_webhook` (X-GitHub-Event AND `x-hub-signature-256`/`x-hub-signature`
  AND a `GitHub-Hookshot/` user agent; key presence, since stored signature values are masked),
  `status_unparseable` (`simulated_response_status` present but not an HTTP status) and `github_404_body`
  (`message` "Not Found" or `status` "404", with `documentation_url`). They go to the state key `gate_signals`,
  not `facts`, because `facts` is rendered into Claude's prompt; a test pins the prompt text. `gate_node` passes
  them to `gate_decision`; a state without them (checkpointed earlier) gets `{}`, the strict reading. Callers that
  pass no signals at all (`gate_replay.py`, which models the measured rule from result rows) keep the old reading.
  A test checks over a grid of providers, statuses, header sets and payloads that the hardened rule never
  approves what the old one escalated. Free engines unaffected: baseline, lookup and offline, 1 run each on
  p4-semisynth-v2 (546 rows) and p4-semisynth-v1 (900 rows), give the same (case, engine, predicted, correct,
  route) as run 1 of `2026-12-08-semisynth2-free.json` and `2026-12-08-semisynth-free.json`, 0 differences.
- **Dependency:** `anyio`, imported directly by `agent/mcp_client.py`, is declared in `backend/pyproject.toml`
  (`>=4.16.0,<5`, the resolved version), not left to arrive through `mcp`.

## 21. Calibrated gate measured on fresh held-out data (8 Dec 2026)
- **Set:** p4-semisynth-v2, 182 held-out cases, sha256 `8abe1f20...`, no source unit shared with v1, 10 of 11 labels.
- **Run:** commit 6f39f5d from a clean worktree, claude_v2 `--mirror v2`, prompt `b6ba5be8...` unchanged, gate 0.80 rules /
  0.70 LLM + GitHub-404 rule, 3 runs, 453 calls, 0 errors, $5.82255 (`2026-12-08-semisynth2-claude_v2-3runs.json`).
- **Measured:** accuracy 97.3%, 97.3%, 97.8%; auto-approved 144, 144, 145 of 182 (79.1-79.7%), all correct (Wilson 95%
  lower bound for 144/144: 97.4%). Free engines, same commit: offline 74.7%, lookup 70.3%, baseline 50.5%.
- **Post hoc** relative to earlier results, which stay as measured.
- **How it was run:** Windows Application Control blocks compiled modules in a freshly created virtual environment, so
  the run used the main checkout's environment with the clean worktree's source first on `PYTHONPATH` (verified by
  printing the loaded module paths before any paid call).
