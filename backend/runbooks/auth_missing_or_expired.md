---
title: Missing, expired or revoked credentials
provider: oauth
cause: auth_missing_or_expired
---
# Missing, expired or revoked credentials

An HTTP `401` means the caller is not authenticated: the Authorization header is absent, malformed, or the token has passed its expiry or was revoked. GitHub answers `401 Bad credentials` in that case. Access tokens are short-lived by design, so a client must refresh them before expiry.

When refreshing an OAuth token, the error `invalid_grant` means the refresh token itself is no longer usable: it expired, was already used (rotation), was revoked, or belongs to another client. Refreshing again will not help; the user must authorise again.

Kurzfassung (DE): Fehler 401, Token abgelaufen oder fehlt, Zugangsdaten ungültig. Bei invalid_grant ist das Refresh-Token verbraucht oder widerrufen: neu autorisieren.

Sources: https://datatracker.ietf.org/doc/html/rfc6749#section-5.2 ; https://docs.github.com/en/rest
