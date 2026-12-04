# Incident report: Stripe webhooks rejected after a signing-secret change

**Customer:** Example Shop GmbH · **Reference:** INC-1042 · **Status:** resolved · **Prepared:** 2026-12-04

## Summary

Between 09:12 and 09:47 UTC on 4 December 2026, payment notifications from Stripe to your webhook endpoint
`/webhooks/stripe` were rejected with HTTP 400 (`signature_mismatch`). The cause was a signing secret that had been
rotated on the Stripe side but not updated in your configuration. After the new secret was entered, deliveries were
accepted again.

## Impact

- Affected: `payment_intent.succeeded` events for 14 orders in that window. None were processed on first delivery.
- Not affected: the payments themselves. Stripe took the money as normal; only the notification to your system
  was refused.
- No data was lost or processed twice. Stripe retries failed deliveries, and the 14 events were accepted after the fix.

## Root cause

Stripe signs every webhook with the signing secret of the endpoint (`whsec_…`). The secret on file was an older,
rotated one, so the signature your endpoint computed did not match the one in the `Stripe-Signature` header. The request was
therefore rejected before any of its content was used. This is the intended safe behaviour.

## Evidence

All times UTC. Taken from the desk's delivery record and diagnosis (first rejected delivery: delivery 1, incident INC-1042):

- 09:12:04: `POST /webhooks/stripe` returned `HTTP 400 signature_mismatch`.
- Re-check of the signature with the current secret: mismatch.
- Recent deliveries to `/webhooks/stripe`: 14 of the last 14 failed the signature check.
- Ruled out: a changed payload (the body was never parsed) and an error in your handler (never reached).

In this example, the failures began at the time the secret was rotated on the Stripe side; that timeline comes from the
customer's account of the change, not from the desk's record.

## Fix

1. 09:41: you copied the current signing secret for this endpoint (the same mode as the failing events) from the Stripe Dashboard
   into your configuration.
2. 09:47: the pending events were resent from the Dashboard and accepted (HTTP 200). All 14 orders were processed.

## Prevention

- Rotate secrets with Stripe's overlap period: put the new secret in your configuration first, then retire the old one.
- Keep the test-mode and live-mode secrets apart, one per endpoint.
- Alert on a run of HTTP 400 responses on the webhook endpoint, so a change like this is seen within minutes.
- We keep this check in our runbook, so the next case is a five-minute triage.

*Built from the desk's reproduction of a rotated Stripe signing secret (test data, not a production customer).*
