Source: this project's demo "Acme Orders API" (desk/demo_api.py)

## 401
`missing_token`: no `Authorization: Bearer` header. `invalid_token`: token unknown or revoked.
`token_expired`: the token was valid but its lifetime ended; the client must refresh or re-issue it.
401 is about *who you are* (authentication).

## 403
`insufficient_scope`: the token is valid but lacks the scope the endpoint needs (here `orders:read`).
403 is about *what you may do* (authorisation). Re-issuing the same token does not help; grant the scope.

## 429
`rate_limited`: more than 5 requests per 10 seconds for one token. Honour `Retry-After` and back off
exponentially with jitter; batch or cache reads.
