---
title: Expired or invalid TLS certificate on the endpoint
provider: generic
cause: tls_certificate
---
# Expired or invalid TLS certificate on the endpoint

Providers deliver webhooks over HTTPS and verify the certificate. If the certificate has expired, the chain is incomplete (missing intermediate), or the hostname does not match, the TLS handshake fails before any HTTP status exists. The sender reports a connection or SSL error, not a 4xx or 5xx.

Inspect the certificate dates and chain with a TLS probe, renew it, and install the full chain. Automate renewal and alert well before expiry.

Kurzfassung (DE): TLS-Zertifikat abgelaufen oder ungültig, Handshake schlägt fehl. Zertifikat erneuern und die komplette Kette installieren.

Sources: https://docs.stripe.com/webhooks ; https://letsencrypt.org/docs/
