"""Exercise 2: idempotent insert with PostgreSQL ON CONFLICT DO NOTHING.

Insert a row keyed by (workspace_id, external_id) and return it, or None when it already exists.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


async def insert_once(session: AsyncSession, workspace_id: UUID, external_id: str) -> bool:
    """Return True if a new row was inserted, False if the key already existed."""
    raise NotImplementedError
