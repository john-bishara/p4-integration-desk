---
title: Payload shape differs from what the handler expects
provider: stripe
cause: payload_schema_changed
---
# Payload shape differs from what the handler expects

The structure of an event depends on its API version. Stripe pins each webhook endpoint to an API version; upgrading the account or endpoint can rename, move or remove fields. GitHub payloads vary per event type (`X-GitHub-Event`) and action, so a field present for one action may be absent for another.

Symptoms: `KeyError`, `TypeError`, validation errors or a 422 or 500 right after a provider-side change. Validate required fields, read the version from the event, tolerate unknown fields, and log the offending payload keys.

Kurzfassung (DE): Das Schema der Nutzdaten hat sich geändert (Feld fehlt oder umbenannt, neue API-Version). Payload validieren und Felder tolerant auslesen.

Sources: https://docs.stripe.com/webhooks ; https://docs.stripe.com/upgrades
