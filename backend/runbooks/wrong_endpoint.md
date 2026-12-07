---
title: Delivery points at a URL the server does not serve
provider: generic
cause: wrong_endpoint
---
# Delivery points at a URL the server does not serve

An HTTP `404 Not Found` on a webhook means the sender posts to a path your application has no route for. Common reasons: a typo in the configured URL, a missing or extra trailing slash, `http` versus `https`, a staging host registered in the production account, or a route that was renamed in a deploy.

Compare the URL in the provider's dashboard with the routes the app exposes, then redeliver. Note that for private repositories GitHub's API may answer 404 instead of 403 when permissions are missing.

Kurzfassung (DE): Fehler 404, falscher Endpunkt oder falsche URL. Webhook-URL im Dashboard mit den Routen der Anwendung vergleichen.

Sources: https://docs.stripe.com/webhooks ; https://docs.github.com/en/webhooks
