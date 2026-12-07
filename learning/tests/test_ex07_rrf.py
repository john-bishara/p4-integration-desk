import inspect

from learning.ex07_rrf import rrf_fuse


def test_rrf_fuse_is_implemented() -> None:
    assert "NotImplementedError" not in inspect.getsource(rrf_fuse)
