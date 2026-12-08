# Screenshots

Made by `scripts/screenshots.py` (Playwright, Chromium). It starts its own copy of the desk on a spare port with a
fresh temporary database, seeds it with the demo traffic (`python -m desk.seed`: healthy deliveries, one of each
fault, offline diagnoses) and takes the pictures below. No model and no API key are used. The Try it pictures show a
paste diagnosed by the offline rules engine.

Desktop pictures are 1440 px wide (device scale 1), phone pictures 390 px wide; long pages are cut at 1500 px
(desktop) or 2200 px (phone). The same run checks every page at 390x844, 768x1024 and 1440x900 for sideways
scrolling and fails if there is any.

Regenerate: `.venv/Scripts/python scripts/screenshots.py` (macOS/Linux: `.venv/bin/python`).

| File | Page | Size |
|---|---|---|
| [deliveries-desktop.png](deliveries-desktop.png) | Delivery log, newest first | 1440 wide |
| [delivery-desktop.png](delivery-desktop.png) | One failed delivery (a 400 the desk answered), headers and masked body | 1440 wide |
| [incidents-desktop.png](incidents-desktop.png) | Incidents list and the paste-an-error form | 1440 wide |
| [incident-desktop.png](incident-desktop.png) | A diagnosed incident: cause, confidence, evidence, draft reply, tool trail, audit | 1440 wide |
| [try-desktop.png](try-desktop.png) | Try it, with a pasted Stripe error diagnosed offline | 1440 wide |
| [break-it-desktop.png](break-it-desktop.png) | Break it: one button per known fault | 1440 wide |
| [metrics-desktop.png](metrics-desktop.png) | Live counts and the held-out evaluation table | 1440 wide |
| [audit-desktop.png](audit-desktop.png) | Audit log | 1440 wide |
| [login-desktop.png](login-desktop.png) | Reviewer login | 1440 wide |
| [deliveries-mobile.png](deliveries-mobile.png) | Delivery log on a phone: rows become stacked cards | 390 wide |
| [incident-mobile.png](incident-mobile.png) | A diagnosed incident on a phone | 390 wide |
| [try-mobile.png](try-mobile.png) | Try it on a phone, with a result | 390 wide |
