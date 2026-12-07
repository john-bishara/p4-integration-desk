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
