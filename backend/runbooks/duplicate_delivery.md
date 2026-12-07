---
title: Same event delivered more than once
provider: stripe
cause: duplicate_delivery
---
# Same event delivered more than once

Webhook delivery is at-least-once. Stripe retries with back-off when it does not see a 2xx, and the same `evt_` id can arrive repeatedly. GitHub keeps the `X-GitHub-Delivery` GUID on a redelivery. A handler that is not idempotent then charges twice, sends two emails or creates two rows.

Store the event or delivery id with a unique constraint, skip ids already seen, and do the check atomically (for example a unique insert or a set-if-absent key with expiry) rather than read-then-write.

Kurzfassung (DE): Doppelte Zustellung desselben Ereignisses (Duplikat, Wiederholung). Handler idempotent machen und die Delivery-ID eindeutig speichern.

Sources: https://docs.stripe.com/webhooks ; https://docs.github.com/en/webhooks
