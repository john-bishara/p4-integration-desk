import time
import uuid

import pytest

from p4desk.core.security import AuthError, PermissionDenied, decode_token, issue_token, require_role
from p4desk.db.models import Role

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
