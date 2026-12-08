# Tech explained: the stack, in my own words

This project was built with Claude Code under my direction. I own the spec, the acceptance tests, the evals and the handover. This page is how I explain each part in an interview. Each section says what the part does here, why I chose it, and a likely question with a short answer. For my background: Tier-3 support for Microsoft customers via Concentrix.

The one headline number I quote: 91.8% right root cause on 69 held-out cases (mean of 3 live runs) vs 76.8% offline rules, about $0.02 per incident.

## FastAPI
**What it does here:** `desk/app.py` builds the web app. `desk/receiver.py` holds the two webhook routes, `desk/demo_api.py` is the fake "Acme Orders" customer API that the desk diagnoses (it produces realistic 401/403/429 errors), and `desk/try_routes.py` serves the HTML "Try it" page at `/try`. Pinned at `fastapi==0.165.0`, served by `uvicorn==0.55.0` (`requirements.txt`).
**Why I chose it:** it is async-first and validates requests from type hints. The alternative was Flask, which is simpler and well known, but I would have added those pieces myself.
**Likely interview question:** "Why not Flask?" Flask would also work. (FastAPI can serve generated API docs; this app switches them off on purpose, `docs_url=None` in `desk/app.py`, because it is an operator tool, not a public API.) I wanted an async-first design and built-in validation, plus easy access to the raw request body, which signatures need.

## Jinja2
**What it does here:** server-rendered pages live in `desk/templates/` (for example `base.html`, `audit.html`) and are rendered through `Jinja2Templates` in `desk/web.py`. Pinned at `Jinja2==3.1.6`.
**Why I chose it:** the desk is an operator tool with tables and detail pages, so plain HTML from the server is enough. The alternative was a JavaScript front end, which would add a build step and a second language to maintain.
**Likely interview question:** "Why no React?" The pages are mostly read-only views, so server rendering is simpler and has fewer moving parts to break.

## httpx
**What it does here:** `desk/faults.py` uses an `httpx.AsyncClient` with `ASGITransport` to send signed webhooks into the app in-process, which is how the "break it" demo works without a network. Pinned at `httpx==0.29.0`. It also has an explicit timeout on the client.
**Why I chose it:** it is async, has the same API for real HTTP and in-process calls, and it is what FastAPI's own tooling uses. The alternative was `requests`, which is sync only.
**Likely interview question:** "How do you call external services safely?" That is my standard, and I will be exact about where it applies. The Claude client has a 60 s timeout and 3 retries with back-off (`desk/llm.py`). The in-process httpx clients (`desk/faults.py`, `desk/tools.py`) have a 30 s timeout and no retries, because they never leave the process.

