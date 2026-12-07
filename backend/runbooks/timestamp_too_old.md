---
title: Signed timestamp outside the tolerance window
provider: stripe
cause: timestamp_too_old
---
# Signed timestamp outside the tolerance window

Signing schemes that include a timestamp let the receiver reject requests that are too old, which stops an attacker from replaying a captured request. Stripe's libraries default to a tolerance of five minutes between the `t=` value in the header and the receiver's clock. A failure with a valid HMAC but a stale timestamp points to a replay, a skewed server clock, or a queue that delays verification.

Check NTP on the receiving host, verify the signature as early as possible in the request path, and note that a fresh provider retry carries a new timestamp.

Kurzfassung (DE): Der Zeitstempel ist zu alt (Replay-Schutz, Toleranz 5 Minuten). Serveruhr prüfen, Signatur sofort beim Empfang validieren.

Sources: https://docs.stripe.com/webhooks
