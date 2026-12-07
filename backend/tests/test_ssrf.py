import pytest

from p4desk.core.security import SSRFBlocked, is_blocked_ip, resolve_public

BLOCKED = ["10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.1.1", "127.0.0.1", "169.254.169.254", "::1",
           "fc00::1", "fd12::1", "fe80::1", "::ffff:127.0.0.1", "0.0.0.0", "100.64.0.1"]
ALLOWED = ["8.8.8.8", "172.32.0.1", "2606:4700::1111"]


@pytest.mark.parametrize("ip", BLOCKED)
def test_blocked(ip: str) -> None:
    assert is_blocked_ip(ip) is True


@pytest.mark.parametrize("ip", ALLOWED)
def test_allowed(ip: str) -> None:
    assert is_blocked_ip(ip) is False


def test_garbage_ip_is_blocked() -> None:
    assert is_blocked_ip("not-an-ip") is True


def test_mixed_resolution_blocked() -> None:
    with pytest.raises(SSRFBlocked):
        resolve_public("x.test", 443, resolver=lambda h, p: ["93.184.216.34", "127.0.0.1"])


def test_empty_resolution_blocked() -> None:
    with pytest.raises(SSRFBlocked):
        resolve_public("x.test", 443, resolver=lambda h, p: [])


def test_public_resolution_ok() -> None:
    assert resolve_public("x.test", 443, resolver=lambda h, p: ["93.184.216.34"]) == ["93.184.216.34"]
