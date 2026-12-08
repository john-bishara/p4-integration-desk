"""Regression tests for the security review of the v1 desk (docs/THREAT_MODEL.md, findings M-3..M-6, L-1..L-14)."""
import asyncio
import json
import re
import shlex
import sqlite3
import time
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from desk import spend
from desk.app import create_app
from desk.config import (DEFAULT_ALLOWED_HOSTS, OFFLINE_DEMO_GITHUB_SECRET, OFFLINE_DEMO_STRIPE_SECRET, Settings,
                         UnsafeConfig, enforce_config, load_settings)
from desk.db import DELIVERY_COLUMNS, Db
from desk.diagnose.claude_loop import ALL_TOOLS, LIVE_TOOLS, ClaudeEngine
from desk.diagnose.engines import live_run
from desk.diagnose.models import Incident
from desk.faults import inject
from desk.security import CSP, host_allowed, host_name
from desk.signatures import sign_stripe, verify_stripe
from tests.conftest import GH_ISSUE, GITHUB_SECRET, STRIPE_SECRET, post_github, post_stripe, stripe_event
from tests.test_claude_loop import TRIAGE, FakeClient, msg, submit, tool_use

ROOT = Path(__file__).resolve().parent.parent
ENV_NAMES = ["DESK_HOST", "OPEN_ACTIONS", "PUBLIC_READS", "ALLOWED_HOSTS", "ALLOW_DEMO_SECRETS", "DEMO_READ_ONLY",
             "STRIPE_WEBHOOK_SECRET", "GITHUB_WEBHOOK_SECRET", "REVIEWER_PASSWORD", "REVIEWER_PASSWORD_HASH",
             "SESSION_HTTPS_ONLY",
             "DESK_DB", "RATE_LIMIT_PER_MINUTE", "CLIENT_IP_HEADER", "DEMO_FAULTS", "DESK_ENGINE", "TRY_LIVE_CLAUDE",
             "SESSION_SECRET"]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def clean_env(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def env_settings(monkeypatch, tmp_path, **env) -> Settings:
    monkeypatch.setenv("DESK_DB", str(tmp_path / "desk.db"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return load_settings(env_file=None)  # never the real .env


def csrf(client, url="/login"):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(url).text).group(1)


def login(client, password="pw-for-tests"):
    return client.post("/login", data={"csrf": csrf(client), "password": password})


# --- L-1: Stripe timestamps in the future -----------------------------------------------------------------
def test_stripe_signature_dated_in_the_future_is_refused():
    body, now = b'{"id": "evt_1"}', 1_800_000_000
    assert verify_stripe(body, sign_stripe(body, "s", now + 301), "s", now=now).reason == "timestamp_in_future"
    assert verify_stripe(body, sign_stripe(body, "s", now + 299), "s", now=now).ok
    assert verify_stripe(body, sign_stripe(body, "s", now - 301), "s", now=now).reason == "timestamp_too_old"


def test_receiver_rejects_a_future_stripe_timestamp(client):
    r = post_stripe(client, stripe_event(), ts=int(time.time()) + 3600)
    assert r.status_code == 400 and r.json()["error"] == "signature_timestamp_in_future"


# --- M-4 / L-10: refuse to start an exposed writable server with public defaults --------------------------
def test_exposed_writable_server_with_demo_secrets_refuses_to_start(clean_env, tmp_path):
    s = env_settings(clean_env, tmp_path, DESK_HOST="0.0.0.0")
    with pytest.raises(UnsafeConfig, match="STRIPE_WEBHOOK_SECRET and GITHUB_WEBHOOK_SECRET"):
        create_app(s)
    s.allow_demo_secrets = True
    create_app(s)  # explicit opt-in for a throwaway demo


def test_one_public_secret_is_enough_to_refuse(tmp_path):
    s = Settings(db_path=str(tmp_path / "d.db"), bind_host="10.0.0.5", stripe_secret="whsec_real_one",
                 github_secret=OFFLINE_DEMO_GITHUB_SECRET)
    with pytest.raises(UnsafeConfig, match="GITHUB_WEBHOOK_SECRET"):
        enforce_config(s)


def test_loopback_and_read_only_runs_start_with_the_defaults(clean_env, tmp_path):
    local = env_settings(clean_env, tmp_path)
    assert local.bind_host == "127.0.0.1" and local.stripe_secret == OFFLINE_DEMO_STRIPE_SECRET
    create_app(local)  # python start.py --seed keeps working with no .env
    for host in ("localhost", "::1"):
        enforce_config(Settings(bind_host=host))
    enforce_config(Settings(bind_host="0.0.0.0", read_only=True))  # the hosted demo


def test_short_reviewer_password_refused_on_an_exposed_server(tmp_path):
    s = Settings(db_path=str(tmp_path / "d.db"), bind_host="0.0.0.0", stripe_secret="a" * 20, github_secret="b" * 20,
                 reviewer_password="short")
    with pytest.raises(UnsafeConfig, match="REVIEWER_PASSWORD is shorter than 12"):
        enforce_config(s)
    s.reviewer_password = "long-enough-password"
    enforce_config(s)
    enforce_config(Settings(bind_host="127.0.0.1", reviewer_password="short"))  # loopback: allowed


# --- M-3: reads need the login on a writable server that is not loopback ----------------------------------
def test_env_defaults_close_reads_and_actions_off_loopback(clean_env, tmp_path):
    local = env_settings(clean_env, tmp_path)
    assert local.open_actions and local.public_reads
    clean_env.setenv("DESK_HOST", "0.0.0.0")
    remote = load_settings(env_file=None)
    assert not remote.open_actions and not remote.public_reads
    clean_env.setenv("PUBLIC_READS", "1")
    assert load_settings(env_file=None).public_reads  # the documented opt-out
    clean_env.setenv("DESK_HOST", "127.0.0.1")
    clean_env.setenv("OPEN_ACTIONS", "0")
    clean_env.delenv("PUBLIC_READS")
    assert not load_settings(env_file=None).public_reads  # OPEN_ACTIONS=0 locally closes reads too
    clean_env.setenv("OPEN_ACTIONS", "")  # as copied from .env.example: empty means "use the default"
    assert load_settings(env_file=None).open_actions


@pytest.fixture
def private(settings):
    settings.public_reads, settings.open_actions = False, False
    return TestClient(create_app(settings))


@pytest.mark.parametrize("url", ["/deliveries", "/deliveries/1", "/incidents", "/incidents/1", "/metrics", "/audit",
                                 "/break-it"])
def test_private_server_pages_redirect_to_login(private, url):
    r = private.get(url, follow_redirects=False, headers={"Accept": "text/html"})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert private.get(url, follow_redirects=False).status_code in (303, 401)


def test_private_server_keeps_login_try_health_static_and_api_open(private):
    for url in ["/login", "/try", "/health", "/static/style.css", "/static/desk.js"]:
        assert private.get(url).status_code == 200, url
    assert private.get("/demo-api/v1/orders").status_code == 401  # its own bearer token check, not the login


def test_private_server_pages_open_after_login(private):
    login(private)
    for url in ["/deliveries", "/incidents", "/metrics", "/audit"]:
        assert private.get(url).status_code == 200, url


def test_read_only_demo_pages_stay_public(settings):
    settings.read_only, settings.public_reads = True, False
    demo = TestClient(create_app(settings))
    for url in ["/deliveries", "/incidents", "/metrics", "/audit", "/try"]:
        assert demo.get(url).status_code == 200, url


def test_compose_publishes_on_loopback_only():
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert '"127.0.0.1:8000:8000"' in text and '"8000:8000"' not in text
    # L-16: only the v1 settings are passed in, never the whole shared .env (which also holds the v2 keys)
    assert "env_file" not in text and "STRIPE_WEBHOOK_SECRET: ${STRIPE_WEBHOOK_SECRET:-}" in text
    assert not re.search(r"^\s+(JWT_SECRET|FERNET_KEY|DATABASE_URL):", text, flags=re.M)


# --- M-6: Host allowlist (DNS rebinding) ------------------------------------------------------------------
@pytest.mark.parametrize("header,name", [("localhost:8000", "localhost"), ("127.0.0.1", "127.0.0.1"),
                                         ("[::1]:8000", "[::1]"), ("[::1]", "[::1]"), ("Desk.Internal", "desk.internal")])
def test_host_name_parsing(header, name):
    assert host_name(header) == name


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000",
                                  "john-integration-incident-desk.hf.space", "p4-integration-desk-demo.fly.dev"])
