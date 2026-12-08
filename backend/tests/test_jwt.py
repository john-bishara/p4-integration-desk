import time
import uuid

import jwt
import pytest

from p4desk.core.enums import Role
from p4desk.core.security import (
    DEFAULT_AUDIENCE,
    DEFAULT_ISSUER,
    AuthError,
    PermissionDenied,
    decode_token,
    issue_token,
    require_role,
)

SECRET = "s3cret-s3cret-s3cret-s3cret-0123"


def test_roundtrip() -> None:
    uid = uuid.uuid4()
    claims = decode_token(issue_token(uid, Role.engineer, SECRET, 60), SECRET)
    assert claims.user_id == uid
    assert claims.role == Role.engineer
    assert claims.exp - claims.iat == 60


def test_expired() -> None:
    tok = issue_token(uuid.uuid4(), Role.admin, SECRET, 60, now=int(time.time()) - 3600)
    with pytest.raises(AuthError):
        decode_token(tok, SECRET)


def test_wrong_secret_and_garbage() -> None:
    tok = issue_token(uuid.uuid4(), Role.admin, SECRET, 60)
    with pytest.raises(AuthError):
        decode_token(tok, "other-secret-other-secret-other-0")
    with pytest.raises(AuthError):
        decode_token("not.a.jwt", SECRET)


def test_require_role() -> None:
    viewer = decode_token(issue_token(uuid.uuid4(), Role.viewer, SECRET, 60), SECRET)
    with pytest.raises(PermissionDenied):
        require_role(viewer, Role.admin, Role.engineer)
    require_role(viewer, Role.viewer)


def _raw(payload: dict, alg: str = "HS256", key: str = SECRET) -> str:
    return jwt.encode(payload, key, algorithm=alg)


def _payload(**over: object) -> dict:
    now = int(time.time())
    base = {
        "sub": str(uuid.uuid4()),
        "role": "admin",
        "iat": now,
        "exp": now + 60,
        "iss": DEFAULT_ISSUER,
        "aud": DEFAULT_AUDIENCE,
        "ver": 0,
    }
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


@pytest.mark.filterwarnings("ignore:The HMAC key is:Warning")
def test_wrong_algorithms_rejected() -> None:
    with pytest.raises(AuthError):
        decode_token(_raw(_payload(), "HS512"), SECRET)
    none_tok = jwt.encode(_payload(), None, algorithm="none")
    with pytest.raises(AuthError):
        decode_token(none_tok, SECRET)


def test_missing_or_unknown_role() -> None:
    with pytest.raises(AuthError):
        decode_token(_raw(_payload(role=None)), SECRET)
    with pytest.raises(AuthError):
        decode_token(_raw(_payload(role="root")), SECRET)


def test_issue_token_guards() -> None:
    with pytest.raises(ValueError):
        issue_token(uuid.uuid4(), Role.admin, "short", 60)
    with pytest.raises(ValueError):
        issue_token(uuid.uuid4(), Role.admin, SECRET, 0)


def test_well_formed_payload_decodes() -> None:
    """The helper payload is valid, so the rejections above test only what they change."""
    claims = decode_token(_raw(_payload(ver=3)), SECRET)
    assert claims.role is Role.admin and claims.version == 3


def test_issuer_audience_and_version_are_required_and_checked() -> None:
    for missing in ("iss", "aud", "ver"):
        with pytest.raises(AuthError):
            decode_token(_raw(_payload(**{missing: None})), SECRET)
    with pytest.raises(AuthError):
        decode_token(_raw(_payload(iss="someone-else")), SECRET)
    with pytest.raises(AuthError):
        decode_token(_raw(_payload(aud="another-api")), SECRET)
    with pytest.raises(AuthError):
        decode_token(_raw(_payload(ver="1")), SECRET)
    tok = issue_token(uuid.uuid4(), Role.viewer, SECRET, 60, version=7, issuer="i", audience="a")
    assert decode_token(tok, SECRET, issuer="i", audience="a").version == 7
    with pytest.raises(AuthError):
        decode_token(tok, SECRET)  # default issuer/audience differ
