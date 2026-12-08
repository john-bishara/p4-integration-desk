"""Web UI: delivery log, incidents with evidence, approve/edit, break-it panel, metrics, audit, one login.

Server-rendered HTML (Jinja2), no JavaScript build. Every POST from a page carries a CSRF token.
"""
import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time
from http import HTTPStatus
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from desk.config import exposed
from desk.demo_api import RateLimiter
from desk.diagnose.engines import ENGINES, run_engine
from desk.diagnose.models import ROOT_CAUSES, Diagnosis, Incident, needs_human
from desk.faults import FAULTS, inject, send_healthy
from desk.masking import mask, mask_cut
from desk.passwords import check_reviewer_password
from desk.redact import redact_body

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
EVAL_RESULTS = HERE.parent / "evals" / "results" / "latest.json"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MAX_SHOWN_CHARS = 50_000


TRY_POST_PATHS = {"/try", "/try/live"}   # the only POSTs a read-only demo accepts (desk/try_routes.py)
SESSION_MAX_AGE_S = 8 * 3600
LOGIN_LIMIT, LOGIN_WINDOW_S = 5, 300     # attempts per client address, kept in the database across restarts
# Paths anyone may GET when reads need the login (PUBLIC_READS=0): the login page itself, the health check,
# the static files, the public try page and the pretend customer API (it has its own bearer tokens).
OPEN_READ_PREFIXES = ("/static/", "/try/", "/demo-api/")
OPEN_READ_PATHS = {"/", "/login", "/health", "/try"}
MAX_TRY_BODY_BYTES = 200 * 1024  # 20,000 characters, URL-encoded (non-ASCII can take 9 bytes each)

def status_class(code: int) -> str:
    return "ok" if code < 300 else "warn" if code < 500 else "fault"


templates.env.globals.update(status_class=status_class, causes=ROOT_CAUSES)
templates.env.filters["mask"] = mask


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    session = request.session
    session.setdefault("csrf", secrets.token_urlsafe(24))
    ctx.update(reviewer="reviewer" if is_reviewer(request) else None, csrf=session["csrf"],
               settings=request.app.state.settings,
               flash=session.pop("flash", None), flash_error=session.pop("flash_error", False),
               flash_field=session.pop("flash_field", None))
    return templates.TemplateResponse(request, name, ctx)


ERROR_TITLES = {400: "That request did not make sense", 403: "Not allowed", 404: "Not found",
                405: "No page here", 500: "Something broke on our side"}
JSON_ONLY_PREFIXES = ("/webhooks", "/webhook", "/demo-api", "/health")


def wants_html(request: Request) -> bool:
    """A browser asking for a page gets an HTML error page; API clients and webhooks keep the JSON answer."""
    return ("text/html" in request.headers.get("accept", "")
            and not request.url.path.startswith(JSON_ONLY_PREFIXES))


def error_page(request: Request, status: int, detail: str | None = None) -> HTMLResponse:
    """Rendered without the session (a 500 can happen outside it), so the bar shows the logged-out view."""
    message = detail if detail and detail != HTTPStatus(status).phrase else {
        404: "There is nothing at this address. It may have been a delivery or incident id that does not exist.",
        405: "There is no page at this address (it only accepts webhook POSTs). Check the link.",
        500: "The desk hit an unexpected error. Nothing was sent anywhere. Reload the page, or check the server log.",
    }.get(status, "The desk could not handle this request.")
    title = ERROR_TITLES.get(status, HTTPStatus(status).phrase)
    ctx = {"status": status, "title": title, "message": message, "reviewer": None, "csrf": "", "flash": None,
           "flash_error": False, "flash_field": None, "settings": request.app.state.settings}
    return templates.TemplateResponse(request, "error.html", ctx, status_code=status)


def check_csrf(request: Request, token: str) -> None:
    expected = request.session.get("csrf", "")
    if not expected or not hmac.compare_digest(expected, token or ""):
        raise HTTPException(403, "Form expired. Reload the page and try again.")


def client_ip(request: Request) -> str:
    """The visitor's IP. Behind a host proxy, use the header that proxy sets (configured, never guessed)."""
    header = request.app.state.settings.client_ip_header
    if header and request.headers.get(header):
        # X-Forwarded-For is a list; only the last entry was written by the host's own proxy
        return request.headers[header].split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def is_reviewer(request: Request) -> bool:
    """Logged in as the reviewer: the signed cookie says so AND its nonce is still listed in the database.
    Logging out deletes the nonce, so a copy of the cookie stops working at once (L-9)."""
    nonce = request.session.get("reviewer_nonce")
    if not request.session.get("reviewer") or not isinstance(nonce, str):
        return False
    row = request.app.state.db.one("SELECT 1 AS ok FROM reviewer_sessions WHERE nonce=? AND expires_at > ?",
                                   (nonce, time.time()))
    return row is not None


