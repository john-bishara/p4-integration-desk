---
title: "Synthetic post-mortem: refresh token rotation broke nightly sync"
provider: oauth
cause: auth_missing_or_expired
---
This incident is fictional and was written to illustrate a pattern; it did not happen.

# Synthetic post-mortem: refresh token rotation broke nightly sync

A nightly job began failing with `401` and, on refresh, `invalid_grant`. Two worker processes had refreshed the same token at once; the provider rotates refresh tokens, so the second call used an already consumed token and the stored one was lost. Fix: a lock around refresh, store the new token before using it, and alert on invalid_grant so someone re-authorises.

Kurzfassung (DE): Fiktiver Vorfall: parallele Token-Erneuerung, invalid_grant und 401 bei nächtlichem Abgleich.
