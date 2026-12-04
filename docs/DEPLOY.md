# Deploy the public demo

Not deployed yet; John does the account steps. The hosted demo is **read-only and offline**:

- it opens on the "Try it" page (`/try`): pastes go to the offline rules engine, and benchmark incidents show recorded Claude answers;
- it has no API key and makes no paid call; live Claude is off (`TRY_LIVE_CLAUDE=0`);
- every POST is blocked except the two try-it forms, which are limited to 200 KB, never stored and masked on display;
- each visitor address is limited to 60 requests per minute and 20 pastes per minute;
- at start the log is seeded with one example of each fault and its diagnosis.

## Hugging Face Spaces (recommended: free, no card)

Why this host: a Docker Space runs free on "CPU basic" with no payment card. Fly.io no longer has a free tier for new accounts, and Render's free tier sleeps after a short idle time. A free Space sleeps only after long inactivity and wakes on the next visit. The Space holds just two files (`deploy/huggingface/`). Its Dockerfile clones this public repo at build time, so the Space needs no GitHub token.

John's steps (the button labels were current at the time of writing and may move a little):

The Space builds from the `main` branch, so do this after the try-it pull request is merged (it is, if `/try` exists on `main`).

1. Sign in at https://huggingface.co (or create an account). This is your step; I do not create accounts.
2. Open https://huggingface.co/new-space.
3. Fill in:
   - **Space name:** `integration-incident-desk`
   - **Select the Space SDK:** **Docker**, template **Blank**
   - **Space hardware:** **CPU basic · FREE**
   - **Visibility:** **Public**
   Then click **Create Space**.
4. In the new Space open the **Files** tab and click **+ Contribute → Upload files**. Drag in `deploy/huggingface/Dockerfile` and `deploy/huggingface/README.md` from this repo; the README replaces the generated one. Click **Commit changes to main**.
5. Open the **App** tab. It shows "Building", then "Running", after a few minutes. If it says "Build error", open **Logs** and send me the last lines.
6. The direct link is `https://<your-username>-integration-incident-desk.hf.space/try`. Send it to me and I will put it in the README's "Try it live" section.

Do **not** add an `ANTHROPIC_API_KEY` secret. To pick up new commits from `main` later, use **Settings → Factory rebuild**.

The proxy note: `CLIENT_IP_HEADER=X-Forwarded-For` uses the last address in that header, which the Space's proxy writes. If that turns out to be an internal address, all visitors share one rate limit. That is stricter, never looser.

### Turning on live Claude later (John's decision, not done)

Only if you decide to:
1. In the Anthropic Console, set a monthly spend limit for the key's workspace. This is the hard backstop.
2. In the Space's **Settings → Variables and secrets**:
   - add the secret `ANTHROPIC_API_KEY`;
   - add the variables `TRY_LIVE_CLAUDE=1`, `TRY_LIVE_DAILY_CAP_USD=1` and `TRY_LIVE_PER_IP_PER_DAY=3`.
3. The daily cap is kept in SQLite, and a free Space has no persistent disk, so a restart resets the day's count. That is why step 1 matters.

## Fly.io (paid: no free tier for new accounts)

`fly.toml` is still here for a paid account: `fly launch --copy-config --now`. It sets `DEMO_READ_ONLY=1`, `DEMO_FAULTS=0`, `DESK_ENGINE=offline`, `SESSION_HTTPS_ONLY=1` and `CLIENT_IP_HEADER=Fly-Client-IP`. It has not been run.

If a database was seeded before 2026-12-03 (round 2), delete it and re-seed. Older rows still hold the demo-fault header and demo token names, which the tools would show.

## Any other host with Docker

```
docker build -t integration-desk .
docker run -p 8000:8000 -e DEMO_READ_ONLY=1 -e DEMO_FAULTS=0 integration-desk sh -c "python -m desk.seed && python start.py"
```

## Connect real test webhooks (local, through a tunnel)

Run the desk locally (`python start.py`), then:

**Stripe test mode**
1. Sign in or sign up at the Stripe dashboard yourself and switch to **test mode**.
2. Either:
   - install the Stripe CLI, run `stripe login`, then `stripe listen --forward-to localhost:8000/webhooks/stripe`, and copy the `whsec_...` it prints; or
   - in the dashboard (Developers → Webhooks), add an endpoint at `https://<your-tunnel>/webhooks/stripe` and copy its signing secret.
3. Put it in `.env` as `STRIPE_WEBHOOK_SECRET=...` and restart the desk.
4. Send a test event: `stripe trigger payment_intent.succeeded`. It should appear in `/deliveries` with signature `ok`.

**GitHub (a throwaway repo)**
1. Start a tunnel to port 8000 (for example `cloudflared tunnel --url http://localhost:8000`, or ngrok) and note its HTTPS URL.
2. Generate a secret: `python -c "import secrets; print(secrets.token_hex(32))"`.
3. In the throwaway repo: Settings → Webhooks → Add webhook. Set the payload URL to `https://<your-tunnel>/webhooks/github`, the content type to `application/json`, the secret from step 2, and the events to "Issues" (or "Send me everything").
4. Put the same secret in `.env` as `GITHUB_WEBHOOK_SECRET=...` and restart the desk.
5. GitHub sends a `ping` at once; open an issue to send an `issues` event. Both should appear in `/deliveries` with signature `ok`.

Keep `DEMO_FAULTS=0` on any server reachable from the internet.

## TODO for John (needs your accounts or secrets)

- [ ] Create the Hugging Face Space and upload the two files (steps above), then send me the link.
- [ ] Stripe test mode: create a webhook endpoint pointing at `https://<your-host>/webhooks/stripe`. Copy its signing secret into the host's secrets as `STRIPE_WEBHOOK_SECRET`. A public webhook receiver needs `DEMO_READ_ONLY=0`. Use a separate, non-demo deployment with `DEMO_FAULTS=0` and a `REVIEWER_PASSWORD`; the Docker image already sets `OPEN_ACTIONS=0`, so break-it and diagnosing need the login there. Or use a local tunnel (`stripe listen --forward-to localhost:8000/webhooks/stripe`).
- [ ] GitHub: in a throwaway repo, add a webhook to `https://<your-host>/webhooks/github` with content type `application/json` and a secret. Put the secret in `GITHUB_WEBHOOK_SECRET`.
- [ ] Never put `ANTHROPIC_API_KEY` on the public read-only demo.
