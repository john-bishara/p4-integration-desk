"""Routes for the public "Try it" page (see desk/tryit.py for the safety rules)."""
import hashlib
import hmac
import os

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from desk import tryit
from desk.demo_api import RateLimiter
from desk.diagnose.models import ROOT_CAUSES
from desk.llm import make_client
from desk.web import client_ip, render


def visitor_key(request: Request) -> str:
    """A short keyed hash of the visitor address: enough to spot abuse in the audit log, not the address."""
    secret = request.app.state.settings.session_secret.encode()
    return hmac.new(secret, client_ip(request).encode(), hashlib.sha256).hexdigest()[:12]


def live_ready(settings) -> bool:
    return settings.try_live and bool(os.environ.get("ANTHROPIC_API_KEY"))


def install(app: FastAPI) -> None:
    settings = app.state.settings
    paste_limiter = RateLimiter(limit=20, window=60)                                  # per IP, offline pastes
    live_limiter = RateLimiter(limit=settings.try_live_per_ip_per_day, window=86_400)  # per IP, live calls
    budget = tryit.LiveBudget(app.state.db, settings.try_live_daily_cap_usd)
    app.state.try_client_factory = make_client

    def page(request: Request, **ctx) -> HTMLResponse:
        show = tryit.showcase()
        ctx.setdefault("result", None)
        ctx.setdefault("pasted", "")
        return render(request, "try.html", show=show, causes=ROOT_CAUSES, samples=tryit.SAMPLES,
                      max_chars=tryit.MAX_PASTE_CHARS, live=live_ready(settings),
                      live_cap=settings.try_live_daily_cap_usd, **ctx)

    @app.get("/try", response_class=HTMLResponse)
    async def try_page(request: Request, case: str = "", sample: str = ""):
        picked = None
        if case:
            picked = tryit.showcase_case(case)
            if picked is None:
                raise HTTPException(404, "No benchmark incident with that id.")
        pasted = tryit.SAMPLES.get(sample, "")
        return page(request, case=picked, pasted=pasted)

    # No CSRF token here, on purpose: these forms carry no login and change nothing stored, and a hosted Space
    # is shown inside an iframe where the strict session cookie is not sent (DECISIONS #34).
    async def _paste(request: Request, text: str, live: bool) -> HTMLResponse:
        if not text.strip():
            return page(request, error="Paste an error message, log lines or a webhook body first.")
        limiter = live_limiter if live else paste_limiter
        if not limiter.allow(client_ip(request))[0]:
            msg = ("You have used today's live tries from this address." if live
                   else "Too many tries in a minute. Wait a moment.")
            return page(request, pasted=tryit.mask(text[:tryit.MAX_PASTE_CHARS]), error=msg)
        try:
            if live:
                result = await tryit.diagnose_paste_live(text, settings, budget, app.state.try_client_factory,
                                                         slots=app.state.claude_slots)
            else:
                result = await tryit.diagnose_paste(text, settings)
        except tryit.PasteTooLong as exc:
            return page(request, error=str(exc))
        # a lasting record of every automated diagnosis, without the pasted text itself
        app.state.db.audit("visitor", "try_live" if live else "try_paste", None,
                           {"visitor": visitor_key(request), "chars": len(text)},
                           {"root_cause": result.root_cause, "cost_usd": result.usage.get("cost_usd", 0.0),
                            "error": result.error})
        return page(request, result=result, pasted=tryit.mask(text.strip()), live_used=live)

    @app.post("/try", response_class=HTMLResponse)
    async def try_paste(request: Request, text: str = Form("")):
        return await _paste(request, text, live=False)

    @app.post("/try/live", response_class=HTMLResponse)
    async def try_live(request: Request, text: str = Form("")):
        if not live_ready(settings):
            raise HTTPException(404, "Live mode is off on this server.")
        return await _paste(request, text, live=True)
