"""FastAPI app factory."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from p4desk.core.config import Settings, get_settings
from p4desk.db.session import make_engine

_PROBE_TIMEOUT_S = 2.0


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

    async def _db_ok() -> bool:
        try:
            async with app.state.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def _redis_ok() -> bool:
        try:
            return bool(await app.state.redis.ping())
        except Exception:
            return False

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        try:
            db, redis = await asyncio.wait_for(asyncio.gather(_db_ok(), _redis_ok()), _PROBE_TIMEOUT_S)
        except TimeoutError:
            db, redis = False, False
        ok = db and redis
        return JSONResponse(
            {"status": "ok" if ok else "degraded", "db": db, "redis": redis},
            status_code=200 if ok else 503,
        )

    return app


app = create_app()
