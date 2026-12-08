# Threat model: p4 integration desk (v1 and v2)

Written 2026-12-08 from a read-only review of commit `b36b240`. Line numbers refer to that commit. The v1 findings were then fixed on the `hardening` branch; section 9 lists what changed, section 10 does the same for v2, and the tables below mark those rows *(mitigated, §9)*. This document covers what the code does today; where a control is missing, it says so. The detailed findings (ids M-*, L-*, I-*) are tracked separately; this file names the main ones in its last section.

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
| **S**poofing a provider | HMAC-SHA256 over the raw body | `backend/src/p4desk/core/security.py:44-85` and `desk/signatures.py` (`verify_github`, `verify_stripe`) use constant-time compare. v2 secrets are per workspace and Fernet-encrypted. | v1 falls back to **public** demo secrets and only warns (`desk/app.py:16-22`) (M-4). *(mitigated, §9: a reachable writable server refuses to start with them)* |
| **T**ampering or replay | Stripe: signed timestamp. GitHub: none. | v2 Stripe window ±300 s (`security.py:66-69`). Dedup by Redis `SET NX` plus `UNIQUE(workspace_id, external_delivery_id)` (`webhooks.py:264`, `db/models.py:69`). Unverified posts get a synthetic id and cannot pre-claim a real one (`webhooks.py:270-273`). | v1 has no future-timestamp bound (`desk/signatures.py:81`) (L-1) *(mitigated, §9)*. GitHub's `X-GitHub-Delivery` is unsigned, so a captured body replays under new ids; documented (README-v2 Limitations, DESIGN M-6) (L-2) *(v1 mitigated, §9: body-hash dedupe; v2 mitigated, §10)*. The v2 unique key lacks the provider, a correctness nit (I-7) *(mitigated, §10)*. |
| **R**epudiation | Who sent what | Every post is stored with signature result and reason; correlation id (`webhooks.py:186-187`); v1 audit rows | The v1 catch-all stores anything, so stored rows prove nothing about the sender |
| **I**nformation disclosure | Secrets inside headers or payloads | v2 stores signature, `authorization` and `cookie` headers as `<present>` (`webhooks.py:41-42,101-111`). v1 redacts by header name (`desk/receiver.py:27-35`). | v2 stores other credential headers raw (L-7) *(mitigated, §10)* |
| **D**enial of service | Big bodies, floods | 1 MB cap (Content-Length and streamed). v2 limits invalid signatures to 60/60 s per (workspace, provider), failing closed (`webhooks.py:228-237`). | v2 still stores up to about 60 MB/min of unsigned payloads per (workspace, provider) and triages each one (M-2) *(mitigated, §10: 8 KB cut and retention; unsigned posts never reach the model)*. v1 has no limit on writable servers (L-11) *(mitigated, §9)*. Valid v2 posts are never rate-limited (M-1). |
| **E**levation of privilege | Unsigned input choosing actions | v2: unsigned deliveries never reach Claude and never set the probe URL (`agent/classifiers.py:141-155`, `agent/nodes.py:104-113`) | none found |

### B2: v2 API clients to the API

| Threat | In place | Residual |
|---|---|---|
| Spoofing a user | scrypt (N=2^14) with a dummy hash for unknown e-mails (`core/security.py:88-120`). Login is throttled per e-mail and per IP in Redis, failing closed (`api/v1/auth.py:43-90`). JWT is HS256-only with required claims (`security.py:142-159`). Start-up refuses a public or short `JWT_SECRET` or a missing `FERNET_KEY` (`core/config.py:50-66`). | Per-e-mail lockout DoS (documented) (L-4) *(mitigated in part, §10)*. No revocation, logout, `aud` or `iss`; 1 h TTL (L-5) *(mitigated, §10)*. |
| Tampering or IDOR | Every incident route goes through `_owned` (foreign workspace → 404, `api/v1/incidents.py:59-65`). The decision `UPDATE` re-checks `workspace_id` and status (`incidents.py:247-260`). Break-it is restricted to the "demo" workspace (`demo_break_it.py:110-111`). Role and workspace are read from the DB row, not the token (`api/deps.py:48-65`). | none found |
| Repudiation | `decided_by`/`approved_by` user ids are stored; the `decision_applied` log line carries the user id | Logs are local stdout only |
| Information disclosure | The detail route never returns payload text. Headers are masked by value pattern (`incidents.py:72-77,171-185`). | `/docs` and `/openapi.json` are public; `/healthz` reports config state (I-1) *(docs mitigated, §10)* |
| DoS | SSE streams capped at 300 s each | No per-user stream cap (I-6) *(mitigated, §10)* |
| Elevation | `require_roles(admin, engineer)` on the writes | Admin and engineer are identical today |
| CSRF | Not applicable: bearer header auth, no cookies, no CORS middleware | none |

### B3: browsers to the v1 desk

