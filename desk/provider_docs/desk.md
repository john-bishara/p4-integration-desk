Source: this project's webhook receiver (desk/receiver.py)

## 400
`signature_mismatch`, `signature_missing_header`, `signature_malformed_header`, `signature_timestamp_too_old`
or `invalid_json`. Nothing was processed.

## 413
Body larger than 1 MB; rejected and only the first 1 KB stored.

## 422
`payload_schema_mismatch`: a field our handler requires is missing (see `missing`). Usually the provider
changed the payload (API version upgrade) or the event type is new.

## 200
`queued`: the event was verified, stored and put in the job queue; the provider's part is done. Our worker runs
the handler afterwards. Its result is the delivery's `processing` field: `done`, `failed` with the error (an
exception, or a TimeoutError when the handler ran past its time budget) or `dead`. The provider already got
its 200 and will not send the event again, so the desk retries a failed job by itself with backoff (after
10 s, 1 min, 5 min, 30 min). After 5 failed attempts the job is `dead` and waits for a person: fix the handler,
then replay the delivery. `duplicate_ignored`: the event id was already queued, running or done, so nothing
runs twice (idempotency working).

## Jobs
Each job has a lease. If the worker process dies mid-job, the lease runs out and another worker takes the job
again, so a crash cannot drop an event. A handler failure is an engineering issue on our side.
