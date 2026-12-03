"""Fill the database with demo traffic: healthy deliveries, one of each fault, and offline diagnoses.

Used for the hosted read-only demo and the demo video. Run: python -m desk.seed
"""
import asyncio
import json

from desk.app import create_app
from desk.config import load_settings
from desk.diagnose.engines import run_engine
from desk.diagnose.models import Incident
from desk.faults import FAULTS, inject, send_healthy


async def seed(app) -> list[int]:
    await send_healthy(app)
    db = app.state.db
    incident_ids = []
    for fault in FAULTS:
        delivery_id = await inject(app, fault)
        cur = db.execute("INSERT INTO incidents (created_at, delivery_id, engine) VALUES (datetime('now'), ?, ?)",
                         (delivery_id, "offline"))
        incident_id = int(cur.lastrowid)
        d = await run_engine("offline", Incident(incident_id, delivery_id), app)
        db.execute("UPDATE incidents SET status='diagnosed', diagnosis_json=? WHERE id=?",
                   (json.dumps(d.to_dict()), incident_id))
        incident_ids.append(incident_id)
    await send_healthy(app)
    return incident_ids


def main():
    """Seed with faults on and writes allowed, even when the server itself will run read-only."""
    settings = load_settings()
    settings.read_only, settings.demo_faults = False, True
    app = create_app(settings)
    ids = asyncio.run(seed(app))
    print(f"Seeded {len(ids)} incidents into {settings.db_path}")
    return app


if __name__ == "__main__":
    main()
