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
  - The agent calls them through an MCP client session.
- **Why:** this is the leak class that withdrew v1's 96%, and SSRF is the classic risk of a probe tool.
- **Cost if wrong:** a leak would inflate scores. The test is the guard.

## 12. Scope for this upgrade
- **In (the 6 steps plus what they need):**
  - Compose with api, arq-worker, postgres+pgvector and redis;
  - Alembic schema from the blueprint;
  - `POST /api/v1/webhooks/{provider}/{workspace_id}`: HMAC + ≤300 s timestamp check, SETNX dedup, 202;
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
