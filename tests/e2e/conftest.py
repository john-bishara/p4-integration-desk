"""Fixtures for the Playwright end-to-end tests (marker: e2e, deselected by default).

Run:  python start.py pytest -q -m e2e
Needs: pip install -r tests/e2e/requirements.txt  and  python -m playwright install chromium  (inside .venv)

One copy of the app is started per test session on a free port, with a fresh temporary database seeded by
desk.seed (healthy deliveries, one of each fault, offline diagnoses). It can never call a model: the API key
is blanked (not just unset, since the app loads .env for unset names), live "Try it" is off, the engine is
offline and the Anthropic base URL points at a closed local port. Every browser context also blocks any
request that is not to the app itself (Google Fonts included), so the suite is offline and costs $0.
At the end of the session the database is checked for model calls; there must be none.

Set E2E_ARTIFACTS to a folder to keep a Playwright trace and a screenshot of every failing test there
(plus the server log when anything failed).
Set E2E_REQUIRED=1 (CI does) to turn "playwright is not installed" into an error instead of a skip.
"""
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# A generated test password for this run only: never the REVIEWER_PASSWORD from the real .env.
REVIEWER_PASSWORD = "e2e-" + secrets.token_urlsafe(12)

if os.environ.get("E2E_REQUIRED") == "1":
    import playwright.sync_api  # noqa: F401  (fail loudly in CI rather than skip the whole suite)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    setattr(item, f"rep_{report.when}", report)
    return report


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _server_env(db_path: Path, port: int) -> dict[str, str]:
    env = {**os.environ, "PORT": str(port), "DESK_DB": str(db_path), "DESK_ENGINE": "offline",
           "DESK_CASSETTES": "replay", "HANDLER_TIMEOUT_S": "1.0", "DEMO_FAULTS": "1", "DEMO_READ_ONLY": "0",
           "OPEN_ACTIONS": "1", "SESSION_HTTPS_ONLY": "0", "CLIENT_IP_HEADER": "",
           "REVIEWER_PASSWORD": REVIEWER_PASSWORD, "SESSION_SECRET": secrets.token_hex(32),
           # empty = the app's public offline demo secrets; set so a real .env cannot change the run
           "STRIPE_WEBHOOK_SECRET": "", "GITHUB_WEBHOOK_SECRET": "",
           "RATE_LIMIT_PER_MINUTE": "1000", "PYTHONUNBUFFERED": "1"}
    # blank, not just unset: the app loads .env for unset names, and these tests must never call a model
    env.update(ANTHROPIC_API_KEY="", ANTHROPIC_AUTH_TOKEN="", TRY_LIVE_CLAUDE="0",
               ANTHROPIC_BASE_URL="http://127.0.0.1:9")
    return env


def model_calls(db_path: Path) -> int:
    con = sqlite3.connect(db_path)
    try:
        return con.execute("SELECT COUNT(*) FROM audit WHERE actor = 'model' OR action LIKE 'model_call%' "
                           "OR action = 'try_live'").fetchone()[0]
    finally:
        con.close()


@pytest.fixture(scope="session")
def desk_server(request):
    """Start the seeded app; yield {'base': url, 'db': path}. Torn down (and checked for model calls) after."""
    tmp = Path(tempfile.mkdtemp(prefix="desk-e2e-"))
    port = _free_port()
    db_path = tmp / "e2e.db"
    env = _server_env(db_path, port)
    subprocess.run([sys.executable, "-m", "desk.seed"], cwd=ROOT, env=env, check=True,
                   stdout=subprocess.DEVNULL)
    log_path = tmp / "server.log"
    log = open(log_path, "wb")
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "desk.app:create_app", "--factory",
                               "--host", "127.0.0.1", "--port", str(port)],
                              cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            if server.poll() is not None:
                raise RuntimeError(f"the app exited early:\n{log_path.read_text(errors='replace')}")
            try:
                urllib.request.urlopen(base + "/health", timeout=1)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"the app did not answer /health on {base}")
                time.sleep(0.2)  # polling the server process, not waiting on the page
        yield {"base": base, "db": db_path, "log": log_path}
        # read while the server still runs: WAL allows a second reader, and on Windows a database that a
        # just-terminated process had open can briefly fail with "disk I/O error"
        calls = model_calls(db_path)
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
        log.close()
    out = _artifact_dir()
    if out and request.session.testsfailed:
        out.mkdir(parents=True, exist_ok=True)
        shutil.copy(log_path, out / "server.log")
    shutil.rmtree(tmp, ignore_errors=True)
    assert calls == 0, f"{calls} model call(s) in the audit log: the e2e suite must never call a model"


@pytest.fixture(scope="session")
def reviewer_password() -> str:
    return REVIEWER_PASSWORD


@pytest.fixture(scope="session")
def base_url(desk_server) -> str:
    return desk_server["base"]


@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def _artifact_dir() -> Path | None:
    value = os.environ.get("E2E_ARTIFACTS")
    return Path(value) if value else None


@pytest.fixture
def new_context(browser, base_url, request):
    """Factory for isolated browser contexts (own cookies) that can only reach the app. With E2E_ARTIFACTS
    set, each one is traced, and a failing test leaves its traces and screenshots there."""
    made = []
    out = _artifact_dir()

    def make(**kwargs):
        ctx = browser.new_context(base_url=base_url, reduced_motion="reduce", **kwargs)
        ctx.set_default_timeout(10_000)

        def only_the_app(route):
            if route.request.url.startswith(base_url):
                route.continue_()
            else:
                route.abort()
        ctx.route("**/*", only_the_app)
        if out:
            ctx.tracing.start(screenshots=True, snapshots=True, sources=False)
        made.append(ctx)
        return ctx

    yield make
    failed = getattr(request.node, "rep_call", None) is not None and request.node.rep_call.failed
    name = request.node.name.replace("/", "_")
    for n, ctx in enumerate(made):
        if out and failed:
            out.mkdir(parents=True, exist_ok=True)
            for i, pg in enumerate(ctx.pages):
                pg.screenshot(path=str(out / f"{name}-ctx{n}-page{i}.png"), full_page=True)
            ctx.tracing.stop(path=str(out / f"{name}-ctx{n}-trace.zip"))
        elif out:
            ctx.tracing.stop()
        ctx.close()


@pytest.fixture
def context(new_context):
    return new_context(viewport={"width": 1280, "height": 900})


@pytest.fixture
def page(context):
    return context.new_page()
