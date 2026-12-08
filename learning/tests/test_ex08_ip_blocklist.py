from learning.ex08_ip_blocklist import any_blocked


def test_any_blocked() -> None:
    assert any_blocked(["93.184.216.34", "10.0.0.5"]) is True
    assert any_blocked(["::ffff:169.254.169.254"]) is True
    assert any_blocked(["93.184.216.34"]) is False
