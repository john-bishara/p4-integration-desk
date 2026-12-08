"""Take the README screenshots of the desk (docs/media/screens/*.png) with Playwright, and check the layout.

Needs: playwright in .venv (python -m playwright install chromium once).
Run:   .venv/Scripts/python scripts/screenshots.py   (macOS/Linux: .venv/bin/python)

It starts its own copy of the app on a spare port with a fresh temporary database, seeds it with the demo
traffic (desk.seed: healthy deliveries, one of each fault, offline diagnoses), and never calls a model or
any outside service except Google Fonts. Before each capture it waits for both web fonts and fails if
either did not load. It also checks every page at phone, tablet and desktop sizes for sideways scrolling.
"""
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "media" / "screens"
PORT = os.environ.get("SCREENSHOT_PORT", "8767")
BASE = f"http://127.0.0.1:{PORT}"
VIEWPORTS = {"mobile": (390, 844), "tablet": (768, 1024), "desktop": (1440, 900)}
MAX_HEIGHT = {"desktop": 1500, "mobile": 2200}  # keep the PNGs small; the top of a page carries the story
FONTS = ['16px "Atkinson Hyperlegible Next"', '600 13px "Martian Mono"']


def wait_for_server(timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(BASE + "/health", timeout=1)
            return
        except OSError:
            time.sleep(0.3)
    raise SystemExit(f"the app did not start on {BASE}")


def settle(page: Page) -> None:
    page.wait_for_load_state("networkidle")
    page.evaluate("document.fonts.ready")
    # fonts load lazily, so ask for each one: an empty answer means the face is not available at all
    missing = [f for f in FONTS if not page.evaluate("f => document.fonts.load(f).then(l => l.length > 0)", f)]
    page.evaluate("document.fonts.ready")
    if missing:
        raise SystemExit(f"web fonts did not load on {page.url}: {missing}")


def shoot(page: Page, name: str, kind: str) -> Path:
    settle(page)
    width = page.viewport_size["width"]
    height = page.evaluate("document.documentElement.scrollHeight")
    path = OUT / f"{name}-{kind}.png"
    page.screenshot(path=str(path), full_page=True,
                    clip={"x": 0, "y": 0, "width": width, "height": min(height, MAX_HEIGHT[kind])})
    print(f"  {path.relative_to(ROOT).as_posix()}  {path.stat().st_size / 1024:.0f} KB")
    return path


def overflow(page: Page) -> int:
    """How many CSS pixels the page scrolls sideways (0 is the goal)."""
    return page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")


def pick_urls(page: Page) -> dict[str, str]:
    """Find a failed delivery and a diagnosed incident with evidence from the list pages (no hard-coded ids)."""
    page.goto(BASE + "/deliveries?failed=1")
    # a 4xx we answered (signature mismatch) rather than a 200 whose job failed later
    failed = page.locator("tr.s-warn:has(.tag.bad) td.lead a").first.get_attribute("href")
    page.goto(BASE + "/incidents")
    incident = None
    for href in page.locator("tr.s-signal td.lead a").evaluate_all("els => els.map(e => e.getAttribute('href'))"):
        page.goto(BASE + href)
        if page.locator(".evidence li").count() >= 2 and page.locator(".trail li").count() >= 2:
            incident = href
            break
    if not failed or not incident:
        raise SystemExit("seed data did not produce a failed delivery and a diagnosed incident")
    return {"delivery": failed, "incident": incident}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.mkdtemp()
    env = {**os.environ, "PORT": PORT, "DESK_DB": str(Path(tmp) / "screens.db"), "DESK_ENGINE": "offline",
           "DESK_CASSETTES": "replay", "HANDLER_TIMEOUT_S": "1.0", "DEMO_FAULTS": "1", "DEMO_READ_ONLY": "0"}
    # blank, not just unset: the app loads .env for unset names, and these pictures must never call a model
    env.update(ANTHROPIC_API_KEY="", ANTHROPIC_AUTH_TOKEN="", TRY_LIVE_CLAUDE="0")
    env.pop("REVIEWER_PASSWORD", None)
    subprocess.run([sys.executable, "-m", "desk.seed"], cwd=ROOT, env=env, check=True)
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "desk.app:create_app", "--factory", "--port", PORT],
                              cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    problems: list[str] = []
    try:
        wait_for_server()
        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1,
                                          reduced_motion="reduce")
            page = context.new_page()
            picked = pick_urls(page)
            pages = {"deliveries": "/deliveries", "delivery": picked["delivery"], "incidents": "/incidents",
                     "incident": picked["incident"], "try": "/try", "break-it": "/break-it", "metrics": "/metrics",
                     "audit": "/audit", "login": "/login"}

            # layout check: no sideways scrolling anywhere, at every size
            for kind, (w, h) in VIEWPORTS.items():
                page.set_viewport_size({"width": w, "height": h})
                for name, url in pages.items():
                    page.goto(BASE + url)
                    settle(page)
                    if (extra := overflow(page)) > 0:
                        problems.append(f"{name} at {w}x{h} scrolls sideways by {extra}px")
            print("layout:", "no sideways scrolling at 390x844, 768x1024 and 1440x900" if not problems
                  else "; ".join(problems))

            def try_with_result() -> None:
                page.goto(BASE + "/try?sample=Stripe%20signature%20error#paste")
                page.get_by_role("button", name="Diagnose with offline rules").click()
                page.wait_for_selector("#result .verdict")
                page.evaluate("window.scrollTo(0, 0)")

            print("desktop 1440x900:")
            page.set_viewport_size({"width": 1440, "height": 900})
            for name, url in pages.items():
                try_with_result() if name == "try" else page.goto(BASE + url)
                shoot(page, name, "desktop")

            print("mobile 390x844:")
            phone = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=1,
                                        reduced_motion="reduce", is_mobile=True, has_touch=True)
            page = phone.new_page()
            for name in ("deliveries", "incident", "try"):
                try_with_result() if name == "try" else page.goto(BASE + pages[name])
                shoot(page, name, "mobile")
            browser.close()
    finally:
        server.terminate()
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
