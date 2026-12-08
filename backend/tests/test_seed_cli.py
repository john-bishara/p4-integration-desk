"""`python -m p4desk.cli seed`: demo workspace, three users, runbooks; secrets only in the git-ignored file."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk import cli
from p4desk.core.config import Settings
from p4desk.core.enums import Role
from p4desk.core.security import verify_password
from p4desk.db.models import Provider, RunbookChunk, User, Workspace
from p4desk.db.repositories import get_workspace_secret
from tests._api import KEY


def _settings(pg_url: str) -> Settings:
    return Settings(database_url=pg_url, fernet_key=KEY, embedder="fake")


async def _counts(s: AsyncSession) -> tuple[int, int, int]:
    s.expire_all()
    ws = (await s.execute(select(func.count()).select_from(Workspace).where(Workspace.name == "demo"))).scalar_one()
    users = (await s.execute(select(func.count()).select_from(User))).scalar_one()
    chunks = (await s.execute(select(func.count()).select_from(RunbookChunk))).scalar_one()
    return ws, users, chunks


async def test_seed_is_idempotent_and_never_prints_secrets(
    pg_url: str,
    db_session: AsyncSession,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("P4_SEED_PASSWORD", raising=False)
    creds = tmp_path / ".seed-credentials.local.json"
    await cli.seed(_settings(pg_url), credentials_path=creds)
    out = capsys.readouterr().out
    data = json.loads(creds.read_text(encoding="utf-8"))
    ws_count, user_count, chunks = await _counts(db_session)
    assert (ws_count, user_count) == (1, 3) and chunks > 0
    assert str(creds) in out
    for value in [*data["webhook_secrets"].values(), *(u["password"] for u in data["users"].values())]:
        assert value and value not in out

    ws = (await db_session.execute(select(Workspace).where(Workspace.name == "demo"))).scalar_one()
    assert data["workspace_id"] == str(ws.id)
    assert await get_workspace_secret(db_session, ws.id, Provider.stripe, KEY) == data["webhook_secrets"]["stripe"]
    users = {u.email: u for u in (await db_session.execute(select(User))).scalars()}
    for role, info in data["users"].items():
        u = users[info["email"]]
        assert u.role.value == role and u.workspace_id == ws.id and verify_password(info["password"], u.password_hash)

    await cli.seed(_settings(pg_url), credentials_path=creds)  # re-run keeps everything
    assert (await _counts(db_session))[:2] == (1, 3)
    assert json.loads(creds.read_text(encoding="utf-8")) == data

    await cli.seed(_settings(pg_url), credentials_path=creds, reset=True)  # --reset rotates
    assert (await _counts(db_session))[:2] == (1, 3)
    rotated = json.loads(creds.read_text(encoding="utf-8"))
    assert rotated["workspace_id"] != data["workspace_id"]
    assert rotated["webhook_secrets"]["stripe"] != data["webhook_secrets"]["stripe"]


async def test_seed_uses_p4_seed_password(
    pg_url: str, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("P4_SEED_PASSWORD", "from-the-env-123")
    creds = tmp_path / "c.json"
    assert await cli.run(["seed", "--credentials-file", str(creds)], settings=_settings(pg_url)) == 0
    users = list((await db_session.execute(select(User))).scalars())
    assert len(users) == 3 and all(verify_password("from-the-env-123", u.password_hash) for u in users)


async def test_seed_refuses_without_fernet_key(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        await cli.run(["seed", "--credentials-file", str(tmp_path / "c.json")], settings=Settings(fernet_key=None))
    assert not (tmp_path / "c.json").exists()


def test_seed_credentials_file_is_git_ignored() -> None:
    ignore = (Path(__file__).resolve().parents[2] / ".gitignore").read_text(encoding="utf-8")
    assert "backend/.seed-credentials.local.json" in ignore.splitlines()


async def test_credentials_survive_a_failed_ingest(
    pg_url: str, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("P4_SEED_PASSWORD", raising=False)
    creds = tmp_path / "c.json"
    with pytest.raises(ValueError):  # no runbooks found
        await cli.seed(_settings(pg_url), credentials_path=creds, runbooks_dir=tmp_path / "missing")
    data = json.loads(creds.read_text(encoding="utf-8"))
    users = {u.email: u for u in (await db_session.execute(select(User))).scalars()}
    assert len(users) == 3
    assert all(verify_password(i["password"], users[i["email"]].password_hash) for i in data["users"].values())


async def test_reset_deletes_demo_rows_in_fk_order(
    pg_url: str, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from p4desk.db.models import IncidentResolution, WebhookDelivery
    from p4desk.db.repositories import create_user, create_workspace, insert_delivery, upsert_resolution

    monkeypatch.delenv("P4_SEED_PASSWORD", raising=False)
    creds = tmp_path / "c.json"
    await cli.seed(_settings(pg_url), credentials_path=creds)
    demo = (await db_session.execute(select(Workspace).where(Workspace.name == "demo"))).scalar_one()
    admin = (await db_session.execute(select(User).where(User.email == "admin@demo.p4desk.test"))).scalar_one()
    other = await create_workspace(db_session, "other", {"stripe": "x"}, KEY)
    keeper = await create_user(db_session, other.id, "Keeper@Other.TEST", "h", Role.engineer)
    assert keeper.email == "keeper@other.test"  # e-mails are stored lower-cased
    ids = []
    for ws in (demo.id, other.id):
        d = await insert_delivery(
            db_session, workspace_id=ws, provider=Provider.stripe, external_delivery_id=uuid.uuid4().hex,
            signature_valid=True, signature_reason="ok", headers={}, payload={}, http_status=202,
        )  # fmt: skip
        assert d is not None
        ids.append(d.id)
        await upsert_resolution(
            db_session, d.id, root_cause_code="rate_limited", confidence=0.9, decision="approve",
            approved_by=admin.id, decided_by=admin.id,
        )  # fmt: skip
    await db_session.commit()

    await cli.seed(_settings(pg_url), credentials_path=creds, reset=True)
    db_session.expire_all()
    remaining = set((await db_session.execute(select(WebhookDelivery.id))).scalars())
    assert remaining == {ids[1]}  # only the demo workspace's delivery went
    res = (await db_session.execute(select(IncidentResolution))).scalars().all()
    assert [r.delivery_id for r in res] == [ids[1]]  # the other workspace's resolution survives...
    assert res[0].approved_by is None and res[0].decided_by is None  # ...with its demo-user references cleared
    assert (await db_session.execute(select(User.id).where(User.email == "keeper@other.test"))).first() is not None
    assert (await _counts(db_session))[:1] == (1,)
