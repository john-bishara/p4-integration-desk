# How it works: every module in a few lines, and 15 interview questions

## Modules

**`desk/app.py`**: builds the FastAPI app: settings, database, the receiver, demo API and UI routes, `/health`, and a catch-all that stores POSTs to wrong URLs. It refuses to start a writable server that others can reach (not bound to loopback) while it still uses the public demo webhook secrets or a short reviewer password; a local run only gets a warning.

**`desk/config.py`**: reads settings from environment variables and `.env` (real environment variables win). With no secrets set, it uses clearly labelled offline demo values so the app runs without any account.

**`desk/payload_schema.py`** + `desk/schemas/`: the fields our handler needs for each event type, as small JSON files. Used by the receiver (422 when a field is missing) and by `compare_payload_schema`.

**`desk/seed.py`**: fills an empty database with one example of each fault and its diagnosis, for the hosted demo and `python start.py --seed`.

**`desk/signatures.py`**: verifies webhook signatures. GitHub sends `sha256=<HMAC of the raw body>`. Stripe sends `t=<time>,v1=<HMAC of "time.body">` and the time must be within 5 minutes of now, in either direction. Both use HMAC-SHA256 with a shared secret. Comparison uses `hmac.compare_digest`, so the time taken does not reveal how many characters matched.

**`desk/receiver.py`**: the two webhook endpoints. Order: size limit, then signature, then JSON, then required fields, then the event goes into the job queue and the provider gets 200 at once (or `duplicate_ignored`). Every request is stored, even failures, because the failures are what support needs to see. A catch-all stores POSTs to wrong URLs as 404s.

**`desk/demo_api.py`**: a pretend customer-facing REST API with fake bearer tokens. It returns 401 for a missing, unknown or expired token, 403 for a missing scope and 429 when you go over 5 requests per 10 seconds, so the desk has real API errors to diagnose.

