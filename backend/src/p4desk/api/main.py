"""FastAPI app factory."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from p4desk.core.config import Settings, get_settings
from p4desk.db.session import make_engine

_PROBE_TIMEOUT_S = 2.0
log = structlog.get_logger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = cfg
        app.state.engine = make_engine(cfg.database_url)
        app.state.redis = Redis.from_url(cfg.redis_url)
        try:
            yield
        finally:
            await app.state.redis.aclose()
            await app.state.engine.dispose()

    app = FastAPI(title="p4 integration desk v2", lifespan=lifespan)

    async def _db_probe() -> None:
        async with app.state.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def _redis_probe() -> None:
        await app.state.redis.ping()

    async def _check(name: str, probe: Callable[[], Awaitable[None]]) -> bool:
        try:
            await asyncio.wait_for(probe(), _PROBE_TIMEOUT_S)
            return True
        except Exception as exc:  # class name only: messages may carry DSNs
            log.warning("health_probe_failed", probe=name, error_type=type(exc).__name__)
            return False

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        db, redis = await asyncio.gather(_check("db", _db_probe), _check("redis", _redis_probe))
        ok = db and redis
        return JSONResponse(
            {"status": "ok" if ok else "degraded", "db": db, "redis": redis},
            status_code=200 if ok else 503,
        )

    return app


app = create_app()
