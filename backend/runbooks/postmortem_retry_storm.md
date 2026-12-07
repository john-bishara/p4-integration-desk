---
title: "Synthetic post-mortem: slow handler caused a retry storm and duplicates"
provider: stripe
cause: handler_timeout
---
This incident is fictional and was written to illustrate a pattern; it did not happen.

# Synthetic post-mortem: slow handler caused a retry storm and duplicates

A report export ran inside the webhook handler and pushed response time past the provider's limit. The sender logged timeouts and retried, so the database slowed further and duplicate orders appeared. Fix: acknowledge immediately, queue the work, deduplicate by delivery id, and alert on handler latency.

Kurzfassung (DE): Fiktiver Vorfall: langsamer Handler, Timeout, Wiederholungswelle und doppelte Verarbeitung.
