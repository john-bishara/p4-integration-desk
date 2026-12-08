# Threat model: p4 integration desk (v1 and v2)

Written 2026-12-08 from a read-only review of commit `b36b240`. Line numbers refer to that commit. This document covers what the code does today; where a control is missing, it says so. The detailed findings (ids M-*, L-*, I-*) are tracked separately; this file names the main ones in its last section.

## 1. System in one paragraph

**v1** (`desk/`, FastAPI + Jinja2 + SQLite) is a single-tenant "integration desk":
- It receives signed Stripe and GitHub webhooks and runs a toy handler from a SQLite job queue.
- It hosts a fake "Acme Orders" demo API.
- It diagnoses incidents with offline rules or a Claude tool-use loop.
- It has a reviewer login for approving draft replies.
- It has a public "Try it" page, and exposes the same tools to an MCP stdio server.

The hosted copies (Hugging Face Space, Fly) run **read-only** with the offline engine. There is also a static GitHub Pages build (Pyodide).

**v2** (`backend/`, package `p4desk`) is multi-workspace:
- A FastAPI webhook gateway verifies each post, dedupes it (Redis `SET NX` plus a Postgres unique key), stores it and enqueues an ARQ job.
- A worker runs a LangGraph triage: extract → retrieve (pgvector + tsvector runbooks) → two read-only MCP stdio tools (`provider_inspector`, `net_probe`) → classify (rules, or Claude via one strict `submit_diagnosis` tool) → confidence gate → **human approval interrupt** or escalate → finalize.
- A JWT-authenticated API lists incidents, streams the trace over SSE and takes the approve/reject decision.

## 2. Assets

| Asset | Where it lives | Why it matters |
|---|---|---|
| Webhook signing secrets | v1: env (`STRIPE_WEBHOOK_SECRET`, `GITHUB_WEBHOOK_SECRET`), with public offline defaults in `desk/config.py:12-13`. v2: Fernet-encrypted per workspace in `workspaces.webhook_secrets_enc` (`backend/src/p4desk/db/repositories.py:14-40`) | Whoever holds one can forge "genuine" provider events |
| `ANTHROPIC_API_KEY` and model spend | repo-root `.env`, process env of the v1 desk and the v2 worker/API | Direct money; also the channel to the model |
| `JWT_SECRET`, `FERNET_KEY` (v2) | `.env` | Forge any user's token; decrypt every webhook secret |
| `REVIEWER_PASSWORD`, `SESSION_SECRET` (v1) | `.env` | Approve replies; forge sessions |
| User credentials (v2) | `users.password_hash` (scrypt); demo passwords in git-ignored `backend/.seed-credentials.local.json` | Account takeover |
| Delivery payloads and headers | v1 SQLite `deliveries`; v2 Postgres `webhook_deliveries` (JSONB) | Customer and business data from Stripe/GitHub events (masked on display, stored raw) |
| Incident verdicts, draft replies, approvals | v1 `incidents`; v2 `incident_resolutions` + LangGraph checkpoints | Integrity of what is told to customers; audit of who approved |
| Audit/event trail | v1 `audit` table; v2 Redis event lists + structlog JSON lines | Accountability |
| Availability and storage | Postgres, Redis, SQLite disk, worker CPU, MCP child processes | DoS target |
| Build and deploy pipeline | GitHub repo, Actions, HF Space build (`deploy/huggingface/Dockerfile`) | Supply chain |

## 3. Trust boundaries

```
                 Internet / LAN                                    |  Host (Docker or local)
                                                                   |
 [Stripe / GitHub senders] --HMAC-signed POST--> (B1) v2 gateway -+-> Postgres (p4/p4, not published)
 [anyone with the URL] ------unsigned POST-----> (B1)   :8080     |   Redis (no auth, not published)
                                                  127.0.0.1 only  |      ^
 [v2 users] --form login / Bearer JWT---------> (B2) v2 API ------+      |  ARQ jobs
                                                                   |      v
                                                                   |  v2 worker --(B4)--> Claude API (HTTPS)
                                                                   |     |  stdio (B5)
                                                                   |     +--> provider_inspector child -> Postgres (read-only txn)
                                                                   |     +--> net_probe child --(B6)--> public internet (HEAD/TLS)
                                                                   |
 [visitors] --GET pages, POST /try-----------> (B3) v1 desk :8000 -+-> SQLite (data/desk.db)
 [reviewer] --session cookie + CSRF form------> (B3)  0.0.0.0 in   |     |
 [Stripe/GitHub/any POST] --------------------> (B3)  compose.yaml |     +--(B4)--> Claude API (claude engine / Try-it live)
 [local MCP client] --stdio-----------------------> desk.mcp_server (same SQLite, same tools)
                                                                   |
 [GitHub repo / Actions] --(B7)--> HF Space build (ADD main.tar.gz), Pages, Docker images
```

