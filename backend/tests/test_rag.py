import math
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.db.models import RunbookChunk
from p4desk.rag.doc_ingestor import chunk_markdown, ingest_dir, parse_runbook
from p4desk.rag.embedder import FakeEmbedder
from p4desk.rag.hybrid_rrf import build_tsquery, hybrid_search, rrf_fuse

RUNBOOKS = Path(__file__).resolve().parents[1] / "runbooks"


def test_rrf_fuse_order_and_score() -> None:
    fused = rrf_fuse([[1, 2, 3], [3, 1]])
    assert [i for i, _ in fused] == [1, 3, 2]
    assert fused[0][1] == pytest.approx(1 / 61 + 1 / 62)


def test_fake_embedder_dim_norm_deterministic() -> None:
    e = FakeEmbedder()
    v = e.embed(["a"])[0]
    assert e.dim == 384 and len(v) == 384
    assert math.sqrt(sum(x * x for x in v)) == pytest.approx(1.0)
    assert e.embed(["Hello World"]) == e.embed(["hello world"])


def test_chunker_respects_max_words() -> None:
    text = "# T\n\n" + "\n\n".join(" ".join(f"w{i}_{j}" for j in range(40)) for i in range(7))
    chunks = chunk_markdown(text, max_words=110)
    assert len(chunks) > 1
    assert all(len(c.split()) <= 110 for c in chunks)
    assert chunk_markdown(" ".join(["x"] * 300), max_words=110)  # oversize paragraph is split
    assert all(len(c.split()) <= 110 for c in chunk_markdown(" ".join(["x"] * 300), max_words=110))


def test_tsquery_sanitised() -> None:
    assert build_tsquery("invalid_grant | ' & ! :* (x)") == "invalid_grant | x"
    assert build_tsquery("!!! ???") is None


def test_every_runbook_has_front_matter() -> None:
    files = sorted(RUNBOOKS.glob("*.md"))
    assert len(files) >= 13
    docs = [parse_runbook(p) for p in files]
    assert all(d.provider and d.cause and d.title and d.body for d in docs)
    causes = {d.cause for d in docs}
    assert {
        "signature_mismatch",
        "timestamp_too_old",
        "auth_missing_or_expired",
        "insufficient_scope",
        "rate_limited",
        "handler_timeout",
        "payload_schema_changed",
        "wrong_endpoint",
        "duplicate_delivery",
        "handler_error",
        "tls_certificate",
    } <= causes
    synthetic = [d for d in docs if d.title.startswith("Synthetic post-mortem:")]
    assert len(synthetic) == 2
    assert all("fictional" in d.body.splitlines()[0] for d in synthetic)


async def _count(s: AsyncSession) -> int:
    return (await s.execute(select(func.count()).select_from(RunbookChunk))).scalar_one()


async def test_ingest_idempotent_and_search(db_session: AsyncSession) -> None:
    e = FakeEmbedder()
    n = await ingest_dir(db_session, e, RUNBOOKS)
    assert n > 0 and await _count(db_session) == n
    assert await ingest_dir(db_session, e, RUNBOOKS) == n
    assert await _count(db_session) == n

    hits = await hybrid_search(db_session, e, "invalid_grant when refreshing", top_k=3)
    assert hits[0].cause == "auth_missing_or_expired"
    hits = await hybrid_search(db_session, e, "Retry-After 429", top_k=3)
    assert "rate_limited" in [h.cause for h in hits]
    hits = await hybrid_search(db_session, e, "X-Accepted-OAuth-Scopes repo", top_k=3)
    assert "insufficient_scope" in [h.cause for h in hits]
    assert await hybrid_search(db_session, e, "!!! ???", top_k=3) is not None  # vector leg only, no crash


@pytest.mark.slow
def test_fastembedder_real_model() -> None:
    from p4desk.rag.embedder import FastEmbedder

    vecs = FastEmbedder().embed(["webhook signature mismatch", "Signatur ungültig"])
    assert len(vecs) == 2 and len(vecs[0]) == 384


def _write_runbook(root: Path, name: str, title: str, cause: str = "rate_limited") -> None:
    (root / name).write_text(
        f"---\ntitle: {title}\nprovider: github\ncause: {cause}\n---\nSome own-words runbook text about {cause}.\n",
        encoding="utf-8",
    )


async def test_ingest_removes_docs_no_longer_present(db_session: AsyncSession, tmp_path: Path) -> None:
    e = FakeEmbedder()
    _write_runbook(tmp_path, "a.md", "Doc A")
    _write_runbook(tmp_path, "b.md", "Doc B", "handler_error")
    await ingest_dir(db_session, e, tmp_path)
    (tmp_path / "b.md").unlink()
    await ingest_dir(db_session, e, tmp_path)
    titles = set((await db_session.execute(select(RunbookChunk.doc_title))).scalars())
    assert titles == {"Doc A"}


async def test_ingest_rejects_duplicate_titles_and_empty_dir(db_session: AsyncSession, tmp_path: Path) -> None:
    e = FakeEmbedder()
    _write_runbook(tmp_path, "a.md", "Doc A")
    await ingest_dir(db_session, e, tmp_path)
    _write_runbook(tmp_path, "b.md", "Doc A", "handler_error")
    with pytest.raises(ValueError, match="duplicate"):
        await ingest_dir(db_session, e, tmp_path)
    await db_session.rollback()
    assert await _count(db_session) == 1  # nothing was deleted or added
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError):
        await ingest_dir(db_session, e, empty)
