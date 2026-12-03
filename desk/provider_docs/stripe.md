Source: https://docs.stripe.com/webhooks (summary written for this project, not a copy)

## signature
Stripe signs each webhook with the endpoint's own signing secret (starts with `whsec_`). The
`Stripe-Signature` header holds `t=<unix time>` and one or more `v1=<hex>` values. The signed text is
`<t>.<raw body>` with HMAC-SHA256. Each endpoint has its own secret, and test mode and live mode use
different secrets. When a secret is rolled, the old one can stay valid for a short overlap and Stripe then
sends one `v1` per active secret. A mismatch usually means the server uses the secret of another endpoint or
mode, an old rolled secret, or the body was changed (re-serialised JSON, a proxy) before verification.

## timestamp
Stripe's libraries reject a signature whose timestamp is older than a tolerance (default 5 minutes). This
blocks replay attacks. Typical causes: the server clock is wrong, a queue delays verification, or someone
replays an old request. Stripe's own retries are signed again with a new timestamp.

## retries
If the endpoint does not answer with a 2xx in time, Stripe retries with exponential back-off for up to
3 days in live mode (a few retries over hours in test mode). The same event (same `evt_` id) can arrive more
than once, so handlers must be idempotent: store processed event ids and skip repeats.

## 404
A 404 from your server means Stripe is posting to a URL your app does not serve: check the endpoint URL in
the Dashboard (path, trailing slash, http vs https, the deployed host).

## 4xx/5xx
Return 2xx quickly, then do slow work in the background. Non-2xx responses and timeouts count as failed
deliveries and trigger retries. Repeated failures for days can disable the endpoint.

## payload
Event payload shape depends on the API version of the endpoint. Upgrading the account or endpoint API version
can rename or move fields; handlers should read the version and validate required fields.
