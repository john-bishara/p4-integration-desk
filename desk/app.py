"""Build the FastAPI app. `create_app()` is used by start.py, the tests and the MCP server."""
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from desk import demo_api, receiver, spend, try_routes, web, worker
from desk.config import (OFFLINE_DEMO_GITHUB_SECRET, OFFLINE_DEMO_STRIPE_SECRET, Settings, enforce_config,
                         load_settings)
from desk.db import Db
from desk.security import HostAllowlist, SecurityHeaders


log = logging.getLogger("desk")


def warn_if_demo_secrets(settings: Settings) -> None:
    """The offline demo secrets are public. Say so loudly if a writable server is using them."""
    if settings.read_only:
        return
    if settings.stripe_secret == OFFLINE_DEMO_STRIPE_SECRET or settings.github_secret == OFFLINE_DEMO_GITHUB_SECRET:
        log.warning("Using the public offline demo webhook secret(s). Anyone can sign webhooks for this server. "
                    "Set STRIPE_WEBHOOK_SECRET and GITHUB_WEBHOOK_SECRET before exposing it, and DEMO_FAULTS=0.")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    enforce_config(settings)  # a reachable writable server with public defaults does not start (M-4, L-10)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Start the queue worker with the server; it also picks up jobs a crashed process left behind."""
        web.sweep_stale_diagnoses(app)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run_forever(app, stop))
        yield
        stop.set()
        await task

    app = FastAPI(title="Integration incident desk", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.db = Db(settings.db_path, max_deliveries=settings.max_deliveries,
                      body_dedupe=settings.github_body_dedupe, max_audit_rows=settings.max_audit_rows)
    app.state.api_limiter = demo_api.RateLimiter()
    # live Claude spend controls, shared by every live engine run and the try page's live mode (M-5, L-14)
    app.state.claude_slots = spend.Slots(settings.claude_max_concurrent)
    app.state.claude_budget = spend.LiveBudget(app.state.db, settings.claude_daily_cap_usd,
                                               reserve_usd=settings.claude_run_max_usd, table="engine_spend")

    app.include_router(receiver.router)
    app.include_router(demo_api.router)
    web.install(app)
    try_routes.install(app)
    warn_if_demo_secrets(settings)
    # Outermost last: the Host check runs before anything else, the headers go on every response.
    if settings.security_headers:
        app.add_middleware(SecurityHeaders, hsts=settings.session_https_only)
    app.add_middleware(HostAllowlist, allowed=settings.allowed_hosts)

    @app.get("/health")
    async def health():
        return {"ok": True, "engine": settings.engine, "read_only": settings.read_only}

    @app.post("/{path:path}", include_in_schema=False)
    async def unknown_post(request: Request, path: str):
        return await receiver.not_found(request)

    return app
