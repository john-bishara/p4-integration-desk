import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from desk.app import create_app
from desk.config import Settings
from desk.signatures import sign_github, sign_stripe

STRIPE_SECRET = "whsec_unit_test_secret"
GITHUB_SECRET = "unit-test-github-secret"


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=str(tmp_path / "desk.db"), stripe_secret=STRIPE_SECRET, github_secret=GITHUB_SECRET,
                    reviewer_password="pw-for-tests", session_secret="s" * 32, handler_timeout_s=0.2,
                    demo_faults=True)


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    return TestClient(app)


def stripe_event(event_id=None, **obj):
    data = {"id": "pi_1", "amount": 2000, "currency": "eur", "status": "succeeded", **obj}
    return {"id": event_id or f"evt_{uuid.uuid4().hex[:12]}", "type": "payment_intent.succeeded",
            "data": {"object": data}}


def post_stripe(client, event, secret=STRIPE_SECRET, ts=None, headers=None, path="/webhooks/stripe"):
    body = json.dumps(event).encode()
    sig = sign_stripe(body, secret, ts or int(time.time()))
    return client.post(path, content=body, headers={"Stripe-Signature": sig, "Content-Type": "application/json",
                                                     **(headers or {})})


def post_github(client, payload, event="issues", secret=GITHUB_SECRET, delivery=None, headers=None):
    body = json.dumps(payload).encode()
    return client.post("/webhooks/github", content=body, headers={
        "X-Hub-Signature-256": sign_github(body, secret), "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery or str(uuid.uuid4()), "Content-Type": "application/json", **(headers or {})})


GH_ISSUE = {"action": "opened", "issue": {"number": 7, "title": "Bug"}, "repository": {"full_name": "acme/demo"}}
