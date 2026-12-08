"""The reviewer password check (security review L-10).

`REVIEWER_PASSWORD_HASH` holds a scrypt hash so the plaintext need not sit in `.env` or a container's environment:

    scrypt:<n>:<r>:<p>:<salt hex>:<hash hex>

Colons, not `$`, so Compose's `$` interpolation cannot mangle it. Make one with `python -m desk.passwords` (it
prompts and prints only the hash). When the hash is set it is the only thing checked; plain `REVIEWER_PASSWORD`
keeps working (meant for loopback and development runs). Every comparison is constant-time on bytes: the
plaintext path compares SHA-256 digests, so even the length is not leaked.
"""
from __future__ import annotations

import getpass
import hashlib
import hmac
import os
import sys

SCRYPT_N, SCRYPT_R, SCRYPT_P, DKLEN, SALT_BYTES = 2**15, 8, 1, 32, 16
MAX_N = 2**20  # refuse a hash that would make every login burn huge memory/CPU


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen,
                          maxmem=256 * 1024 * 1024)


def hash_password(password: str) -> str:
    salt = os.urandom(SALT_BYTES)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, DKLEN)
    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}:{salt.hex()}:{digest.hex()}"


def parse_hash(stored: str) -> tuple[int, int, int, bytes, bytes] | None:
    """(n, r, p, salt, digest), or None when the string is not a usable hash."""
    try:
        scheme, n, r, p, salt_hex, hash_hex = stored.strip().split(":")
        n_i, r_i, p_i = int(n), int(r), int(p)
        salt, digest = bytes.fromhex(salt_hex), bytes.fromhex(hash_hex)
    except ValueError:
        return None
    if scheme != "scrypt" or n_i < 2 or n_i & (n_i - 1) or n_i > MAX_N or not (0 < r_i <= 32 and 0 < p_i <= 16):
        return None
    if len(salt) < 8 or len(digest) < 16:
        return None
    return n_i, r_i, p_i, salt, digest


def verify_hash(password: str, stored: str) -> bool:
    parsed = parse_hash(stored)
    if parsed is None:
        return False
    n, r, p, salt, expected = parsed
    return hmac.compare_digest(_scrypt(password, salt, n, r, p, len(expected)), expected)


def verify_plain(password: str, configured: str) -> bool:
    """Constant-time on bytes of equal length (SHA-256 of both), so the configured length is not leaked."""
    return hmac.compare_digest(hashlib.sha256(configured.encode("utf-8")).digest(),
                               hashlib.sha256(password.encode("utf-8")).digest())


def check_reviewer_password(password: str, plain: str, hashed: str) -> bool:
    """The hash wins when it is set; an empty configuration never matches (login off)."""
    if hashed:
        return verify_hash(password, hashed)
    return bool(plain) and verify_plain(password, plain)


def main() -> int:
    first = getpass.getpass("reviewer password: ")
    if len(first) < 12:
        print("use at least 12 characters", file=sys.stderr)
        return 1
    if getpass.getpass("again: ") != first:
        print("the two entries differ", file=sys.stderr)
        return 1
    print(hash_password(first))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
