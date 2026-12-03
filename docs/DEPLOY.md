# Deploy the read-only demo

Not deployed yet; John does this step. The demo runs in **read-only offline mode**:

- no API key;
- every POST is blocked, webhooks included;
- each visitor IP is limited to 60 requests per minute;
- at start the log is seeded with one example of each fault and its diagnosis.

## One command (Fly.io)

Prerequisites: a Fly.io account and `flyctl` installed and logged in (`fly auth login`).

```
fly launch --copy-config --now
```

`fly.toml` already sets `DEMO_READ_ONLY=1`, `DEMO_FAULTS=0`, `DESK_ENGINE=offline`, `SESSION_HTTPS_ONLY=1` and `CLIENT_IP_HEADER=Fly-Client-IP`, so the per-IP limit sees real visitors behind Fly's proxy. It runs `python -m desk.seed` before starting; the seed turns faults on and read-only off for itself only. This file was written from Fly's documentation and has not been run yet. The machine stops when idle, so the cost stays near zero.

If a database was seeded before 2026-12-03 (round 2), delete it and re-seed: older rows still hold the demo-fault header and demo token names that the tools would show.

After deploying, put the URL in the README's demo-link line.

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

- [ ] Create the Fly.io app (or another host) and run the command above.
- [ ] Stripe test mode: create a webhook endpoint pointing at `https://<your-host>/webhooks/stripe`. Copy its signing secret into the host's secrets as `STRIPE_WEBHOOK_SECRET`. A public webhook receiver needs `DEMO_READ_ONLY=0`. Use a separate, non-demo deployment with `DEMO_FAULTS=0` and a `REVIEWER_PASSWORD`; the Docker image already sets `OPEN_ACTIONS=0`, so break-it and diagnosing need the login there. Or use a local tunnel (`stripe listen --forward-to localhost:8000/webhooks/stripe`).
- [ ] GitHub: in a throwaway repo, add a webhook to `https://<your-host>/webhooks/github` with content type `application/json` and a secret. Put the secret in `GITHUB_WEBHOOK_SECRET`.
- [ ] Never put `ANTHROPIC_API_KEY` on the public read-only demo.
