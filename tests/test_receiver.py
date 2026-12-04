"""Webhook receiver: store every delivery, verify signatures, process each event once (criteria A, C, D)."""
import json

import pytest

from tests.conftest import GH_ISSUE, post_github, post_stripe, stripe_event

pytestmark = pytest.mark.handwritten


def last_delivery(app):
    return app.state.db.one("SELECT * FROM deliveries ORDER BY id DESC LIMIT 1")


def test_valid_stripe_delivery_is_processed_and_stored(client, app):
    r = post_stripe(client, stripe_event("evt_ok1"))
    assert r.status_code == 200 and r.json() == {"status": "queued"}
    assert app.state.db.job("stripe", "evt_ok1")["state"] == "done"  # the worker ran right after the 200
    assert app.state.db.one("SELECT COUNT(*) n FROM orders WHERE event_id='evt_ok1'")["n"] == 1
    d = last_delivery(app)
    assert d["sig_ok"] == 1 and d["event_id"] == "evt_ok1" and d["status_code"] == 200
    assert d["latency_ms"] >= 0 and json.loads(d["headers_json"])["stripe-signature"].startswith("t=")


def test_valid_github_delivery_is_processed(client, app):
    assert post_github(client, GH_ISSUE).status_code == 200
    assert last_delivery(app)["event_type"] == "issues"


def test_wrong_secret_is_rejected_and_stored(client, app):
    r = post_stripe(client, stripe_event(), secret="whsec_somebody_else")
    assert r.status_code == 400 and r.json()["error"] == "signature_mismatch"
    d = last_delivery(app)
    assert d["sig_ok"] == 0 and d["sig_reason"] == "mismatch"
    assert post_github(client, GH_ISSUE, secret="nope").status_code == 400


def test_old_stripe_timestamp_is_rejected(client):
    r = post_stripe(client, stripe_event(), ts=1_600_000_000)
    assert r.json()["error"] == "signature_timestamp_too_old"


def test_duplicate_event_is_processed_once(client, app):
    assert post_stripe(client, stripe_event("evt_dup")).json()["status"] == "queued"
    r = post_stripe(client, stripe_event("evt_dup"))
    assert r.status_code == 200 and r.json()["status"] == "duplicate_ignored"
    assert app.state.db.one("SELECT attempts FROM events WHERE event_id='evt_dup'")["attempts"] == 1
    assert app.state.db.one("SELECT COUNT(*) AS n FROM orders WHERE event_id='evt_dup'")["n"] == 1


def test_demo_faults_slow_and_crash(client, app):
    db = app.state.db
    # The provider always gets a quick 200: the slow or crashing handler runs later, in the worker.
    assert post_stripe(client, stripe_event("evt_s"), headers={"X-Desk-Demo-Fault": "slow"}).status_code == 200
    assert db.job("stripe", "evt_s")["last_error"].startswith("TimeoutError")
    assert post_stripe(client, stripe_event("evt_c"), headers={"X-Desk-Demo-Fault": "crash"}).status_code == 200
    job = db.job("stripe", "evt_c")
    assert job["state"] == "failed" and job["last_error"] == "KeyError: 'shipping_address'"  # realistic, no label
    # The fault is remembered by event id, so the provider's retry hits the same bug (like a real one) ...
    assert post_stripe(client, stripe_event("evt_c")).json()["status"] == "queued"
    assert db.job("stripe", "evt_c")["state"] == "failed" and db.job("stripe", "evt_c")["attempts"] == 2
    # ... and a failed event can be re-sent, so a retry after the fix succeeds.
    db.execute("DELETE FROM injected_faults")
    post_stripe(client, stripe_event("evt_c"))
    assert db.job("stripe", "evt_c")["state"] == "done"


def test_fault_header_is_never_stored(client, app):
    post_stripe(client, stripe_event("evt_h"), headers={"X-Desk-Demo-Fault": "crash"})
    stored = app.state.db.one("SELECT headers_json FROM deliveries WHERE event_id='evt_h'")["headers_json"]
    assert "fault" not in stored.lower()


