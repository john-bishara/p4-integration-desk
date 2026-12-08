---
title: Webhook signature mismatch
provider: stripe
cause: signature_mismatch
---
# Webhook signature mismatch

A signature mismatch means the HMAC your server computes differs from the one the sender attached. Stripe sends a `Stripe-Signature` header with a timestamp and `v1` values, computed over the timestamp, a dot and the raw body, using the endpoint's `whsec_` secret. GitHub sends `X-Hub-Signature-256: sha256=...` computed over the raw body.

Usual culprits: the secret belongs to another endpoint, another mode (test versus live) or was rotated; the body was parsed and re-serialised before hashing; a proxy changed whitespace or encoding. Verify against the raw bytes and compare in constant time.

Kurzfassung (DE): Die Signatur stimmt nicht überein (Signatur ungültig). Meist ist das Secret falsch oder abgelaufen, oder der Body wurde vor der Prüfung verändert. Rohen Body und das richtige Signing-Secret verwenden.

Sources: https://docs.stripe.com/webhooks ; https://docs.github.com/en/webhooks
