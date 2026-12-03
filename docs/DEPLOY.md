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

After deploying, put the URL in the README's demo-link line.

## Any other host with Docker

```
docker build -t integration-desk .
docker run -p 8000:8000 -e DEMO_READ_ONLY=1 -e DEMO_FAULTS=0 integration-desk sh -c "python -m desk.seed && python start.py"
```

## TODO for John (needs your accounts or secrets)

- [ ] Create the Fly.io app (or another host) and run the command above.
- [ ] Stripe test mode: create a webhook endpoint pointing at `https://<your-host>/webhooks/stripe`. Copy its signing secret into the host's secrets as `STRIPE_WEBHOOK_SECRET`. A public webhook receiver needs `DEMO_READ_ONLY=0`. Use a separate, non-demo deployment with `DEMO_FAULTS=0` and a `REVIEWER_PASSWORD`; the Docker image already sets `OPEN_ACTIONS=0`, so break-it and diagnosing need the login there. Or use a local tunnel (`stripe listen --forward-to localhost:8000/webhooks/stripe`).
- [ ] GitHub: in a throwaway repo, add a webhook to `https://<your-host>/webhooks/github` with content type `application/json` and a secret. Put the secret in `GITHUB_WEBHOOK_SECRET`.
- [ ] Never put `ANTHROPIC_API_KEY` on the public read-only demo.
