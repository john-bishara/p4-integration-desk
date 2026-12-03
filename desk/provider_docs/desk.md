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
the handler afterwards. Its result is the delivery's `processing` field: `done`, or `failed` with the error
(an exception, or a TimeoutError when the handler ran past its time budget). A failed event is not lost: when
the provider re-sends it (or it is replayed) it is queued again. `duplicate_ignored`: the event id was already
queued or done, so nothing runs twice (idempotency working).

## Jobs
Each job has a lease. If the worker process dies mid-job, the lease runs out and another worker takes the job
again, so a crash cannot drop an event. A handler failure is an engineering issue on our side.
