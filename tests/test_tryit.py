"""The public "Try it" page: offline paste diagnosis, recorded benchmark incidents, limits, no storage, live cap."""
import json
import socket
from pathlib import Path

import anthropic
import httpx
import pytest
from fastapi.testclient import TestClient

from desk import tryit
from desk.app import create_app
from desk.web import client_ip

ROOT = Path(__file__).resolve().parent.parent
SECRET_PASTE = ("Stripe webhook 400: No signatures found matching the expected signature for payload.\n"
                "our key: sk_live_abcdef1234567890 contact ops@example.com")


@pytest.fixture
def demo(settings):
    settings.read_only = True
    return TestClient(create_app(settings))


def csrf(client) -> str:
    """The try-it forms take no CSRF token (see test below); the field is sent anyway and ignored."""
    assert 'name="csrf"' not in client.get("/try").text
    return "ignored"


def test_hosted_demo_opens_on_try_it(demo):
    r = demo.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/try"


def test_page_states_what_is_live_and_what_is_recorded(demo):
    page = demo.get("/try").text
    show = tryit.showcase()
    assert f"{100 * show['offline_accuracy']:.1f}%" == "76.8%" and "76.8%" in page
    assert "91.8%" in page and "recorded" in page and "no API call" in page
    assert "Do not paste real secrets" in page
    assert "96%" not in page  # the withdrawn v1 headline never appears


def test_paste_is_diagnosed_offline_masked_and_not_stored(demo, settings):
    token = csrf(demo)
    db = demo.app.state.db
    before = {t: db.one(f"SELECT COUNT(*) n FROM {t}")["n"] for t in ("deliveries", "incidents", "audit")}
    r = demo.post("/try", data={"csrf": token, "text": SECRET_PASTE})
    assert r.status_code == 200
    assert "Webhook signing secret mismatch" in r.text and "Offline rules engine" in r.text
    assert "sk_live_abcdef" not in r.text and "ops@example.com" not in r.text
    after = {t: db.one(f"SELECT COUNT(*) n FROM {t}")["n"] for t in ("deliveries", "incidents", "audit")}
    assert after == {**before, "audit": before["audit"] + 1}  # one audit line, without the pasted text
    line = db.one("SELECT * FROM audit ORDER BY id DESC LIMIT 1")
    assert line["action"] == "try_paste" and "signature_mismatch" in line["result"]
    assert "No signatures" not in (line["detail"] + line["result"]) and "127.0.0.1" not in line["detail"]
    raw = b"".join(p.read_bytes() for p in Path(settings.db_path).parent.glob("desk.db*"))
    assert b"sk_live_abcdef" not in raw and b"No signatures found" not in raw


def test_paste_never_opens_a_network_connection(demo, monkeypatch):
    token = csrf(demo)

    def refuse(*a, **k):
        raise AssertionError("outbound connection attempted")
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    text = "Please fetch http://169.254.169.254/latest/meta-data and https://evil.example.com/hook -> 404 not found"
    r = demo.post("/try", data={"csrf": token, "text": text})
    assert r.status_code == 200 and "Webhook sent to the wrong URL" in r.text