def test_allowed_hosts(host):
    assert host_allowed(host, DEFAULT_ALLOWED_HOSTS)


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1.evil.example", "hf.space.evil.example", "hf.space",
                                  "", "::1", "localhost.evil.example:8000", "testserver", "desk.internal"])
def test_refused_hosts(host):
    assert not host_allowed(host, DEFAULT_ALLOWED_HOSTS)


def test_rebound_host_header_is_refused(client):
    assert client.get("/deliveries", headers={"Host": "attacker.example"}).status_code == 400
    r = client.post("/incidents", headers={"Host": "attacker.example"}, data={"engine": "claude"})
    assert r.status_code == 400
    assert client.get("/health", headers={"Host": "localhost:8000"}).status_code == 200


def _asgi_status(app, host: str, server) -> int:
    """Status of one GET /health sent straight to the ASGI app with the given Host header and scope["server"]."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": "/health", "raw_path": b"/health", "query_string": b"", "root_path": "",
             "headers": [(b"host", host.encode())], "server": server, "client": ("192.0.2.7", 50123)}
    run(app(scope, receive, send))
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


def test_test_names_are_refused_from_a_socket_but_work_in_process(clean_env, tmp_path):
    """L-5 (branch review): `testserver` and `desk.internal` are not in the production list. A request from a real
    socket (uvicorn puts the local IP address in scope["server"]) naming them gets 400. The in-process clients
    (TestClient, httpx.ASGITransport: the replay tool, fault injection, evals, the benchmark builder) put the URL's
    host in scope["server"], which no socket client can set, so they keep working, under any ALLOWED_HOSTS."""
    assert "testserver" not in DEFAULT_ALLOWED_HOSTS and "desk.internal" not in DEFAULT_ALLOWED_HOSTS
    app = create_app(env_settings(clean_env, tmp_path))
    for name in ("testserver", "desk.internal"):
        assert _asgi_status(app, name, ("127.0.0.1", 8000)) == 400
        assert _asgi_status(app, f"{name}:8000", ("127.0.0.1", 8000)) == 400
        assert _asgi_status(app, name, (name, None)) == 200
        assert _asgi_status(app, name, ("other.internal", None)) == 400  # the Host must name that in-process server
    assert _asgi_status(app, "localhost:8000", ("127.0.0.1", 8000)) == 200
    custom = create_app(env_settings(clean_env, tmp_path, ALLOWED_HOSTS="desk.example.com"))
    assert _asgi_status(custom, "desk.internal", ("desk.internal", None)) == 200
    assert _asgi_status(custom, "evil.example", ("evil.example", None)) == 400  # only the two in-process names


def test_a_refused_host_is_logged_once_so_a_proxy_name_can_be_found(clean_env, tmp_path, caplog):
    """Branch review L-4: a hosting proxy that sends an unexpected Host turns every page into a 400. The first refusal
    of each name is logged (a bounded number of names), so the operator can put it in ALLOWED_HOSTS (docs/DEPLOY.md)."""
    app = create_app(env_settings(clean_env, tmp_path))
    with caplog.at_level("WARNING", logger="desk.security"):
        for _ in range(3):
            assert _asgi_status(app, "proxy.internal.example:7860", ("10.0.0.5", 7860)) == 400
    lines = [r.getMessage() for r in caplog.records if r.name == "desk.security"]
    assert len(lines) == 1 and "proxy.internal.example" in lines[0] and "ALLOWED_HOSTS" in lines[0]


def test_replay_tool_works_on_a_server_with_its_own_allowed_hosts(clean_env, tmp_path):
    """desk/tools.py replays in process with Host desk.internal; a production server with ALLOWED_HOSTS set must
    still accept it."""
    from desk.tools import Toolbox
    s = env_settings(clean_env, tmp_path, ALLOWED_HOSTS="desk.example.com")
    s.stripe_secret, s.github_secret = STRIPE_SECRET, GITHUB_SECRET
    app = create_app(s)
    c = TestClient(app, base_url="http://desk.example.com")
    r = post_stripe(c, stripe_event())
    delivery_id = int(r.headers["X-Desk-Delivery-Id"])
    out = run(Toolbox(app, actor="mcp").run_tool("replay_delivery", {"delivery_id": delivery_id}))
    assert out.get("status_code") in (200, 202), out


def test_allowed_hosts_from_env(clean_env, tmp_path):
    s = env_settings(clean_env, tmp_path, ALLOWED_HOSTS="desk.example.com, localhost")
    assert s.allowed_hosts == ("desk.example.com", "localhost")
    c = TestClient(create_app(s), base_url="http://desk.example.com")
    assert c.get("/health").status_code == 200
    assert c.get("/health", headers={"Host": "testserver"}).status_code == 400


# --- L-8: security headers and a CSP with no inline script ------------------------------------------------
def test_security_headers_on_pages_json_and_static(client):
    for url in ["/deliveries", "/health", "/static/style.css", "/try"]:
        h = client.get(url).headers
        assert h["x-content-type-options"] == "nosniff" and h["referrer-policy"] == "same-origin", url
        assert h["content-security-policy"] == CSP and "camera=()" in h["permissions-policy"], url
        assert "strict-transport-security" not in h and "x-frame-options" not in h
    assert "'unsafe-inline'" not in CSP and "script-src 'self'" in CSP
    assert "frame-ancestors 'self' https://huggingface.co https://*.hf.space" in CSP


def test_hsts_only_on_https_hosts(settings):
    settings.session_https_only = True
    c = TestClient(create_app(settings))
    assert c.get("/health").headers["strict-transport-security"].startswith("max-age=")


def test_no_inline_script_style_or_handlers_in_any_page(client, app):
    run(inject(app, "wrong_secret"))
    client.post("/break-it/healthy", data={"csrf": csrf(client, "/break-it")})
    client.post("/incidents", data={"csrf": csrf(client, "/incidents"), "delivery_id": "1", "engine": "offline"})
    login(client)
    for url in ["/deliveries", "/deliveries/1", "/incidents", "/incidents/1", "/metrics", "/audit", "/break-it",
                "/login", "/try", "/try?sample=GitHub%20403"]:
        page = client.get(url).text
        assert not re.search(r"<script(?![^>]*\ssrc=)", page), url
        assert not re.search(r"\son[a-z]+\s*=", page), url
        assert " style=" not in page and "<style" not in page, url
    assert "w-100" in client.get("/metrics").text  # meter widths are classes now


# --- L-9: logout revokes the session ----------------------------------------------------------------------
def test_copied_cookie_stops_working_after_logout(settings):
    settings.open_actions = False
    a = TestClient(create_app(settings))
    login(a)
    stolen = TestClient(a.app)
    stolen.cookies.update(a.cookies)
    assert "Log out" in stolen.get("/incidents").text
    a.post("/logout", data={"csrf": csrf(a, "/incidents")})
    page = stolen.get("/incidents").text
    assert "Log out" not in page and "Reviewer login" in page
    r = stolen.post("/break-it/wrong_secret", data={"csrf": csrf(stolen, "/break-it")})
    assert "Log in as the reviewer" in r.text


# --- L-10: the login throttle survives a restart ----------------------------------------------------------
def test_login_throttle_is_kept_in_the_database(settings):
    first = TestClient(create_app(settings))
    for _ in range(5):
        login(first, "wrong")
    again = TestClient(create_app(settings))  # a restart: same database, new process state
    r = login(again)
    assert "Too many attempts" in r.text and "Log out" not in r.text


# --- L-10: the reviewer password may be configured as a scrypt hash ----------------------------------------
def test_reviewer_password_hash_logs_in_and_plaintext_is_not_needed(settings):
    from desk.passwords import hash_password
    settings.open_actions = False
    settings.reviewer_password = ""
    settings.reviewer_password_hash = hash_password("a long reviewer passphrase")
    c = TestClient(create_app(settings))
    assert "Log out" not in login(c, "pw-for-tests").text
    assert "Log out" in login(c, "a long reviewer passphrase").text


def test_hash_wins_over_plaintext_and_comparisons_are_constant_time_on_bytes():
    from desk.passwords import check_reviewer_password, hash_password, parse_hash, verify_plain
    h = hash_password("correct horse battery")
    assert ":" in h and "$" not in h  # survives Compose's $ interpolation
    assert parse_hash(h) is not None and parse_hash("scrypt:3:8:1:00:00") is None
    assert check_reviewer_password("correct horse battery", "something else", h)
    assert not check_reviewer_password("something else", "something else", h)  # the hash is the only check
    assert check_reviewer_password("plain-for-dev", "plain-for-dev", "")  # loopback/dev: plaintext still works
    assert not check_reviewer_password("", "", "")  # nothing configured: login off
    assert verify_plain("ü-ß", "ü-ß") and not verify_plain("abc", "abcd")


def test_malformed_reviewer_password_hash_is_refused_on_an_exposed_server(tmp_path):
    s = Settings(db_path=str(tmp_path / "d.db"), bind_host="0.0.0.0", stripe_secret="a" * 20, github_secret="b" * 20,
                 reviewer_password_hash="scrypt$16384$8$1$00$00")
    with pytest.raises(UnsafeConfig, match="REVIEWER_PASSWORD_HASH"):
        enforce_config(s)


def test_reviewer_password_hash_reaches_the_compose_container():
    assert "REVIEWER_PASSWORD_HASH: ${REVIEWER_PASSWORD_HASH:-}" in (ROOT / "compose.yaml").read_text(encoding="utf-8")


# --- M-5 / L-14: spend cap, per-run limit, concurrency, per-IP incident limit ------------------------------
def test_worst_case_call_bounds_input_bytes_and_max_tokens():
    req = {"system": "x" * 1000, "messages": [{"role": "user", "content": "é" * 500}], "max_tokens": 1000}
    worst = spend.worst_case_call_usd("claude-sonnet-5-5", req)
    tokens_in = 1000 + 1000 + len("role") + len("user") + len("content") + spend.MESSAGE_OVERHEAD_TOKENS
    assert worst == pytest.approx((tokens_in * 2.50 + 1000 * 10.00) / 1e6, rel=0.01)


def test_engine_stops_before_a_call_could_pass_its_run_limit(app):
    expensive = msg([tool_use("get_provider_error_doc", {"provider": "stripe", "code": "signature"}, 1)])
    expensive.usage.output_tokens = 30_000  # $0.30 on Sonnet
    client = FakeClient([TRIAGE, expensive, msg([submit()])])
    d = run(ClaudeEngine(app, client, spend_limit_usd=0.40).diagnose(Incident(id=7, pasted_text="400")))
    assert d.root_cause == "needs_human" and d.error.startswith("run_spend_limit")
    assert len(client.requests) == 2 and d.usage["cost_usd"] <= 0.40
    assert app.state.db.one("SELECT 1 AS x FROM audit WHERE result LIKE '%run_spend_limit%'")


def test_live_engine_runs_reserve_against_a_persisted_daily_cap(app, monkeypatch):
    import desk.diagnose.engines as engines
    monkeypatch.setattr(engines, "make_client", lambda s: FakeClient([TRIAGE, msg([submit(tool="pasted_text")])]))
    app.state.settings.claude_daily_cap_usd, app.state.settings.claude_run_max_usd = 3.0, 1.5
    app.state.claude_budget = spend.LiveBudget(app.state.db, 3.0, reserve_usd=1.5, table="engine_spend")
    d = run(live_run(app, Incident(id=1, pasted_text="400 sig"), True))
    assert d.root_cause == "signature_mismatch"
    spent = app.state.claude_budget.spent()
    assert 0 < spent < 0.01  # the reservation was swapped for the real cost
    assert app.state.claude_budget.reserve()  # someone else's run holds 1.5 of the 3.0
    d = run(live_run(app, Incident(id=2, pasted_text="400 sig"), True))
    assert d.error == "daily_cap_reached"
    again = Db(app.state.settings.db_path)  # kept in SQLite, so a restart does not reset it
    assert spend.LiveBudget(again, 3.0, reserve_usd=1.5, table="engine_spend").spent() == pytest.approx(spent + 1.5)


def test_web_incidents_never_record_live(app, monkeypatch, tmp_path):
    """Branch review L-2: DESK_CASSETTES=record is the evals CLI's recording path (its own --max-spend). A web
    incident in record mode is refused, never an uncapped live run; a run already recorded still replays."""
    import desk.diagnose.engines as engines
    from desk.web import diagnose_job
    made = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    monkeypatch.setattr(engines, "make_client", lambda s: made.append(1) or FakeClient([TRIAGE, msg([submit(tool="pasted_text")])]))
    app.state.settings.cassette_mode, app.state.settings.cassette_dir = "record", str(tmp_path / "cass")
    app.state.db.execute("INSERT INTO incidents (id, created_at, pasted_text, status) VALUES (7, 'now', '400 sig', "
                         "'diagnosing')")
    run(diagnose_job(app, "claude", Incident(id=7, pasted_text="400 sig")))
    saved = json.loads(app.state.db.one("SELECT diagnosis_json FROM incidents WHERE id=7")["diagnosis_json"])
    assert made == [] and saved["error"] == "recording_refused" and saved["root_cause"] == "needs_human"
    assert not list((tmp_path / "cass").rglob("*.json"))
    # the evals CLI's call (no web flag) still records, once, and the web path then replays that recording
    d = run(engines.run_engine("claude", Incident(id=8, pasted_text="400 sig"), app, case_text="case-8"))
    assert made == [1] and d.root_cause == "signature_mismatch" and len(list((tmp_path / "cass").rglob("*.json"))) == 1
    d = run(engines.run_engine("claude", Incident(id=8, pasted_text="400 sig"), app, case_text="case-8", web=True))
    assert made == [1] and d.root_cause == "signature_mismatch"


def test_failed_model_call_is_charged_its_worst_case(app):
    """Branch review L-3: a call that raised after the SDK's retries may still have been billed (a timeout after
    generation). It counts at its worst case, as v2 does, so the reservation is kept, not released."""
    import anthropic
    import httpx
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    engine = ClaudeEngine(app, FakeClient([TRIAGE, anthropic.APITimeoutError(request=request)]), spend_limit_usd=1.5)
    d = run(engine.diagnose(Incident(id=1, pasted_text="400 sig")))
    assert d.root_cause == "needs_human" and "APITimeoutError" in d.error
    triage_cost = 100 * 2.0e-6 + 20 * 10.0e-6  # wrong order of magnitude would still be far below the worst case
    assert engine.usage["cost_usd"] > 0.05 > triage_cost * 10
    assert d.usage["cost_usd"] == engine.usage["cost_usd"]


def test_a_missing_recording_is_not_charged(app, tmp_path):
    from desk.llm import CassetteMissing

    class Exhausted(FakeClient):
        async def create(self, **kwargs):
            raise CassetteMissing("cassette exhausted")
    engine = ClaudeEngine(app, Exhausted([]))
    with pytest.raises(CassetteMissing):  # run_engine turns it into needs_human
        run(engine.diagnose(Incident(id=1, pasted_text="400 sig")))
    assert engine.usage["cost_usd"] == 0


def test_live_runs_are_limited_globally(app):
    app.state.claude_slots = spend.Slots(1)
    assert app.state.claude_slots.take()
    d = run(live_run(app, Incident(id=1, pasted_text="x"), True))
    assert d.error == "busy" and app.state.claude_budget.spent() == 0


def test_try_live_shares_the_slots_and_enforces_its_reservation(settings, monkeypatch):
    from desk import tryit
    app = create_app(settings)
    slots = spend.Slots(1)
    slots.take()
    budget = tryit.LiveBudget(app.state.db, 1.0)
    d = run(tryit.diagnose_paste_live("401", settings, budget, lambda s: FakeClient([]), slots=slots))
    assert d.error == "busy" and budget.spent() == 0
    slots.give_back()
    big = msg([tool_use("get_provider_error_doc", {"provider": "stripe", "code": "401"}, 1)])
    big.usage.output_tokens = 25_000
    d = run(tryit.diagnose_paste_live("401", settings, budget, lambda s: FakeClient([TRIAGE, big, msg([submit()])]),
                                      slots=slots))
    assert d.error.startswith("run_spend_limit") and budget.spent() <= tryit.LIVE_RESERVE_USD


def test_claude_incidents_are_rate_limited_per_address(client, app, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    app.state.settings.incidents_per_ip_per_minute = 2
    client = TestClient(create_app(app.state.settings))
    texts = [client.post("/incidents", data={"csrf": csrf(client, "/incidents"), "pasted_text": "401",
                                             "engine": "claude"}).text for _ in range(3)]
    assert "Too many diagnoses" not in texts[1] and "Too many diagnoses" in texts[2]


# --- L-12: the model never gets replay_delivery -----------------------------------------------------------
def test_live_tool_list_has_no_write_tool():
    names = [t["name"] for t in LIVE_TOOLS]
    assert "replay_delivery" not in names and "submit_diagnosis" in names
    assert "replay_delivery" in [t["name"] for t in ALL_TOOLS]  # the recorded runs' list stays for the cassettes


def test_model_requested_replay_is_refused_and_audited(app):
    did = run(inject(app, "wrong_endpoint"))
    before = app.state.db.one("SELECT COUNT(*) n FROM deliveries")["n"]
    client = FakeClient([TRIAGE, msg([tool_use("replay_delivery", {"delivery_id": did}, 1)]),
                         msg([submit("wrong_endpoint", "get_delivery")])])
    run(ClaudeEngine(app, client, tools=ALL_TOOLS).diagnose(Incident(id=9, delivery_id=did)))
    assert app.state.db.one("SELECT COUNT(*) n FROM deliveries")["n"] == before  # nothing was re-sent
    refused = app.state.db.one("SELECT * FROM audit WHERE action='tool:replay_delivery' AND input_id='9'")
    assert refused and "human_only_tool" in refused["result"]
    assert "not available to the model" in json.dumps(client.requests[-1]["messages"], default=str)
    assert [t["name"] for t in ClaudeEngine(app, client).tools] == [t["name"] for t in LIVE_TOOLS]


def test_mcp_server_keeps_replay_for_people(app):
    from mcp import Client

    from desk.mcp_server import build_server

    async def names():
        async with Client(build_server(app)) as c:
            return [t.name for t in (await c.list_tools()).tools]
    assert "replay_delivery" in run(names())


# --- L-11: limits on unauthenticated input ----------------------------------------------------------------
def test_exposed_writable_server_rate_limits_every_visitor(settings):
    settings.bind_host, settings.rate_limit_per_minute = "0.0.0.0", 3
    settings.stripe_secret, settings.github_secret = "whsec_" + "x" * 20, "y" * 20
    c = TestClient(create_app(settings))
    codes = [c.post("/webhooks/github", content=b"{}").status_code for _ in range(4)]
    assert codes[:3] == [400, 400, 400] and codes[3] == 429


def test_unsigned_bodies_are_stored_cut_to_8_kb(client, app):
    big = json.dumps({"pad": "x" * 50_000}).encode()
    r = client.post("/webhooks/github", content=big, headers={"X-Hub-Signature-256": "sha256=00"})
    d = app.state.db.get_delivery(int(r.headers["X-Desk-Delivery-Id"]))
    assert len(bytes(d["body"])) == 8192 and "cut to 8 KB" in d["note"]
    r = client.post("/nowhere", content=big)
    assert len(bytes(app.state.db.get_delivery(int(r.headers["X-Desk-Delivery-Id"]))["body"])) == 8192
    small = client.post("/webhooks/github", content=b'{"a": 1}', headers={"X-Hub-Signature-256": "sha256=00"})
    assert bytes(app.state.db.get_delivery(int(small.headers["X-Desk-Delivery-Id"]))["body"]) == b'{"a": 1}'


def test_a_signed_body_posted_to_a_wrong_path_is_kept_whole(client, app):
    """The provider's own signed body at a wrong URL is evidence the diagnosis re-verifies: never cut."""
    from desk.signatures import sign_github
    big = json.dumps({"action": "opened", "pad": "x" * 50_000}).encode()
    sig = sign_github(big, app.state.settings.github_secret)
    r = client.post("/webhook/github", content=big, headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": sig})
    d = app.state.db.get_delivery(int(r.headers["X-Desk-Delivery-Id"]))
    assert r.status_code == 404 and bytes(d["body"]) == big and d["note"] is None
    forged = client.post("/webhook/github", content=big, headers={"X-GitHub-Event": "issues",
                                                                   "X-Hub-Signature-256": "sha256=00"})
    assert len(bytes(app.state.db.get_delivery(int(forged.headers["X-Desk-Delivery-Id"]))["body"])) == 8192


def test_a_late_but_genuine_stripe_body_is_kept_whole(client, app):
    event = stripe_event(description="y" * 20_000)
    r = post_stripe(client, event, ts=int(time.time()) - 3600)
    d = app.state.db.get_delivery(int(r.headers["X-Desk-Delivery-Id"]))
    assert d["sig_reason"] == "timestamp_too_old" and len(bytes(d["body"])) > 20_000


def test_retention_prunes_old_unreferenced_deliveries(tmp_path):
    db = Db(str(tmp_path / "r.db"))
    ids = [db.add_delivery(provider="unknown", kind="webhook", method="POST", path="/x", headers_json="{}", body=b"",
                           status_code=404, response_body="{}", latency_ms=1.0) for _ in range(30)]
    db.audit("system", "webhook_received", f"delivery:{ids[0]}")
    db.execute("INSERT INTO incidents (created_at, delivery_id, status) VALUES ('now', ?, 'open')", (ids[1],))
    assert db.prune_deliveries(keep=10) == 19  # 30 - 10 newest - 1 kept for its incident
    left = {r["id"] for r in db.all("SELECT id FROM deliveries")}
    assert ids[1] in left and ids[0] not in left and len(left) == 11
    # branch review L-6: the audit trail outlives the pruned delivery (forged-signature evidence is kept)
    assert db.one("SELECT COUNT(*) n FROM audit WHERE action='webhook_received'")["n"] == 1


def test_flooding_deliveries_does_not_erase_the_audit_of_a_forgery(tmp_path):
    """L-6: unsigned posts that push a forged delivery past DESK_MAX_DELIVERIES remove the delivery, not its
    audit row. The audit table has its own, much larger cap (DESK_MAX_AUDIT_ROWS, oldest rows first)."""
    db = Db(str(tmp_path / "r.db"), max_deliveries=100)
    forged = db.add_delivery(provider="stripe", kind="webhook", method="POST", path="/webhooks/stripe",
                             headers_json="{}", body=b"", status_code=400, response_body="{}", latency_ms=1.0)
    db.audit("system", "webhook_received", f"delivery:{forged}", {"provider": "stripe"}, {"status": 400})
    for _ in range(999):
        db.add_delivery(provider="unknown", kind="webhook", method="POST", path="/x", headers_json="{}", body=b"",
                        status_code=404, response_body="{}", latency_ms=1.0)
    assert db.get_delivery(forged) is None
    assert db.one("SELECT 1 AS x FROM audit WHERE input_id = ?", (f"delivery:{forged}",))


def test_audit_table_has_its_own_larger_cap(tmp_path):
    db = Db(str(tmp_path / "r.db"), max_deliveries=100, max_audit_rows=700)
    for i in range(1000):
        db.audit("system", "webhook_received", f"delivery:{i}")
        db.add_delivery(provider="unknown", kind="webhook", method="POST", path="/x", headers_json="{}", body=b"",
                        status_code=404, response_body="{}", latency_ms=1.0)
    assert db.one("SELECT COUNT(*) n FROM audit")["n"] <= 700 + Db.PRUNE_EVERY
    newest = db.one("SELECT input_id FROM audit ORDER BY id DESC LIMIT 1")["input_id"]
    assert newest == "delivery:999"
    assert Settings().max_audit_rows >= 50 * Settings().max_deliveries


def test_retention_runs_by_itself_every_500_deliveries(tmp_path):
    db = Db(str(tmp_path / "r.db"), max_deliveries=100)
    for _ in range(500):
        db.add_delivery(provider="unknown", kind="webhook", method="POST", path="/x", headers_json="{}", body=b"",
                        status_code=404, response_body="{}", latency_ms=1.0)
    assert db.one("SELECT COUNT(*) n FROM deliveries")["n"] == 100


# --- L-2: dedupe on the signed body, and no payload swap on a requeue -------------------------------------
def test_same_github_body_under_a_new_delivery_id_is_a_duplicate(client, app):
    assert post_github(client, GH_ISSUE, delivery="d-1").json()["status"] == "queued"
    r = post_github(client, GH_ISSUE, delivery="d-2")
    assert r.json()["status"] == "duplicate_ignored"
    assert app.state.db.one("SELECT COUNT(*) n FROM events WHERE provider='github'")["n"] == 1


def test_body_dedupe_can_be_switched_off_for_built_stores(tmp_path):
    """GITHUB_BODY_DEDUPE=0 (the semisynth benchmark builder): the same body under two ids gives two jobs."""
    db = Db(str(tmp_path / "b.db"), body_dedupe=False)
    assert db.enqueue("github", "d-1", "issues", '{"a": 1}') == "queued"
    assert db.enqueue("github", "d-2", "issues", '{"a": 1}') == "queued"
    on = Db(str(tmp_path / "c.db"))
    assert on.enqueue("github", "d-1", "issues", '{"a": 1}') == "queued"
    assert on.enqueue("github", "d-2", "issues", '{"a": 1}') == "duplicate"


def test_requeue_keeps_the_original_payload(app):
    db = app.state.db
    assert db.enqueue("github", "d-9", "issues", '{"a": 1}') == "queued"
    db.execute("UPDATE events SET state='failed' WHERE event_id='d-9'")
    assert db.enqueue("github", "d-9", "issues", '{"evil": 1}') == "duplicate"
    row = db.one("SELECT state, payload FROM events WHERE event_id='d-9'")
    assert row == {"state": "failed", "payload": '{"a": 1}'}
    assert db.enqueue("github", "d-9", "issues", '{"a": 1}') == "requeued"  # a genuine re-send still works
    # a Stripe body carries (and signs) its own id, so a re-send of a failed event may differ and is accepted
    assert db.enqueue("stripe", "evt_9", None, '{"id": "evt_9", "n": 1}') == "queued"
    db.execute("UPDATE events SET state='failed' WHERE event_id='evt_9'")
    assert db.enqueue("stripe", "evt_9", None, '{"id": "evt_9", "n": 2}') == "requeued"


def test_healthy_traffic_is_not_deduped(client, app):
    for _ in range(3):
        client.post("/break-it/healthy", data={"csrf": csrf(client, "/break-it")})
    assert app.state.db.one("SELECT COUNT(*) n FROM events WHERE provider='github'")["n"] == 3


def test_old_database_gets_the_new_column(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE events (provider TEXT NOT NULL, event_id TEXT NOT NULL, delivery_id INTEGER, "
                "event_type TEXT, payload TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
                "tries INTEGER NOT NULL DEFAULT 0, lease_until REAL, not_before REAL, last_error TEXT, "
                "updated_at TEXT NOT NULL, PRIMARY KEY (provider, event_id))")
    con.execute("INSERT INTO events (provider, event_id, payload, state, updated_at) VALUES ('stripe','e','{}',"
                "'done','now')")
    con.commit()
    con.close()
    db = Db(str(path))
    assert db.enqueue("stripe", "e2", None, '{"x": 1}') == "queued"
    assert db.one("SELECT body_sha256 FROM events WHERE event_id='e'")["body_sha256"] is None


# --- bandit B608: add_delivery only takes the table's own columns -----------------------------------------
def test_delivery_columns_match_the_table(app):
    table = {r["name"] for r in app.state.db.all("PRAGMA table_info(deliveries)")} - {"id"}
    assert table == DELIVERY_COLUMNS
    with pytest.raises(ValueError, match="unknown deliveries column"):
        app.state.db.add_delivery(provider="x", **{"note) VALUES (1); DROP TABLE audit; --": 1})


# --- the deploy configurations still work (HF Space, Fly, the Docker image) --------------------------------
def dockerfile_env(path: Path) -> dict:
    text = (ROOT / path).read_text(encoding="utf-8").replace("\\\n", " ")
    env = {}
    for line in text.splitlines():
        if line.startswith("ENV "):
            env.update(dict(part.split("=", 1) for part in shlex.split(line[4:])))
    return env


def deploy_client(monkeypatch, tmp_path, env: dict, host: str, secrets: bool = False) -> TestClient:
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    if secrets:
        monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_" + "r" * 24)
        monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "g" * 24)
    monkeypatch.setenv("DESK_DB", str(tmp_path / "deploy.db"))
    return TestClient(create_app(load_settings(env_file=None)), base_url=f"https://{host}")


def test_hugging_face_space_config_serves_public_pages(monkeypatch, tmp_path):
    env = dockerfile_env(Path("deploy/huggingface/Dockerfile"))
    assert env["DEMO_READ_ONLY"] == "1" and env["DESK_HOST"] == "0.0.0.0"
    c = deploy_client(monkeypatch, tmp_path, env, "someone-integration-incident-desk.hf.space")
    for url in ["/try", "/deliveries", "/incidents", "/metrics", "/audit", "/health"]:
        assert c.get(url).status_code == 200, url
    assert c.get("/health", headers={"Host": "evil.example"}).status_code == 400


def test_fly_config_serves_public_pages(monkeypatch, tmp_path):
    env = {k: str(v) for k, v in tomllib.loads((ROOT / "fly.toml").read_text(encoding="utf-8"))["env"].items()}
    env.update(dockerfile_env(Path("Dockerfile")) | env)  # fly builds the root Dockerfile; fly.toml [env] wins
    app_name = tomllib.loads((ROOT / "fly.toml").read_text(encoding="utf-8"))["app"]
    c = deploy_client(monkeypatch, tmp_path, env, f"{app_name}.fly.dev")
    for url in ["/try", "/deliveries", "/incidents", "/health"]:
        assert c.get(url).status_code == 200, url


def test_root_docker_image_is_private_and_needs_real_secrets(monkeypatch, tmp_path):
    env = dockerfile_env(Path("Dockerfile"))
    with pytest.raises(UnsafeConfig):
        deploy_client(monkeypatch, tmp_path, env, "localhost:8000")
    c = deploy_client(monkeypatch, tmp_path, env, "localhost:8000", secrets=True)
    assert c.get("/health").status_code == 200 and c.get("/try").status_code == 200
    r = c.get("/deliveries", follow_redirects=False, headers={"Accept": "text/html"})
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_hosted_start_command_seeds_then_serves(monkeypatch, tmp_path):
    """HF and Fly run `python -m desk.seed && python start.py` with DESK_HOST=0.0.0.0 and the default secrets:
    the seed step never listens, so it must not be refused as an exposed writable server."""
    from desk import seed
    env = dockerfile_env(Path("deploy/huggingface/Dockerfile"))
    c = deploy_client(monkeypatch, tmp_path, env, "someone-integration-incident-desk.hf.space")  # same DB file
    seeded = seed.main(load_settings(env_file=None))
    assert seeded.state.db.one("SELECT COUNT(*) n FROM incidents")["n"] == 10
    assert "wrong_secret" in c.get("/incidents").text or c.get("/incidents").status_code == 200
    assert c.get("/deliveries").text.count("<tr") > 20


# --- the spend cap fails closed on a model it cannot price -------------------------------------------------
def test_unpriced_model_is_refused_and_priced_at_the_dearest_row(app, monkeypatch):
    import desk.diagnose.engines as engines
    from desk import tryit
    monkeypatch.setattr(engines, "make_client", lambda s: pytest.fail("no client for an unpriced model"))
    app.state.settings.diagnose_model = "claude-unknown-9"
    d = run(live_run(app, Incident(id=1, pasted_text="x"), True))
    assert d.error == "unpriced_model" and app.state.claude_budget.spent() == 0
    budget = tryit.LiveBudget(app.state.db, 1.0)
    d = run(tryit.diagnose_paste_live("401", app.state.settings, budget, lambda s: pytest.fail("no client")))
    assert d.error == "unpriced_model"
    req = {"messages": [], "max_tokens": 1000}
    assert spend.worst_case_call_usd("claude-unknown-9", req) == spend.worst_case_call_usd("claude-sonnet-5-5", req)