| Threat | In place | Residual |
|---|---|---|
| Spoofing the reviewer | Single password with `compare_digest`; in-memory throttle 5 per 5 min per IP (`desk/web.py:149,336-351`); signed `SameSite=Strict` cookie, `Secure` when `SESSION_HTTPS_ONLY=1` (`web.py:172-173`) | One shared identity, no password policy, no server-side revocation on logout (L-9, L-10) *(mitigated, §9; the single shared identity remains)* |
| Tampering (CSRF) | A per-session token checked on every state-changing POST except `/try` (`web.py:80-83`) | No Host-header check, so DNS rebinding makes an attacker page same-origin with a localhost desk (M-6) *(mitigated, §9)* |
| XSS | Jinja autoescape on (`select_autoescape`); no `|safe` or `Markup`; model output is rendered as text (`templates/_diagnosis.html`) | No CSP, frame-ancestors, nosniff or Referrer-Policy (L-8) *(v1 mitigated, §9; v2 mitigated, §10)* |
| Information disclosure | Allowlist body redaction (`desk/redact.py`) and masking (`desk/masking.py`) before display | All read pages are public even on a writable server, and `compose.yaml` publishes on 0.0.0.0 (M-3) *(mitigated, §9)* |
| DoS | Per-IP limiter, but only in read-only mode (`web.py:152-169`); 200 KB cap on `/try` bodies | Writable servers have no limit (L-11) *(mitigated, §9)* |
| Elevation | `may_act` gates break-it and diagnosis when `OPEN_ACTIONS=0`; approve always needs the reviewer | `OPEN_ACTIONS` defaults to 1, so any visitor can start a paid `claude` run (M-5) *(mitigated, §9: 0 off loopback, and every live run is under a spend cap)* |

### B4: application to the Claude API (OWASP LLM Top 10)

| Risk | v2 | v1 |
|---|---|---|
| LLM01 prompt injection | Inputs: masked `error`/`message` (300 chars), allow-listed header values (including `user-agent`) and tool facts. The probe facts include the signed `endpoint_url` and the probed server's own `Location` header (each up to 2048 chars) and `tls_error`. All of it sits inside `<untrusted_data>`, with `<` neutralised (`core/masking.py:untrusted`, `agent/classifiers.py:194-207`). The prompt tells the model to ignore embedded instructions (`backend/prompts/diagnose_v2.md`). | Customer message, pasted text and tool results inside `<untrusted_data>` (`desk/diagnose/claude_loop.py:47-61,152`) |
| What an injection can achieve | Pick the cause and confidence from the enum and write the draft reply and notes. This can push a delivery into the **human approval queue** with a misleading draft. There is no auto-resolution: the `approve` route is an `interrupt()` that waits for a human decision (`agent/graph.py:73-74`, `agent/nodes.py:203-206`). `ground_evidence` checks the source label but not the fact text (`agent/causes.py:53`) (L-13) *(mitigated in part, §10: evidence must quote a shown value; a flagged reply always escalates)*. | Call the six tools with chosen arguments, including `replay_delivery` (own receiver only, previously valid signatures only, at most 3 per delivery) (L-12) *(mitigated, §9: the model gets the five read tools only)* |
| LLM05 output handling | Output is returned as JSON only; there is no v2 UI. The enum is enforced by a strict schema plus `normalise_verdict`. | Rendered autoescaped; evidence limited to tools that were really called (`claude_loop.py:165-168`) |
| LLM06 excessive agency | One tool (`submit_diagnosis`). Diagnostic tool arguments are chosen by code, not by the model (`agent/nodes.py:159-177`). | Five read tools; the write tool (replay) is kept for people *(§9)* |
| LLM02 sensitive information | Masking before the prompt (`core/masking.py`); the inspector never returns payload text; leak markers are scrubbed (`mcp_servers/__init__.py`) | `mask` and `redact_body` before every tool result |
| LLM10 cost / DoS | 3 attempts, `max_tokens` 2048, 60 s client timeout, 240 s triage timeout. Unsigned deliveries go to the rules classifier only. **No budget and no rate limit on signed traffic** (M-1) *(mitigated, §10)*. This applies only with `LLM_MODE=live` (the default is `off`, `core/config.py:40`) and only to deliveries that carry a failure signal; healthy ones are short-circuited before the graph. | Try-it live: daily DB cap plus per-IP daily limit (`desk/tryit.py:82-130`), which can be overshot (L-14). The desk `claude` engine has **no cap** (M-5). *(both mitigated, §9)* |

### B5: worker to the MCP child processes

- **In place:**
  - The children are separate processes. `net_probe` gets the MCP SDK's default allow-listed environment (verified: `mcp/client/stdio.py` merges `server.env` over `get_default_environment()`); `provider_inspector` gets only `DATABASE_URL` (`agent/mcp_client.py:166-172`).
  - Inspector queries run in `SET TRANSACTION READ ONLY` plus `default_transaction_read_only=on` (`provider_inspector_server.py:103-107,117-121`).
  - Tool error text is never echoed (`mcp_client.py:tool_error`).
