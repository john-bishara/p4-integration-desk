"""Per-incident progress events: Redis pub/sub for live viewers plus a capped-lifetime list for history."""

import json
from typing import Any

EVENT_TTL_S = 86400


def channel(delivery_id: str) -> str:
    return f"incident:{delivery_id}"


def log_key(delivery_id: str) -> str:
    return f"incident:{delivery_id}:log"


async def publish(redis: Any, delivery_id: str, event: dict[str, Any]) -> None:
    data = json.dumps(event, default=str)
    pipe = redis.pipeline(transaction=False)
    pipe.publish(channel(delivery_id), data)
    pipe.rpush(log_key(delivery_id), data)
    pipe.expire(log_key(delivery_id), EVENT_TTL_S)
    await pipe.execute()


async def history(redis: Any, delivery_id: str) -> list[dict[str, Any]]:
    return [json.loads(item) for item in await redis.lrange(log_key(delivery_id), 0, -1)]