def start_reviewer_session(request: Request) -> None:
    db = request.app.state.db
    now = time.time()
    db.execute("DELETE FROM reviewer_sessions WHERE expires_at <= ?", (now,))
    nonce = secrets.token_urlsafe(24)
    db.execute("INSERT INTO reviewer_sessions (nonce, expires_at) VALUES (?, ?)", (nonce, now + SESSION_MAX_AGE_S))
    request.session["reviewer"] = "reviewer"
    request.session["reviewer_nonce"] = nonce
    request.session["csrf"] = secrets.token_urlsafe(24)


def end_reviewer_session(request: Request) -> None:
    nonce = request.session.get("reviewer_nonce")
    if isinstance(nonce, str):
        request.app.state.db.execute("DELETE FROM reviewer_sessions WHERE nonce=?", (nonce,))
    request.session.clear()


def login_allowed(request: Request) -> bool:
    """At most LOGIN_LIMIT attempts per client address in LOGIN_WINDOW_S, counted in SQLite so a restart does
    not reset it (L-10). The address is stored as a hash."""
    db = request.app.state.db
    now = time.time()
    client = hashlib.sha256(client_ip(request).encode()).hexdigest()[:16]
    db.execute("DELETE FROM login_attempts WHERE ts < ?", (now - LOGIN_WINDOW_S,))
    if db.one("SELECT COUNT(*) AS n FROM login_attempts WHERE client=?", (client,))["n"] >= LOGIN_LIMIT:
        return False
    db.execute("INSERT INTO login_attempts (client, ts) VALUES (?, ?)", (client, now))
    return True


def open_read(path: str) -> bool:
    return path in OPEN_READ_PATHS or path.startswith(OPEN_READ_PREFIXES)


def may_act(request: Request) -> bool:
    """Break-it and diagnosing are open locally; on a shared server (OPEN_ACTIONS=0) they need the login."""
    return request.app.state.settings.open_actions or is_reviewer(request)


def go(url: str, flash: str | None = None, request: Request | None = None, error: bool = False,
       field: str | None = None) -> RedirectResponse:
    """Redirect with a one-time message. error=True shows it as an alert; field names the form field it is about."""
    if flash and request is not None:
        request.session["flash"] = flash
        if error:
            request.session["flash_error"] = True
        if field:
            request.session["flash_field"] = field
    return RedirectResponse(url, status_code=303)


async def diagnose_job(app: FastAPI, engine: str, incident: Incident, budget_s: float = 300.0) -> None:
    """Background job: run the engine with a wall-clock budget and save the result. Never leaves it stuck."""
    db = app.state.db
    diagnosis = None
    try:
        diagnosis = await asyncio.wait_for(run_engine(engine, incident, app, web=True), budget_s)
    except Exception as exc:  # includes the time budget: fall back to a human
        error = f"{type(exc).__name__}: {mask_cut(str(exc), 200)}"
        db.audit("system", "diagnosis_failed", incident.id, {"engine": engine}, error)
        diagnosis = needs_human(engine, ["a working diagnosis run (the engine failed; see the error)"], error=error)
    finally:  # also on cancellation (the server is stopping): never leave the incident 'diagnosing'
        if diagnosis is None:
            diagnosis = needs_human(engine, ["a new diagnosis run (the server stopped during this one)"],
                                    error="cancelled")
        db.execute("UPDATE incidents SET status='diagnosed', diagnosis_json=? WHERE id=?",
                   (json.dumps(diagnosis.to_dict()), incident.id))
        db.audit("system", "diagnosis_saved", incident.id, {"engine": engine},
                 {"root_cause": diagnosis.root_cause, "confidence": diagnosis.confidence, "error": diagnosis.error})


def sweep_stale_diagnoses(app: FastAPI) -> int:
    """At start-up: an incident still 'diagnosing' belongs to a process that died (power loss, kill -9)."""
    db = app.state.db
    stale = db.all("SELECT id, engine FROM incidents WHERE status='diagnosing'")
    for row in stale:
        d = needs_human(row["engine"] or "unknown", ["a new diagnosis run (the server stopped during this one)"],
                        error="interrupted")
        db.execute("UPDATE incidents SET status='diagnosed', diagnosis_json=? WHERE id=? AND status='diagnosing'",
                   (json.dumps(d.to_dict()), row["id"]))
        db.audit("system", "diagnosis_interrupted", row["id"], {}, "marked needs_human at start-up")
    return len(stale)


