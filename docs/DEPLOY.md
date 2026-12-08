# Deploy the public demo

## GitHub Pages (the public demo: free, static, nothing to run)

The public demo is a static page: `site/`, built by `scripts/build_site.py`. It runs the desk's offline engine in the visitor's browser through Pyodide, and it shows the recorded benchmark incidents. `.github/workflows/pages.yml` builds it on every push and pull request and deploys it from `main`.

**Live:** https://john-bishara.github.io/p4-integration-desk/ (Pages switched on 2026-12-04 with Source: **GitHub Actions**).

Every push to `main` deploys it. To deploy at once, open **Actions → pages → Run workflow**, or run `gh workflow run pages.yml`. If Pages is ever switched off, the deploy step is skipped (with a notice), not failed; any other error from the Pages API fails the job.

To set it up again on a fork: **Settings → Pages → Build and deployment → Source: GitHub Actions**, or from the command line:

```
gh api -X POST repos/<owner>/<repo>/pages -f build_type=workflow
```

Build it locally: `python scripts/build_site.py`, then serve `_site/` with any static server that sends `.mjs` files as JavaScript.

## Hugging Face Spaces (needs a PRO subscription now)

Hugging Face refused the Space on 2026-12-04: Docker Spaces on free "CPU basic" now need a PRO subscription (API 402), and nothing was created. The files in `deploy/huggingface/` still work for an account with PRO. They run the full server desk read-only, with the `/try` page. These were the steps:

1. Sign in at https://huggingface.co.
2. Open https://huggingface.co/new-space and create a Space: name `integration-incident-desk`, SDK **Docker**, template **Blank**, visibility **Public**.
3. In **Files → + Contribute → Upload files**, upload `deploy/huggingface/Dockerfile` and `deploy/huggingface/README.md`, then commit.
4. Wait for "Running". The site is at `https://<username>-integration-incident-desk.hf.space/try`.

The Dockerfile builds one fixed commit (`ARG REF=<commit SHA>`), not the `main` branch, so a push to the repo cannot change what the Space runs. To deploy a newer version: set `REF` in the Space's Dockerfile to the new commit SHA from `main`, commit, and let the Space rebuild. The `REF` pinned in `deploy/huggingface/Dockerfile` still names a commit from before the security fixes; bumping it (and rebuilding the Space) needs the owner's account.

**Host allowlist (read before bumping `REF`).** From the hardening fixes on, the app answers 400 "Invalid host header" to any request whose `Host` header is not on its allowlist (a DNS-rebinding guard, `desk/security.py`). The default list is `localhost`, `127.0.0.1`, `[::1]`, `*.hf.space` and `p4-integration-desk-demo.fly.dev`. That covers a Space served at `https://<username>-integration-incident-desk.hf.space` only if Hugging Face's proxy passes that name through as `Host`, which could not be checked from here. If it sends another name (a custom domain, an internal proxy name), every page, the health check included, gets 400 and the demo goes dark. To check and fix it:

1. After the rebuild, open `/health`, `/try` and `/deliveries` on the `*.hf.space` address. 200s mean the default list fits; nothing more to do.
2. On a 400, find the name the proxy sends in the Space's **Logs**: the app logs the first refusal of each name as `refused Host header '<name>' (not in ALLOWED_HOSTS)`.
3. In the Space's **Settings → Variables and secrets**, set a variable `ALLOWED_HOSTS` to that name plus the defaults you still want, comma-separated, for example `<that-host>,*.hf.space,localhost,127.0.0.1`, and restart. `ALLOWED_HOSTS` replaces the default list; it does not add to it. A custom domain on the Space goes in the same variable.

Do not add an `ANTHROPIC_API_KEY` secret unless you have decided to turn on live Claude.

### Turning on live Claude later (optional; not enabled)

Only if you decide to:
1. In the Anthropic Console, set a monthly spend limit for the key's workspace. This is the hard backstop.
2. In the Space's **Settings → Variables and secrets**:
   - add the secret `ANTHROPIC_API_KEY`;
   - add the variables `TRY_LIVE_CLAUDE=1`, `TRY_LIVE_DAILY_CAP_USD=1` and `TRY_LIVE_PER_IP_PER_DAY=3`.
