"""Web UI (criterion E), approvals (safety), audit page (D), read-only demo (G)."""
import re

import pytest
from fastapi.testclient import TestClient

from desk.app import create_app


def csrf(client, url="/incidents"):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(url).text).group(1)


def login(client, password="pw-for-tests"):
    return client.post("/login", data={"csrf": csrf(client, "/login"), "password": password})


def break_and_diagnose(client, fault="wrong_secret", engine="offline"):
    r = client.post(f"/break-it/{fault}", data={"csrf": csrf(client, "/break-it")})
    delivery_id = int(r.url.path.rsplit("/", 1)[1])
    r = client.post("/incidents", data={"csrf": csrf(client), "delivery_id": str(delivery_id), "engine": engine})
    return delivery_id, int(r.url.path.rsplit("/", 1)[1]), r


@pytest.mark.parametrize("url", ["/deliveries", "/incidents", "/break-it", "/metrics", "/audit", "/login",
                                 "/deliveries?failed=1&provider=stripe"])
def test_pages_render(client, url):
    r = client.get(url)
    assert r.status_code == 200 and "Integration desk" in r.text


def test_break_diagnose_and_view_incident(client):
    delivery_id, incident_id, r = break_and_diagnose(client)
    assert "Webhook signing secret mismatch" in r.text and "verify_signature" in r.text
    page = client.get(f"/deliveries/{delivery_id}").text
    assert "signature" in page and f"/incidents/{incident_id}" in page
    assert "whsec_" not in page  # secrets never shown


def test_pasted_error_incident(client):
    r = client.post("/incidents", data={"csrf": csrf(client), "pasted_text": 'HTTP 401 {"error":"token_expired"}',
                                        "engine": "offline"})
    assert "API token missing, invalid or expired" in r.text


def test_empty_incident_is_refused_with_a_message(client):
    r = client.post("/incidents", data={"csrf": csrf(client), "engine": "offline"})
    assert "Add a delivery id" in r.text


def test_post_without_csrf_is_refused(client):
    assert client.post("/break-it/wrong_secret").status_code == 403
    assert client.post("/incidents", data={"csrf": "forged", "pasted_text": "x"}).status_code == 403


def test_approve_requires_login(client, app):
    _, incident_id, _ = break_and_diagnose(client)
    r = client.post(f"/incidents/{incident_id}/approve", data={"csrf": csrf(client), "reply": "Hi"})
    assert "Log in as the reviewer" in r.text
    assert app.state.db.one("SELECT status FROM incidents WHERE id=?", (incident_id,))["status"] == "diagnosed"


def test_wrong_password_and_disabled_login(client, app):
    assert "Wrong password" in login(client, "nope").text
    app.state.settings.reviewer_password = ""
    assert "Login is off" in login(client, "").text


def test_approve_edit_is_audited_and_double_click_sends_once(client, app):
    _, incident_id, _ = break_and_diagnose(client)
    login(client)
    token = csrf(client, f"/incidents/{incident_id}")
    r = client.post(f"/incidents/{incident_id}/approve", data={"csrf": token, "reply": "Edited reply."})
    assert "Marked as sent" in r.text
    r2 = client.post(f"/incidents/{incident_id}/approve", data={"csrf": token, "reply": "Second click"})
    assert "Already approved" in r2.text
    row = app.state.db.one("SELECT * FROM incidents WHERE id=?", (incident_id,))
    assert row["status"] == "sent" and row["reply_final"] == "Edited reply."
    approvals = app.state.db.all("SELECT * FROM audit WHERE action='reply_approved'")
    assert len(approvals) == 1 and '"edited": true' in approvals[0]["detail"]
    assert "reply_approved" in client.get("/audit").text