def install(app: FastAPI) -> None:
    settings = app.state.settings
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    visitor_limiter = RateLimiter(limit=settings.rate_limit_per_minute, window=60)
    incident_limiter = RateLimiter(limit=settings.incidents_per_ip_per_minute, window=60)
    exposed_server = exposed(settings)  # writable and not bound to loopback

    @app.middleware("http")
    async def read_only_and_rate_limit(request: Request, call_next):
        # per-visitor limit on the hosted demo and on any writable server others can reach (L-11)
        if settings.read_only or exposed_server:
            allowed, retry = visitor_limiter.allow(client_ip(request))
            if not allowed:
                return JSONResponse({"error": "rate_limited"}, status_code=429, headers={"Retry-After": str(retry)})
        if settings.read_only:
            try_post = request.method == "POST" and request.url.path in TRY_POST_PATHS
            if (request.method not in SAFE_METHODS and not try_post) or request.url.path.startswith("/demo-api/"):
                return JSONResponse({"error": "read_only_demo",
                                     "message": "This hosted demo is read-only. Run it locally to break things."},
                                    status_code=403)
        elif (not settings.public_reads and request.method in SAFE_METHODS and not open_read(request.url.path)
              and not is_reviewer(request)):  # a writable server's pages show its data: reviewer only (M-3)
            if wants_html(request) or request.method != "GET":
                return go("/login", "Log in as the reviewer to see this server's deliveries and incidents.",
                          request, error=True)
            return JSONResponse({"error": "login_required"}, status_code=401)
        if request.method == "POST" and request.url.path in TRY_POST_PATHS:
            length = request.headers.get("content-length", "")
            if not length.isdigit():
                return JSONResponse({"error": "length_required"}, status_code=411)
            if int(length) > MAX_TRY_BODY_BYTES:
                return JSONResponse({"error": "too_large", "message": "Paste at most 20,000 characters."},
                                    status_code=413)
        return await call_next(request)

    # Added after the middleware above, so it wraps it and request.session works everywhere.
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, same_site="strict",
                       https_only=settings.session_https_only, max_age=SESSION_MAX_AGE_S)

    @app.exception_handler(StarletteHTTPException)
    async def html_http_errors(request: Request, exc: StarletteHTTPException):
        if wants_html(request) and exc.status_code >= 400:
            return error_page(request, exc.status_code, exc.detail if isinstance(exc.detail, str) else None)
        return await http_exception_handler(request, exc)

    @app.exception_handler(500)
    async def html_server_error(request: Request, exc: Exception):
        if wants_html(request):
            return error_page(request, 500)
        return PlainTextResponse("Internal Server Error", status_code=500)  # what Starlette answered before

    db = app.state.db

    @app.get("/", include_in_schema=False)
    async def home():
        return RedirectResponse("/try" if settings.read_only else "/deliveries")

    # --- deliveries --------------------------------------------------------
    @app.get("/deliveries", response_class=HTMLResponse)
    async def deliveries(request: Request, provider: str = "", failed: str = ""):
        # the job state comes from the queue: a 200 whose handler later failed is still a problem
        sql = ("SELECT d.*, e.state AS job_state FROM deliveries d LEFT JOIN events e ON e.delivery_id = d.id "
               "WHERE 1=1")
        params: list = []
        if provider:
            sql += " AND d.provider = ?"
            params.append(provider)
        if failed:
            sql += " AND (d.status_code >= 400 OR d.note = 'duplicate' OR e.state IN ('failed', 'dead'))"
        rows = db.all(sql + " ORDER BY d.id DESC LIMIT 150", tuple(params))
        return render(request, "deliveries.html", rows=rows, provider=provider, failed=failed)

    @app.get("/deliveries/{delivery_id}", response_class=HTMLResponse)
    async def delivery(request: Request, delivery_id: int):
        d = db.get_delivery(delivery_id)
        if not d:
            raise HTTPException(404, "No delivery with that id.")
        # allowlist redaction (unknown fields hidden, the rest masked) before cutting: never a half secret
        body = redact_body(bytes(d["body"]).decode("utf-8", errors="replace"), indent=2)
        if len(body) > MAX_SHOWN_CHARS:  # keep rendering fast on huge bodies
            body = body[:MAX_SHOWN_CHARS] + "\n...[truncated for display]"
        incidents = db.all("SELECT id, status, diagnosis_json FROM incidents WHERE delivery_id=? ORDER BY id DESC",
                           (delivery_id,))
        return render(request, "delivery.html", d=d, headers=json.loads(d["headers_json"]), body=body,
                      incidents=incidents, engines=ENGINES, job=db.job(d["provider"], d["event_id"]))

    # --- incidents ---------------------------------------------------------
    @app.get("/incidents", response_class=HTMLResponse)
    async def incidents(request: Request):
        rows = db.all("SELECT * FROM incidents ORDER BY id DESC LIMIT 100")
        for r in rows:
            r["diagnosis"] = json.loads(r["diagnosis_json"]) if r["diagnosis_json"] else None
        return render(request, "incidents.html", rows=rows, engines=ENGINES)

    @app.post("/incidents")
    async def create_incident(request: Request, csrf: str = Form(""), delivery_id: str = Form(""),
                              pasted_text: str = Form(""), customer_message: str = Form(""),
                              engine: str = Form("offline")):
        check_csrf(request, csrf)
        if not may_act(request):
            return go("/login", "Log in as the reviewer to diagnose on this server.", request, error=True)
        if engine not in ENGINES:
            raise HTTPException(400, "Unknown engine.")
        # a live engine costs money and any reachable server can be flooded: limit per visitor address (M-5)
        if (engine == "claude" or exposed_server) and not incident_limiter.allow(client_ip(request))[0]:
            return go("/incidents", "Too many diagnoses from this address in a minute. Wait a moment, then try again.",
                      request, error=True, field="incident")
        did = int(delivery_id) if re.fullmatch(r"[0-9]{1,9}", delivery_id.strip()) else None
        pasted, message = mask_cut(pasted_text.strip(), 5000) or None, mask_cut(customer_message.strip(), 5000) or None
        if did is None and not pasted and not message:
            return go("/incidents", "Add a delivery id, a pasted error or the customer's message, then press Diagnose.",
                      request, error=True, field="incident")
        cur = db.execute("INSERT INTO incidents (created_at, delivery_id, pasted_text, customer_message, engine, status) "
                         "VALUES (datetime('now'), ?, ?, ?, ?, 'diagnosing')", (did, pasted, message, engine))
        incident_id = int(cur.lastrowid)
        db.audit("reviewer" if is_reviewer(request) else "visitor", "incident_created", incident_id,
                 {"delivery_id": did, "engine": engine})
        # Answer at once; the diagnosis runs after the response is sent and the page polls until it is saved.
        response = go(f"/incidents/{incident_id}")
        response.background = BackgroundTask(diagnose_job, app, engine, Incident(incident_id, did, pasted, message))
        return response

    @app.get("/incidents/{incident_id}", response_class=HTMLResponse)
    async def incident(request: Request, incident_id: int):
        row = db.one("SELECT * FROM incidents WHERE id=?", (incident_id,))
        if not row:
            raise HTTPException(404, "No incident with that id.")
        diagnosis = Diagnosis.from_dict(json.loads(row["diagnosis_json"])) if row["diagnosis_json"] else None
        trail = db.all("SELECT * FROM audit WHERE input_id=? ORDER BY id", (str(incident_id),))
        tools_used = min(5, sum(1 for a in trail if str(a["action"]).startswith("tool:")))
        return render(request, "incident.html", inc=row, dx=diagnosis, trail=trail, tools_used=tools_used)

    @app.post("/incidents/{incident_id}/approve")
    async def approve(request: Request, incident_id: int, csrf: str = Form(""), reply: str = Form("")):
        check_csrf(request, csrf)
        reviewer = "reviewer" if is_reviewer(request) else None
        if not reviewer:
            return go("/login", "Log in as the reviewer to approve replies.", request, error=True)
        row = db.one("SELECT * FROM incidents WHERE id=?", (incident_id,))
        if not row or not row["diagnosis_json"]:
            raise HTTPException(404, "No diagnosed incident with that id.")
        reply = reply.strip()[:5000]
        if not reply:
            return go(f"/incidents/{incident_id}",
                      "The reply is empty. Write the message the customer should get, then approve.",
                      request, error=True, field="reply")
        draft = json.loads(row["diagnosis_json"])["customer_reply"]
        cur = db.execute("UPDATE incidents SET status='sent', reply_final=?, approved_by=?, approved_at=datetime('now') "
                         "WHERE id=? AND status != 'sent'", (reply, reviewer, incident_id))
        if cur.rowcount == 0:
            return go(f"/incidents/{incident_id}", "Already approved and marked sent. Nothing changed.", request,
                      error=True)
        db.audit("reviewer", "reply_approved", incident_id, {"edited": reply != draft},
                 "marked sent (nothing is actually sent)")
        return go(f"/incidents/{incident_id}", "Approved. Marked as sent; no message left this app.", request)

    # --- break it ----------------------------------------------------------
    @app.get("/break-it", response_class=HTMLResponse)
    async def break_it(request: Request):
        return render(request, "break_it.html", faults=FAULTS)

    @app.post("/break-it/{fault}")
    async def break_it_post(request: Request, fault: str, csrf: str = Form("")):
        check_csrf(request, csrf)
        if not may_act(request):
            return go("/login", "Log in as the reviewer to break things on this server.", request, error=True)
        if fault == "healthy":
            await send_healthy(app)
            return go("/deliveries", "Sent three healthy deliveries.", request)
        if fault not in FAULTS:
            raise HTTPException(404, "Unknown fault.")
        if fault in {"slow_handler", "handler_crash"} and not settings.demo_faults:
            return go("/break-it", "Handler faults are off on this server (DEMO_FAULTS=0). Set DEMO_FAULTS=1 in .env "
                      "and restart to use them.", request, error=True)
        delivery_id = await inject(app, fault)
        return go(f"/deliveries/{delivery_id}", f"Injected: {FAULTS[fault]}.", request)

    # --- metrics & audit ---------------------------------------------------
    @app.get("/metrics", response_class=HTMLResponse)
    async def metrics(request: Request):
        by_status = db.all("SELECT status_code, COUNT(*) n FROM deliveries GROUP BY status_code ORDER BY status_code")
        incidents_rows = db.all("SELECT status, diagnosis_json FROM incidents")
        causes: dict[str, int] = {}
        for r in incidents_rows:
            if r["diagnosis_json"]:
                c = json.loads(r["diagnosis_json"])["root_cause"]
                causes[c] = causes.get(c, 0) + 1
        evals = json.loads(EVAL_RESULTS.read_text(encoding="utf-8")) if EVAL_RESULTS.exists() else None
        totals = db.one("SELECT COUNT(*) n, AVG(latency_ms) avg_ms FROM deliveries")
        jobs = db.all("SELECT state, COUNT(*) n FROM events GROUP BY state ORDER BY state")
        return render(request, "metrics.html", by_status=by_status, cause_counts=sorted(causes.items(), key=lambda x: -x[1]),
                      totals=totals, sent=sum(1 for r in incidents_rows if r["status"] == "sent"),
                      n_incidents=len(incidents_rows), evals=evals, jobs=jobs)

    @app.get("/audit", response_class=HTMLResponse)
    async def audit(request: Request):
        rows = db.all("SELECT * FROM audit ORDER BY id DESC LIMIT 300")
        return render(request, "audit.html", rows=rows)

    # --- login -------------------------------------------------------------
    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        return render(request, "login.html")

    @app.post("/login")
    async def login(request: Request, csrf: str = Form(""), password: str = Form("")):
        check_csrf(request, csrf)
        if not login_allowed(request):
            return go("/login", "Too many attempts. Wait five minutes, then try again.", request, error=True,
                      field="password")
        configured = settings.reviewer_password or settings.reviewer_password_hash
        # L-10: the hash (scrypt, off the event loop) wins when set; plaintext is compared on bytes in constant time
        if configured and await asyncio.to_thread(check_reviewer_password, password, settings.reviewer_password,
                                                  settings.reviewer_password_hash):
            start_reviewer_session(request)
            db.audit("reviewer", "login", None, None, "ok")
            return go("/incidents", "Logged in as reviewer.", request)
        db.audit("visitor", "login", None, None, "failed")
        message = ("Wrong password. Check REVIEWER_PASSWORD in .env and try again." if configured
                   else "Login is off: set REVIEWER_PASSWORD in .env and restart the server.")
        return go("/login", message, request, error=True, field="password")

    @app.post("/logout")
    async def logout(request: Request, csrf: str = Form("")):
        check_csrf(request, csrf)
        end_reviewer_session(request)
        db.audit("reviewer", "logout", None, None, "session revoked")
        return go("/try" if not settings.public_reads else "/deliveries")
