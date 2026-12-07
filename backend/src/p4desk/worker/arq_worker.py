"""ARQ worker settings (placeholder until Task 6 registers the real job functions)."""

from typing import Any

from arq.connections import RedisSettings

from p4desk.core.config import get_settings


async def noop(ctx: dict[str, Any]) -> None:
    """arq refuses to start with zero functions; Task 6 replaces this list."""


class WorkerSettings:
    functions: list[Any] = [noop]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
