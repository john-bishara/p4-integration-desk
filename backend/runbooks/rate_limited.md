---
title: Rate limit exceeded
provider: github
cause: rate_limited
---
# Rate limit exceeded

HTTP `429 Too Many Requests` tells the client to slow down. Read the `Retry-After` header: it gives the seconds to wait, and the client should honour it. GitHub also reports `x-ratelimit-remaining: 0` and `x-ratelimit-reset` (epoch seconds) for primary limits, and may use 403 for secondary limits with a message mentioning the rate limit.

Respond with exponential back-off plus jitter, cut down request bursts, cache results, and prefer webhooks over polling. Retrying immediately only adds requests that are likely to be refused as well.

Kurzfassung (DE): Fehler 429, zu viele Anfragen (Ratenlimit überschritten). Retry-After abwarten, mit Backoff erneut versuchen.

Sources: https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api ; https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Retry-After
