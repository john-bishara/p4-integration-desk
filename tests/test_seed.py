import asyncio

from desk import seed as seed_module
from desk.faults import FAULTS
from desk.seed import seed


def test_seed_creates_one_diagnosed_incident_per_fault(app):
    ids = asyncio.run(seed(app))
    assert len(ids) == len(FAULTS)
    rows = app.state.db.all("SELECT diagnosis_json FROM incidents")
    assert all('"root_cause": "needs_human"' not in r["diagnosis_json"] for r in rows)


def test_seed_works_under_hosted_demo_settings(tmp_path, monkeypatch):
    """fly.toml runs the seed with DEMO_READ_ONLY=1 and DEMO_FAULTS=0; it must still seed every fault."""
    monkeypatch.setenv("DEMO_READ_ONLY", "1")
    monkeypatch.setenv("DEMO_FAULTS", "0")
    monkeypatch.setenv("DESK_DB", str(tmp_path / "demo.db"))
    app = seed_module.main()
    rows = app.state.db.all("SELECT diagnosis_json FROM incidents")
    assert len(rows) == len(FAULTS)
    assert all('"root_cause": "needs_human"' not in r["diagnosis_json"] for r in rows)
