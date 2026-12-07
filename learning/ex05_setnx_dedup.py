"""Exercise 5: webhook dedup with Redis SET NX EX.

Claim a delivery key atomically; the first caller wins, retries within the TTL lose.
Key format: dedup:{workspace_id}:{provider}:{external_delivery_id}, TTL 86400 s.
"""

from redis.asyncio import Redis


async def claim_delivery(redis: Redis, workspace_id: str, provider: str, external_id: str) -> bool:
    """Return True if this call claimed the key (first delivery), False for a duplicate."""
    raise NotImplementedError
