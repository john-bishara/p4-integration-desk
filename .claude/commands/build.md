---
description: Build the approved SPEC end to end, autonomously, until all checks pass
---

Build this project from the approved `SPEC.md`, following `CLAUDE.md`.

1. Write `PLAN.md`: numbered small tasks, each mapped to acceptance criteria. Show it to John ONCE and wait for "go". This is the only stop before the end.
2. Then work through every task without asking further questions:
   - test first → code → run the checks in `.claude/checks.json`
   - after each task: use the `reviewer` agent; fix every MUST-FIX
   - tick the task in `PLAN.md`; log assumptions in `DECISIONS.md`
3. When all tasks are ticked: use the `tester` agent. If NOT READY, fix and repeat.
4. Update the README (problem, architecture diagram, how to run, results with numbers, limitations) and write `DEMO_SCRIPT.md` (a 2–3 minute video walkthrough).
5. Final message to John: what was built, the results (tests, eval numbers vs baseline), open assumptions from `DECISIONS.md`, and what he should check by hand. Don't commit or push.
