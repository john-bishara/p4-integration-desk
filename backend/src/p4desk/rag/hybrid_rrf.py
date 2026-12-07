"""Hybrid retrieval: pgvector cosine + tsvector ts_rank, fused with Reciprocal Rank Fusion."""

import re
from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.db.models import RunbookChunk
from p4desk.rag.embedder import Embedder

_WORD = re.compile(r"\w+", re.UNICODE)
# Common function words add noise to an OR'd query because ts_rank has no IDF.
_STOP = frozenset(
    "a an the and or of to in on at for with when is are was were be it this that how why what i we my our "
    "der die das und oder ein eine einer ist sind wenn bei mit von zu im den dem nicht wir ich".split()
)


def rrf_fuse(rankings: list[list[int]], k: int = 60) -> list[tuple[int, float]]:
    """Fuse ranked id lists: score(id) = sum over lists of 1 / (k + rank), rank starting at 1."""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


def build_tsquery(query: str) -> str | None:
    """OR together sanitised word tokens; nothing but \\w characters survives, so no tsquery syntax injection."""
    seen: list[str] = []
    for tok in _WORD.findall(query.lower()):
        if tok not in _STOP and tok not in seen:
            seen.append(tok)
    return " | ".join(seen) if seen else None


@dataclass
class Hit:
    chunk_id: int
    doc_title: str
    cause: str | None
    provider: str
    content: str
    score: float


async def hybrid_search(
    session: AsyncSession, embedder: Embedder, query: str, top_k: int = 5, candidates: int = 20
) -> list[Hit]:
    qvec = embedder.embed([query])[0]
    vec_rows = await session.execute(
        select(RunbookChunk.id).order_by(RunbookChunk.embedding.cosine_distance(qvec)).limit(candidates)
    )
    rankings = [[r[0] for r in vec_rows]]

    tsq = build_tsquery(query)
    if tsq is not None:
        q = func.to_tsquery(text("'simple'"), tsq)
        kw_rows = await session.execute(
            select(RunbookChunk.id)
            .where(RunbookChunk.tsv.op("@@")(q))
            .order_by(func.ts_rank(RunbookChunk.tsv, q).desc(), RunbookChunk.id)
            .limit(candidates)
        )
        rankings.append([r[0] for r in kw_rows])

    fused = rrf_fuse(rankings)[:top_k]
    if not fused:
        return []
    rows = (await session.execute(select(RunbookChunk).where(RunbookChunk.id.in_([i for i, _ in fused])))).scalars()
    by_id = {c.id: c for c in rows}
    return [
        Hit(i, by_id[i].doc_title, by_id[i].cause, by_id[i].provider, by_id[i].content, score)
        for i, score in fused
    ]
