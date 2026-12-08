import asyncio
import os
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


@pytest.fixture(scope="session")
def _pg_container() -> Iterator[object]:
    if os.environ.get("P4_TEST_PG_URL"):  # long-lived container supplied by the environment
        yield None
        return
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:pg16", username="p4", password="p4", dbname="p4") as pg:
        yield pg


@pytest.fixture(scope="session")
def pg_url(_pg_container: object) -> str:
    if env_url := os.environ.get("P4_TEST_PG_URL"):
        return env_url
    c = _pg_container
    return f"postgresql+asyncpg://p4:p4@{c.get_container_host_ip()}:{c.get_exposed_port(5432)}/p4"  # type: ignore[attr-defined]


@pytest.fixture(scope="session")
def pg_url_psycopg(_pg_container: object) -> str:
    if env_url := os.environ.get("P4_TEST_PG_URL_PSYCOPG"):
        return env_url
    c = _pg_container
    return f"postgresql://p4:p4@{c.get_container_host_ip()}:{c.get_exposed_port(5432)}/p4"  # type: ignore[attr-defined]


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    if env_url := os.environ.get("P4_TEST_REDIS_URL"):
        yield env_url
        return
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:7-alpine") as r:
        yield f"redis://{r.get_container_host_ip()}:{r.get_exposed_port(6379)}/0"


@pytest.fixture(autouse=True)
def _test_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test settings: the app may start with the public JWT default / no FERNET_KEY (production refuses, M-1)."""
    monkeypatch.setenv("APP_ENV", "test")


@pytest.fixture(autouse=True)
def _webhook_outbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The webhook outbox (DECISIONS #69) is on in tests, in a per-test temp directory (on this dev host that is the
    C: SSD). `P4_TEST_OUTBOX=0` runs the whole suite on the old synchronous-commit path instead."""
    if os.environ.get("P4_TEST_OUTBOX", "1") == "0":
        monkeypatch.setenv("WEBHOOK_OUTBOX_DIR", "")
    else:
        monkeypatch.setenv("WEBHOOK_OUTBOX_DIR", str(tmp_path / "outbox"))


@pytest.fixture(autouse=True)
def _tracing_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermetic: Langfuse keys in a developer's .env must never build a real client in tests."""
    from p4desk.core import tracing

    monkeypatch.setattr(tracing, "_client", None)
    monkeypatch.setattr(tracing, "keys_configured", lambda: False)


@pytest.fixture(autouse=True)
def _clear_structlog_context() -> Iterator[None]:
    yield
    structlog.contextvars.clear_contextvars()


@pytest.fixture(scope="session")
def _migrated(pg_url: str) -> str:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    cfg.set_main_option("sqlalchemy.url", pg_url)
    command.upgrade(cfg, "head")
    return pg_url


async def clean_tables(url: str) -> None:
    """Empty the app tables in FK-safe order (DELETE: TRUNCATE took ~20 s per test on the dev host)."""
    from sqlalchemy import text

    from p4desk.db.session import make_engine

    engine = make_engine(url)
    try:
        async with engine.begin() as conn:
            for table in ("incident_resolutions", "webhook_deliveries", "users", "runbook_chunks", "workspaces"):
                await conn.execute(text(f"DELETE FROM {table}"))
    finally:
        await engine.dispose()


@pytest.fixture
async def clean_db(_migrated: str) -> AsyncIterator[str]:
    """For tests that run the benchmark against the test database: start and leave it empty."""
    await clean_tables(_migrated)
    yield _migrated
    await clean_tables(_migrated)


@pytest.fixture
async def db_session(_migrated: str) -> AsyncIterator[AsyncSession]:
    from p4desk.db.session import make_engine, make_sessionmaker

    await clean_tables(_migrated)  # a test that wrote outside db_session must not leak rows into this one
    engine = make_engine(_migrated)
    async with make_sessionmaker(engine)() as session:
        yield session
        await session.rollback()
    await engine.dispose()
    await clean_tables(_migrated)
