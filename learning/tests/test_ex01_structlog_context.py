from learning.ex01_structlog_context import log_with_correlation


def test_correlation_id_in_record() -> None:
    rec = log_with_correlation("hi", "c1")
    assert rec["event"] == "hi" and rec["correlation_id"] == "c1"
