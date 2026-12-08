import pytest

from p4desk.core.security import SSRFBlocked, is_blocked_ip, resolve_public

BLOCKED = [
    "10.1.2.3",
    "172.16.0.1",
    "172.31.255.255",
    "192.168.1.1",
    "127.0.0.1",
    "169.254.169.254",
    "::1",
    "fc00::1",
    "fd12::1",
    "fe80::1",
    "::ffff:127.0.0.1",
    "0.0.0.0",
    "100.64.0.1",
    "2002:7f00:1::",
    "2002:a9fe:a9fe::",
    "64:ff9b::a9fe:a9fe",
    "64:ff9b::7f00:1",
    "::127.0.0.1",
    "::a00:1",
    "2001:0:4136:e378:8000:63bf:80ff:fffe",
    "224.0.0.1",
    "255.255.255.255",
    "ff02::1",
    "fe80::1%eth0",
    "198.18.0.1",
]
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


def test_resolver_oserror_blocked() -> None:
    def boom(h: str, p: int) -> list[str]:
        raise OSError("dns down")

    with pytest.raises(SSRFBlocked):
        resolve_public("x.test", 443, resolver=boom)