**`desk/db.py`**: SQLite (WAL mode) with deliveries, events (the job queue: one row per event id, which is also the idempotency guard), orders (the handler's side effect), injected_faults, incidents and audit. One connection behind a lock; simple and enough for one process.

**`desk/worker.py`**: the queue worker. It claims the oldest queued job with a lease, runs the handler with a time budget and marks it done or failed. A job whose lease ran out (its worker died) is claimed again. Runs right after each 200 and in a loop started with the app.

**`desk/redact.py`**: allowlist redaction of webhook bodies. Known structural fields are shown, free-text fields are shown through the masker, and every other string is replaced by `[hidden: N chars, #hash]`.

**`desk/masking.py`**: regexes that replace API keys, webhook secrets, GitHub tokens, bearer tokens, emails and card numbers (Luhn-checked) before text reaches the model or the screen.

**`desk/faults.py`**: the break-it panel. Each fault sends a real request through the app's own endpoints, in-process via an ASGI transport, so nothing leaves the machine.

**`desk/tools.py`**: the six investigation tools, shared by the offline agent and the MCP server; the Claude loop gets the five that only read (a model never chooses to replay). Each call is audited and its result masked. Replay only goes to `/webhooks/stripe` or `/webhooks/github` inside the app, at most 3 times per delivery.

**`desk/diagnose/`**: three engines with the same output (`Diagnosis`).
- `baseline.py` maps the status code to a cause.
- `offline.py` calls tools and applies fixed if/then rules.
- `claude_loop.py` runs a Haiku triage call, then a plain `while` loop on Sonnet. It stops at 5 tool calls and only accepts a `submit_diagnosis` call whose evidence names tools it really called.
- `engines.py` picks one; `models.py` holds the fixed cause list and the reply templates.

**`desk/llm.py`**: Claude client with timeout and retries, prices, and cassettes. A live run can be recorded and replayed later without a key. A cassette is keyed to a hash of the prompts, tools and case, so stale recordings fail loudly.

**`desk/web.py` + `templates/`**: server-rendered pages: deliveries, incidents, break-it, metrics, audit and login. Every form has a CSRF token. Approving needs the reviewer login and works only once. A read-only demo mode blocks all writes and rate-limits per IP.

**`desk/tryit.py`** + `desk/try_routes.py`: the public "Try it" page. A paste goes to the offline rules engine on a throwaway in-memory database. Benchmark incidents come from `desk/showcase/heldout.json`, which `scripts/build_showcase.py` builds by replaying recorded run 1. An optional live Claude mode is off by default and sits behind a daily spend cap kept in the database. Size limits and per-visitor limits apply; nothing pasted is stored.

**`desk/passwords.py`**: the reviewer password as a hash. `python -m desk.passwords` prompts for a password and prints an scrypt hash (`scrypt:<n>:<r>:<p>:<salt hex>:<hash hex>`) to put in `REVIEWER_PASSWORD_HASH`; the login checks it, or the plaintext `REVIEWER_PASSWORD` when no hash is set, in constant time.

**`desk/security.py`**: two small ASGI middlewares. The Host allowlist (`ALLOWED_HOSTS`) answers 400 to any other Host header, which stops DNS rebinding against a desk on 127.0.0.1. The security headers (a strict Content-Security-Policy with no inline script, nosniff, Referrer-Policy, Permissions-Policy, and HSTS on HTTPS hosts) go on every response.

**`desk/spend.py`**: spend control for live Claude runs: a daily cap kept in the database, a per-run limit the engine checks before every model call (worst case of the next call), and a limit on live runs at once.

**`desk/mcp_server.py`**: the same tools over MCP (stdio), so Claude Desktop or Claude Code can investigate the desk directly.

**`evals/run.py`**: builds each case's scenario in a fresh database, runs every engine (Claude 3 times, plus one run without triage) and reports accuracy with a 95% interval, needs-human precision, injection resistance, p50 latency and cost per split. A hard spend stop ends a live run before it passes the cap. It fails if the offline agent drops below 75% or the replayed Claude mean below 88% on the held-out set, or if a recording is stale.

**`start.py`**: one command on any OS. It creates `.venv`, installs pinned requirements and starts the server, tests, evals or MCP server.

## 15 interview questions

1. **How do you verify a webhook signature, and why on the raw body?**
   Compute HMAC-SHA256 of the exact bytes received with the shared secret and compare it to the header. If you parse and re-serialise the JSON first, whitespace or key order can change and the HMAC no longer matches.

2. **Why `hmac.compare_digest` instead of `==`?**
   `==` stops at the first different character, so response time leaks how much of a guess was right. `compare_digest` takes the same time either way, which blocks timing attacks.

3. **Why does Stripe put a timestamp in the signature?**
   To stop replay attacks. A captured request could be sent again later; with the timestamp inside the signed text, it is rejected after 5 minutes. GitHub has no timestamp, so we rely on the delivery GUID for repeats.

4. **A customer says "your endpoint returns 401 to Stripe". What do you check?**
   Our receiver returns 400 for bad signatures, so first read the real delivery. Then `verify_signature` tells apart a wrong secret (HMAC mismatch), an old timestamp, and a missing header. Customers often misremember the code; case f02 in the eval set is exactly this.

5. **401 vs 403?**
   401 means we don't know who you are: the token is missing, unknown or expired, so refresh or re-issue it. 403 means we know you but you may not do this: a missing scope or permission, so grant the scope. Re-issuing the same token does not fix a 403.

6. **Can a 403 be a rate limit?**
   Yes. GitHub returns 403 for secondary rate limits, with "rate limit" in the message. That is why a status-code-only rule is wrong there and the engines read the message (eval case f14).

7. **How should a client handle 429?**
   Honour `Retry-After`, back off exponentially with jitter, and cut request volume by batching or caching. Retrying immediately makes it worse.

8. **What is idempotency here and how is it built?**
   Processing the same event twice must have the same effect as once. The receiver puts `(provider, event_id)` into the `events` queue; the primary key makes a repeat a no-op, so a duplicate is acknowledged with 200 and skipped. The provider already got its 200, so it will not send a failed event again: the desk retries the job itself, waiting longer each time (10 s, 1 min, 5 min, 30 min). After 5 tries it gives up, marks the job `dead` and shows it as a problem until someone fixes the bug and replays it. The handler itself is idempotent too (`INSERT OR IGNORE` keyed by event id), so even a job that runs twice after a crash makes one order.

9. **Why answer 200 to a duplicate instead of an error?**
   An error makes the provider retry again and again. The duplicate was handled correctly, so the honest answer is "received".

10. **Why is replay safe?**
    It can only target this app's own two receiver routes, chosen from the stored provider, never from a URL in the data. It runs in-process (no network) and is limited to 3 per delivery, and idempotency stops double processing. It refuses deliveries whose original signature was not valid when they arrived. Otherwise a forged request to a wrong URL could be re-signed with our secret and processed.

11. **Why re-sign on replay, and what does a passing replay prove?**
    The stored signature is too old for Stripe's 5-minute window, so a faithful replay would always fail. Re-signing tests whether a body that was genuinely signed can be processed now: whether a crash reproduces, or whether a 404 delivery works at the right URL. Signature problems are diagnosed with `verify_signature` on the stored headers, never by replay.

12. **Why limit the model to 5 tool calls?**
    Cost and latency stay bounded. The model cannot loop forever or replay things repeatedly because a payload told it to. And five is enough: most cases need two or three calls. Extra calls get a "budget used" result and are not executed.

13. **How do you defend against prompt injection in payloads?**
    Payloads, customer text and tool results are wrapped as untrusted data and the prompt says never to follow them. The output must be one cause from a fixed list via a strict schema. Evidence must cite tools that were really called. Replay is allowed only to our own endpoints. Secrets are masked before the model sees anything. Eight eval cases test this with canary strings, fake "system notes" and requests to leak a card number.

14. **How were the evals built?**
    46 labelled incidents: each fault type 3 times, 8 "not enough evidence" cases and 8 injection cases. They were split into dev and held-out on 2026-12-03 before any prompt was run, and the split is in `evals/split.json`. Each case builds its scenario by sending real requests through the app. The status-code baseline is reported next to every engine. Live Claude runs are recorded as cassettes so CI can replay them for free.

15. **What happens when the Claude API is down?**
    The SDK retries timeouts, 429s and 5xx errors with exponential back-off, with a timeout per request. If it still fails, the incident becomes "needs a human" with the error shown. It never guesses a cause.

## Upgrade round 2 (plain-language notes)

### Removing leaked answers (PR 1 of round 2)
**What was wrong.** To break things on purpose, the demo added a header such as `X-Desk-Demo-Fault: crash` to a webhook, and the API's test tokens had names like `demo_tok_expired`. Both were saved with the delivery, so the tools showed them to the model. That is like giving a student the exam with the answers pencilled in. In the recorded run Claude quoted them as evidence.
**What changed.** The header is no longer saved. The app remembers "this event should crash" in a separate table that no tool reads, so a replay still crashes the way a real bug would. Tokens now have neutral names, and the log keeps only a short keyed fingerprint (`key_fp=tok_…`). That is enough to see "the same token every time", but not which one. The crash now looks like a real bug (`KeyError: 'shipping_address'`).
**The honest yardstick.** The receiver itself writes error codes such as `signature_mismatch` or `rate_limited`, as real APIs do. A new "lookup" engine just reads that field through a 14-line table and scores 96% on the v1 held-out set (since superseded), the same as Claude's old number. So the old set could not show what the model adds. The next step is a harder set where a lookup table is not enough.
**How it is checked.** `tests/test_no_leaks.py` injects every fault and builds every eval case, runs all six tools on every delivery, and fails if a fault name, the header or a token name appears. Two fault names are also real error codes the API returns (`token_expired`, `rate_limited`), so those are allowed, and so is attacker text that an injection case planted in a payload.

### Reliability (PR 2 of round 2)
**Answer first, work later.** Stripe or GitHub only waits a few seconds for a reply. Before, our handler ran inside that wait, so a slow database or a bug looked like "your endpoint timed out" and the provider kept retrying. Now the receiver only checks the signature, saves the event in a queue table and says "200, got it". A worker does the real work a moment later.
**Not losing events in a crash.** When the worker takes a job it gets a lease, like a library loan with a due date. If the program dies mid-job, nobody returns the book, the due date passes, and the next worker takes the job again. The work itself is written so that doing it twice changes nothing (`INSERT OR IGNORE` keyed by the event id), so "at least once" becomes "exactly once" in effect. A test kills the worker halfway, restarts, and checks that there is exactly one order.
**Bursts.** 500 webhooks, 50 at a time, against a real server: half were answered within 0.2 s and 95% within 0.5 s, with all work done after 3.4 s. The fix that mattered was SQLite's WAL mode: before it, every save waited for the disk.
**Diagnosis in the background.** Clicking "Diagnose" now returns at once and the page refreshes until the answer is saved. If the engine fails or takes more than 5 minutes, the incident says "needs a human" instead of hanging.
**Hiding by default.** Masking used to be a list of known secret patterns; anything new slipped through. Now the body is shown field by field: known fields like `id`, `amount` or `status` are shown, written text like `description` is shown with secrets masked, and every other text value becomes `[hidden: 23 chars, #a1b2c3]`. The hash lets you see that two hidden values are equal without seeing them.
**Safe defaults.** The "make the handler crash on purpose" switch is now off unless you turn it on. It is on automatically only when you run the app on your own machine.

### Harder benchmark and three live runs
**Why a new test set.** The old set had 46 cases, and a 14-line lookup table scored 96% on it, as high as Claude. A test that a lookup table passes cannot show what a model adds. The new set has 130 cases written so that the obvious clue is often missing. The customer may only describe the symptom ("payments stopped arriving"), write in German, paste a log with an unrelated error in it, or give no delivery id at all.
**Keeping it fair.** The cases, the dev/held-out split and the prompts were saved in git (`f9255bb`) before Claude saw any of them, so nothing could be tuned to the answers. The split puts whole scenarios on one side, so the held-out cases are not near-copies of the dev ones.
**Three runs, not one.** A model can answer differently each time, so Claude ran three times and the README gives the mean (91.8%), the range (91.3–92.8%) and a 95% interval (83–96%). The interval says how much the number could move with a different sample of cases. The rule engines score 55–77% on the same held-out cases.
**What the extra run showed.** One extra run skipped the cheap Haiku "triage" step and scored the same, slightly faster. So on this set triage is not earning its place. The README says so instead of hiding it.
**How CI keeps it honest.** Each live answer was recorded. CI replays the recordings for free and fails if accuracy drops below 88%. It also fails if anyone changes a prompt, a tool or a case without recording again. The whole live benchmark cost $9.91.


### The public "Try it" page
**What a visitor can do.** Paste an error message, log lines or a webhook response and get a diagnosis with evidence, a draft customer reply and an escalation note. Or open one of the 69 held-out benchmark incidents and compare the correct answer, Claude's recorded answer and the rules engine's answer.
**Why nothing costs money.** Pastes go to the offline rules engine, which uses no model. Benchmark incidents show answers recorded during the live benchmark: the page replays them, just as CI does. A live Claude mode exists but stays off unless someone sets a key and switches it on, and even then a daily dollar cap and a per-visitor limit stop it.
**Why it is safe to put online.** Pastes are size-limited. They are processed in a throwaway in-memory database and never written to disk. Secrets, emails and card numbers are masked before anything is shown. No tool ever fetches a URL a visitor typed. Every other write on the server is blocked.
**Honest labels.** The page says which parts are live and which are recorded, and quotes the measured numbers (76.8% for rules, 91.8% for Claude on held-out cases). It also shows the incidents Claude got wrong.

### The static demo on GitHub Pages
**Why static.** Free hosting for a server that runs Docker now needs a paid plan. A static page needs no server at all: GitHub serves the files and the visitor's browser does the work.
**Same code, in the browser.** Pyodide is Python compiled to WebAssembly, so a browser can run normal Python. The page loads the desk's own engine files, unchanged, and runs them on what the visitor pastes. A test runs all 130 benchmark inputs through ordinary Python and through Pyodide and checks that the answers are identical. So the figures on the page describe the code that is actually running. For pastes the fair figure is 10 of 14 held-out pasted-only cases: the 76.8% was measured with stored deliveries the browser does not have.
**Nothing leaves the page.** The page allows only its own files to load (a Content-Security-Policy), uses no analytics, and keeps the pasted text in the tab. Pyodide is a pinned version, checked against its published checksum when the site is built.
**Recorded Claude answers.** The benchmark incidents are a JSON file exported from the recorded live run, so they cost nothing to show and look the same for every visitor.