- **Residual:**
  - The inspector child calls `get_settings()`, which parses the repo `.env` in a local run, so it does see the app secrets in memory. This contradicts DECISIONS #41.
  - It connects with the app's read-write role; read-only is a session setting, not a grant (L-6). *(mitigated, §10: a SELECT-only role, no `.env`)*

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
  - The non-routable 2001:db8::/32 and 2001:10::/28 are not listed. Low impact (I-2). *(mitigated, §10, with a port allowlist)*

### B7: source to build and deploy

- **In place:**
  - CI has `permissions: contents: read` and runs on `pull_request` (not `pull_request_target`).
  - Both images run as non-root.
  - The v2 data services are not published; the v2 API and Langfuse bind to 127.0.0.1.
  - The Pyodide download in the Pages build is checksum-verified.
- **Residual:**
  - The HF Space builds from an unpinned `main` tarball. *(mitigated, §9: a commit SHA; the Space itself is rebuilt by the owner)*
  - Actions and images are pinned by tag; requirements are not hashed; the embedding model is downloaded at runtime (L-17). *(actions pinned by SHA, §9; images by digest except MinIO, §10; v1 hashes and the model remain)*
  - The root `.dockerignore` lets local-only files (`.claude/`, venvs, a future seed-credentials file) into the v1 image (L-15). *(mitigated, §9)*
  - One `.env` is fed to every container of both stacks (L-16). *(v1 container mitigated, §9; v2 mitigated, §10)*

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

1. ~~**v2 LLM cost and abuse on the signed path.** No budget or rate limit; a GitHub signed body can be replayed with new delivery ids. This matters when `LLM_MODE=live` and the delivery carries a failure signal (M-1).~~ Mitigated (§10).
2. ~~**v2 storage and triage of unauthenticated posts.** Up to about 60 MB/min per (workspace, provider), kept with no retention (M-2).~~ Mitigated (§10).
3. ~~**v1 on a writable, reachable server.** Read pages are public (M-3), the public default webhook secrets are accepted (M-4), and a visitor can start a `claude` engine run with no spend cap (M-5).~~ Mitigated (§9).
4. ~~**DNS rebinding against a localhost v1 desk.** There is no Host allowlist (M-6).~~ Mitigated (§9).

Then, all low:
- prompt-injection steering of the draft reply into the approval queue (L-13; mitigated in part, §10);
- ~~v1's autonomous `replay_delivery` tool (L-12);~~ mitigated (§9);
- ~~missing security headers (L-8);~~ mitigated (§9, §10);
- ~~JWT and session revocation (L-5, L-9);~~ mitigated (§9, §10);
- ~~the inspector child's `.env` access and DB role (L-6);~~ mitigated (§10);
- ~~credential-bearing headers stored raw in v2 (L-7);~~ mitigated (§10);
- Docker build-context, `.env`-sharing and supply-chain pinning gaps (L-15, L-16, L-17); L-15 and L-16 mitigated, L-17 in part (§9, §10).

Accepted and documented by the project: GitHub's unsigned delivery id and missing timestamp (README-v2 Limitations, DESIGN M-6); login lockout trade-offs; the 30 s window for an old secret after rotation; the CSRF exemption for `/try` (DECISIONS #34).

Not covered: dependency CVEs (to be run with pip-audit or `uv` audit), container image CVEs, and dynamic testing against a running deployment. Since then CI runs `pip-audit` on both stacks and gitleaks over the history (§9); a local trivy scan found no vulnerable dependency.

## 9. v1 hardening status (branch `hardening`)

Every v1 finding of the review, what changed and the regression test. Tests are in `tests/test_security_fixes.py` unless named otherwise; the end-to-end check of the CSP is `tests/e2e/test_e2e_desk.py::test_strict_csp_breaks_nothing`. Commits: `d0e83f5` (pages without inline script), `b8ebe88` (the app fixes and their tests), `88278bc` (seed/MCP as loopback, spend cap fails closed), `b58bd27` (CI: actions pinned, gitleaks, pip-audit), `1b59e6f` (Docker and the HF build).

