Source: this project's webhook receiver (desk/receiver.py)

## 400
`signature_mismatch`, `signature_missing_header`, `signature_malformed_header`, `signature_timestamp_too_old`
or `invalid_json`. Nothing was processed.

## 413
Body larger than 1 MB; rejected and only the first 1 KB stored.

## 422
`payload_schema_mismatch`: a field our handler requires is missing (see `missing`). Usually the provider
changed the payload (API version upgrade) or the event type is new.

## 500
`handler_error`: our handler raised an exception. Not marked processed, so a retry can process it once the
bug is fixed. This is an engineering issue on our side.

## 504
`handler_timeout`: our handler took longer than the limit (2 s). Providers treat slow answers as failures
and retry, which can create duplicates.

## 200
`processed`, or `duplicate_ignored` when the same event id was already processed (idempotency working).
