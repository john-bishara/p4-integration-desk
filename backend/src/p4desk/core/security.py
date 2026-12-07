"""Security primitives: webhook HMAC + replay window, JWT RBAC, SSRF guard. Pure: no DB, no network."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import socket
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import jwt

from p4desk.db.models import Role

Reason = Literal[
    "ok", "missing_header", "malformed_header", "timestamp_too_old", "timestamp_in_future", "signature_mismatch"
]


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    reason: Reason


def _hex_hmac(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def sign_stripe(body: bytes, secret: str, t: int) -> str:
    return f"t={t},v1={_hex_hmac(secret, f'{t}.'.encode() + body)}"


def sign_github(body: bytes, secret: str) -> str:
    return f"sha256={_hex_hmac(secret, body)}"


def verify_stripe(body: bytes, header: str | None, secret: str, now: int, tolerance_s: int = 300) -> VerifyResult:
    if not header:
        return VerifyResult(False, "missing_header")
    t_raw: str | None = None
    sigs: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            return VerifyResult(False, "malformed_header")
        if key == "t":
            t_raw = value
        elif key == "v1":
            sigs.append(value)
    if t_raw is None or not sigs:
        return VerifyResult(False, "malformed_header")
    try:
        t = int(t_raw)
    except ValueError:
        return VerifyResult(False, "malformed_header")
    if now - t > tolerance_s:
        return VerifyResult(False, "timestamp_too_old")
    if t - now > tolerance_s:
        return VerifyResult(False, "timestamp_in_future")
    expected = _hex_hmac(secret, f"{t}.".encode() + body)
    matched = False
    for sig in sigs:  # no early exit: compare all candidates
        matched |= hmac.compare_digest(expected.encode(), sig.encode())
    return VerifyResult(True, "ok") if matched else VerifyResult(False, "signature_mismatch")


def verify_github(body: bytes, header: str | None, secret: str) -> VerifyResult:
    if not header:
        return VerifyResult(False, "missing_header")
    if not header.startswith("sha256="):
        return VerifyResult(False, "malformed_header")
    expected = sign_github(body, secret)
    if hmac.compare_digest(expected.encode(), header.encode()):
        return VerifyResult(True, "ok")
    return VerifyResult(False, "signature_mismatch")


# ---- JWT RBAC ----


class AuthError(Exception):
    """Token missing, malformed, expired or badly signed."""


class PermissionDenied(Exception):
    """Authenticated but role not allowed."""


@dataclass(frozen=True)
class TokenClaims:
    user_id: uuid.UUID
    role: Role
    iat: int
    exp: int


def issue_token(user_id: uuid.UUID, role: Role, secret: str, ttl_s: int, now: int | None = None) -> str:
    iat = int(time.time()) if now is None else now
    payload = {"sub": str(user_id), "role": role.value, "iat": iat, "exp": iat + ttl_s}
    return jwt.encode(payload, secret, algorithm="HS256")


def decode_token(token: str, secret: str) -> TokenClaims:
    try:
        data = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["sub", "role", "iat", "exp"]})
        return TokenClaims(
            user_id=uuid.UUID(data["sub"]), role=Role(data["role"]), iat=int(data["iat"]), exp=int(data["exp"])
        )
    except (jwt.InvalidTokenError, ValueError, TypeError) as exc:
        raise AuthError(str(exc)) from exc


def require_role(claims: TokenClaims, *allowed: Role) -> None:
    if claims.role not in allowed:
        raise PermissionDenied(f"role {claims.role.value} not in {[r.value for r in allowed]}")


# ---- SSRF guard ----


class SSRFBlocked(Exception):
    """Target resolves to an empty or non-public address set."""


_BLOCKED_NETS = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
        "192.168.0.0/16", "::1/128", "fc00::/7", "fe80::/10", "::/128",
    )
]  # fmt: skip


def is_blocked_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return True  # unparseable: fail closed
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr.version == net.version and addr in net for net in _BLOCKED_NETS)


def default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def resolve_public(
    host: str, port: int, resolver: Callable[[str, int], list[str]] = default_resolver
) -> list[str]:
    try:
        ips = resolver(host, port)
    except OSError as exc:
        raise SSRFBlocked(f"cannot resolve {host}: {exc}") from exc
    if not ips:
        raise SSRFBlocked(f"{host} resolved to nothing")
    bad = [ip for ip in ips if is_blocked_ip(ip)]
    if bad:
        raise SSRFBlocked(f"{host} resolves to blocked address(es): {bad}")
    return ips