def test_demo_faults_ignored_when_disabled(client, app):
    app.state.settings.demo_faults = False
    post_stripe(client, stripe_event("evt_off"), headers={"X-Desk-Demo-Fault": "crash"})
    assert app.state.db.job("stripe", "evt_off")["state"] == "done"


def test_changed_payload_field_returns_422_with_missing_fields(client):
    event = stripe_event()
    event["data"]["object"]["amount_cents"] = event["data"]["object"].pop("amount")
    r = post_stripe(client, event)
    assert r.status_code == 422 and r.json()["missing"] == ["data.object.amount"]


def test_unknown_path_is_stored_as_404(client, app):
    r = post_stripe(client, stripe_event(), path="/webhook/stripe")
    assert r.status_code == 404
    d = last_delivery(app)
    assert d["provider"] == "stripe" and d["path"] == "/webhook/stripe"


@pytest.mark.parametrize("body", [b"", b"\xff\xfe not json", b"[1,2]"])
def test_bad_bodies_are_rejected_cleanly(client, body):
    from desk.signatures import sign_github
    r = client.post("/webhooks/github", content=body, headers={
        "X-Hub-Signature-256": sign_github(body, "unit-test-github-secret"), "X-GitHub-Event": "issues"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_json"


def test_huge_body_is_rejected_413(client, app):
    r = client.post("/webhooks/stripe", content=b"x" * 1_000_001)
    assert r.status_code == 413
    d = last_delivery(app)
    assert d["status_code"] == 413 and d["note"] == "rejected on Content-Length before reading"


def test_every_delivery_writes_an_audit_row(client, app):
    post_stripe(client, stripe_event())
    post_stripe(client, stripe_event(), secret="bad")
    rows = app.state.db.all("SELECT * FROM audit WHERE action='webhook_received'")
    assert len(rows) == 2


def test_missing_or_non_string_event_id_is_rejected(client, app):
    r = post_stripe(client, {"id": {"x": 1}, "type": "payment_intent.succeeded", "data": {"object": {}}})
    assert r.status_code == 400 and r.json()["error"] == "missing_event_id"
    from desk.signatures import sign_github
    body = b'{"action":"opened","issue":{"number":1,"title":"t"},"repository":{"full_name":"a/b"}}'
    r = client.post("/webhooks/github", content=body, headers={
        "X-Hub-Signature-256": sign_github(body, "unit-test-github-secret"), "X-GitHub-Event": "issues"})
    assert r.status_code == 400 and r.json()["error"] == "missing_event_id"


def test_content_length_over_limit_rejected_before_reading(client):
    r = client.post("/webhooks/stripe", content=b"{}", headers={"Content-Length": "5000000"})
    assert r.status_code == 413


def test_non_ascii_digit_timestamp_does_not_crash():
    from desk.signatures import verify_stripe
    assert verify_stripe(b"{}", "t=²,v1=x", "s", now=1).reason == "malformed_header"


@pytest.mark.parametrize("event_type", ["charge.succeeded", "customer.created"])
def test_unknown_stripe_event_type_falls_back_to_default_schema(client, app, event_type):
    """No stripe.<type>.json exists, so stripe.default.json (id, type, data.object) is the contract."""
    from desk.payload_schema import SCHEMA_DIR, required_fields
    assert not (SCHEMA_DIR / f"stripe.{event_type}.json").exists()
    assert required_fields("stripe", event_type) == json.loads(
        (SCHEMA_DIR / "stripe.default.json").read_text())["required"]
    event = {"id": "evt_live_1", "type": event_type, "data": {"object": {"id": "ch_1", "amount": 500}}}
    r = post_stripe(client, event)
    assert 200 <= r.status_code < 300 and r.json()["status"] == "queued"
    assert last_delivery(app)["event_type"] == event_type
    # the default schema is really enforced: drop data.object and it is a 422, not a 500
    bad = post_stripe(client, {"id": "evt_live_2", "type": event_type})
    assert bad.status_code == 422 and bad.json()["missing"] == ["data.object"]


def test_github_ping_is_acknowledged(client, app):
    before = app.state.db.one("SELECT COUNT(*) AS n FROM incidents")["n"]
    r = post_github(client, {"zen": "Keep it logically awesome.", "hook_id": 123,
                             "hook": {"type": "Repository"}, "repository": {"full_name": "acme/demo"}}, event="ping")
    assert 200 <= r.status_code < 300
    d = last_delivery(app)
    assert d["event_type"] == "ping" and d["sig_ok"] == 1
    job = app.state.db.job("github", d["event_id"])
    assert job["state"] == "done" and job["last_error"] is None  # acknowledged and handled as a no-op, not failed
    assert app.state.db.one("SELECT COUNT(*) AS n FROM incidents")["n"] == before


def test_incident_page_never_shows_signing_secret(client, app):
    """Secrets in stored headers, the body and raw incident text must not reach the HTML pages.
    Each secret sits next to a marker in a field that is rendered; the marker proves the field was shown."""
    import re
    whsec, sk = "whsec_test123abc", "sk_test_abc123"
    r = post_stripe(client, stripe_event(description=f"MARK_BODY key {sk} secret {whsec}"),
                    headers={"Authorization": f"Bearer {sk}", "X-Debug-Signing": f"MARK_HDR {whsec}",
                             "Cookie": f"s={whsec}"})
    delivery_id = int(r.headers["X-Desk-Delivery-Id"])
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/incidents").text).group(1)
    r = client.post("/incidents", data={"csrf": token, "delivery_id": str(delivery_id), "engine": "offline"})
    incident_id = int(r.url.path.rsplit("/", 1)[1])
    # raw secrets written straight into the incident row, bypassing input masking: the page must still hide them
    app.state.db.execute(
        "UPDATE incidents SET pasted_text=?, customer_message=?, reply_final=?, status='sent', approved_by='t', "
        "approved_at='now' WHERE id=?",
        (f"MARK_PASTE Authorization: Bearer {sk}\nwebhook secret {whsec}", f"MARK_MSG my key is {sk}",
         f"MARK_REPLY we saw {whsec}", incident_id))
    # the stored diagnosis (what an engine wrote) is rendered too: plant secrets in every free-text field
    import json
    row = app.state.db.one("SELECT diagnosis_json FROM incidents WHERE id=?", (incident_id,))
    dx = json.loads(row["diagnosis_json"])
    dx["evidence"] = [{"tool": "t", "fact": f"MARK_EVID header was {whsec}"}]
    dx["customer_reply"] = f"MARK_DXREPLY use {sk}"
    dx["escalation_note"] = f"MARK_NOTE secret {whsec}"
    dx["missing_info"] = [f"MARK_MISSING {sk}"]
    dx["tool_calls"] = [{"name": "get_delivery", "args": {"note": f"MARK_ARGS {whsec}"}}]
    dx["error"] = f"MARK_ERR {sk}"
    app.state.db.execute("UPDATE incidents SET diagnosis_json=?, engine=? WHERE id=?",
                         (json.dumps(dx), f"MARK_ENG {sk}", incident_id))
    app.state.db.execute("UPDATE deliveries SET event_type=? WHERE id=?", (f"MARK_TYPE {whsec}", delivery_id))
    dx_markers = ["MARK_EVID", "MARK_NOTE", "MARK_MISSING", "MARK_ARGS", "MARK_ERR"]
    expected = {f"/incidents/{incident_id}": ["MARK_PASTE", "MARK_MSG", "MARK_REPLY"] + dx_markers,
                f"/deliveries/{delivery_id}": ["MARK_BODY", "MARK_HDR"],
                "/incidents": ["MARK_ENG"], "/deliveries": ["MARK_TYPE"]}
    for url, markers in expected.items():
        text = client.get(url).text
        for m in markers:
            assert m in text, f"{m} not rendered on {url}: the check would be vacuous"
        assert "whsec_" not in text and "sk_test_" not in text, url
