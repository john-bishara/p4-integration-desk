import uuid

from cryptography.fernet import Fernet
from sqlalchemy import text

from p4desk.db import repositories as repo
from p4desk.db.models import DeliveryStatus, Provider

FERNET = Fernet.generate_key().decode()


async def _delivery(s, ws, ext="d1"):  # type: ignore[no-untyped-def]
    return await repo.insert_delivery(
        s,
        workspace_id=ws.id,
        provider=Provider.stripe,
        external_delivery_id=ext,
        signature_valid=True,
        headers={},
        payload={"a": 1},
    )


async def test_migration_creates_tables_and_indexes(db_session) -> None:  # type: ignore[no-untyped-def]
    rows = (
        (await db_session.execute(text("SELECT indexdef FROM pg_indexes WHERE tablename='runbook_chunks'")))
        .scalars()
        .all()
    )
    defs = " ".join(rows).lower()
    assert "using hnsw" in defs and "vector_cosine_ops" in defs
    assert "using gin" in defs
    udt = (
        await db_session.execute(
            text(
                "SELECT udt_name FROM information_schema.columns "
                "WHERE table_name='runbook_chunks' AND column_name='embedding'"
            )
        )
    ).scalar_one()
    assert udt == "vector"
    cols = (
        (
            await db_session.execute(
                text("SELECT column_name FROM information_schema.columns WHERE table_name='webhook_deliveries'")
            )
        )
        .scalars()
        .all()
    )
    assert "signature_reason" in cols


async def test_duplicate_delivery_returns_none(db_session) -> None:  # type: ignore[no-untyped-def]
    ws = await repo.create_workspace(db_session, "w", {"stripe": "whsec_x"}, FERNET)
    first = await _delivery(db_session, ws)
    second = await _delivery(db_session, ws)
    assert first is not None and second is None
    count = (await db_session.execute(text("SELECT count(*) FROM webhook_deliveries"))).scalar_one()
    assert count == 1


async def test_workspace_secret_roundtrip_is_encrypted(db_session) -> None:  # type: ignore[no-untyped-def]
    ws = await repo.create_workspace(db_session, "w", {"stripe": "whsec_plain"}, FERNET)
    raw = (await db_session.execute(text("SELECT webhook_secrets_enc::text FROM workspaces"))).scalar_one()
    assert "whsec_plain" not in raw
    assert await repo.get_workspace_secret(db_session, ws.id, Provider.stripe, FERNET) == "whsec_plain"
    assert await repo.get_workspace_secret(db_session, ws.id, Provider.github, FERNET) is None
    assert await repo.get_workspace_secret(db_session, uuid.uuid4(), Provider.stripe, FERNET) is None


async def test_tsv_is_generated(db_session) -> None:  # type: ignore[no-untyped-def]
    await db_session.execute(
        text(
            "INSERT INTO runbook_chunks (provider, doc_title, content, embedding) "
            "VALUES ('stripe', 'OAuth', 'Error invalid_grant means the code expired', "
            "(SELECT array_fill(0.1::real, ARRAY[384])::vector))"
        )
    )
    hit = (
        await db_session.execute(
            text("SELECT count(*) FROM runbook_chunks WHERE tsv @@ to_tsquery('simple','invalid_grant')")
        )
    ).scalar_one()
    assert hit == 1


async def test_status_resolution_and_listing(db_session) -> None:  # type: ignore[no-untyped-def]
    ws = await repo.create_workspace(db_session, "w", {}, FERNET)
    d = await _delivery(db_session, ws)
    assert d is not None
    await repo.set_delivery_status(db_session, d.id, DeliveryStatus.triaging)
    got = await repo.get_delivery(db_session, d.id)
    assert got is not None and got.status == DeliveryStatus.triaging
    r1 = await repo.upsert_resolution(
        db_session, d.id, root_cause_code="x", confidence=0.5, evidence_citations=[], drafted_reply="a"
    )
    r2 = await repo.upsert_resolution(
        db_session, d.id, root_cause_code="y", confidence=0.9, evidence_citations=[], drafted_reply="b"
    )
    assert r1.id == r2.id and r2.root_cause_code == "y"
    assert [x.id for x in await repo.list_incidents(db_session, ws.id)] == [d.id]
    assert await repo.list_incidents(db_session, uuid.uuid4()) == []
    assert await repo.get_delivery(db_session, uuid.uuid4()) is None
