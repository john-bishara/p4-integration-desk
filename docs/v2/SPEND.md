# v2 spend ledger

| Date | What | Cost (USD) | Approved by |
|---|---|---|---|
| 2026-12-07 | (nothing yet) | 0.00 | - |
| 2026-12-08 | claude_v2 smoke: 1 call, claude-sonnet-5-5 (usage-metered) | 0.010448 | John ("Ok spend") |
| 2026-12-08 | claude_v2 run 1: 130 cases, 116 calls (`results/2026-12-08-claude_v2-run1.json`); **superseded**: shared-workspace input leak, not cited (DESIGN §16) | 1.270026 | John ("Ok spend") |
| 2026-12-08 | claude_v2 3 clean runs: 130 cases x 3, 348 calls, 0 errors (`results/2026-12-08-claude_v2-3runs.json`); started with `--max-cost-usd 6.20 --max-cost-usd-per-run 3.50` | 3.757476 | John ("Yes", for ~$3.81, cap $6.20) |
| 2026-12-08 | claude_v2 fair-evidence rerun (`--mirror v2`, prompt 1c8016b): 130 cases x 3, 348 calls, 0 errors (`results/2026-12-08-claude_v2-mirror2-3runs.json`); started with `--max-cost-usd 5.50 --max-cost-usd-per-run 1.90` | 4.589612 | John (typed "Yes, approve all five", item A, cap $5.50) |

**Total v2 spend: $9.627562** (v1 spent $9.91 on 3 Dec; whether that counts toward the $10 cap is a question for John.)

The 3-run results file predates the cap-recording fix (`cfa41f2`): its `cost.cap_usd` (6.005734) is the cap in force at the end, not the request. The requested caps were $6.20 total and $3.50 per run.
