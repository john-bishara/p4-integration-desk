from learning.ex10_sse_format import format_event, heartbeat


def test_single_event() -> None:
    assert format_event('{"node": "extract"}', event="node") == 'event: node\ndata: {"node": "extract"}\n\n'


def test_multiline_data_and_retry() -> None:
    assert format_event("a\nb", retry_ms=3000) == "data: a\ndata: b\nretry: 3000\n\n"


def test_heartbeat_is_a_comment() -> None:
    assert heartbeat() == ": heartbeat\n\n"
