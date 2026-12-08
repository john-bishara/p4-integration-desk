# v2 spend ledger

| Date | What | Cost (USD) | Approved by |
|---|---|---|---|
| 2026-12-07 | (nothing yet) | 0.00 | - |
| 2026-12-08 | claude_v2 smoke: 1 call, claude-sonnet-5-5 (usage-metered) | 0.010448 | John ("Ok spend") |
| 2026-12-08 | claude_v2 run 1: 130 cases, 116 calls (`results/2026-12-08-claude_v2-run1.json`); **superseded**: shared-workspace input leak, not cited (DESIGN §16) | 1.270026 | John ("Ok spend") |
| 2026-12-08 | claude_v2 3 clean runs: 130 cases x 3, 348 calls, 0 errors (`results/2026-12-08-claude_v2-3runs.json`); started with `--max-cost-usd 6.20 --max-cost-usd-per-run 3.50` | 3.757476 | John ("Yes", for ~$3.81, cap $6.20) |
| 2026-12-08 | claude_v2 fair-evidence rerun (`--mirror v2`, prompt 1c8016b): 130 cases x 3, 348 calls, 0 errors (`results/2026-12-08-claude_v2-mirror2-3runs.json`); started with `--max-cost-usd 5.50 --max-cost-usd-per-run 1.90` | 4.589612 | John (typed "Yes, approve all five", item A, cap $5.50) |
| 2026-12-08 | claude_v2 on semi-synthetic p4-semisynth-v1 (`--dataset semisynth --mirror v2`): 300 cases x 3 runs planned, 859 graph runs, 750 calls (`results/2026-12-08-semisynth-claude_v2-3runs.json`, `complete: false`); runs 1-2 complete with 0 errors, run 3 hit a network outage (41 failed attempts, 13 cases scored as errors) and stopped at its per-run cap after 259 of 300 cases; started with `--max-cost-usd 13 --max-cost-usd-per-run 4.33`. Metered figure; it books each failed attempt at its worst-case estimate ($1.63 on the error rows), so the token-based cost is about $9.08 | 10.800155 | John (typed "Yes, approve all five", item B, cap $13) |
| 2026-12-08 | claude_v2 clean rerun of semisynth run 3 (`--dataset semisynth --mirror v2 --runs 1`): 300 cases, 253 calls, 0 errors, `complete: true` (`results/2026-12-08-semisynth-claude_v2-run3-rerun.json`); started with `--max-cost-usd 4.33` | 3.248612 | John (typed "Yes please", for ~$3.25, cap $4.33) |
| 2026-12-08 | claude_v2 on the fresh held-out set p4-semisynth-v2 with the calibrated gate (commit 6f39f5d, `--dataset semisynth2 --mirror v2`): 182 cases x 3 runs, 453 calls, 0 errors, `complete: true` (`results/2026-12-08-semisynth2-claude_v2-3runs.json`); started with `--max-cost-usd 9 --max-cost-usd-per-run 3.10` | 5.82255 | John (typed "Yes to both", est. ~$6.50, cap $9) |
| 2026-12-08 | **Unapproved, accidental:** during the UI pass a local check of the v1 desk ran its claude engine because the repo `.env` holds a live key: 1 logged Haiku triage call; one Sonnet call may have been in flight when the server stopped (not logged, cost unknown, small). The screenshot script now blanks the key and turns live mode off; the committed screenshots used no model | 0.000086 (+ unknown, small) | Not approved; disclosed to John |

**Total v2 spend: $29.498965** (+ one possible unlogged small call) (metered, an upper bound; see the semi-synthetic row) (v1 spent $9.91 on 3 Dec; whether that counts toward the $10 cap is a question for John.)

The 3-run results file predates the cap-recording fix (`cfa41f2`): its `cost.cap_usd` (6.005734) is the cap in force at the end, not the request. The requested caps were $6.20 total and $3.50 per run.
