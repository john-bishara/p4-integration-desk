from learning.ex03_constant_time_compare import safe_equal


def test_safe_equal() -> None:
    assert safe_equal("abc", "abc")
    assert not safe_equal("abc", "abd")
    assert not safe_equal("abc", "ab")
