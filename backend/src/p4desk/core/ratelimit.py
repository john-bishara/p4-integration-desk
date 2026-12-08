"""Fixed-window counters in Redis (login throttle, invalid-signature webhook limit).

A window starts with the first hit: the key is created with the window as its TTL and later hits never refresh it,
so the window does not slide. Callers decide what to do when Redis is down (both current callers fail closed).
"""

from __future__ import annotations

import hashlib

from redis.asyncio import Redis


def email_key(email: str) -> str:
    """Counter key for a normalised e-mail. Hashed: the address is user input and never stored in Redis as is."""
    return "throttle:login:email:" + hashlib.sha256(email.encode("utf-8")).hexdigest()[:32]


def email_ip_key(email: str, ip: str) -> str:
    """Counter key for one (normalised e-mail, client IP) pair (L-4). Hashed like `email_key`."""
    digest = hashlib.sha256(f"{email}\n{ip}".encode()).hexdigest()[:32]
    return "throttle:login:pair:" + digest


def ip_key(ip: str) -> str:
    return f"throttle:login:ip:{ip}"


def retry_after(ttl: int, window_s: int) -> int:
    """Seconds left in the window; the window length when the TTL is missing (-1/-2), never below 1."""
    return max(1, ttl if ttl > 0 else window_s)


async def hit(redis: Redis, key: str, window_s: int) -> tuple[int, int]:
    """Count one event; returns (count in this window, seconds left in it)."""
    async with redis.pipeline(transaction=True) as pipe:
        pipe.set(key, 0, nx=True, ex=window_s)
        pipe.incr(key)
        pipe.ttl(key)
        _, count, ttl = await pipe.execute()
    return int(count), retry_after(int(ttl), window_s)


_GIVE_BACK = "if redis.call('EXISTS', KEYS[1]) == 1 then return redis.call('DECR', KEYS[1]) end return 0"


async def give_back(redis: Redis, key: str) -> None:
    """Undo one hit if the window still exists (a plain DECR on an expired key would leave a key with no TTL)."""
    await redis.eval(_GIVE_BACK, 1, key)  # type: ignore[misc]
