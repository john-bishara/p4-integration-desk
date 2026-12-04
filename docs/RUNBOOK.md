# Operator runbook: webhook and API incidents

For the person on support duty. Every check below can be done in the desk: `/deliveries` for the raw requests,
`/incidents` for the diagnosis and the reply draft. The desk records what it received; it does not guess.
Nothing is ever sent to a customer without a person approving it.

## Triage in 5 minutes

1. **Get one concrete request.** Ask for the event id (`evt_...`), the time in UTC and the endpoint URL. Without
   a request to look at, you are guessing.
2. **Find it.** Open `/deliveries?failed=1` (4xx, duplicates and jobs that failed after a 200). Filter by provider
   if needed. Open the delivery detail page.
3. **Read the status and the reason.** A 400 with `signature_*` means we rejected it before parsing the body. A 401,
   403 or 429 is an API call, not a webhook. A 422 means the signature was fine but a required field was missing.
   A 200 whose job later `failed` is our handler, not the customer.
4. **Start an incident** from that delivery. The diagnosis page lists the evidence and the checks it ran. Read the
   evidence yourself before you trust the label.
5. **Edit the reply, approve it, hand over.** If the confidence is low or the label is "Needs a human", stop and
   escalate (below).

## Common root causes

| Symptom | Check | Fix |
|---|---|---|
| 400 `signature_mismatch` on a Stripe or GitHub webhook (wrong secret) | Delivery detail: signature check result. Compare with other deliveries to the same path: if all fail, the secret is wrong; if some pass, look at the next row. Is it test mode vs live mode, or a rotated secret? | Customer or ops copies the current signing secret of **that endpoint and mode** into the config, then the event is resent. Remember a rolled secret can stay valid for a short overlap. |
| 400 `signature_timestamp_too_old` (clock skew or replay) | The HMAC matches, but the signature is older than 5 minutes when it arrived. Look for a queue or proxy delaying the request, or a wrong server clock. | Fix the clock (NTP) or the delay. A fresh delivery is accepted. Do not raise the tolerance. |
| 400 `signature_mismatch`, only some requests, body changed after signing | Is there a proxy, gateway or middleware that re-serialises JSON before verification? The signature covers the raw bytes, so any whitespace or key order change breaks it. | Verify against the raw request body, before any parsing. |
| 401 `token_expired`, `invalid_token` or `missing_token` on an API call (expired or revoked key) | Delivery detail: the `Authorization` header (masked) and the error code in the response. | Create or refresh a token and send it as `Authorization: Bearer <token>`. If a key was revoked on purpose, say so to the customer. |
| 403 `insufficient_scope` | The response names the missing scope; the token itself is valid. | Add the named scope to the token, or issue a new one. |
| 429 `rate_limited` | Count recent calls to the same path (`/deliveries?provider=demo_api`). Is it a burst or steady volume? Look for `Retry-After`. | Back off with exponential delay and honour `Retry-After`; batch or cache reads. A higher limit is a product decision, escalate it. |
| 422 `payload_schema_mismatch` (changed payload schema) | Signature is fine. The detail page shows the `missing` field names. Did the customer upgrade the API version of the endpoint? | Update the handler for the new payload shape and ask the provider to resend the failed events. Ask the customer which API version they set. |

Other labels the desk knows: wrong URL (404, check the path and trailing slash), duplicate delivery (handled once,
repeats are normal when a provider retries), handler too slow, handler crashed. The last two are on our side:
the provider got its 200, the job failed after it. The desk retries by itself with back-off, and after 5 attempts the
job is `dead` and waits for a person.

## What to check in the logs

- **Delivery detail page** (`/deliveries/<id>`): method, path, status, response body, `sig_reason`
  (`missing_header`, `malformed_header`, `mismatch`, `timestamp_too_old`), the masked headers and the redacted body.
  Secrets and personal fields are masked on screen.
- **Same path, recent deliveries:** one failure is an incident, ten in a row is a configuration.
- **Job state** on the delivery: `done`, `failed` (with the error) or `dead`.
- **Incident page** (`/incidents/<id>`): root cause, confidence, the evidence list and the tool trail.
- **Audit page** (`/audit`): who diagnosed, who approved, what was replayed. Check it before you contradict a colleague.

## When to escalate

- The label is "Needs a human: not enough evidence", or the confidence is not high.
- Handler too slow, handler crashed, or any job that is `dead`: engineering owns it.
- A schema change that needs a code change, or a request for a higher rate limit.
- Signatures fail for **all** customers at once (we may have changed our own secret).
- Anything that involves money, deleting data or sending in bulk. Those need a human approval, always.

Send engineering the escalation note from the incident page (root cause, what was checked, what was ruled out)
and add the delivery id and the time in UTC yourself; the note does not include them.

## Handover

At the end of your shift, for each open incident write down:

- delivery id and incident id, customer, time first seen (UTC);
- root cause and how sure you are;
- what you already told the customer and what they still owe us;
- what the next person should check, and by when.

Close the loop in the desk: approve the reply (marked sent, nothing leaves the app in this demo) and put the handover note in
your ticket. The audit page keeps the record of who diagnosed and approved.
