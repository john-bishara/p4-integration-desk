"""Runbook parsing, chunking and idempotent ingestion into runbook_chunks."""

import re
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.db.models import RunbookChunk
from p4desk.rag.embedder import Embedder


@dataclass(frozen=True)
class RunbookDoc:
    provider: str
    cause: str
    title: str
    body: str


def parse_runbook(path: Path) -> RunbookDoc:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    m = re.match(r"---\n(.*?)\n---\n(.*)\Z", text, re.DOTALL)
    if not m:
        raise ValueError(f"{path.name}: missing front-matter")
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip().strip('"')
    for required in ("provider", "cause", "title"):
        if not meta.get(required):
            raise ValueError(f"{path.name}: front-matter lacks '{required}'")
    return RunbookDoc(meta["provider"], meta["cause"], meta["title"], m.group(2).strip())


def chunk_markdown(text: str, max_words: int = 110) -> list[str]:
    """Split on blank lines and headings, merge paragraphs up to max_words, hard-split oversize ones."""
    blocks: list[list[str]] = []
    for para in re.split(r"\n\s*\n|\n(?=#)", text):
        words = para.split()
        for i in range(0, len(words), max_words):
            blocks.append(words[i : i + max_words])
    chunks: list[str] = []
    current: list[str] = []
    for words in blocks:
        if current and len(current) + len(words) > max_words:
            chunks.append(" ".join(current))
            current = []
        current.extend(words)
    if current:
        chunks.append(" ".join(current))
    return chunks


async def ingest_dir(session: AsyncSession, embedder: Embedder, root: Path) -> int:
    """Make runbook_chunks mirror the *.md files in `root` exactly (idempotent).

    Every file is parsed and validated before anything is deleted: duplicate titles or an empty directory
    raise ValueError and leave the table untouched. Chunks of titles no longer present are removed.
    """
    docs = [parse_runbook(path) for path in sorted(root.glob("*.md"))]
    if not docs:
        raise ValueError(f"no runbooks found in {root}")
    titles = [d.title for d in docs]
    dupes = sorted({t for t in titles if titles.count(t) > 1})
    if dupes:
        raise ValueError(f"duplicate runbook titles: {', '.join(dupes)}")
    await session.execute(delete(RunbookChunk).where(RunbookChunk.doc_title.notin_(titles)))
    total = 0
    for doc in docs:
        chunks = chunk_markdown(doc.body)
        vectors = embedder.embed(chunks)
        await session.execute(delete(RunbookChunk).where(RunbookChunk.doc_title == doc.title))
        for content, vec in zip(chunks, vectors, strict=True):
            session.add(
                RunbookChunk(
                    provider=doc.provider, doc_title=doc.title, cause=doc.cause, content=content, embedding=vec
                )
            )
        total += len(chunks)
    await session.commit()
    return total