- **B1:** Webhook senders to the receivers. They are untrusted until the HMAC verifies, and even signed content is data, not instructions.
- **B2:** v2 API clients to the API. Authenticated by a bearer JWT; role and workspace are read from the DB.
- **B3:** Browsers to the v1 desk. Anonymous visitors, plus one reviewer identity (signed cookie session).
- **B4:** Application to the Anthropic API. Untrusted data crosses into a prompt; model output crosses back.
- **B5:** Worker to the MCP child processes (stdio). The children get an allow-listed environment.
- **B6:** `net_probe` to the internet. The SSRF boundary.
- **B7:** Source to build and deploy.

## 4. Entry points

**v1** (`desk/app.py`, `desk/web.py`, `desk/receiver.py`, `desk/demo_api.py`, `desk/try_routes.py`):
- **Webhook receivers:**
  - POST `/webhooks/stripe` and `/webhooks/github`: HMAC, Stripe tolerance 300 s, 1 MB cap.
  - POST `/{any}`: a catch-all that stores the request as a 404 delivery (`desk/app.py:52-54`).
- **Public pages and demo API:**
  - GET `/demo-api/v1/orders`: a fake bearer API; every call is stored.
  - GET `/`, `/deliveries`, `/deliveries/{id}`, `/incidents`, `/incidents/{id}`, `/metrics`, `/audit`, `/break-it`, `/login`, `/try` and `/health`: no login needed.
