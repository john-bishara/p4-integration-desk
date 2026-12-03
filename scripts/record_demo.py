"""Record the silent demo walkthrough (docs/media/demo.mp4 + docs/media/demo.gif) with Playwright.

Needs: pip install playwright && python -m playwright install chromium, and ffmpeg on PATH.
Run:   .venv/Scripts/python scripts/record_demo.py   (macOS/Linux: .venv/bin/python)

It starts the app on a fresh temporary database in offline mode, so no API key is used.
The cursor, highlights, step captions and title cards are drawn by this script only (DEMO_OVERLAY_JS);
they are never part of the app. The captions match docs/DEMO_SCRIPT.md.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
MEDIA = ROOT / "docs" / "media"
PORT = "8766"
BASE = f"http://127.0.0.1:{PORT}"
PASSWORD = "demo-only-password"
REPO_URL = "github.com/john-bishara/p4-integration-desk"
VIEW = {"width": 1280, "height": 720}

# Injected into every page by this script: a visible cursor with click ripples, a spotlight outline,
# a one-line caption bar with a step number, and full-screen title cards.
DEMO_OVERLAY_JS = r"""
(() => {
  if (window.__demo) return;
  const S = window.sessionStorage;
  const css = `
    #demo-cursor{position:fixed;left:0;top:0;width:26px;height:26px;z-index:2147483647;pointer-events:none;
      transform:translate(-3px,-2px);filter:drop-shadow(0 2px 3px rgba(0,0,0,.45))}
    .demo-ripple{position:fixed;width:16px;height:16px;margin:-8px 0 0 -8px;border-radius:50%;z-index:2147483646;
      pointer-events:none;border:3px solid #f59e0b;animation:demo-rip .6s ease-out forwards}
    @keyframes demo-rip{from{transform:scale(.4);opacity:1}to{transform:scale(3.4);opacity:0}}
    #demo-spot{position:fixed;z-index:2147483640;pointer-events:none;border:3px solid #f59e0b;border-radius:12px;
      box-shadow:0 0 0 9999px rgba(15,23,42,.38),0 0 22px rgba(245,158,11,.65);opacity:0;transition:opacity .25s}
    #demo-cap{position:fixed;left:0;right:0;bottom:0;z-index:2147483645;pointer-events:none;display:flex;gap:14px;
      align-items:center;padding:14px 28px;background:rgba(15,23,42,.94);color:#fff;
      font:500 21px/1.3 "Segoe UI",system-ui,sans-serif;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    #demo-cap b{flex:none;background:#f59e0b;color:#111827;border-radius:6px;padding:3px 10px;font-size:17px}
    #demo-card{position:fixed;inset:0;z-index:2147483646;display:flex;flex-direction:column;justify-content:center;
      padding:0 110px;background:#0f172a;color:#e2e8f0;font:400 24px/1.5 "Segoe UI",system-ui,sans-serif}
    #demo-card h1{font-size:52px;margin:0 0 18px;color:#fff;font-weight:700}
    #demo-card .k{color:#fbbf24;font-weight:600}
    #demo-card ul{margin:10px 0 0;padding-left:26px}
    #demo-card .url{margin-top:28px;font:600 22px Consolas,monospace;color:#93c5fd}`;
  const arrow = '<svg viewBox="0 0 24 24" width="26" height="26"><path d="M3 2l7.5 19 2.6-7.7L21 10.8z" '
    + 'fill="#fff" stroke="#111827" stroke-width="1.6" stroke-linejoin="round"/></svg>';
  let cur, spot, cap;
  function place(x, y) { if (cur) { cur.style.left = x + 'px'; cur.style.top = y + 'px'; }
                         S.setItem('cx', x); S.setItem('cy', y); }
  function boot() {
    const st = document.createElement('style'); st.textContent = css; document.head.appendChild(st);
    cur = document.createElement('div'); cur.id = 'demo-cursor'; cur.innerHTML = arrow; document.body.appendChild(cur);
    spot = document.createElement('div'); spot.id = 'demo-spot'; document.body.appendChild(spot);
    cap = document.createElement('div'); cap.id = 'demo-cap'; document.body.appendChild(cap);
    place(+(S.getItem('cx') || 640), +(S.getItem('cy') || 360));
    const saved = S.getItem('cap'); if (saved) window.__demo.caption(...JSON.parse(saved)); else cap.style.display = 'none';
  }
  document.addEventListener('mousemove', e => place(e.clientX, e.clientY), true);
  document.addEventListener('mousedown', e => {
    const r = document.createElement('div'); r.className = 'demo-ripple';
    r.style.left = e.clientX + 'px'; r.style.top = e.clientY + 'px';
    document.body.appendChild(r); setTimeout(() => r.remove(), 700);
  }, true);
  window.__demo = {
    caption(step, text) {
      S.setItem('cap', JSON.stringify([step, text]));
      cap.style.display = step || text ? 'flex' : 'none';
      cap.innerHTML = ''; if (step) { const b = document.createElement('b'); b.textContent = 'Step ' + step; cap.appendChild(b); }
      const t = document.createElement('span'); t.textContent = text; cap.appendChild(t);
    },
    spot(r) { const p = 8; Object.assign(spot.style, {left: (r.x - p) + 'px', top: (r.y - p) + 'px',
              width: (r.width + 2 * p) + 'px', height: (r.height + 2 * p) + 'px', opacity: 1}); },
    unspot() { spot.style.opacity = 0; },
    card(html) { let c = document.getElementById('demo-card');
                 if (!c) { c = document.createElement('div'); c.id = 'demo-card'; document.body.appendChild(c); }
                 c.innerHTML = html; cur.style.display = 'none'; },
    uncard() { const c = document.getElementById('demo-card'); if (c) c.remove(); cur.style.display = ''; },
  };
  if (document.body) boot(); else document.addEventListener('DOMContentLoaded', boot);
})();
"""


def wait_for_server() -> None:
    for _ in range(60):
        try:
            urllib.request.urlopen(f"{BASE}/health", timeout=2)
            return
        except OSError:
            time.sleep(0.5)
    raise SystemExit("server did not start")


class Director:
    """Moves the visible cursor, spotlights targets and writes captions, like a person presenting."""

    def __init__(self, page):
        self.page = page
        self.x, self.y = 640.0, 360.0
        self.log: list[tuple[float, int | None, str]] = []  # (wall time, step, caption) for DEMO_SCRIPT.md

    def goto(self, path: str) -> None:
        self.page.goto(BASE + path)
        self.page.wait_for_load_state("networkidle")

    def caption(self, step: int | None, text: str, hold: float = 0.0) -> None:
        self.page.evaluate("([s, t]) => window.__demo.caption(s, t)", [step, text])
        self.log.append((time.time(), step, text))
        time.sleep(hold)

    def move(self, x: float, y: float, ms: int = 550) -> None:
        steps = 22
        x0, y0 = self.x, self.y
        for i in range(1, steps + 1):
            t = i / steps
            e = t * t * (3 - 2 * t)  # ease in-out
            self.page.mouse.move(x0 + (x - x0) * e, y0 + (y - y0) * e)
            time.sleep(ms / 1000 / steps)
        self.x, self.y = x, y

    def box(self, locator):
        locator.scroll_into_view_if_needed()
        time.sleep(0.25)
        return locator.bounding_box()

    def spot(self, locator, hold: float = 1.0, point: bool = True) -> dict:
        b = self.box(locator)
        self.page.evaluate("r => window.__demo.spot(r)", b)
        if point:
            self.move(b["x"] + min(b["width"] * 0.5, 160), b["y"] + b["height"] * 0.55)
        time.sleep(hold)
        return b

    def unspot(self) -> None:
        self.page.evaluate("() => window.__demo.unspot()")

    def click(self, locator, hold: float = 0.9, nav: bool = True) -> None:
        b = self.spot(locator, hold)
        x, y = b["x"] + min(b["width"] * 0.5, 160), b["y"] + b["height"] * 0.55
        if nav:  # links and form buttons: wait until the next page has loaded
            with self.page.expect_navigation():
                self.page.mouse.click(x, y)
            self.page.wait_for_load_state("networkidle")
        else:
            self.page.mouse.click(x, y)

    def type_into(self, locator, text: str, delay: int = 20) -> None:
        self.click(locator, hold=0.5, nav=False)
        self.page.keyboard.type(text, delay=delay)
        self.unspot()

    def card(self, html: str, hold: float) -> None:
        self.page.evaluate("h => window.__demo.card(h)", html)
        time.sleep(hold)
        self.page.evaluate("() => window.__demo.uncard()")


def results_line() -> str:
    data = json.loads((ROOT / "evals" / "results" / "latest.json").read_text(encoding="utf-8"))
    held = data["heldout"]
    line = (f"Held-out root-cause accuracy ({data['split']['heldout']} cases): status-code baseline "
            f"{held['baseline']['accuracy']:.1%}, lookup {held['lookup']['accuracy']:.1%}, "
            f"offline rules {held['offline']['accuracy']:.1%}")
    claude = held.get("claude", {})
    if claude.get("measured"):
        line += (f", Claude {claude['accuracy']:.1%} (mean of {len(claude['runs'])} runs), "
                 f"${claude['cost_usd'] / data['split']['heldout']:.3f} per incident")
    return line


def walkthrough(d: Director, marks: dict) -> None:
    page = d.page
    d.goto("/deliveries")
    d.card("<h1>Integration incident desk</h1>"
           "<div>A customer writes: <span class='k'>“your webhook stopped working”</span>.</div>"
           "<div>The desk finds the root cause with evidence, drafts the reply,<br>and a human approves it.</div>",
           3.5)

    d.caption(1, "The desk logs every webhook and API call, including the failures", 0.6)
    d.spot(page.locator("table").first, 2.2)
    d.unspot()

    marks["gif_start"] = time.time()
    d.caption(2, "We break it on purpose: each button sends a real request with one known fault")
    d.click(page.locator("nav").get_by_role("link", name="Break it"), 0.6)
    time.sleep(1.2)
    d.caption(3, "Fault: a Stripe webhook signed with an old, rotated secret")
    d.click(page.get_by_role("button", name="Wrong secret"), 1.4)
    d.caption(3, "Our receiver rejects it with 400, and the delivery is stored for support")
    d.spot(page.locator("h1").first, 2.6)
    d.unspot()

    d.caption(4, "Diagnose: the engine calls investigation tools (max 5)")
    d.click(page.get_by_role("button", name="Diagnose this delivery"), 0.9)
    d.caption(4, "Root cause: one answer from a fixed list. Here: signature mismatch")
    page.wait_for_selector(".verdict h1", timeout=60_000)  # diagnosis runs in the background; the page refreshes
    d.spot(page.locator(".verdict h1"), 3.2)
    d.caption(4, "Evidence: each fact names the tool call that produced it")
    d.spot(page.locator("ul.evidence"), 3.0)
    marks["gif_end"] = time.time()
    d.caption(4, "Tool trail: the exact calls, in order")
    d.spot(page.locator("ol.trail"), 2.4)
    d.unspot()

    d.caption(5, "Suggested fix: a plain-English reply for the customer")
    d.spot(page.get_by_label("Customer reply"), 2.8)
    d.caption(5, "…and an escalation note for engineering: what was checked, what is ruled out")
    d.spot(page.locator("pre.note"), 2.8)
    d.unspot()
    incident_url = page.url

    d.caption(6, "Only the logged-in reviewer can approve a reply")
    d.goto("/login")
    d.type_into(page.get_by_label("Password"), PASSWORD, delay=50)
    d.click(page.get_by_role("button", name="Log in"), 0.5)
    d.page.goto(incident_url)
    d.page.wait_for_load_state("networkidle")
    d.caption(6, "The reviewer edits the draft, then approves it")
    box = page.get_by_label("Customer reply")
    d.click(box, 0.5, nav=False)
    page.keyboard.press("Control+End")
    page.keyboard.type(" If it still fails, send us the event id.", delay=22)
    d.click(page.get_by_role("button", name="Approve and mark sent"), 0.8)
    d.caption(6, "Approved and marked sent. Nothing ever leaves the app")
    d.spot(page.locator("p.sent"), 2.8)
    d.unspot()

    d.caption(7, "A customer pastes an error instead: a GitHub 403")
    d.click(page.locator("nav").get_by_role("link", name="Incidents"), 0.4)
    d.type_into(page.get_by_label("Pasted error"),
                'GitHub API 403: {"message": "You have exceeded a secondary rate limit."}', delay=12)
    d.click(page.get_by_role("button", name="Diagnose", exact=True), 0.5)
    d.caption(7, "A status-code rule says “permissions”. The desk reads the message: rate limit")
    page.wait_for_selector(".verdict h1", timeout=60_000)
    d.spot(page.locator(".verdict h1"), 3.4)
    d.unspot()

    d.caption(8, "Every tool call, injected fault and approval is in the audit log")
    d.click(page.locator("nav").get_by_role("link", name="Audit log"), 0.4)
    d.spot(page.locator("table").first, 2.6)
    d.unspot()

    d.caption(9, "Evals: 130 labelled incidents (English and German), held-out results next to three no-model engines")
    d.click(page.locator("nav").get_by_role("link", name="Metrics"), 0.4)
    d.spot(page.get_by_role("heading", name="Evaluation (held-out set)").locator("xpath=.."), 3.6)
    d.unspot()
    d.caption(None, "")
    d.card("<h1>Results</h1>"
           f"<ul><li>{results_line()}</li>"
           "<li>Claude: Haiku triage + Sonnet tool loop, max 5 tool calls, every fact tied to a tool</li>"
           "<li>Human approval on every reply; secrets and card data masked</li></ul>"
           f"<div class='url'>{REPO_URL}</div>", 4.5)


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def main() -> int:
    if not shutil.which("ffmpeg"):
        raise SystemExit("ffmpeg not found on PATH")
    raw = MEDIA / "raw"
    shutil.rmtree(raw, ignore_errors=True)
    raw.mkdir(parents=True)
    tmp = tempfile.mkdtemp()
    env = {**os.environ, "PORT": PORT, "DESK_DB": str(Path(tmp) / "demo.db"), "REVIEWER_PASSWORD": PASSWORD,
           "DESK_ENGINE": "offline", "DESK_CASSETTES": "replay", "HANDLER_TIMEOUT_S": "1.0"}
    env.pop("ANTHROPIC_API_KEY", None)
    subprocess.run([sys.executable, "-c", "import asyncio; from desk.app import create_app; "
                    "from desk.faults import send_healthy, inject; app = create_app(); "
                    "asyncio.run(send_healthy(app)); asyncio.run(inject(app, 'token_expired')); "
                    "asyncio.run(inject(app, 'rate_limit')); asyncio.run(send_healthy(app))"],
                   cwd=ROOT, env=env, check=True)
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "desk.app:create_app", "--factory", "--port", PORT],
                              cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    marks: dict[str, float] = {}
    try:
        wait_for_server()
        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport=VIEW, record_video_dir=str(raw), record_video_size=VIEW)
            context.add_init_script(DEMO_OVERLAY_JS)
            page = context.new_page()
            video_start = time.time()
            page.goto(BASE + "/deliveries")
            page.wait_for_load_state("networkidle")
            skip = max(0.0, time.time() - video_start - 0.2)  # cut the blank frames before the first paint
            director = Director(page)
            walkthrough(director, marks)
            context.close()
            browser.close()
    finally:
        server.terminate()
    webm = next(raw.glob("*.webm"))
    mp4, gif = MEDIA / "demo.mp4", MEDIA / "demo.gif"
    ffmpeg("-ss", f"{skip:.2f}", "-i", str(webm), "-c:v", "libx264", "-preset", "slow", "-crf", "24",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4))
    # GIF: only the core moment (break it -> diagnosis -> evidence), 15-25 s.
    g0 = marks["gif_start"] - video_start
    g1 = marks["gif_end"] - video_start
    clip = ["-ss", f"{g0:.2f}", "-t", f"{g1 - g0:.2f}", "-i", str(webm)]
    palette = raw / "palette.png"
    scale = "fps=10,scale=960:-1:flags=lanczos"
    ffmpeg(*clip, "-vf", f"{scale},palettegen=max_colors=128:stats_mode=diff", str(palette))
    ffmpeg(*clip, "-i", str(palette), "-lavfi", f"{scale}[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle",
           str(gif))
    for wall, step, text in director.log:
        t = wall - video_start - skip
        print(f"{int(t // 60)}:{t % 60:04.1f}  step {step}: {text}")
    print(f"wrote {mp4} ({mp4.stat().st_size // 1024} KB) and {gif} ({gif.stat().st_size // 1024} KB); "
          f"gif covers {g1 - g0:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
