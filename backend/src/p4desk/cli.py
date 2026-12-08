"""Operator CLI. `python -m p4desk.cli seed [--reset] [--credentials-file PATH] [--runbooks DIR]`

`seed` creates the demo workspace (random webhook secrets) with an admin, an engineer and a viewer, and ingests
the runbooks. Generated secrets and passwords go only to a git-ignored JSON file; the CLI prints its path, never
the values. Passwords come from `P4_SEED_PASSWORD` if set, otherwise they are generated. Re-running keeps the
existing workspace and users; `--reset` deletes the demo workspace (and its deliveries) and creates a new one.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.core.config import Settings, get_settings
from p4desk.core.enums import Role
from p4desk.core.security import hash_password
from p4desk.db.models import IncidentResolution, User, WebhookDelivery, Workspace
from p4desk.db.repositories import create_user, create_workspace
from p4desk.db.session import make_engine, make_sessionmaker
from p4desk.rag.doc_ingestor import ingest_dir
from p4desk.rag.embedder import make_embedder

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_CREDENTIALS = BACKEND_DIR / ".seed-credentials.local.json"
DEFAULT_RUNBOOKS = BACKEND_DIR / "runbooks"
DEMO_WORKSPACE = "demo"
DEMO_EMAIL = "{role}@demo.p4desk.test"  # .test is a reserved TLD: never a real mailbox


def _write_private(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


async def _demo_workspaces(s: AsyncSession) -> list[Workspace]:
    q = select(Workspace).where(Workspace.name == DEMO_WORKSPACE).order_by(Workspace.created_at)
    return list((await s.execute(q)).scalars().all())


async def _delete_demo(s: AsyncSession, ws_ids: list[uuid.UUID]) -> None:
    """FK order, demo workspace rows only."""
    deliveries = select(WebhookDelivery.id).where(WebhookDelivery.workspace_id.in_(ws_ids))
    users = select(User.id).where(User.workspace_id.in_(ws_ids))
    await s.execute(delete(IncidentResolution).where(IncidentResolution.delivery_id.in_(deliveries)))
    # rows outside the demo workspace are never deleted; a stray reference to a demo user is cleared instead
    for col in (IncidentResolution.approved_by, IncidentResolution.decided_by):
        await s.execute(update(IncidentResolution).where(col.in_(users)).values({col.key: None}))
    await s.execute(delete(WebhookDelivery).where(WebhookDelivery.workspace_id.in_(ws_ids)))
    await s.execute(delete(User).where(User.workspace_id.in_(ws_ids)))
    await s.execute(delete(Workspace).where(Workspace.id.in_(ws_ids)))


def _password() -> str:
    return os.environ.get("P4_SEED_PASSWORD") or secrets.token_urlsafe(18)


async def seed(
    settings: Settings,
    *,
    credentials_path: Path = DEFAULT_CREDENTIALS,
    runbooks_dir: Path = DEFAULT_RUNBOOKS,
    reset: bool = False,
) -> Path:
    if not settings.fernet_key:
        raise SystemExit("FERNET_KEY is not set: refusing to seed (webhook secrets are stored encrypted)")
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as s:
            existing = await _demo_workspaces(s)
            if reset and existing:
                await _delete_demo(s, [w.id for w in existing])
                await s.commit()
                existing = []
            creds = {} if reset else _read(credentials_path)
            changed = False
            if existing:
                ws = existing[0]
                print(f"demo workspace exists ({ws.id}); keeping it (use --reset to recreate)")
            else:
                hooks = {"stripe": f"whsec_{secrets.token_urlsafe(24)}", "github": secrets.token_urlsafe(24)}
                ws = await create_workspace(s, DEMO_WORKSPACE, hooks, settings.fernet_key)
                creds = {"workspace_id": str(ws.id), "webhook_secrets": hooks, "users": {}}
                changed = True
            creds.setdefault("users", {})
            for role in Role:
                email = DEMO_EMAIL.format(role=role.value).lower()  # login looks e-mails up lower-cased
                if (await s.execute(select(User.id).where(User.email == email))).first() is not None:
                    continue
                pw = _password()
                await create_user(s, ws.id, email, hash_password(pw), role)
                creds["users"][role.value] = {"email": email, "password": pw}
                changed = True
            await s.commit()
            # Written before the ingest: a failed ingest must never leave users whose passwords are lost.
            if changed:
                _write_private(credentials_path, creds)
            elif not credentials_path.exists():
                print("credentials were generated by an earlier seed elsewhere; use --reset to rotate them")
            chunks = await ingest_dir(s, make_embedder(settings), runbooks_dir)
        print(f"ingested {chunks} runbook chunks")
        print(f"credentials file: {credentials_path}")
        return credentials_path
    finally:
        await engine.dispose()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m p4desk.cli")
    sub = p.add_subparsers(dest="command", required=True)
    sp = sub.add_parser("seed", help="create the demo workspace, users and runbook index")
    sp.add_argument("--reset", action="store_true", help="delete and recreate the demo workspace")
    sp.add_argument("--credentials-file", type=Path, default=DEFAULT_CREDENTIALS)
    sp.add_argument("--runbooks", type=Path, default=DEFAULT_RUNBOOKS)
    return p


async def run(argv: Sequence[str] | None = None, settings: Settings | None = None) -> int:
    args = _parser().parse_args(argv)
    cfg = settings or get_settings()
    if args.command == "seed":
        await seed(cfg, credentials_path=args.credentials_file, runbooks_dir=args.runbooks, reset=args.reset)
    return 0


def main(argv: Sequence[str] | None = None, settings: Settings | None = None) -> int:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # psycopg/asyncpg on Windows
    return asyncio.run(run(argv, settings))


if __name__ == "__main__":
    raise SystemExit(main())