- **State-changing POSTs:**
  - POST `/incidents` and `/break-it/{fault}`: CSRF token required, plus a login when `OPEN_ACTIONS=0`.
  - POST `/incidents/{id}/approve`: CSRF and reviewer.
  - POST `/login` and `/logout`: CSRF.
  - POST `/try` and `/try/live`: no CSRF by design (DECISIONS #34); per-IP limits; live mode is off unless `TRY_LIVE_CLAUDE=1` and a key is set.
- **Local only:** the MCP stdio server `python -m desk.mcp_server`, which has the six tools, including `replay_delivery`.

**v2** (`backend/src/p4desk/api/`):
- **Unauthenticated:**
  - POST `/api/v1/webhooks/{provider}/{workspace_id}`
  - POST `/api/v1/auth/token`
  - GET `/healthz`
  - FastAPI's default `/docs`, `/redoc` and `/openapi.json`
- **Bearer JWT, any role:** GET `/api/v1/incidents`, `/api/v1/incidents/{id}` and `/api/v1/incidents/{id}/stream` (SSE).
- **Bearer JWT, admin or engineer:** POST `/api/v1/incidents/{id}/decision` and `/api/v1/demo/break-it`.
- **Operator CLI and jobs:** `python -m p4desk.cli seed`, the ARQ jobs and `alembic`.

## 5. Attacker profiles

1. **Anonymous internet user.** Can reach the hosted read-only v1 demo, any port someone publishes (v1 `compose.yaml` binds 0.0.0.0:8000), and the v2 webhook URL if it is ever exposed. Knows the public repo, including v1's offline demo secrets.
2. **Malicious web page.** Runs in the browser of a developer who has the desk running on localhost, via CSRF or DNS rebinding.
3. **Holder of a webhook secret, or of a captured signed GitHub body.** A leaked secret, a compromised sender, or a logging proxy. Can produce deliveries that verify.
4. **Content author inside signed traffic.** Anyone whose text a provider relays (error messages, issue text, customer messages pasted into v1). Aims at prompt injection.
5. **Authenticated low-privilege v2 user** (viewer), or a user of another workspace. Aims at IDOR or privilege escalation.
6. **Insider or compromised dependency or build.** A package, base image, action or HF build source.

## 6. STRIDE per boundary

### B1: webhook senders to the receivers

| Threat | Analysis | In place (code) | Residual |
|---|---|---|---|
| **S**poofing a provider | HMAC-SHA256 over the raw body | `backend/src/p4desk/core/security.py:44-85` and `desk/signatures.py` (`verify_github`, `verify_stripe`) use constant-time compare. v2 secrets are per workspace and Fernet-encrypted. | v1 falls back to **public** demo secrets and only warns (`desk/app.py:16-22`) (M-4) |
| **T**ampering or replay | Stripe: signed timestamp. GitHub: none. | v2 Stripe window ±300 s (`security.py:66-69`). Dedup by Redis `SET NX` plus `UNIQUE(workspace_id, external_delivery_id)` (`webhooks.py:264`, `db/models.py:69`). Unverified posts get a synthetic id and cannot pre-claim a real one (`webhooks.py:270-273`). | v1 has no future-timestamp bound (`desk/signatures.py:81`) (L-1). GitHub's `X-GitHub-Delivery` is unsigned, so a captured body replays under new ids; documented (README-v2 Limitations, DESIGN M-6) (L-2). The v2 unique key lacks the provider, a correctness nit (I-7). |
| **R**epudiation | Who sent what | Every post is stored with signature result and reason; correlation id (`webhooks.py:186-187`); v1 audit rows | The v1 catch-all stores anything, so stored rows prove nothing about the sender |
| **I**nformation disclosure | Secrets inside headers or payloads | v2 stores signature, `authorization` and `cookie` headers as `<present>` (`webhooks.py:41-42,101-111`). v1 redacts by header name (`desk/receiver.py:27-35`). | v2 stores other credential headers raw (L-7) |
| **D**enial of service | Big bodies, floods | 1 MB cap (Content-Length and streamed). v2 limits invalid signatures to 60/60 s per (workspace, provider), failing closed (`webhooks.py:228-237`). | v2 still stores up to about 60 MB/min of unsigned payloads per (workspace, provider) and triages each one (M-2). v1 has no limit on writable servers (L-11). Valid v2 posts are never rate-limited (M-1). |
| **E**levation of privilege | Unsigned input choosing actions | v2: unsigned deliveries never reach Claude and never set the probe URL (`agent/classifiers.py:141-155`, `agent/nodes.py:104-113`) | none found |

### B2: v2 API clients to the API

| Threat | In place | Residual |
|---|---|---|
| Spoofing a user | scrypt (N=2^14) with a dummy hash for unknown e-mails (`core/security.py:88-120`). Login is throttled per e-mail and per IP in Redis, failing closed (`api/v1/auth.py:43-90`). JWT is HS256-only with required claims (`security.py:142-159`). Start-up refuses a public or short `JWT_SECRET` or a missing `FERNET_KEY` (`core/config.py:50-66`). | Per-e-mail lockout DoS (documented) (L-4). No revocation, logout, `aud` or `iss`; 1 h TTL (L-5). |
| Tampering or IDOR | Every incident route goes through `_owned` (foreign workspace → 404, `api/v1/incidents.py:59-65`). The decision `UPDATE` re-checks `workspace_id` and status (`incidents.py:247-260`). Break-it is restricted to the "demo" workspace (`demo_break_it.py:110-111`). Role and workspace are read from the DB row, not the token (`api/deps.py:48-65`). | none found |
| Repudiation | `decided_by`/`approved_by` user ids are stored; the `decision_applied` log line carries the user id | Logs are local stdout only |
| Information disclosure | The detail route never returns payload text. Headers are masked by value pattern (`incidents.py:72-77,171-185`). | `/docs` and `/openapi.json` are public; `/healthz` reports config state (I-1) |
| DoS | SSE streams capped at 300 s each | No per-user stream cap (I-6) |
| Elevation | `require_roles(admin, engineer)` on the writes | Admin and engineer are identical today |
| CSRF | Not applicable: bearer header auth, no cookies, no CORS middleware | none |

### B3: browsers to the v1 desk

| Threat | In place | Residual |
|---|---|---|
| Spoofing the reviewer | Single password with `compare_digest`; in-memory throttle 5 per 5 min per IP (`desk/web.py:149,336-351`); signed `SameSite=Strict` cookie, `Secure` when `SESSION_HTTPS_ONLY=1` (`web.py:172-173`) | One shared identity, no password policy, no server-side revocation on logout (L-9, L-10) |
| Tampering (CSRF) | A per-session token checked on every state-changing POST except `/try` (`web.py:80-83`) | No Host-header check, so DNS rebinding makes an attacker page same-origin with a localhost desk (M-6) |
| XSS | Jinja autoescape on (`select_autoescape`); no `|safe` or `Markup`; model output is rendered as text (`templates/_diagnosis.html`) | No CSP, frame-ancestors, nosniff or Referrer-Policy (L-8) |
| Information disclosure | Allowlist body redaction (`desk/redact.py`) and masking (`desk/masking.py`) before display | All read pages are public even on a writable server, and `compose.yaml` publishes on 0.0.0.0 (M-3) |
| DoS | Per-IP limiter, but only in read-only mode (`web.py:152-169`); 200 KB cap on `/try` bodies | Writable servers have no limit (L-11) |
| Elevation | `may_act` gates break-it and diagnosis when `OPEN_ACTIONS=0`; approve always needs the reviewer | `OPEN_ACTIONS` defaults to 1, so any visitor can start a paid `claude` run (M-5) |

### B4: application to the Claude API (OWASP LLM Top 10)

| Risk | v2 | v1 |
|---|---|---|
| LLM01 prompt injection | Inputs: masked `error`/`message` (300 chars), allow-listed header values (including `user-agent`) and tool facts. The probe facts include the signed `endpoint_url` and the probed server's own `Location` header (each up to 2048 chars) and `tls_error`. All of it sits inside `<untrusted_data>`, with `<` neutralised (`core/masking.py:untrusted`, `agent/classifiers.py:194-207`). The prompt tells the model to ignore embedded instructions (`backend/prompts/diagnose_v2.md`). | Customer message, pasted text and tool results inside `<untrusted_data>` (`desk/diagnose/claude_loop.py:47-61,152`) |
| What an injection can achieve | Pick the cause and confidence from the enum and write the draft reply and notes. This can push a delivery into the **human approval queue** with a misleading draft. There is no auto-resolution: the `approve` route is an `interrupt()` that waits for a human decision (`agent/graph.py:73-74`, `agent/nodes.py:203-206`). `ground_evidence` checks the source label but not the fact text (`agent/causes.py:53`) (L-13). | Call the six tools with chosen arguments, including `replay_delivery` (own receiver only, previously valid signatures only, at most 3 per delivery) (L-12) |
| LLM05 output handling | Output is returned as JSON only; there is no v2 UI. The enum is enforced by a strict schema plus `normalise_verdict`. | Rendered autoescaped; evidence limited to tools that were really called (`claude_loop.py:165-168`) |
| LLM06 excessive agency | One tool (`submit_diagnosis`). Diagnostic tool arguments are chosen by code, not by the model (`agent/nodes.py:159-177`). | Five read tools and one write tool (replay) |
| LLM02 sensitive information | Masking before the prompt (`core/masking.py`); the inspector never returns payload text; leak markers are scrubbed (`mcp_servers/__init__.py`) | `mask` and `redact_body` before every tool result |
| LLM10 cost / DoS | 3 attempts, `max_tokens` 2048, 60 s client timeout, 240 s triage timeout. Unsigned deliveries go to the rules classifier only. **No budget and no rate limit on signed traffic** (M-1). This applies only with `LLM_MODE=live` (the default is `off`, `core/config.py:40`) and only to deliveries that carry a failure signal; healthy ones are short-circuited before the graph. | Try-it live: daily DB cap plus per-IP daily limit (`desk/tryit.py:82-130`), which can be overshot (L-14). The desk `claude` engine has **no cap** (M-5). |

### B5: worker to the MCP child processes

- **In place:**
  - The children are separate processes. `net_probe` gets the MCP SDK's default allow-listed environment (verified: `mcp/client/stdio.py` merges `server.env` over `get_default_environment()`); `provider_inspector` gets only `DATABASE_URL` (`agent/mcp_client.py:166-172`).
  - Inspector queries run in `SET TRANSACTION READ ONLY` plus `default_transaction_read_only=on` (`provider_inspector_server.py:103-107,117-121`).
  - Tool error text is never echoed (`mcp_client.py:tool_error`).
- **Residual:**
  - The inspector child calls `get_settings()`, which parses the repo `.env` in a local run, so it does see the app secrets in memory. This contradicts DECISIONS #41.
  - It connects with the app's read-write role; read-only is a session setting, not a grant (L-6).

### B6: net_probe to the internet (SSRF)

- **In place** (`core/security.py:167-243`, `mcp_servers/net_probe_server.py:228-298`):
  - Only signed deliveries can supply the URL, and a URL that contains a secret is skipped.
  - Only the `http` and `https` schemes; length limit 2048; ASCII only; no control characters.
  - Every resolved IP is checked against private, loopback, link-local, CGNAT, benchmark, multicast, reserved and unspecified ranges. Embedded IPv4 in mapped, 6to4, Teredo, NAT64 and v4-compatible IPv6 forms is checked too.
  - The connection goes to the checked IP only (no second DNS lookup, so rebinding is closed). Redirects are reported, never followed. Only a HEAD request is sent, with timeouts and a 64 KB read cap.
  - DNS runs on a bounded pool.
  - Decimal and octal hosts are not parsed as literals; whatever the OS resolver makes of them is checked.
- **Residual:**
  - Any port on a public host is allowed.
  - The non-routable 2001:db8::/32 and 2001:10::/28 are not listed. Low impact (I-2).

### B7: source to build and deploy

- **In place:**
  - CI has `permissions: contents: read` and runs on `pull_request` (not `pull_request_target`).
  - Both images run as non-root.
  - The v2 data services are not published; the v2 API and Langfuse bind to 127.0.0.1.
  - The Pyodide download in the Pages build is checksum-verified.
- **Residual:**
  - The HF Space builds from an unpinned `main` tarball.
  - Actions and images are pinned by tag; requirements are not hashed; the embedding model is downloaded at runtime (L-17).
  - The root `.dockerignore` lets local-only files (`.claude/`, venvs, a future seed-credentials file) into the v1 image (L-15).
  - One `.env` is fed to every container of both stacks (L-16).

## 7. Mitigations in place (summary with references)

- **Webhook HMAC:** constant-time; Stripe ±300 s in v2; 1 MB cap. See `backend/src/p4desk/core/security.py:44-85`, `backend/src/p4desk/api/v1/webhooks.py:89-98` and `desk/signatures.py`.
- **Idempotency:** Redis `SET NX` plus the DB unique constraint; unverified posts cannot pre-claim ids. See `webhooks.py:257-294`.
- **Invalid-signature rate limit, failing closed:** `webhooks.py:228-237`.
- **Auth (v2):**
  - scrypt plus dummy-hash timing parity;
  - Redis login throttle, failing closed;
  - JWT HS256 with required claims;
  - role and workspace read from the DB;
  - refusal to start with weak secrets.

  See `core/security.py`, `api/v1/auth.py`, `api/deps.py` and `core/config.py:50-66`.
- **Tenant isolation:** `_owned()` plus workspace-scoped `UPDATE`s. See `api/v1/incidents.py:59-65,247-260`.
- **CSRF (v1):** per-session token on every state-changing form; `SameSite=Strict` cookie. See `desk/web.py:80-83,172`.
- **Output encoding:** Jinja autoescape; the static site has a strict CSP (`site/index.html:7`).
- **Masking and redaction:** before storage (v1 header names), display, prompts and logs. See `desk/masking.py`, `desk/redact.py` and `backend/src/p4desk/core/masking.py`.
- **LLM guardrails:**
  - `<untrusted_data>` wrapping;
  - strict tool schemas with enums;
  - unsigned deliveries go to the rules classifier only;
  - human approval interrupt before any resolution;
  - v1 tool budget (5 calls, 9 turns) and Try-it daily cap.
- **SSRF guard:** resolve, check, pin; no redirects. See `core/security.py:167-243` and `mcp_servers/net_probe_server.py`.
- **Least privilege for tools:** separate MCP child processes, allow-listed environment, read-only transactions.
- **Deployment hygiene:**
  - non-root containers;
  - v2 ports on 127.0.0.1 only;
  - hosted v1 runs read-only with the offline engine and `SESSION_HTTPS_ONLY=1` (`fly.toml`, `deploy/huggingface/Dockerfile`).

## 8. Residual risks (ranked)

No critical or high findings. Medium:

1. **v2 LLM cost and abuse on the signed path.** No budget or rate limit; a GitHub signed body can be replayed with new delivery ids. This matters when `LLM_MODE=live` and the delivery carries a failure signal (M-1).
2. **v2 storage and triage of unauthenticated posts.** Up to about 60 MB/min per (workspace, provider), kept with no retention (M-2).
3. **v1 on a writable, reachable server.** Read pages are public (M-3), the public default webhook secrets are accepted (M-4), and a visitor can start a `claude` engine run with no spend cap (M-5).
4. **DNS rebinding against a localhost v1 desk.** There is no Host allowlist (M-6).

Then, all low:
- prompt-injection steering of the draft reply into the approval queue (L-13);
- v1's autonomous `replay_delivery` tool (L-12);
- missing security headers (L-8);
- JWT and session revocation (L-5, L-9);
- the inspector child's `.env` access and DB role (L-6);
- credential-bearing headers stored raw in v2 (L-7);
- Docker build-context, `.env`-sharing and supply-chain pinning gaps (L-15, L-16, L-17).

Accepted and documented by the project: GitHub's unsigned delivery id and missing timestamp (README-v2 Limitations, DESIGN M-6); login lockout trade-offs; the 30 s window for an old secret after rotation; the CSRF exemption for `/try` (DECISIONS #34).

Not covered: dependency CVEs (to be run with pip-audit or `uv` audit), container image CVEs, and dynamic testing against a running deployment.
