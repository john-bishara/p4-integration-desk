# CV / Upwork entry: p4-integration-desk v2 (draft)

Draft for John to edit. Every figure comes from `backend/benchmarks/results/2026-12-07-baseline-lookup-offline-claude_v1_replay.json` (run 7 Dec 2026) or, for latency, the `-m perf` test runs made right after it; the Wilson intervals for gate and retrieval rates are computed from that file's counts. The benchmark is synthetic: 130 cases written for this project (81 EN / 49 DE; 61 dev / 69 held-out). Do not use these numbers without the words "synthetic benchmark".

## CV bullets

**Webhook incident triage platform (Python, FastAPI, Postgres/pgvector, Redis/ARQ, LangGraph, MCP)**. Built with Claude Code under my direction.

- Added a confidence gate in front of human approval. On the 69 held-out cases of a synthetic benchmark, the offline rules engine auto-approved 32 of 69 (46.4%, Wilson 95% CI 35.1–58.0%), and all 32 approvals named the right cause (precision 100.0%, CI 89.3–100%); the rest went to a human.
- Built hybrid retrieval (pgvector cosine + `simple` tsvector, Reciprocal Rank Fusion) over 21 runbook chunks: the correct runbook was in the top 3 for 74 of 111 cases (66.7%, CI 57.5–74.7%; synthetic benchmark, 19 needs-human cases excluded). It reached 17 of 17 when a case had an API-call record and 32 of 44 when it had a webhook delivery, but only 8 of 28 when the case had neither a delivery nor error text.
- Re-ran a frozen 130-case EN/DE synthetic benchmark through the new LangGraph pipeline (4 engines × 3 runs, 1,560 runs, $0): the offline engine scored 72.3% on all 130 cases (CI 64.1–79.3%), identical to v1 case for case. v1's Claude result (91.8% held-out) is reproduced only as v1 parity via replay (no new paid run); a live Claude run for v2 is not measured yet.
- Moved webhook intake to an async gateway: HMAC check (plus a 5-minute timestamp window for Stripe), Redis `SET NX` plus a Postgres unique key for dedup, ARQ queue, Postgres-checkpointed pause and resume for human approval, JWT roles, and an SSRF guard checked after DNS resolution. Measured ack latency p50 35–37 ms and p95 51–56 ms over 2 local runs of 50 webhooks; this missed the test's own p95 target of 50 ms.

Background line, if used: 3 years Tier-3 support for Microsoft enterprise customers (via Concentrix).

## Upwork version

I build webhook and API integration tooling that tells you *why* a delivery failed, then waits for an engineer to approve the fix. In my portfolio project (built with Claude Code under my direction), Stripe and GitHub webhooks are acknowledged straight away (exercised with simulated deliveries; not yet connected to live Stripe/GitHub). A queue worker then runs a LangGraph pipeline that checks the signature, rate-limit and OAuth-scope evidence, retrieves the matching runbook and drafts a reply. Anything it is not confident about goes to a human. Synthetic benchmark (130 English/German cases written for the project, 69 held out): with the rule-based engine (no LLM) as classifier, the confidence gate auto-approved 46.4% of held-out cases (32 of 69; 95% CI 35.1–58.0%), with no wrong approval (32 of 32 correct; 95% CI 89.3–100%). Retrieval found the right runbook in the top 3 for 66.7% of 111 cases (95% CI 57.5–74.7%), and I report where it fails (cases with no delivery data: 8 of 28). The stack is FastAPI, Postgres + pgvector, Redis + ARQ, LangGraph, MCP and Docker Compose. Background: 3 years Tier-3 support for Microsoft enterprise customers (via Concentrix).
