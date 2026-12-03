"""Diagnosis runs as a background job (AC Q): the request answers at once; the job never leaves it stuck."""
import asyncio

from desk import web
from desk.diagnose.models import Incident
from tests.test_web import csrf


def test_post_incident_answers_with_a_redirect_and_the_job_saves_the_diagnosis(client, app):
    r = client.post("/incidents", data={"csrf": csrf(client), "pasted_text": "HTTP 429 Too Many Requests",
                                        "engine": "offline"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/incidents/")
    row = app.state.db.one("SELECT status, diagnosis_json FROM incidents ORDER BY id DESC LIMIT 1")
    assert row["status"] == "diagnosed" and '"rate_limited"' in row["diagnosis_json"]  # TestClient waits for it


def test_page_polls_while_diagnosing(client, app):
    app.state.db.execute("INSERT INTO incidents (created_at, pasted_text, engine, status) "
                         "VALUES (datetime('now'), 'x', 'offline', 'diagnosing')")
    page = client.get("/incidents/1").text
    assert 'http-equiv="refresh"' in page and "Diagnosing in the background" in page


def test_a_failing_or_too_slow_engine_ends_as_needs_human(app, monkeypatch):
    async def slow(*args, **kwargs):
        await asyncio.sleep(5)

    async def broken(*args, **kwargs):
        raise RuntimeError("engine exploded")

    for fake, budget in ((slow, 0.05), (broken, 5)):
        cur = app.state.db.execute("INSERT INTO incidents (created_at, pasted_text, engine, status) "
                                   "VALUES (datetime('now'), 'x', 'offline', 'diagnosing')")
        monkeypatch.setattr(web, "run_engine", fake)
        asyncio.run(web.diagnose_job(app, "offline", Incident(cur.lastrowid, None, "x", None), budget_s=budget))
        row = app.state.db.one("SELECT status, diagnosis_json FROM incidents WHERE id=?", (cur.lastrowid,))
        assert row["status"] == "diagnosed" and '"needs_human"' in row["diagnosis_json"]


def test_a_cancelled_diagnosis_is_saved_as_needs_human(app, monkeypatch):
    async def forever(*args, **kwargs):
        await asyncio.sleep(60)

    monkeypatch.setattr(web, "run_engine", forever)
    db = app.state.db
    db.execute("INSERT INTO incidents (created_at, pasted_text, engine, status) "
               "VALUES (datetime('now'), 'x', 'offline', 'diagnosing')")

    async def run_and_cancel():
        task = asyncio.create_task(web.diagnose_job(app, "offline", Incident(id=1, pasted_text="x")))
        await asyncio.sleep(0.05)
        task.cancel()  # the server is shutting down
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_and_cancel())
    row = db.one("SELECT status, diagnosis_json FROM incidents WHERE id=1")
    assert row["status"] == "diagnosed" and '"needs_human"' in row["diagnosis_json"]


def test_start_up_sweeps_incidents_left_diagnosing_by_a_dead_process(app):
    db = app.state.db
    db.execute("INSERT INTO incidents (created_at, pasted_text, engine, status) "
               "VALUES (datetime('now'), 'x', 'claude', 'diagnosing')")
    assert web.sweep_stale_diagnoses(app) == 1
    row = db.one("SELECT status, diagnosis_json FROM incidents WHERE id=1")
    assert row["status"] == "diagnosed" and '"interrupted"' in row["diagnosis_json"]
    assert web.sweep_stale_diagnoses(app) == 0
