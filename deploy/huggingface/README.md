---
title: Integration Incident Desk
emoji: 🔌
colorFrom: green
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
short_description: Paste a broken webhook or API error, get the root cause.
---

# Integration incident desk (read-only demo)

_Note: Docker Spaces on free CPU need a Hugging Face PRO subscription as of 2026-12-04. The free public demo is the static GitHub Pages site: https://john-bishara.github.io/p4-integration-desk/_

Paste a failing webhook or API error and the desk names the root cause with evidence. Or open one of the 69 held-out benchmark incidents and see what Claude answered in a recorded run.

- **Your paste** is diagnosed by the offline rules engine: no model and no API call. It scores 76.8% on the held-out benchmark.
- **Benchmark incidents** are recorded Claude runs, replayed. Claude scored 91.8% on held-out cases, averaged over 3 runs.
- Nothing you paste is stored. Do not paste real secrets.

Code, evals and limitations: https://github.com/john-bishara/p4-integration-desk
