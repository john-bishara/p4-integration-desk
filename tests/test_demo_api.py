import pytest

from desk.demo_api import RateLimiter


def call(client, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.get("/demo-api/v1/orders", headers=headers)


@pytest.mark.parametrize("token,status,error", [
    (None, 401, "missing_token"), ("demo_tok_expired", 401, "token_expired"),
    ("bogus", 401, "invalid_token"), ("demo_tok_noscope", 403, "insufficient_scope"),
])
def test_auth_errors(client, token, status, error):
    r = call(client, token)
    assert r.status_code == status and r.json()["error"] == error


def test_valid_token_then_rate_limit(client, app):
    codes = [call(client, "demo_tok_valid").status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]
    last = app.state.db.one("SELECT * FROM deliveries ORDER BY id DESC LIMIT 1")
    assert last["kind"] == "api_call" and last["status_code"] == 429
    assert "demo_tok_valid" not in last["headers_json"]  # token not stored


def test_rate_limiter_window_frees_up():
    rl = RateLimiter(limit=2, window=10)
    assert rl.allow("k", 0)[0] and rl.allow("k", 1)[0]
    assert rl.allow("k", 2) == (False, 9)
    assert rl.allow("k", 10.5)[0]