def test_claude_engine_without_key_needs_human(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    _, _, r = break_and_diagnose(client, engine="claude")
    assert "Needs a human" in r.text and "no API key" in r.text


def test_read_only_demo_blocks_writes_and_rate_limits(settings):
    settings.read_only = True
    settings.rate_limit_per_minute = 5
    client = TestClient(create_app(settings))
    assert client.get("/deliveries").status_code == 200
    r = client.post("/webhooks/stripe", content=b"{}")
    assert r.status_code == 403 and r.json()["error"] == "read_only_demo"
    codes = [client.get("/metrics").status_code for _ in range(5)]
    assert codes[-1] == 429


def test_unknown_ids_are_404(client):
    assert client.get("/deliveries/99999").status_code == 404
    assert client.get("/incidents/99999").status_code == 404


def test_incident_audit_trail_only_shows_that_incident(client, app):
    for _ in range(3):
        client.post("/break-it/healthy", data={"csrf": csrf(client, "/break-it")})
    _, incident_id, r = break_and_diagnose(client)
    assert incident_id == 1 and "webhook_received" not in r.text.split("Audit for this incident")[1]


def test_engine_crash_becomes_needs_human_not_500(client, app, monkeypatch):
    import desk.web as web

    async def boom(*a, **k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(web, "run_engine", boom)
    _, incident_id, r = break_and_diagnose(client)
    assert r.status_code == 200 and "Needs a human" in r.text
    row = app.state.db.one("SELECT status FROM incidents WHERE id=?", (incident_id,))
    assert row["status"] == "diagnosed"
    assert app.state.db.one("SELECT * FROM audit WHERE action='diagnosis_failed'")


def test_actions_need_login_when_open_actions_is_off(client, app):
    app.state.settings.open_actions = False
    r = client.post("/break-it/wrong_secret", data={"csrf": csrf(client, "/break-it")})
    assert "Log in as the reviewer" in r.text
    login(client)
    assert client.post("/break-it/wrong_secret", data={"csrf": csrf(client, "/break-it")}).status_code == 200


def test_bad_delivery_id_in_form_is_ignored(client):
    r = client.post("/incidents", data={"csrf": csrf(client), "delivery_id": "²", "engine": "offline"})
    assert r.status_code == 200 and "Add a delivery id" in r.text


def test_read_only_blocks_demo_api(settings):
    settings.read_only = True
    app = create_app(settings)
    r = TestClient(app).get("/demo-api/v1/orders")
    assert r.status_code == 403
    assert app.state.db.one("SELECT COUNT(*) n FROM deliveries")["n"] == 0


def test_rate_limit_uses_configured_proxy_header(settings):
    settings.read_only, settings.rate_limit_per_minute, settings.client_ip_header = True, 2, "Fly-Client-IP"
    client = TestClient(create_app(settings))
    a = [client.get("/health", headers={"Fly-Client-IP": "1.1.1.1"}).status_code for _ in range(3)]
    b = client.get("/health", headers={"Fly-Client-IP": "2.2.2.2"}).status_code
    assert a == [200, 200, 429] and b == 200


# --- UI states and accessibility -----------------------------------------------------------------------
HTML = {"Accept": "text/html,application/xhtml+xml"}


def test_every_page_has_a_skip_link_and_marks_the_current_nav_item(client):
    for url, label in [("/deliveries", "Deliveries"), ("/incidents", "Incidents"), ("/break-it", "Break it"),
                       ("/metrics", "Metrics"), ("/audit", "Audit log"), ("/try", "Try it")]:
        page = client.get(url).text
        assert '<a class="skip" href="#main">Skip to content</a>' in page and '<main id="main"' in page
        assert re.search(rf'aria-current="page">{label}</a>', page), url


def test_empty_and_filtered_empty_states_offer_the_next_action(client):
    empty = client.get("/deliveries").text
    assert "No deliveries yet" in empty and 'href="/break-it">Send a test webhook</a>' in empty
    filtered = client.get("/deliveries?failed=1&provider=stripe").text
    assert "No deliveries match" in filtered and 'href="/deliveries">Clear filters</a>' in filtered
    assert "No deliveries yet" not in filtered
    assert "No incidents yet" in client.get("/incidents").text
    assert "Nothing logged yet" in client.get("/audit").text


def test_tables_carry_labels_for_the_stacked_mobile_layout(client):
    client.post("/break-it/healthy", data={"csrf": csrf(client, "/break-it")})
    page = client.get("/deliveries").text
    assert '<caption class="sr-only">' in page and 'class="s-ok"' in page
    for label in ("Status", "Delivery", "Received", "Provider", "Request", "Time"):
        assert f'data-label="{label}"' in page


def test_error_flash_is_an_alert_and_marks_the_fields(client):
    r = client.post("/incidents", data={"csrf": csrf(client), "engine": "offline"})
    assert re.search(r'<p class="flash error" id="flash" role="alert">Add a delivery id', r.text)
    assert r.text.count('aria-invalid="true" aria-describedby="flash"') == 3
    assert 'aria-invalid' not in client.get("/incidents").text  # shown once, then gone


def test_success_flash_is_a_status_message(client):
    r = client.post("/break-it/healthy", data={"csrf": csrf(client, "/break-it")})
    assert '<p class="flash ok" id="flash" role="status">Sent three healthy deliveries.</p>' in r.text


def test_wrong_password_marks_the_password_field(client):
    page = login(client, "nope").text
    assert 'role="alert"' in page and 'name="password"' in page and 'aria-invalid="true"' in page


def test_diagnosing_incident_shows_progress_and_keeps_polling(client, app):
    db = app.state.db
    cur = db.execute("INSERT INTO incidents (created_at, pasted_text, engine, status) "
                     "VALUES (datetime('now'), '401', 'offline', 'diagnosing')")
    incident_id = int(cur.lastrowid)
    db.audit("model", "tool:get_delivery", incident_id, {}, "ok")
    page = client.get(f"/incidents/{incident_id}").text
    assert '<meta http-equiv="refresh" content="2">' in page and 'aria-live="polite"' in page
    assert 'role="progressbar"' in page and 'aria-valuenow="1"' in page and "1 of at most 5 tool calls" in page


def test_diagnosed_incident_uses_a_test_card_not_a_meta_string(client):
    _, incident_id, r = break_and_diagnose(client)
    assert '<dl class="tc">' in r.text and "<dt>Confidence</dt>" in r.text and "<dt>Engine</dt>" in r.text
    assert 'data-pending="Approving..."' in r.text  # the pending state script is a static file (strict CSP)
    assert '<script src="/static/desk.js" defer></script>' in r.text
    assert 'aria-busy' in client.get("/static/desk.js").text


def test_browsers_get_html_error_pages_and_api_clients_keep_json(client, app, monkeypatch):
    page = client.get("/deliveries/99999", headers=HTML)
    assert page.status_code == 404 and "text/html" in page.headers["content-type"]
    assert "Not found" in page.text and "No delivery with that id." in page.text and "Integration desk" in page.text
    assert client.get("/deliveries/99999").json() == {"detail": "No delivery with that id."}
    unknown = client.get("/no-such-page", headers=HTML)  # 405: the catch-all webhook route takes POST only
    assert unknown.status_code == 405 and "No page here" in unknown.text

    def boom(*a, **k):
        raise RuntimeError("database gone")
    monkeypatch.setattr(app.state.db, "all", boom)
    quiet = TestClient(app, raise_server_exceptions=False)
    r = quiet.get("/deliveries", headers=HTML)
    assert r.status_code == 500 and "Something broke on our side" in r.text and "database gone" not in r.text
    plain = quiet.get("/deliveries")
    assert plain.status_code == 500 and plain.text == "Internal Server Error"  # unchanged for non-browsers
