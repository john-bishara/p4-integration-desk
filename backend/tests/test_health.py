import httpx

from p4desk.api.main import create_app
from p4desk.core.config import Settings


async def test_healthz_reports_dependencies(pg_url: str, redis_url: str) -> None:
    app = create_app(Settings(database_url=pg_url, redis_url=redis_url, jwt_secret="h" * 40, fernet_key="k"))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "db": True, "redis": True, "config": True}


async def test_healthz_degraded_when_dependencies_down() -> None:
    app = create_app(
        Settings(
            _env_file=None,  # type: ignore[call-arg]  # a developer .env with real secrets must not flip "config"
            database_url="postgresql+asyncpg://p4:p4@127.0.0.1:1/p4",
            redis_url="redis://127.0.0.1:1/0",
        )
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/healthz")
    assert r.status_code == 503
    assert r.json() == {"status": "degraded", "db": False, "redis": False, "config": False}
