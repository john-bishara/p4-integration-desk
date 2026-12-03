"""Assign each scenario (not each case) to dev or held-out, so near-variants never sit on both sides.

    python evals/split_by_scenario.py      # rewrites the "split" field in cases.jsonl and evals/split.json

Within each label, the scenarios are shuffled with a fixed seed and about 40% go to dev. Run once, before any
prompt is run against the new set; the commit that adds the result is cited in the README.
"""
import json
import random
from collections import defaultdict
from pathlib import Path

EVALS = Path(__file__).resolve().parent
SEED = 20261203
DEV_SHARE = 0.4


def main() -> None:
    path = EVALS / "cases.jsonl"
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_label: dict[str, list[str]] = defaultdict(list)
    for c in cases:
        if c["scenario"] not in by_label[c["label"]]:
            by_label[c["label"]].append(c["scenario"])
    rng = random.Random(SEED)
    dev_scenarios: set[str] = set()
    for label in sorted(by_label):
        scenarios = sorted(by_label[label])
        rng.shuffle(scenarios)
        dev_scenarios.update(scenarios[:max(1, round(len(scenarios) * DEV_SHARE))])
    for c in cases:
        c["split"] = "dev" if c["scenario"] in dev_scenarios else "heldout"
    path.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), encoding="utf-8")
    split = {"split_date": "2026-12-03", "version": 2, "seed": SEED,
             "rule": "Split by scenario, stratified by label: within each label the scenarios are shuffled with the "
                     "seed and about 40% go to dev. All cases of a scenario share a side.",
             "authoring": "Cases were written by a separate agent that was not allowed to read the diagnosis code, "
                          "the prompts or the old cases.",
             "tuning": "Prompts and rules may be adjusted on dev only. Held-out results are reported, never tuned on.",
             "dev": sorted(c["id"] for c in cases if c["split"] == "dev"),
             "heldout": sorted(c["id"] for c in cases if c["split"] == "heldout")}
    (EVALS / "split.json").write_text(json.dumps(split, indent=1) + "\n", encoding="utf-8")
    print(f"dev {len(split['dev'])}, held-out {len(split['heldout'])}")


if __name__ == "__main__":
    main()