3. The daily cap is kept in SQLite, and a free Space has no persistent disk, so a restart resets the day's count. That is why step 1 matters.

## Fly.io (paid: no free tier for new accounts)

`fly.toml` is still here for a paid account: `fly launch --copy-config --now`. It sets `DEMO_READ_ONLY=1`, `DEMO_FAULTS=0`, `DESK_ENGINE=offline`, `SESSION_HTTPS_ONLY=1` and `CLIENT_IP_HEADER=Fly-Client-IP`. It has not been run. The default Host allowlist holds `p4-integration-desk-demo.fly.dev`; with another app name or a custom domain, add `ALLOWED_HOSTS=<your host>,localhost,127.0.0.1` to `[env]`.

If a database was seeded before 2026-12-03 (round 2), delete it and re-seed. Older rows still hold the demo-fault header and demo token names, which the tools would show.

## Any other host with Docker

```
docker build -t integration-desk .
docker run -p 8000:8000 -e DEMO_READ_ONLY=1 -e DEMO_FAULTS=0 -e ALLOWED_HOSTS=<your host>,localhost integration-desk sh -c "python -m desk.seed && python start.py"
```

A writable copy (without `DEMO_READ_ONLY=1`) refuses to start until it has real `STRIPE_WEBHOOK_SECRET` and `GITHUB_WEBHOOK_SECRET` values and a `REVIEWER_PASSWORD` of 12+ characters, and its pages need the reviewer login (README, Security).

## Connect real test webhooks (local, through a tunnel)

Run the desk locally (`python start.py`), then:

**Stripe test mode**
1. Sign in or sign up at the Stripe dashboard yourself and switch to **test mode**.
2. Either:
   - install the Stripe CLI, run `stripe login`, then `stripe listen --forward-to localhost:8000/webhooks/stripe`, and copy the `whsec_...` it prints; or
   - in the dashboard (Developers → Webhooks), add an endpoint at `https://<your-tunnel>/webhooks/stripe` and copy its signing secret.
3. Put it in `.env` as `STRIPE_WEBHOOK_SECRET=...` and restart the desk. With `stripe listen`, use the `whsec_...` value that `stripe listen` prints, not the dashboard endpoint's secret: they differ, and the wrong one gives `signature_mismatch`.
4. Send a test event: `stripe trigger payment_intent.succeeded`. It should appear in `/deliveries` with signature `valid`.

**GitHub (a throwaway repo)**
1. Start a tunnel to port 8000 (for example `cloudflared tunnel --url http://localhost:8000`, or ngrok) and note its HTTPS URL.
2. Generate a secret: `python -c "import secrets; print(secrets.token_hex(32))"`.
3. In the throwaway repo: Settings → Webhooks → Add webhook. Set the payload URL to `https://<your-tunnel>/webhooks/github`, the content type to `application/json`, the secret from step 2, and the events to "Issues" (or "Send me everything").
4. Put the same secret in `.env` as `GITHUB_WEBHOOK_SECRET=...` and restart the desk.
5. GitHub sends a `ping` at once; open an issue to send an `issues` event. Both should appear in `/deliveries` with signature `valid`.

Keep `DEMO_FAULTS=0` on any server reachable from the internet.

### On a hosted server

The steps above also work against a host with a public URL: point the Stripe endpoint at `https://<your-host>/webhooks/stripe` and the GitHub webhook at `https://<your-host>/webhooks/github`, and set `STRIPE_WEBHOOK_SECRET` and `GITHUB_WEBHOOK_SECRET` in the host's secrets.

- A public webhook receiver needs `DEMO_READ_ONLY=0`. Use a separate, non-demo deployment with `DEMO_FAULTS=0` and a `REVIEWER_PASSWORD`; the Docker image already sets `OPEN_ACTIONS=0`, so break-it and diagnosing need the login there.
- Never put `ANTHROPIC_API_KEY` on the public read-only demo.
