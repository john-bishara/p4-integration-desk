# p4-integration-desk v2: Production FDE Integration & Incident Triage Platform

Approved by John, 7 Dec 2026. The rules in `E:\ai-portfolio\_shared\V2-RULES.md` (copied to `docs/v2/V2-RULES.md`) override anything here.

## 1. Problem and value
- **Problem:** B2B SaaS engineering and support teams lose hours diagnosing failed Stripe/GitHub webhooks: expired tokens, HMAC signature mismatches, OAuth scope gaps and 429 rate-limit storms. Meanwhile, providers must not time out.
- **What it proves:** HTTP/TLS/webhook reliability, async decoupling, hybrid RAG, MCP tool boundaries and human-in-the-loop safety. It is backed by the existing 130-case EN/DE frozen benchmark, which is kept as-is and re-run in v2.

## 2. Stack
- **API:** Python 3.12, FastAPI, Pydantic v2. Webhooks are acknowledged asynchronously (target under 50 ms).
- **Auth:** PyJWT with RBAC roles admin, engineer and viewer. Provider HMAC-SHA256 verification with 5-minute replay-timestamp protection.
- **Queue:** Redis 7 + ARQ (replaces SQLite polling). Delivery-ID dedup with Redis SETNX.
- **Database and RAG:** PostgreSQL 16 + pgvector + tsvector, using async SQLAlchemy 2.0 and Alembic. Stripe/GitHub troubleshooting docs and post-mortems are retrieved by Reciprocal Rank Fusion, which matters for exact error codes like `invalid_grant` or `401`.
- **Agent and protocol:** LangGraph with the PostgresSaver checkpointer for durable human-in-the-loop pause and resume. The official `mcp` Python SDK runs isolated, read-only diagnostic servers.
- **Observability and tests:** Langfuse; structlog JSON logs keyed by `correlation_id`; pytest + testcontainers; the 130-case benchmark runs in CI in recorded mode.
- **Frontend and infra:**
  - React + TypeScript + Tailwind: an incident inbox, the existing "Break It" simulator, and an SSE live trace.
  - Docker Compose and GitHub Actions.
  - Hosting is optional and comes later: it costs money and needs John's OK.

## 3. Architecture
```
[Stripe / GitHub / "Break It" simulator]
   │ POST /api/v1/webhooks/{provider}/{workspace_id} + HMAC header
   ▼
[FastAPI gateway] ─► verify HMAC + timestamp ─► Redis SETNX dedup ─► insert webhook_deliveries ─► 202 (<50 ms)
   ▼ enqueue ARQ job
[ARQ worker] ─► [LangGraph triage graph (PostgresSaver)]
   1 extract headers, status, latency, error payload
   2 hybrid RAG (pgvector + tsvector RRF) over runbooks
   3 MCP diagnostic client (read-only servers):
       mcp-net-probe: DNS/TLS/endpoint probe (SSRF-guarded)
       mcp-provider-inspector: OAuth scopes, rate-limit headers, secret drift
   4 root-cause classifier + confidence gate (<0.80 → escalate to a human)
   5 interrupt() → wait for engineer approval (UI/Slack)
   6 send the approved reply / post-mortem, log to Langfuse
```

### Target layout
- `.github/workflows/ci.yml`
- `docker-compose.yml`: api, arq-worker, postgres (pgvector), redis, langfuse if self-hosted
- `pyproject.toml`
- `alembic/`
- `backend/src/`
  - `core/`: config, structlog, security (JWT, HMAC, SSRF IP guard)
  - `db/`: models, session, repositories
  - `rag/`: doc_ingestor, hybrid_rrf
  - `mcp_servers/`: net_probe_server, provider_inspector_server
  - `agent/`: state, graph, nodes, confidence_gate
  - `worker/`: arq_worker
  - `api/v1/`: webhooks, incidents, demo_break_it, auth
- `backend/benchmarks/`: the existing 130 EN/DE cases (keep them) and run_benchmark
- `backend/tests/`: test_hmac_replay, test_ssrf, test_hitl_resume and the rest
- `frontend/`

Migrating to this layout is a ruling for the session. Keep the v1 code paths working until v2 replaces them.

### Schema
- **workspaces:** id UUID PK, name, webhook_secrets_enc JSONB, created_at.
- **users:** id UUID PK, workspace_id FK, email, password_hash, role ENUM.
- **webhook_deliveries:**
  - id UUID PK, workspace_id FK, provider ENUM(stripe, github), external_delivery_id;
  - signature_valid BOOL, headers JSONB, payload JSONB, http_status INT, processing_ms INT;
  - status ENUM(queued, triaging, awaiting_approval, escalated, resolved, failed);
  - langfuse_trace_id, created_at;
  - UNIQUE(workspace_id, external_delivery_id).
- **runbook_chunks:** id, provider, doc_title, content, embedding VECTOR(dim of the chosen local model), tsv TSVECTOR GENERATED. HNSW index on embedding, GIN index on tsv.
- **incident_resolutions:** id, delivery_id FK, root_cause_code, confidence FLOAT, evidence_citations JSONB, drafted_reply, approved_by NULL, approved_at.

## 4. Endpoints and guardrails
- `POST /api/v1/webhooks/{provider}/{workspace_id}`: HMAC + timestamp check (≤300 s), Redis dedup, enqueue, 202.
- `GET /api/v1/incidents/{id}/stream`: SSE stream of graph node transitions and MCP tool results.
- `POST /api/v1/incidents/{id}/decision`: JWT-protected `{action: approve|reject, edited_reply}`. Resumes the graph with `Command(resume=...)`.
- `POST /api/v1/demo/break-it`: realistic failures: expired TLS certificate, missing GitHub repo scope, invalid Stripe secret, a 429 burst with Retry-After.
- **Guardrails:**
  - The SSRF validator blocks private, loopback and link-local ranges (10.0.0.0/8, 172.16/12, 192.168/16, 127.0.0.0/8, 169.254.0.0/16, ::1, fc00::/7) in net-probe, including after DNS resolution.
  - LLM retries use tenacity. A LiteLLM provider fallback is optional and off by default.
  - Confidence below 0.80 forces human escalation.

## 5. Upgrade sequence
1. Docker Compose plus Alembic schemas for Postgres and Redis.
2. Replace the SQLite queue with ARQ.
3. RRF search over `runbook_chunks`.
4. Move the probe and inspection tools into `mcp_servers/`.
5. Wrap diagnosis in LangGraph with PostgresSaver and Langfuse.
6. Re-run the 130-case EN/DE benchmark: the same frozen split, 3 runs. Report the measured accuracy against v1's 91.8%, whichever way it goes.
