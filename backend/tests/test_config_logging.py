import json

from p4desk.core.config import Settings
from p4desk.core.logging import bind_correlation_id, configure_logging, get_logger


def test_settings_defaults(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("CONFIDENCE_THRESHOLD", raising=False)
    monkeypatch.delenv("HMAC_TOLERANCE_S", raising=False)
    s = Settings(_env_file=None)
    assert s.confidence_threshold == 0.80
    assert s.hmac_tolerance_s == 300


def test_log_line_is_json_with_correlation_id(capsys) -> None:  # type: ignore[no-untyped-def]
    configure_logging()
    cid = bind_correlation_id("abc123")
    assert cid == "abc123"
    get_logger("t").info("hello")
    line = capsys.readouterr().out.strip().splitlines()[-1]
    data = json.loads(line)
    assert data["event"] == "hello"
    assert data["correlation_id"] == "abc123"


OPS_VARS = ("HEALTHY_SHORT_CIRCUIT", "WEBHOOK_SECRET_CACHE_TTL_S", "MCP_CALL_DEADLINE_S")


def test_ops_settings_are_read_from_the_env_file_outside_compose(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A local `uv run arq` / `uvicorn` gets .env only through Settings; the ops knobs must honour it too."""
    from p4desk.core import ops_settings

    for var in OPS_VARS:
        monkeypatch.delenv(var, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HEALTHY_SHORT_CIRCUIT=0\nWEBHOOK_SECRET_CACHE_TTL_S=7\nMCP_CALL_DEADLINE_S=12.5\n", encoding="utf-8"
    )
    monkeypatch.setattr(ops_settings, "get_settings", lambda: Settings(_env_file=env_file))  # type: ignore[call-arg]
    assert ops_settings.healthy_short_circuit() is False
    assert ops_settings.webhook_secret_cache_ttl_s() == 7.0
    assert ops_settings.mcp_call_deadline_s() == 12.5
    # the process environment still wins, read live (a test or an operator can flip it without a restart)
    monkeypatch.setenv("HEALTHY_SHORT_CIRCUIT", "1")
    monkeypatch.setenv("MCP_CALL_DEADLINE_S", "3")
    assert ops_settings.healthy_short_circuit() is True
    assert ops_settings.mcp_call_deadline_s() == 3.0


def test_ops_settings_defaults(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from p4desk.core import ops_settings

    for var in OPS_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(ops_settings, "get_settings", lambda: Settings(_env_file=None))  # type: ignore[call-arg]
    assert ops_settings.healthy_short_circuit() is True
    assert ops_settings.webhook_secret_cache_ttl_s() == 30.0
    assert ops_settings.mcp_call_deadline_s() == 30.0


def test_env_example_lists_the_ops_settings() -> None:
    from p4desk.core.config import REPO_ROOT

    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for var in OPS_VARS:
        assert f"{var}=" in example, var
