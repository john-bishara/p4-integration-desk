"""FastAPI app factory."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from p4desk.api import outbox as webhook_outbox
from p4desk.api.v1.auth import router as auth_router
from p4desk.api.v1.demo_break_it import router as break_it_router
from p4desk.api.v1.incidents import router as incidents_router
from p4desk.api.v1.webhooks import router as webhooks_router
from p4desk.core.config import Settings, config_problems, enforce_config, get_settings, is_dev_or_test
from p4desk.core.logging import configure_logging
from p4desk.db.session import make_engine, make_sessionmaker

_PROBE_TIMEOUT_S = 2.0
log = structlog.get_logger(__name__)

DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")
# The API serves JSON (and an SSE stream) only: nothing may frame it, load sub-resources or be sniffed (L-8).
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


class SecurityHeaders:
    """Pure ASGI (no BaseHTTPMiddleware: it would buffer the SSE stream and delay background tasks after the ack).
    Adds nosniff, a deny-all CSP with frame-ancestors 'none', X-Frame-Options DENY and no-referrer to every
    response, and `Cache-Control: no-store` to every /api/ response that set none (bearer-authenticated JSON and
    tokens must not be cached; the SSE stream keeps its own `no-cache`). The docs pages (dev/test only) load
    Swagger's assets from a CDN, so they get no CSP."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("Referrer-Policy", "no-referrer")
                headers.setdefault("X-Frame-Options", "DENY")
                if not path.startswith(DOCS_PATHS):
                    headers.setdefault("Content-Security-Policy", API_CSP)
                if path.startswith("/api/"):
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging()  # structlog JSON lines keyed by correlation_id
        problems = config_problems(cfg)
        for problem in problems:
            log.error("config_problem", problem=problem)
        enforce_config(cfg)  # outside test settings: refuse to start (M-1)
        app.state.settings = cfg
        app.state.config_ok = not problems
        app.state.engine = make_engine(cfg.database_url)
        app.state.sessionmaker = make_sessionmaker(app.state.engine)
        app.state.redis = Redis.from_url(cfg.redis_url)
        arq_settings = RedisSettings.from_dsn(cfg.redis_url)
        arq_settings.conn_retries = 0  # fail fast so /healthz can still report a dead Redis
        arq_pool = None
        try:
            arq_pool = await create_pool(arq_settings)
        except Exception as exc:
            log.error("arq_pool_unavailable", error_type=type(exc).__name__)
        app.state.arq = arq_pool
        app.state.runner = None  # built lazily by api.deps.get_runner from this app's settings
        app.state.outbox = None
        replay_task: asyncio.Task[None] | None = None
        if cfg.webhook_outbox_dir:  # DECISIONS #69; an unusable directory stops start-up (no silent fallback)
            box = webhook_outbox.Outbox(
                Path(cfg.webhook_outbox_dir) / webhook_outbox.OUTBOX_FILE,
                max_attempts=cfg.webhook_outbox_max_attempts,
            )
            await box.open()
            app.state.outbox = box
            replay_task = asyncio.create_task(webhook_outbox.replay_forever(box, app.state), name="outbox-replay")
        try:
            yield
        finally:
            if replay_task is not None:
                replay_task.cancel()
                await asyncio.gather(replay_task, return_exceptions=True)
            if app.state.outbox is not None:
                await app.state.outbox.close()
            runner = getattr(app.state, "runner", None)  # resume never reaches the tools; close any child anyway
            if runner is not None:
                from p4desk.agent.mcp_client import aclose_diagnostics

                await aclose_diagnostics(getattr(getattr(runner, "deps", None), "diagnostics", None))
            if arq_pool is not None:
                await arq_pool.aclose()  # type: ignore[attr-defined]
            await app.state.redis.aclose()
            await app.state.engine.dispose()

    docs = is_dev_or_test(cfg)  # I-1: no /docs, /redoc or /openapi.json in production
    app = FastAPI(
        title="p4 integration desk v2",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.add_middleware(SecurityHeaders)

    app.include_router(webhooks_router)
    app.include_router(auth_router)
    app.include_router(incidents_router)
    app.include_router(break_it_router)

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
        config = bool(getattr(app.state, "config_ok", False))  # JWT_SECRET / FERNET_KEY usable (names only)
        ok = db and redis and config
        return JSONResponse(
            {"status": "ok" if ok else "degraded", "db": db, "redis": redis, "config": config},
            status_code=200 if ok else 503,
        )

    return app


app = create_app()
