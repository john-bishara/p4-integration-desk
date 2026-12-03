# How to use this template

Goal: you approve twice (the SPEC and the PLAN); Claude does the rest and can't stop until the tests pass.

## Start a new project
1. Copy the template into a new folder (PowerShell):
   `Copy-Item -Recurse "$HOME\OneDrive\Desktop\Prompts\project-template" "$HOME\OneDrive\Desktop\my-new-project"`
2. Open that folder in Claude Code.
3. Type `/spec <your idea in 2–3 sentences>`. Answer its questions (at most 5; you can reply "ok" to accept its defaults). Approve the SPEC.
4. Type `/build`. Approve the PLAN with "go". Claude now works through every task by itself.
5. At the end you get: the results, the open assumptions, and a demo-video script. You check, commit and push.

## What runs automatically
| Piece | File | What it does |
|---|---|---|
| Rules | `CLAUDE.md` | Read every session: standards, definition of done, what never to do |
| Spec | `SPEC.md` | The single source of truth; every acceptance criterion becomes a test |
| Done-gate | `.claude/hooks/run_checks.py` + `.claude/checks.json` | When Claude tries to finish, the tests and evals run. If any fails, Claude is told why and keeps working (up to 3 tries, then it stops and tells you) |
| Tester agent | `.claude/agents/tester.md` | Checks every acceptance criterion with real test runs and tries to break the build |
| Reviewer agent | `.claude/agents/reviewer.md` | Looks for bugs, security, reliability, approval steps |
| Permissions | `.claude/settings.json` | Test commands run without asking; `git push` and reading `.env` are blocked |

## Adjust per project
- Edit `.claude/checks.json` to add commands (e.g. `ruff check .`, `npm run lint`, `docker compose config`). Checks whose `if_exists` path is missing are skipped, so the template works before any tests exist.
- Raise `max_retries` for big builds.
- The hook needs `python` on PATH (it is on your PC).

## Tips
- Fewer prompts: in Claude Code, choose the "accept edits" permission mode for the build session.
- If Claude keeps asking things, the answer belongs in `SPEC.md` or `CLAUDE.md`: add it there once.
- Works well together with your Superpowers plugin (brainstorming → writing-plans → subagent-driven-development).