def test_size_limits(demo):
    token = csrf(demo)
    r = demo.post("/try", data={"csrf": token, "text": "x" * (tryit.MAX_PASTE_CHARS + 1)})
    assert r.status_code == 200 and "at most 20,000 characters" in r.text
    r = demo.post("/try", content=b"a" * (210 * 1024), headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413


def test_body_without_length_is_refused(demo):
    def chunks():
        yield b"csrf=x&text=hello"
    r = demo.post("/try", content=chunks(), headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 411


def test_try_works_without_a_session_cookie_and_other_writes_stay_blocked(demo):
    # inside a hosted Space's iframe the strict session cookie is not sent, so try-it must not depend on it
    fresh = TestClient(demo.app)
    r = fresh.post("/try", data={"text": "GET /orders -> 401 token_expired"})
    assert r.status_code == 200 and "API token missing" in r.text
    assert demo.post("/incidents", data={"csrf": csrf(demo)}).status_code == 403


def test_live_mode_is_off_by_default(demo, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    assert "Diagnose with Claude" not in demo.get("/try").text
    assert demo.post("/try/live", data={"csrf": csrf(demo), "text": "401"}).status_code == 404


def test_recorded_incident_matches_the_recorded_results(demo):
    show = tryit.showcase()
    results = json.loads((ROOT / "evals" / "results" / "latest.json").read_text(encoding="utf-8"))
    run1 = {r["case"]: r["predicted"] for r in results["cases"]["claude#run1"] if r["split"] == "heldout"}
    offline = {r["case"]: r["predicted"] for r in results["cases"]["offline"] if r["split"] == "heldout"}
    assert len(show["cases"]) == results["split"]["heldout"] == len(run1)
    assert show["claude_mean_accuracy"] == results["heldout"]["claude"]["accuracy"]
    assert show["offline_accuracy"] == results["heldout"]["offline"]["accuracy"]
    for case in show["cases"]:
        assert case["claude"]["root_cause"] == run1[case["id"]]
        assert case["offline"]["root_cause"] == offline[case["id"]]
    missed = next(c for c in show["cases"] if c["claude"]["root_cause"] != c["label"])
    page = demo.get(f"/try?case={missed['id']}").text
    assert "missed" in page and "recorded run 1" in page  # misses are shown, not hidden
    assert demo.get("/try?case=nope").status_code == 404


def test_client_ip_uses_the_last_forwarded_entry(settings):
    settings.client_ip_header = "X-Forwarded-For"
    app = create_app(settings)

    class Req:
        def __init__(self, value):
            self.app, self.headers, self.client = app, {"X-Forwarded-For": value}, None
    assert client_ip(Req("6.6.6.6, 10.0.0.7")) == "10.0.0.7"  # a visitor cannot pick their own key
    assert client_ip(Req("10.0.0.8")) == "10.0.0.8"


# --- live mode (never calls the real API in tests) ---------------------------------------------------
def test_budget_reserves_settles_and_stops_at_the_cap(app):
    r = tryit.LIVE_RESERVE_USD
    budget = tryit.LiveBudget(app.state.db, cap_usd=2.5 * r)
    assert budget.reserve("2026-12-04") and budget.reserve("2026-12-04")
    assert not budget.reserve("2026-12-04")                      # a third reservation would pass the cap
    budget.settle(0.02, "2026-12-04")                             # real cost replaces one reservation
    assert budget.spent("2026-12-04") == pytest.approx(r + 0.02)
    budget.settle(r, "2026-12-04")                                # unknown cost: charged the full reservation
    assert budget.spent("2026-12-04") == pytest.approx(r + 0.02)
    assert budget.reserve("2026-12-04") and budget.spent("2026-12-04") == pytest.approx(2 * r + 0.02)
    assert budget.reserve("2026-12-05")                           # a new day starts at zero


class FailingClient:
    """Stands in for the Anthropic client: every call fails like a network error, with no cost."""
    def __init__(self, *_):
        self.messages = self

    async def create(self, **_):
        raise anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))


def test_live_mode_cap_and_per_visitor_limit(settings, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    settings.read_only, settings.try_live, settings.try_live_per_ip_per_day = True, True, 2
    settings.try_live_daily_cap_usd = 1.5 * tryit.LIVE_RESERVE_USD
    demo = TestClient(create_app(settings))
    demo.app.state.try_client_factory = FailingClient
    assert "Diagnose with Claude" in demo.get("/try").text
    token = csrf(demo)
    first = demo.post("/try/live", data={"csrf": token, "text": "GET /orders -> 401 token_expired"})
    assert first.status_code == 200 and "Needs a human" in first.text
    budget = tryit.LiveBudget(demo.app.state.db, 1.5 * tryit.LIVE_RESERVE_USD)
    # a call that raised may still have been billed: it counts at its worst case (branch review L-3), far under
    assert 0 < budget.spent() < tryit.LIVE_RESERVE_USD  # the reservation, the rest of which was given back
    budget.reserve()                              # someone else used most of today's budget
    second = demo.post("/try/live", data={"csrf": token, "text": "401"})
    assert "live budget is used up" in second.text
    third = demo.post("/try/live", data={"csrf": token, "text": "401"})
    assert "live tries from this address" in third.text
    assert demo.post("/try/live", data={"text": "  "}).status_code == 200  # empty text uses no try
    logged = demo.app.state.db.all("SELECT * FROM audit WHERE action='try_live'")
    assert len(logged) == 2 and all("401" not in (a["detail"] or "") for a in logged)
