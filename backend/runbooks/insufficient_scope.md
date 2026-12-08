---
title: Token lacks a required scope or permission
provider: github
cause: insufficient_scope
---
# Token lacks a required scope or permission

An HTTP `403` with a valid token usually means the identity is known but not allowed to do this. For GitHub's REST API with OAuth tokens, the response carries two headers: `X-OAuth-Scopes` lists what the token has, and `X-Accepted-OAuth-Scopes` lists what the endpoint would accept. If the accepted list names `repo` and the token only has `read:user`, the missing `repo` scope is the cause.

Fix by requesting the extra scope and re-authorising, or by granting the app or fine-grained token the repository permission. Be careful: a 403 can also be a rate limit.

Kurzfassung (DE): Fehler 403, Berechtigung oder Scope fehlt (z. B. repo). Header X-Accepted-OAuth-Scopes mit den Token-Scopes vergleichen und Scope ergänzen.

Sources: https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps
