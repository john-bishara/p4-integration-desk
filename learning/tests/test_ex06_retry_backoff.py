import inspect

from learning.ex06_retry_backoff import run_with_retry


def test_run_with_retry_is_implemented() -> None:
    assert "NotImplementedError" not in inspect.getsource(run_with_retry)