| Finding | Status | Change | Test |
|---|---|---|---|
| M-3 read pages public on a writable server | mitigated | `PUBLIC_READS` (default: on only for a loopback bind with `OPEN_ACTIONS=1`); when off, every GET except `/`, `/login`, `/health`, `/try*`, `/static/*`, `/demo-api/*` needs the reviewer (`desk/web.py` `read_only_and_rate_limit`, `open_read`). The read-only demo stays public. Compose publishes `127.0.0.1:8000:8000`. | `test_private_server_pages_redirect_to_login`, `test_private_server_keeps_login_try_health_static_and_api_open`, `test_read_only_demo_pages_stay_public`, `test_compose_publishes_on_loopback_only` |
| M-4 public default webhook secrets | mitigated | `desk/config.py` `enforce_config`, called by `create_app`: writable + not loopback + a public secret raises `UnsafeConfig` unless `ALLOW_DEMO_SECRETS=1`. Loopback runs only warn. | `test_exposed_writable_server_with_demo_secrets_refuses_to_start`, `test_loopback_and_read_only_runs_start_with_the_defaults` |
| M-5 `claude` engine without a spend cap | mitigated | `desk/spend.py` (`LiveBudget`, `Slots`, `worst_case_call_usd`); `desk/diagnose/engines.py` `live_run`: a slot (`CLAUDE_MAX_CONCURRENT`), a reservation of `CLAUDE_RUN_MAX_USD` under `CLAUDE_DAILY_CAP_USD` in SQLite, settled to the real cost. `ClaudeEngine` refuses a call whose worst case would pass the reservation, and a call that raised (it may still have been billed) counts at its worst case, as in v2 (branch review L-3). `DESK_CASSETTES=record` records only from the evals CLI: a desk incident in record mode replays an existing recording or is refused (`recording_refused`), never an uncapped live run (branch review L-2). Incidents are limited per address (`INCIDENTS_PER_IP_PER_MINUTE`: `claude` engine always, every engine off loopback). `OPEN_ACTIONS` defaults to 0 off loopback (DECISIONS #70, #78). | `test_live_engine_runs_reserve_against_a_persisted_daily_cap`, `test_engine_stops_before_a_call_could_pass_its_run_limit`, `test_live_runs_are_limited_globally`, `test_claude_incidents_are_rate_limited_per_address`, `test_env_defaults_close_reads_and_actions_off_loopback`, `test_web_incidents_never_record_live`, `test_failed_model_call_is_charged_its_worst_case`, `test_a_missing_recording_is_not_charged` |
| M-6 no Host validation (DNS rebinding) | mitigated | `desk/security.py` `HostAllowlist` (outermost middleware) with `ALLOWED_HOSTS`; default: loopback names, `*.hf.space`, `p4-integration-desk-demo.fly.dev`. Handles `[::1]:port`. The in-process clients' names (`testserver`, `desk.internal`) are not on the list (branch review L-5): `in_process` admits them only when `scope["server"]` names the same host, which only an in-process client sets; uvicorn puts the socket's IP there. | `test_rebound_host_header_is_refused`, `test_allowed_hosts`, `test_refused_hosts`, `test_test_names_are_refused_from_a_socket_but_work_in_process`, `test_replay_tool_works_on_a_server_with_its_own_allowed_hosts`, `test_hugging_face_space_config_serves_public_pages`, `test_fly_config_serves_public_pages` |
| L-1 no future bound on Stripe timestamps | mitigated | `desk/signatures.py` `verify_stripe`: `timestamp_in_future` beyond 300 s. | `test_stripe_signature_dated_in_the_future_is_refused`, `test_receiver_rejects_a_future_stripe_timestamp` |
| L-2 GitHub dedupe on an unsigned header (v1 half) | mitigated | `desk/db.py` `enqueue`: for GitHub, a body hash already queued under another delivery id is a duplicate, and a failed event is requeued only with its own body (`events.body_sha256`, added to old files by `_migrate`). Stripe signs its own event id, so it is unchanged. `GITHUB_BODY_DEDUPE=0` turns the body-hash check off; only the semisynth benchmark builder does that, so the frozen sets rebuild exactly as labelled. | `test_same_github_body_under_a_new_delivery_id_is_a_duplicate`, `test_requeue_keeps_the_original_payload`, `test_old_database_gets_the_new_column` |
| L-8 no security headers (v1 half) | mitigated | `desk/security.py` `SecurityHeaders`: CSP `default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'self' https://huggingface.co https://*.hf.space; base-uri 'none'; form-action 'self'`, nosniff, `Referrer-Policy: same-origin`, `Permissions-Policy`, HSTS with `SESSION_HTTPS_ONLY=1`. No `X-Frame-Options` (it cannot allow the HF iframe). The inline script moved to `desk/static/desk.js`, the `onchange=` handlers became `data-autosubmit`, the meter widths became `.w-N` classes. | `test_security_headers_on_pages_json_and_static`, `test_hsts_only_on_https_hosts`, `test_no_inline_script_style_or_handlers_in_any_page`, e2e `test_strict_csp_breaks_nothing` |
| L-9 logout does not revoke the session | mitigated | A server-side nonce per login (`reviewer_sessions`); `is_reviewer` checks it and logout deletes it (`desk/web.py`). | `test_copied_cookie_stops_working_after_logout` |
| L-10 weak login controls | mitigated in part | Start-up refuses a `REVIEWER_PASSWORD` under 12 characters off loopback; the 5-per-5-min throttle is kept in SQLite (`login_attempts`, address hashed). `REVIEWER_PASSWORD_HASH` (`scrypt:<n>:<r>:<p>:<salt hex>:<hash hex>`, `python -m desk.passwords`) wins over the plaintext, a malformed hash stops an exposed server, and both are compared in constant time on bytes (`desk/passwords.py` `check_reviewer_password`, DECISIONS #77). Still one shared identity, audited as "reviewer". | `test_short_reviewer_password_refused_on_an_exposed_server`, `test_login_throttle_is_kept_in_the_database`, `test_reviewer_password_hash_logs_in_and_plaintext_is_not_needed`, `test_hash_wins_over_plaintext_and_comparisons_are_constant_time_on_bytes`, `test_malformed_reviewer_password_hash_is_refused_on_an_exposed_server`, `test_reviewer_password_hash_reaches_the_compose_container` |
| L-11 unauthenticated input without limits | mitigated | The per-address limiter runs on every writable server that is not loopback; unsigned, bad-signature and unknown-path bodies are stored cut to 8 KB (a genuine but late Stripe body, and a correctly signed body posted to a wrong path, are kept whole for `verify_signature`; cutting the latter lowered the offline engine's confidence on 8 wrong-path GitHub cases of p4-semisynth-v2 until this was fixed); retention deletes the oldest deliveries past `DESK_MAX_DELIVERIES` (20,000) that no event, incident or replay refers to, checked every 500 inserts. Their audit rows stay, so unsigned traffic cannot erase the record of a forged signature (branch review L-6); the audit table has its own cap, `DESK_MAX_AUDIT_ROWS` (1,000,000, oldest first, `desk/db.py` `prune_audit`). The demo API's GET still stores a row per call; on a reachable server it is rate-limited like everything else. | `test_exposed_writable_server_rate_limits_every_visitor`, `test_unsigned_bodies_are_stored_cut_to_8_kb`, `test_a_late_but_genuine_stripe_body_is_kept_whole`, `test_a_signed_body_posted_to_a_wrong_path_is_kept_whole`, `test_retention_prunes_old_unreferenced_deliveries`, `test_retention_runs_by_itself_every_500_deliveries`, `test_flooding_deliveries_does_not_erase_the_audit_of_a_forgery`, `test_audit_table_has_its_own_larger_cap` |
| L-12 model-chosen `replay_delivery` | mitigated | Live runs get `LIVE_TOOLS` (five read tools + submit). The recorded evals keep offering the six-tool list their cassettes were keyed with; any `replay_delivery` the model asks for is refused at dispatch and audited (`desk/diagnose/claude_loop.py`). The MCP server and the offline engine keep the tool. | `test_live_tool_list_has_no_write_tool`, `test_model_requested_replay_is_refused_and_audited`, `test_mcp_server_keeps_replay_for_people` |
| L-14 Try-it cap can be overshot | mitigated | The $0.30 reservation is now the run's hard limit (the engine checks the worst case before every call; `max_tokens` 4096 on this path), and live tries share the global slots. | `test_try_live_shares_the_slots_and_enforces_its_reservation` |
| L-15 Docker build context | mitigated | The root `Dockerfile` copies only `start.py`, `desk/`, `prompts/`, `evals/cassettes/` and `evals/results/latest.json`; `.dockerignore` also drops `**/.env*`, `.claude`, `.superpowers`, `backend`, venvs, caches and seed-credential files. | `docker build` and `/health` checked by hand |
| L-16 shared `.env` (v1 half) | mitigated (v1 half) | `compose.yaml` no longer passes the whole `.env` (`env_file`) to the v1 container: it lists only the v1 settings, which Compose reads from `.env`, so `JWT_SECRET`, `FERNET_KEY` and the other v2 keys never reach it. An empty value means the app default (`desk/config.py` `load_settings` treats `NAME=` as not set). The v2 half is in §10. | `test_compose_publishes_on_loopback_only` |
| L-17 supply chain (v1 parts) | mitigated in part | Every GitHub Action is pinned to a commit SHA with its version in a comment; the HF Dockerfile builds `ARG REF=<commit SHA>` (bump it to deploy, then rebuild the Space: the owner's account). The root and HF Dockerfiles now use the `python:3.12-slim` base by digest (§10). Hashed requirements for v1 remain open. | review of `.github/workflows/*.yml` and `deploy/huggingface/Dockerfile` |
| Scanners | done | gitleaks: `.gitleaks.toml` (narrow allowlists), 0 findings over the history, and a CI job. pip-audit: a CI job for `requirements.txt` and `backend/uv.lock` (not run locally). bandit B608: `add_delivery` accepts only the table's columns (`DELIVERY_COLUMNS`); `list_recent_deliveries` annotated. trivy DS-0026: `HEALTHCHECK` in the root and HF Dockerfiles. | `test_delivery_columns_match_the_table` |

No I-6 item concerns v1.

Residual risks after these changes (v1):
- **Exposure is inferred from `DESK_HOST`.** `start.py` and the Docker image set it; a server started some other way (for example `uvicorn desk.app:create_app --factory --host 0.0.0.0` with no `DESK_HOST`) counts as loopback and gets the open defaults. Set `DESK_HOST` to the address you bind.
- **One address behind a proxy or Compose.** Behind Docker's port publishing every client arrives from the bridge address unless `CLIENT_IP_HEADER` names a header a trusted proxy sets, so the per-address limiter and login throttle are one shared bucket (webhook bursts included).
- **The spend limits are an upper estimate.** The worst case counts every byte sent as a token plus a fixed allowance for framing; a call that failed counts at that worst case; the SDK's own retries of a failed request are not counted. The Anthropic console spend limit (the owner's account) stays the hard backstop.
- **The diagnose prompt still mentions `replay_delivery`.** `prompts/diagnose_system.md` is part of every cassette key, so it was not edited; live runs are not offered the tool (strict tool use cannot call it), and recorded runs that ask for it are refused.
- **Hosted copies run an older commit until the owner redeploys.** The HF Dockerfile pins the last commit on `main` at the time of the fix; bump `REF` after merging (docs/DEPLOY.md). Whether the Space's proxy forwards a `*.hf.space` Host header could not be checked here: if it does not, every page gets 400 until `ALLOWED_HOSTS` names what it sends. The first refusal of each name is logged (`desk.security`, branch review L-4), and docs/DEPLOY.md gives the steps.

## 10. v2 hardening status (branch `hardening`)

Every v2 finding of the review and the v2 half of the shared ones. Tests are in `backend/tests/test_security_v2.py` unless named otherwise. Paths are under `backend/src/p4desk/`.

| Finding | Status | Change | Test |
|---|---|---|---|
| M-1 LLM cost and abuse on the signed path | mitigated | `agent/spend.py`: `CostGuard` reserves the worst case of all attempts in Postgres (`llm_spend`, migration 0007) under a global and a per-workspace daily cap, settles to the metered cost (`MeteredClient`), and limits Claude calls per (workspace, provider) in Redis. Over a limit or without its stores it files `needs_human`, never auto-approved. Prices are keyed by model id; an unpriced `ANTHROPIC_MODEL` is refused before any call (branch review M-A). Wired in `agent/runner.py` `default_deps` (DECISIONS #71, #79). | `test_unpriced_model_is_never_called_and_goes_to_a_human`, `test_prices_are_keyed_by_model`, `test_live_triage_reserves_and_settles_to_the_metered_cost`, `test_over_the_daily_cap_goes_to_a_human_without_a_call`, `test_per_workspace_cap_leaves_other_workspaces_alone`, `test_claude_calls_are_rate_limited_per_workspace_and_provider`, `test_cost_guard_fails_closed_without_its_stores`, `test_live_mode_wires_claude_behind_the_cost_guard_and_the_unsigned_rule` |
| L-2 GitHub dedupe on an unsigned header (v2 half) | mitigated | `api/v1/webhooks.py`: signed GitHub posts also claim `dedupbody:{ws}:github:{sha256}` for 24 h; a body already claimed under another delivery id is answered `duplicate`. Unsigned posts never claim it; a failed enqueue releases it. `GITHUB_BODY_DEDUPE=0` turns it off. | `test_same_github_body_under_a_new_delivery_id_is_a_duplicate`, `test_same_github_delivery_id_is_still_answered_by_the_id_dedup`, `test_unsigned_github_body_never_claims_the_body_hash`, `test_failed_enqueue_releases_the_body_key`, `test_github_body_dedupe_can_be_switched_off`, `test_stripe_bodies_are_not_body_deduped` |
| M-2 storage and triage of unauthenticated posts | mitigated | `api/v1/webhooks.py` `stored_unsigned_payload`: an unsigned body over `UNSIGNED_BODY_MAX_BYTES` (8 KB) is stored as its masked head with a note. `db/repositories.py` `purge_unsigned`, run hourly by `worker/arq_worker.py` `purge_unsigned_deliveries` (age and row-count limits). Unsigned deliveries never reach the model (`classify`'s unsigned rule, checked behind the cost guard). The 60/min invalid-signature limiter is unchanged (DECISIONS #72). | `test_unsigned_body_over_8_kb_is_stored_cut_with_a_note`, `test_small_unsigned_and_large_signed_bodies_are_kept_whole`, `test_unsigned_deliveries_never_reach_the_wrapped_classifier`, `test_retention_purges_old_and_excess_unsigned_rows_only`, `test_retention_job_reads_its_settings` |
| L-4 login lockout of a known account | mitigated in part | `api/v1/auth.py`: failures count per (e-mail, address) (5), per e-mail across addresses (50) and per address (20); a success clears its pair and gives back its hits (`core/ratelimit.py` `email_ip_key`). Someone with many addresses can still reach the any-address backstop. | `test_one_address_cannot_lock_an_account_out_for_another`, `test_guesses_spread_over_addresses_meet_the_any_ip_limit` |
| L-5 JWT revocation and claims | mitigated | `core/security.py` `issue_token`/`decode_token`: `iss`, `aud`, `ver` required. `users.token_version` (migration 0006) is checked in `api/deps.py`; `POST /api/v1/auth/logout` and `cli.py set-password` bump it (DECISIONS #73). An SSE stream already open is not cut on logout. | `test_logout_revokes_every_earlier_token`, `test_password_change_revokes_tokens`, `test_tokens_for_another_issuer_or_audience_are_refused`, `backend/tests/test_jwt.py::test_issuer_audience_and_version_are_required_and_checked` |
| L-6 inspector child `.env` access and DB role | mitigated | `mcp_servers/provider_inspector_server.py` no longer imports the app settings; `agent/runner.py` `inspector_database_url` passes `INSPECTOR_DATABASE_URL` only (dev/test fall back to `DATABASE_URL` with a warning; production without it turns the inspector off). `cli.py ensure-inspector-role` creates a read-only role with `SELECT` on `webhook_deliveries` only; Compose's `migrate` runs it. | `test_inspector_child_never_loads_the_app_settings`, `test_production_without_a_read_only_url_turns_the_inspector_off`, `test_inspector_role_can_read_deliveries_and_nothing_else` |
| L-7 credential-bearing headers stored raw | mitigated | `core/masking.py` `is_sensitive_header_name`; `api/v1/webhooks.py` `_sanitise_headers` stores `<redacted>`; `api/v1/incidents.py` `_masked_value` redacts old rows on output. The OAuth scope headers are kept. | `test_sensitive_header_names`, `test_credential_headers_are_redacted_at_storage` |
| L-8 security headers (v2 half) | mitigated | `api/main.py` `SecurityHeaders` (pure ASGI): `nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, CSP `default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'` (not on the dev docs pages), `Cache-Control: no-store` on `/api/`. | `test_security_headers_on_api_and_health_responses` |
| L-13 prompt-injection steering of the draft reply | mitigated in part | `agent/causes.py` `verify_evidence` (Claude verdicts: unquoted evidence dropped, confidence low) and `check_reply` (links outside `REPLY_URL_ALLOWED_DOMAINS`, replies over 2,000 characters); `agent/confidence_gate.py`: a flagged reply always escalates (DECISIONS #74). Quoting is a heuristic: injected text in a signed payload is itself "shown", and an obfuscated link can be missed. | `test_evidence_quoting_a_shown_value_is_kept`, `test_evidence_quoting_nothing_shown_is_unverified`, `test_unverified_llm_evidence_is_dropped_and_confidence_lowered`, `test_reply_checks_flag_foreign_links_and_cut_long_replies`, `test_reply_check_finds_bare_hosts_ips_and_defanged_links`, `test_reply_check_leaves_allowlisted_hosts_event_types_and_times_alone`, `test_a_flagged_reply_never_routes_to_approval`, `test_injected_reply_with_a_phishing_link_is_escalated_not_approved`, `test_fabricated_llm_evidence_routes_to_a_human`, `test_rules_verdicts_skip_the_llm_evidence_check` |
| L-16 shared `.env` (v2 half) | mitigated | `docker-compose.yml`: no `env_file`; each service lists its own settings; `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `INSPECTOR_DB_PASSWORD`, `JWT_SECRET` and `FERNET_KEY` are required (`${VAR:?}`); Redis runs with `--requirepass`; `migrate` refuses the `p4` password. The worker still gets `JWT_SECRET`/`FERNET_KEY` (its start-up check needs them). | `test_compose_passes_per_service_env_and_requires_its_secrets`; also `docker compose config` with a throwaway env file and with a value missing (fails), and a throwaway stack brought up and checked by hand |
| L-17 supply chain (v2 parts) | mitigated in part | `backend/Dockerfile`, the root `Dockerfile`, `deploy/huggingface/Dockerfile` and every `docker-compose.yml` image pinned by digest, except MinIO (its registry refused an anonymous digest lookup; tag only, commented). fastembed 0.9.1 cannot pin a model revision: documented control is the cache volume plus `HF_HUB_OFFLINE=1` (README-v2). | `test_images_are_pinned_by_digest_and_the_api_image_has_a_healthcheck` |
| I-1 API docs in production | mitigated | `api/main.py`: `/docs`, `/redoc`, `/openapi.json` only with `APP_ENV=dev`/`test`. | `test_docs_are_served_only_in_dev_and_test` |
| I-2 SSRF gaps in the probe | mitigated | `core/security.py` blocks 2001:db8::/32 and 2001:10::/28; `mcp_servers/net_probe_server.py` refuses ports outside `NET_PROBE_ALLOWED_PORTS` (default 80, 443, 8080, 8443) before any DNS lookup. | `test_documentation_and_orchid_ipv6_ranges_are_blocked`, `test_probe_refuses_ports_outside_the_allowlist`, `test_allowed_ports_setting` |
| I-6 resource limits (v2) | mitigated in part | `api/v1/incidents.py` `sse_slot`: at most `SSE_MAX_STREAMS_PER_USER` (5) open streams per user, 503 if Redis is down. No rotation endpoint or minimum length for webhook secrets; file modes are not enforced on Windows. | `test_sse_streams_per_user_are_capped` |
| I-7 delivery key without the provider | mitigated | Unique key `(workspace_id, provider, external_delivery_id)` (migration 0005; `db/repositories.py` `DELIVERY_CONFLICT_KEY`, also used by the outbox replay). The SQLite outbox keeps its stricter key; a clash there falls back to a direct insert. | `test_same_external_id_from_two_providers_is_two_deliveries`, `test_unique_constraint_includes_the_provider` |
| Branch review M-B: outbox without a volume in Compose | mitigated | `docker-compose.yml`: the api service mounts the `outbox` named volume at `/var/lib/p4desk/outbox`, and any non-empty `WEBHOOK_OUTBOX_DIR` maps to that path (`${WEBHOOK_OUTBOX_DIR:+/var/lib/p4desk/outbox}`); unset stays off (DECISIONS #81). | `test_compose_puts_the_opt_in_outbox_on_a_named_volume`; `docker compose config` with a throwaway env file |
| Branch review M-C: ack latency measured only on the opt-in path | mitigated (docs, tests) | README-v2 "Gateway ack latency" now opens with: the target holds only with the outbox on a fast local disk; the default path met it in no recorded run. Its counts and ranges are recounted from the recorded runs (9 of 14, p95 27-48 ms; DECISIONS #69 corrected). A second perf test measures the default path with a loose regression bound (p95 < 5,000 ms). | `test_ack_latency_p95_under_50ms` (outbox on), `test_ack_latency_default_path_regression_bound` (`-m perf`) |
| Branch review L-7: outbox poison entries and data at rest | mitigated | `api/outbox.py`: the file is created 0600 (POSIX; also its `-wal`/`-shm`), `PRAGMA secure_delete=ON` (copies can stay in the WAL until a checkpoint); an entry whose replay fails for a reason of its own (`IntegrityError`, `DataError`, a bad value; never a connection failure) is retried at most `WEBHOOK_OUTBOX_MAX_ATTEMPTS` (40, about 10 min) times, then moved to `outbox_dead` with an ERROR log; an entry that no longer decodes is moved at once and never blocks the others (DECISIONS #81). | `test_poison_entry_is_dead_lettered_after_n_failed_replays`, `test_postgres_outage_never_dead_letters_an_entry`, `test_an_undecodable_entry_is_dead_lettered_not_blocking_the_rest`, `test_outbox_file_is_private` (POSIX only), `test_outbox_overwrites_what_it_deletes`, `test_an_old_outbox_file_gets_the_new_columns` (`backend/tests/test_outbox.py`) |
| Branch review L-8: one outbox shared by several API processes | mitigated | `api/outbox.py` `Outbox.open` takes an exclusive OS lock (`fcntl.flock`, `msvcrt.locking` on Windows) on `webhook-outbox.lock` in the directory; a second process on the same directory gets `OutboxLocked` and the API does not start. The lock goes with its process, so a crash never blocks the next start-up's replay. Documented: one `WEBHOOK_OUTBOX_DIR` per API process. | `test_a_second_process_on_the_same_directory_refuses_to_start` (`backend/tests/test_outbox.py`) |
| Healthcheck | done | `backend/Dockerfile` `HEALTHCHECK` with Python `urllib` against `/healthz`; disabled for `migrate` and `arq-worker` in Compose. | `test_images_are_pinned_by_digest_and_the_api_image_has_a_healthcheck`; throwaway Compose stack |

Residual risks after these changes (v2):
- **Spend estimates.** Prices are per model id in code (`agent/spend.py` `PRICES`); a model with no row is refused, never called (branch review M-A, DECISIONS #79), so a new model needs its row first. The SDK's own retries are not counted. The Anthropic console spend limit (the owner's account) stays the hard backstop.
- **GitHub replay after 24 h.** The body hash is kept for 24 h; a replay after that is new and only the cost guard limits it. A genuine redelivery under a new id within 24 h is a duplicate.
- **L-13 is a heuristic.** It shows evidence cites something the model saw, not that it is true; links are found by scheme, as a bare host under any top-level label, as a bare IP address, or defanged (branch review L-1, DECISIONS #80); a link spelled out or split up can still be missed. The recorded benchmark rows hold no evidence or reply text, so only the gate itself could be replayed (same outcomes). A fresh free benchmark run differs on v2-085 (`claude_v1_replay`; 1 of 520 rows per run, 3 of 1,560 over the recorded runs): its reply links the desk's own example host, so it escalates (DECISIONS #74); the recorded `claude_v2` replies were not kept, so they cannot be checked; deployments add their receiver host to `REPLY_URL_ALLOWED_DOMAINS`.
- **Existing Compose volumes.** A `pgdata` volume created with `p4`/`p4` must have its password changed (or the volume recreated) before `migrate` accepts it; the inspector role appears once `migrate` reruns.
- **The fastembed model and the MinIO image are not pinned** (see L-17).
- **Tokens live their TTL unless revoked**; there are no refresh tokens, and an open SSE stream survives logout until it ends (300 s at most).
