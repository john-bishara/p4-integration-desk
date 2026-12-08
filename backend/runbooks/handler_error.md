---
title: Application error inside the handler
provider: generic
cause: handler_error
---
# Application error inside the handler

An HTTP `500` (or 502/503) from your endpoint means your own code failed after the request was accepted: an unhandled exception, a database outage, a missing environment variable or a bad deploy. The provider counts it as a failed delivery and retries, so the error repeats until the bug is fixed.

Read the application logs and stack trace for the delivery id, reproduce with the stored payload, fix the bug, then redeliver the failed events. Return 2xx only when the event is safely stored.

Kurzfassung (DE): Serverfehler 500 im Handler (Ausnahme, Datenbank oder Konfiguration). Logs und Stacktrace prüfen, Fehler beheben, Ereignisse erneut zustellen.

Sources: https://docs.stripe.com/webhooks
