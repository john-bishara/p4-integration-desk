Source: https://docs.github.com/en/webhooks (summary written for this project, not a copy)

## signature
When a webhook has a secret, GitHub sends `X-Hub-Signature-256: sha256=<hex>`, an HMAC-SHA256 of the raw
body with that secret. Verify against the raw bytes and compare in constant time. A mismatch usually means a
different secret is configured in the repo/org hook than on the server, or the body was changed first.
GitHub has no timestamp in the signature; use `X-GitHub-Delivery` (a GUID) to spot repeats.

## retries
GitHub does not retry failed deliveries automatically. You can redeliver from the hook's "Recent Deliveries"
page or through the REST API; a redelivery keeps the same `X-GitHub-Delivery` GUID. GitHub expects a 2xx
response within 10 seconds, otherwise it marks the delivery as timed out.

## 401
For the REST API, 401 "Bad credentials" means the token is missing, malformed, expired or revoked.

## 403
403 can mean the token lacks a needed permission/scope, the resource is forbidden, or a *secondary rate
limit* was hit. Read the message: rate-limit 403s say "rate limit" and may include `retry-after`.

## 429
Primary rate limits return 403 or 429 with `x-ratelimit-remaining: 0` and `x-ratelimit-reset`. Wait until the
reset time; back off exponentially when `retry-after` is present.

## 404
A delivery to a path your server does not serve returns 404; check the Payload URL of the hook. In the REST
API, 404 can also hide a permission problem on private resources.

## payload
Payloads differ per event (`X-GitHub-Event`). Fields can be absent for some actions; validate the fields your
handler needs.
