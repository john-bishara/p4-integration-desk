import inspect

from learning.ex02_on_conflict import insert_once


def test_insert_once_is_implemented() -> None:
    assert "NotImplementedError" not in inspect.getsource(insert_once)