## Anthropic SDK
**What it does here:** `desk/llm.py` builds the client with a per-request timeout (`llm_timeout_s`, 60 s) and SDK retries with exponential back-off (`llm_max_retries`, 3). It also keeps a price table for cost accounting and records "cassettes": saved model responses that are replayed in CI, so tests need no API key. `desk/config.py` sets triage to Haiku 5.5 and the tool loop to Sonnet 5.5. The default engine is the offline rules (`DESK_ENGINE=offline`). Pinned at `anthropic==2.16.0`.
**Why I chose it:** I split the work in two: a cheap model (Haiku) sorts the incident and a stronger one (Sonnet) investigates with tools. The aim was to cut cost, but my own no-triage ablation scored similarly at about the same cost per incident, so I would question the extra step; that result is why I measure instead of assuming (README, DECISIONS #32). Cassettes make the evals repeatable and free to re-run. The alternative was calling the HTTP API by hand, which means writing retries myself.
**Likely interview question:** "How do you know it works?" I score it on labelled held-out cases: 91.8% right root cause on 69 held-out cases (mean of 3 live runs) vs 76.8% offline rules, about $0.02 per incident.

## MCP
**What it does here:** `desk/mcp_server.py` exposes the six investigation tools (get a delivery, list recent deliveries, verify a signature, replay a delivery, look up a provider error doc, compare a payload schema) over stdio; the desk's own Claude loop gets the five that only read, using `mcp==2.3.0`. It opens the same SQLite database, and every call is audited with actor "mcp". Run it with `python -m desk.mcp_server`.
**Why I chose it:** MCP lets any compatible assistant use the desk's tools without custom glue. The alternative was a private function-calling format that only works with one client.
**Likely interview question:** "Is MCP safe to expose?" It runs over local stdio only, with no network listener. Replay is the one tool that is not read-only: it runs in-process, only for deliveries whose stored signature was valid, and is capped at 3 per delivery (DECISIONS #18 and #23). Every call is audited with actor "mcp".

## pytest
**What it does here:** tests are in `tests/`, 300+ tests. One marker, `handwritten`, tags the webhook receiver and signature tests (`pyproject.toml`). Pinned at `pytest==9.2.0`. The `stripe` library (`stripe==17.1.0` in `requirements-dev.txt`) is used only in `tests/test_signatures.py`, as the reference implementation to check my Stripe signing against.
**Why I chose it:** plain functions and fixtures, and it is the default in Python. The acceptance criteria in the spec each map to a test, and my rule is that a test is never weakened to make the checks pass.
**Likely interview question:** "What did you own here?" The spec and the acceptance tests. I decide what "done" means, and the code has to meet it.

## Docker and compose
**What it does here:** `Dockerfile` uses `python:3.12-slim`, installs the pinned requirements, runs as a non-root user (`desk`), and sets `OPEN_ACTIONS=0` so break-it and diagnose need the reviewer login. `compose.yaml` publishes port 8000, treats `.env` as optional (`required: false`) and mounts a `desk-data` volume for the database.
**Why I chose it:** one command gives anyone the same environment. The alternative was a README of install steps, which drifts.
**Likely interview question:** "Why non-root?" If the app is compromised, the process has fewer rights inside the container.

## fly.toml
**What it does here:** `fly.toml` is config for a read-only hosted demo: `DEMO_READ_ONLY=1`, offline engine, a rate limit of 60 per minute, `SESSION_HTTPS_ONLY=1`, and `CLIENT_IP_HEADER=Fly-Client-IP` so the rate limit sees the real visitor address. Machines stop when idle.
**Why I chose it:** it is a cheap way to run the full server version read-only. I want to be clear that it is not deployed: `docs/DEPLOY.md` says Fly has no free tier for new accounts and that the file "has not been run".
**Likely interview question:** "Is it on Fly?" No. The live demo is the static GitHub Pages site. The Fly config exists for anyone with a paid account.

## GitHub Pages demo
**What it does here:** `site/` plus `scripts/build_site.py` build a static page, and `.github/workflows/pages.yml` deploys it from `main`. Pyodide (Python in WebAssembly) runs the desk's own offline engine files unchanged in the browser, so there is no server and no API key. A parity test (`tests/test_static_site.py`) checks the browser engine gives the same answers as normal Python on all 130 benchmark cases. Live at https://john-bishara.github.io/p4-integration-desk/.
**Why I chose it:** anyone can try it for free and nothing can be abused. The alternative was a hosted server, which costs money and needs a rate limit and secrets.
**Likely interview question:** "Is the demo calling Claude live?" No. The benchmark incidents show recorded Claude answers, and pasted text goes through the offline rules.

## CI
**What it does here:** `.github/workflows/ci.yml` runs on pushes to `main` and on pull requests. The test job runs on Ubuntu and Windows with Python 3.12: all tests (`python start.py pytest -q`), the recorded evals (`python start.py evals`) and a check that the README install commands work on a clean copy (`scripts/check_install.py`). A second job checks `compose.yaml` is valid and the Docker image builds. `pages.yml` builds the static site and runs the parity test.
**Why I chose it:** a green check on every change is the definition of done in this repo. The alternative was running tests by hand, which people skip.
**Likely interview question:** "Why Windows too?" The workflow runs the same tests on both, so a bug that only shows up on one operating system is caught before it ships. (macOS was dropped because no hosted runner was available; see DECISIONS #28.)

## Stripe and GitHub signatures (HMAC and timestamp tolerance)
**What it does here:** `desk/signatures.py` checks both providers. GitHub sends `X-Hub-Signature-256: sha256=<hex>`, an HMAC-SHA256 of the raw body. Stripe sends `t=<unix>,v1=<hex>`, an HMAC-SHA256 of `"<t>." + body`, and I reject it if it is older than `STRIPE_TOLERANCE_SECONDS = 300`. All comparisons use `hmac.compare_digest`. The result carries a reason code (`missing_header`, `malformed_header`, `mismatch`, `timestamp_too_old`), which the diagnosis uses to tell a wrong secret from clock skew. `desk/receiver.py` verifies, stores every delivery, and de-duplicates on the event id, then answers fast and leaves the work to `desk/worker.py`, so a slow handler never makes the provider time out. The response codes are listed at the top of the file.
**Why I chose it:** the raw bytes matter because re-serialised JSON (different spacing or key order) gives a different hash and breaks the signature. The timestamp stops replay of a captured request. Constant-time comparison stops a timing leak that could reveal the signature one character at a time. The alternative, trusting the source address, is not a security check.
**Likely interview question:** "A customer's webhooks all fail with a signature error, where do you look?" First the reason code. `mismatch` usually means a wrong secret or a body changed by a proxy. `timestamp_too_old` means clock skew or a replay.
