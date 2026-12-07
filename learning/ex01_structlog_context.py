"""Exercise 1: implement a request-scoped logger context with structlog.contextvars.

Bind a correlation id, log a line, and make sure the id shows up in the JSON output.
"""


def log_with_correlation(event: str, correlation_id: str) -> dict[str, object]:
    """Return the parsed JSON log record emitted for `event` with `correlation_id` bound."""
    raise NotImplementedError
