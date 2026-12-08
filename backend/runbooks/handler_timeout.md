---
title: Handler too slow, delivery times out
provider: generic
cause: handler_timeout
---
# Handler too slow, delivery times out

Providers wait only a short time for the HTTP response: GitHub expects an answer within about ten seconds, and Stripe also treats a slow response as a failure. If your handler does slow work inline (database writes, calls to other APIs, large exports) the sender gives up, records a timeout and may retry, which then produces duplicates.

Fix by acknowledging first: verify the signature, store or enqueue the event, return 2xx, and process in a background worker. Watch for gateway timeouts (504) from a proxy in front of the app.

Kurzfassung (DE): Zeitüberschreitung (Timeout): der Handler antwortet zu langsam. Sofort mit 2xx bestätigen und die Arbeit in einer Warteschlange erledigen.

Sources: https://docs.github.com/en/webhooks ; https://docs.stripe.com/webhooks
