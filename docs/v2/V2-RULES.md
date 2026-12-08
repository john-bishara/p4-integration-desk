# Standing rules for the v2 builds (7 Dec 2026)

These rules apply to p4-integration-desk v2, p2-support-agent v2 and eu-doc-finops-engine. Where they conflict with the blueprint, these rules win.

## Automation (John: "automate everything for me from here")
- John chose the design. The blueprint in `docs/v2/BLUEPRINT.md` is the approved spec, so skip interactive brainstorming. Write `docs/v2/DESIGN.md` (short), then invoke `superpowers:writing-plans`, then `superpowers:subagent-driven-development` with `superpowers:test-driven-development`, `superpowers:verification-before-completion`, the `/code-review` skill and `superpowers:finishing-a-development-branch`.
- Don't stop to ask about open design points. Decide, and record each decision in `docs/v2/DESIGN.md` as "Ruling: what — why — cost if wrong".
- Stop and ask John only for:
  - **Secrets.** He types every API key into `.env` himself. Until a key exists, build against fakes or recorded fixtures and say which parts are waiting on keys.
  - **Accounts.** Any account sign-up (Langfuse cloud, Slack app, Meta/WhatsApp, hosting) is his.
  - **Money.** Any paid model run over $2, or more than $10 in total per project.
  - **Push, PR and merge.** Commit locally on the v2 branch. Push or open a PR only after John says OK. Never merge without his OK.
  - **Destructive operations.** Anything that can't be undone.

## Protect v1 (CVs, Upwork and live applications link to it)
- Work on the branch `v2` (or `v2/*` feature branches). `main`, GitHub Pages and the README's numbers stay untouched until v2 is re-measured and John approves the swap. The tag `v1.0` marks what is live.
- Keep v1's benchmarks and data. v2 re-runs them and reports whatever it measures. A number is never a target you tune toward, and the benchmark is never rewritten to fit.

## Honesty
- Report only numbers that were measured, with the dataset size. If data is synthetic or seeded, say so in one plain line next to the number.
- Label any mock or simulated channel as simulated.
- Never claim John hand-wrote code. Never write "ex-Microsoft". His background is "3 years Tier-3 support for Microsoft enterprise customers (via Concentrix)".

## Money and tools
- John has no budget, so prefer free and local options:
  - Embeddings: local models such as `bge-m3` or `bge-small` via sentence-transformers or fastembed. The vector dimension follows the chosen model; `VECTOR(1536)` in the blueprint is only an example.
  - Reranking: a local cross-encoder or FlashRank.
  - Langfuse: self-hosted in Docker if that's practical; otherwise the cloud free tier, which needs John's account.
  - Optional paid services (LiteLLM fallback providers, hosting, Cohere) must sit behind a switch and default to off.
- The default LLM is Claude through John's Anthropic key, with recorded/replay mode for CI so CI costs $0.

## Verify before you claim
- For library and API facts (LangGraph, the MCP SDK, ARQ, Celery, pgvector, Presidio, Docling, Langfuse, the VIES REST API), check Context7 first.
- For anything else you're unsure of, ask Google AI Mode in Chrome (google.com → AI Mode / وضع AI) with context, without John's personal data. Say what you checked.

## Learning: non-blocking (John's original reason for these rebuilds)
- After each completed plan task, add ONE exercise for John at `learning/exNN_<topic>.py`. It is a 10–20 line function stub with a docstring, type hints and a failing test in `learning/tests/`.
- Keep `learning/` out of the main CI run. These exercises never block the build. Production code is complete without them.
- Append a 3–6 line "why we chose this" entry to `docs/DECISIONS.md` for every non-obvious pattern, so John can defend it in interviews.

## Done for a phase
- Docker Compose comes up, tests are green, ruff and mypy are clean, and the benchmark has been re-run with its results in the README draft (`docs/v2/README-v2.md`; the live README stays v1).
- `docs/CV-ENTRY.md` has a draft of the CV/Upwork entry using the measured numbers.
- A short report to John covers: what works, what waits on him (keys or accounts), money spent, and what's next.
