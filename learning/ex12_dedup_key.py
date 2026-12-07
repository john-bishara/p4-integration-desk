"""Exercise 12: build the gateway's Redis dedup key.

The key is `dedup:{workspace_id}:{provider}:{external_delivery_id}` (SET NX EX 86400). Rules:
- provider is lower-cased and must be "stripe" or "github", else raise ValueError;
- workspace_id is a UUID and is written in its canonical lower-case form;
- external_delivery_id must be non-empty after strip() and at most 255 characters, else ValueError;
  it is kept as given (no lower-casing: provider ids are case-sensitive).
Why the workspace is in the key: two tenants may receive the same provider event id.
"""

import uuid


def dedup_key(workspace_id: uuid.UUID, provider: str, external_delivery_id: str) -> str:
    """dedup_key(UUID("00000000-0000-0000-0000-00000000000a"), "Stripe", "evt_1") ->
    "dedup:00000000-0000-0000-0000-00000000000a:stripe:evt_1"."""
    raise NotImplementedError
