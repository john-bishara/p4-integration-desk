"""Record the silent demo walkthrough (docs/media/demo.mp4 + demo.gif) with Playwright.

Needs: pip install playwright && python -m playwright install chromium, and ffmpeg on PATH.
Run:   .venv/Scripts/python scripts/record_demo.py   (macOS/Linux: .venv/bin/python)

It starts the app on a fresh temporary database in offline mode, so no API key is used.
Captions are drawn on top of the page by this script only; they are not part of the app.
"""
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

CAPTION_JS = """(text) => {
  let el = document.getElementById('demo-caption');
  if (!el) {
    el = document.createElement('div'); el.id = 'demo-caption';
    el.style.cssText = 'position:fixed;left:50%;bottom:22px;transform:translateX(-50%);background:#0f766e;color:#fff;'
      + 'font:600 17px system-ui,sans-serif;padding:10px 18px;border-radius:8px;z-index:9999;'
      + 'box-shadow:0 4px 18px rgba(0,0,0,.25);max-width:80%;text-align:center';
    document.body.appendChild(el);
  }
  el.textContent = text;
}"""


def wait_for_server() -> None:
    for _ in range(60):
        try:
            urllib.request.urlopen(f"{BASE}/health", timeout=2)
            return
        except OSError:
            time.sleep(0.5)
    raise SystemExit("server did not start")


def walkthrough(page) -> None:
    def caption(text, hold=0.0):
        page.evaluate(CAPTION_JS, text)
        time.sleep(hold)

    def goto(path):
        page.goto(BASE + path)
        page.wait_for_load_state("networkidle")

    goto("/deliveries")
    caption("Every webhook and API call that reaches the desk is logged, failures included", 5)
    goto("/break-it")
    caption("The break-it panel sends real requests with one known fault each", 4)
    page.get_by_role("button", name="Wrong secret").click()
    page.wait_for_load_state("networkidle")
    caption("A Stripe event signed with an old, rotated secret: rejected with 400", 4.5)
    page.mouse.wheel(0, 380)
    caption("Headers and body are stored; secrets and emails are masked", 3.5)
    page.mouse.wheel(0, -380)
    page.get_by_role("button", name="Diagnose this delivery").click()
    page.wait_for_load_state("networkidle")
    caption("Diagnosis: one cause from a fixed list, with evidence from each tool call", 5)
    page.mouse.wheel(0, 420)
    caption("A customer reply and an escalation note for engineering", 4)
    incident_url = page.url

    goto("/login")
    caption("Only the reviewer can approve a reply", 1.5)
    page.get_by_label("Password").type(PASSWORD, delay=60)
    page.get_by_role("button", name="Log in").click()
    page.goto(incident_url)
    page.wait_for_load_state("networkidle")
    box = page.get_by_label("Customer reply")
    box.scroll_into_view_if_needed()
    caption("The reviewer can edit the draft before approving", 1.5)
    box.click()
    page.keyboard.press("Control+End")
    page.keyboard.type(" If it still fails, reply with the event id and we will trace it.", delay=25)
    time.sleep(1)
    page.get_by_role("button", name="Approve and mark sent").click()
    page.wait_for_load_state("networkidle")
    caption("Approved and marked sent. Nothing ever leaves the app", 4)

    goto("/break-it")
    page.get_by_role("button", name="Changed payload").click()
    page.wait_for_load_state("networkidle")
    caption("Another fault: the provider renamed a field our handler needs (422)", 3.5)
    page.get_by_role("button", name="Diagnose this delivery").click()
    page.wait_for_load_state("networkidle")
    caption("The schema comparison names the missing field", 4.5)

    goto("/incidents")
    caption("Or paste the error a customer sent you", 1.5)
    page.get_by_label("Customer message").type("Our GitHub sync says forbidden, but the token has every permission.",
                                               delay=18)
    page.get_by_label("Pasted error").type('GitHub API 403: {"message": "You have exceeded a secondary rate limit."}',
                                           delay=14)
    page.get_by_role("button", name="Diagnose", exact=True).click()
    page.wait_for_load_state("networkidle")
    caption("A 403 that is really a rate limit: a status-code rule would get this wrong", 5)

    goto("/audit")
    caption("Every tool call, fault and approval is in the audit log", 4.5)
    goto("/metrics")
    caption("Evals: 46 labelled incidents, held-out results next to a status-code baseline", 6)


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
    try:
        wait_for_server()
        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport={"width": 1280, "height": 760},
                                          record_video_dir=str(raw), record_video_size={"width": 1280, "height": 760})
            page = context.new_page()
            started = time.time()
            page.goto(BASE + "/deliveries")
            page.wait_for_load_state("networkidle")
            skip = max(0.0, time.time() - started - 0.3)  # cut the blank frames before the first page painted
            walkthrough(page)
            context.close()
            browser.close()
    finally:
        server.terminate()
    webm = next(raw.glob("*.webm"))
    mp4, gif = MEDIA / "demo.mp4", MEDIA / "demo.gif"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{skip:.2f}", "-i", str(webm), "-c:v", "libx264", "-preset", "slow",
                    "-crf", "26", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4)], check=True)
    palette = raw / "palette.png"
    scale = "setpts=PTS/1.6,fps=7,scale=800:-1:flags=lanczos"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{skip:.2f}", "-i", str(webm), "-vf", f"{scale},palettegen=max_colors=96",
                    str(palette)], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{skip:.2f}", "-i", str(webm), "-i", str(palette), "-lavfi",
                    f"{scale}[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=4", str(gif)], check=True)
    print(f"wrote {mp4} ({mp4.stat().st_size // 1024} KB) and {gif} ({gif.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
