import asyncio
import sys
from collections.abc import Iterator

import pytest

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


@pytest.fixture(scope="session")
def _pg_container() -> Iterator[object]:
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg16", username="p4", password="p4", dbname="p4") as pg:
        yield pg


@pytest.fixture(scope="session")
def pg_url(_pg_container: object) -> str:
    c = _pg_container
    return f"postgresql+asyncpg://p4:p4@{c.get_container_host_ip()}:{c.get_exposed_port(5432)}/p4"  # type: ignore[attr-defined]


@pytest.fixture(scope="session")
def pg_url_psycopg(_pg_container: object) -> str:
    c = _pg_container
    return f"postgresql://p4:p4@{c.get_container_host_ip()}:{c.get_exposed_port(5432)}/p4"  # type: ignore[attr-defined]


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:7-alpine") as r:
        yield f"redis://{r.get_container_host_ip()}:{r.get_exposed_port(6379)}/0"
