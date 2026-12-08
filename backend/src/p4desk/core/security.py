"""Security primitives: webhook HMAC + replay window, JWT RBAC, SSRF guard. Pure: no DB, no network."""

from __future__ import annotations

import functools
import hashlib
import hmac
import ipaddress
import os
import socket
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import jwt

from p4desk.core.enums import Role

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
    seen_t = False
    sigs: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            return VerifyResult(False, "malformed_header")
        if key == "t":
            if seen_t:
                return VerifyResult(False, "malformed_header")
            seen_t = True
            t_raw = value
        elif key == "v1":
            sigs.append(value)
    if t_raw is None or not sigs:
        return VerifyResult(False, "malformed_header")
    if not (t_raw.isascii() and t_raw.isdigit()):
        return VerifyResult(False, "malformed_header")
    t = int(t_raw)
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


# ---- password hashing (scrypt) ----

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN, SALT_BYTES = 2**14, 8, 1, 32, 16


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=dklen, maxmem=64 * 1024 * 1024)


def hash_password(password: str) -> str:
    """`scrypt$n$r$p$salt_hex$hash_hex` with a fresh 16-byte salt."""
    salt = os.urandom(SALT_BYTES)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check; any malformed stored hash is simply False."""
    try:
        scheme, n, r, p, salt_hex, hash_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = bytes.fromhex(hash_hex)
        digest = _scrypt(password, bytes.fromhex(salt_hex), int(n), int(r), int(p), len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


@functools.cache
def dummy_password_hash() -> str:
    """A well-formed hash nobody's password matches: unknown e-mails cost the same scrypt work as known ones."""
    return hash_password(os.urandom(16).hex())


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
    version: int = 0  # the user's token_version when issued (L-5)


# Defaults of Settings.jwt_issuer / jwt_audience; every token carries and is checked for both (L-5).
DEFAULT_ISSUER = "p4desk"
DEFAULT_AUDIENCE = "p4desk-api"


def issue_token(
    user_id: uuid.UUID,
    role: Role,
    secret: str,
    ttl_s: int,
    now: int | None = None,
    *,
    version: int = 0,
    issuer: str = DEFAULT_ISSUER,
    audience: str = DEFAULT_AUDIENCE,
) -> str:
    if len(secret) < 32:
        raise ValueError("secret must be at least 32 characters")
    if ttl_s <= 0:
        raise ValueError("ttl_s must be positive")
    iat = int(time.time()) if now is None else now
    payload = {
        "sub": str(user_id),
        "role": role.value,
        "iat": iat,
        "exp": iat + ttl_s,
        "iss": issuer,
        "aud": audience,
        "ver": int(version),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def decode_token(
    token: str, secret: str, *, issuer: str = DEFAULT_ISSUER, audience: str = DEFAULT_AUDIENCE
) -> TokenClaims:
    """HS256 only; `sub`, `role`, `iat`, `exp`, `iss`, `aud` and `ver` required; issuer and audience must match."""
    try:
        data = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            issuer=issuer,
            audience=audience,
            options={"require": ["sub", "role", "iat", "exp", "iss", "aud", "ver"]},
        )
        ver = data["ver"]
        if isinstance(ver, bool) or not isinstance(ver, int):
            raise ValueError("ver must be an integer")
        return TokenClaims(
            user_id=uuid.UUID(data["sub"]),
            role=Role(data["role"]),
            iat=int(data["iat"]),
            exp=int(data["exp"]),
            version=ver,
        )
    except (jwt.InvalidTokenError, ValueError, TypeError) as exc:
        raise AuthError(str(exc)) from exc


def require_role(claims: TokenClaims, *allowed: Role) -> None:
    if claims.role not in allowed:
        raise PermissionDenied(f"role {claims.role.value} not in {[r.value for r in allowed]}")


# ---- SSRF guard ----


class SSRFBlocked(Exception):
    """Target resolves to an empty or non-public address set."""


_BLOCKED_V4 = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
        "192.168.0.0/16", "198.18.0.0/15", "255.255.255.255/32",
    )
]  # fmt: skip
# 2001:db8::/32 (documentation) and 2001:10::/28 (ORCHID) are non-routable; listed explicitly (security review I-2)
# because `is_private`/`is_reserved` coverage of them differs between Python versions.
_BLOCKED_V6 = [
    ipaddress.ip_network(n) for n in ("::1/128", "fc00::/7", "fe80::/10", "::/128", "2001:db8::/32", "2001:10::/28")
]
_NAT64 = [ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48")]
_V4_COMPAT = ipaddress.ip_network("::/96")


def _v4_blocked(addr: ipaddress.IPv4Address) -> bool:
    return (
        any(addr in net for net in _BLOCKED_V4)
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or addr.is_loopback
        or addr.is_private
        or addr.is_link_local
    )


def is_blocked_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return True  # unparseable: fail closed
    if isinstance(addr, ipaddress.IPv4Address):
        return _v4_blocked(addr)
    embedded: list[ipaddress.IPv4Address] = []
    if addr.ipv4_mapped is not None:
        embedded.append(addr.ipv4_mapped)
    if addr.sixtofour is not None:
        embedded.append(addr.sixtofour)
    if addr.teredo is not None:
        embedded.extend(addr.teredo)  # (server, client)
    low32 = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    if any(addr in net for net in _NAT64) or addr in _V4_COMPAT:
        embedded.append(low32)
    if any(_v4_blocked(v4) for v4 in embedded):
        return True
    return (
        any(addr in net for net in _BLOCKED_V6)
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_site_local
    )


def default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def resolve_public(host: str, port: int, resolver: Callable[[str, int], list[str]] = default_resolver) -> list[str]:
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
