# Project rules (read every session)

## Who directs this project
John directs; Claude builds. John approves the SPEC and the plan once. After that, work autonomously until the checks pass. Don't ask John questions the SPEC already answers. Ask only when a decision changes scope, cost, security or data.

## Source of truth
- `SPEC.md` = what to build and the acceptance criteria. If code and SPEC disagree, the SPEC wins. If the SPEC is unclear, write your assumption in `DECISIONS.md` and continue.
- `.claude/checks.json` = the commands that define "done". The Stop hook runs them automatically; if any fails, you keep working.

## How to work
1. Read `SPEC.md` → write `PLAN.md` (small numbered tasks, each linked to an acceptance criterion) → show John once.
2. For each task: write the test first, then the code, then run the checks.
3. Before saying a task is done, use the `tester` agent (checks the SPEC criteria) and the `reviewer` agent (quality, security).
4. Update `PLAN.md` (tick tasks) and `DECISIONS.md` (assumptions, trade-offs) as you go.

## Standards
- Simple and readable over clever. Small files and functions.
- Every external call has a timeout, retries with backoff, and a clear error message.
- Secrets only in `.env` (never committed); keep `.env.example` up to date.
- Log every automated action (what, when, input id, result). Anything risky (sending, paying, deleting) needs a human-approval step.
- If the project uses an LLM: keep prompts in files, use structured output, and keep a labelled eval set in `evals/` with a baseline to compare against.
- The README has: the problem, the architecture (one diagram), how to run it, the results (numbers), and the limitations.

## Definition of done
All commands in `.claude/checks.json` pass, every acceptance criterion in `SPEC.md` has a passing test, the README is updated, and there are no secrets in the code.

## Never
- Never commit or push without John's OK. Never delete data outside this folder.
- Never weaken or skip a test to make the checks pass. Fix the code, or explain in `DECISIONS.md` why the test is wrong.
