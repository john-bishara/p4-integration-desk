"""The frozen held-out benchmark p4-semisynth-v2: shape, disjointness from v1, label validity, no leakage, and
reproducibility. No engine runs here except the free offline/lookup smoke on four cases.

Every case is built in a throwaway v1 app (SQLite only) and checked against its recipe's expected store state; then
everything an engine could see (mirrored v2 delivery row and mirror rule v2's receiver_records, incident included)
is scanned for case metadata, as for v1.
"""

from __future__ import annotations

import asyncio
import collections
import json
import re
from pathlib import Path
from typing import Any

import pytest
from benchmarks.semisynth import builder, generate, generate_v2

V1_LABELS = {
    "signature_mismatch", "timestamp_too_old", "auth_missing_or_expired", "insufficient_scope", "rate_limited",
    "handler_timeout", "payload_schema_changed", "wrong_endpoint", "duplicate_delivery", "handler_error",
    "needs_human",
}  # fmt: skip
LABELS = V1_LABELS - {"payload_schema_changed"}  # no v2 source unit carries a v1 payload contract
SOURCE_ROOT = Path("G:/datasets/p4")
GENERIC_DOC_URLS = {
    "https://docs.github.com/rest",
    "https://docs.github.com/rest/overview/rate-limits-for-the-rest-api",
}


@pytest.fixture(scope="module")
def cases() -> list[dict[str, Any]]:
    return builder.load_cases(builder.CASES_V2_FILE)


@pytest.fixture(scope="module")
def v1_cases() -> list[dict[str, Any]]:
    return builder.load_cases()


def _hook_units(cases: list[dict[str, Any]]) -> set[str]:
    """Every source unit a case touches, background traffic included."""
    units = {c["source"] for c in cases}
    for c in cases:
        for step in c["setup"]:
            if "gh_hook" in step:
                units.add(f"gh:{step['gh_hook']['event']}")
            if "stripe_hook" in step:
                ref = step["stripe_hook"]["payload_ref"]
                units.add(f"stripe:{ref.split(':', 1)[1]}")
                units.add(f"stripe-type:{step['stripe_hook']['type']}")
    return units


def test_size_labels_and_provenance(cases: list[dict[str, Any]]) -> None:
    counts = collections.Counter(c["label"] for c in cases)
    assert set(counts) == LABELS
    assert all(17 <= n <= 22 for n in counts.values()), counts
    assert 170 <= len(cases) <= 210
    assert [c["id"] for c in cases] == [f"s2-{i:04d}" for i in range(1, len(cases) + 1)]
    assert {c["split"] for c in cases} == {"heldout"}  # a pure held-out set
    assert {c["provenance"] for c in cases} == {"semi-synthetic"}
    assert {c["lang"] for c in cases} == {"en"}
    assert {c["dataset"] for c in cases} == {generate_v2.DATASET}
    assert {c["framing"] for c in cases} == {"delivery", "pasted", "customer_only"}
    assert {r for _, r, _ in generate_v2.RECIPES} <= {r for _, r, _ in generate.RECIPES}  # v1 labels only
    assert {r for r, _, _ in generate_v2.RECIPES} <= {r for r, _, _ in generate.RECIPES}  # v1 recipe names only
    assert len(builder.CASES_V2_FILE.read_bytes()) + len(builder.PAYLOADS_V2_FILE.read_bytes()) < 5_000_000


def test_no_source_unit_is_shared_with_v1(cases: list[dict[str, Any]], v1_cases: list[dict[str, Any]]) -> None:
    v1_payloads = json.loads(builder.PAYLOADS_FILE.read_text(encoding="utf-8"))
    v2_payloads = json.loads(builder.PAYLOADS_V2_FILE.read_text(encoding="utf-8"))
    assert not set(v1_payloads) & set(v2_payloads)
    assert not _hook_units(cases) & _hook_units(v1_cases)
    v1_units = generate_v2.v1_units(v1_cases, list(v1_payloads))
    assert not generate_v2.v1_units(cases, list(v2_payloads)) & v1_units
    # REST tags: a v1 tag can appear only inside a v1 pasted text, so compare the operation docs URLs as well
    v1_text = builder.CASES_FILE.read_text(encoding="utf-8")
    v2_text = builder.CASES_V2_FILE.read_text(encoding="utf-8")
    v2_docs = set(re.findall(r"https://docs\.github\.com/rest[^\s\"'\\]*", v2_text)) - GENERIC_DOC_URLS
    assert v2_docs and not {u for u in v2_docs if u in v1_text}
    assert not {t.split(":", 1)[1] for t in v1_units if t.startswith("ghapi:")} & set(generate_v2.GH_TAGS)
    v2_stripe_paths = set(re.findall(r"api\.stripe\.com(/v1/[A-Za-z0-9_/]+)", v2_text))
    assert v2_stripe_paths and not v2_stripe_paths & set(re.findall(r"api\.stripe\.com(/v1/[A-Za-z0-9_/]+)", v1_text))
    assert not set(generate_v2.GH_WRONG_PATHS) & set(generate.GH_WRONG_PATHS)
    assert not set(generate_v2.STRIPE_WRONG_PATHS) & set(generate.STRIPE_WRONG_PATHS)
    assert not set(generate_v2.PASTED_INTRO) & set(generate.PASTED_INTRO)
    assert not {t for ts in generate_v2.PASTED.values() for t in ts} & {
        t for ts in generate.PASTED.values() for t in ts
    }


def test_no_v1_wording_is_reused(cases: list[dict[str, Any]], v1_cases: list[dict[str, Any]]) -> None:
    v1_templates = [t for ts in generate.CUSTOMER.values() for t in ts] + generate.PASTED_INTRO
    v2_templates = [t for ts in generate_v2.CUSTOMER.values() for t in ts] + generate_v2.PASTED_INTRO
    assert not set(v1_templates) & set(v2_templates)
    v1_messages = {c["incident"]["customer_message"] for c in v1_cases}
    v2_messages = {c["incident"]["customer_message"] for c in cases}
    assert not v1_messages & v2_messages
    # no sentence-sized piece of a v1 template recurs in a v2 template, message or pasted text
    fragments = {p.strip(" .,;?") for t in v1_templates for p in re.split(r"\{[a-z]+\}", t)}
    fragments = {f for f in fragments if len(f) >= 20}
    v2_texts = v2_templates + sorted(v2_messages) + [c["incident"].get("pasted_text") or "" for c in cases]
    hits = sorted({f for f in fragments for text in v2_texts if f in text})
    assert not hits, hits
    # v1's pasted-text templates live in closures: compare the rendered texts line by line instead. Allowed: the
    # desk receiver's literal error bodies and GitHub's documented rate-limit header lines.
    receiver = {'{"error": "signature_mismatch"}', '{"error": "signature_timestamp_too_old"}'}
    v1_lines = {
        line.strip()
        for c in v1_cases
        for line in (c["incident"].get("pasted_text") or "").splitlines()
        if len(line.strip()) >= 12 and line.strip() not in receiver and not line.strip().startswith("x-ratelimit-")
    }
    v2_pasted = "\n".join(c["incident"].get("pasted_text") or "" for c in cases)
    reused = sorted(line for line in v1_lines if line in v2_pasted)
    assert not reused, reused


def test_customer_message_never_names_the_label(cases: list[dict[str, Any]]) -> None:
    templates = [t for ts in generate_v2.CUSTOMER.values() for t in ts] + generate_v2.PASTED_INTRO
    for text in templates + [c["incident"]["customer_message"] for c in cases]:
        low = text.lower()
        for label in V1_LABELS:
            assert label not in low and label.replace("_", " ") not in low, (text[:30], label)
    for c in cases:
        assert c["recipe"] not in c["incident"]["customer_message"].lower()


# ---------- build every case once ----------


async def _build_all(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from benchmarks.v1_adapter import close_case, mirror_delivery, receiver_records

    out = []
    for c in cases:
        app, incident, _ = await builder.build_case(c)
        try:
            out.append(
                {
                    "facts": builder.store_facts(app, incident.delivery_id),
                    "seen": json.dumps(
                        [mirror_delivery(app, incident), await receiver_records(app, incident)], ensure_ascii=False
                    ),
                }
            )
        finally:
            close_case(app)
    return out


@pytest.fixture(scope="module")
def built(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return asyncio.run(_build_all(cases))


def test_every_recipe_produces_its_fault(cases: list[dict[str, Any]], built: list[dict[str, Any]]) -> None:
    """Label validity: the store shows exactly the state the recipe is meant to produce."""
    for c, b in zip(cases, built, strict=True):
        assert c["expect"] or c["framing"] != "delivery", c["id"]
        for key, want in c["expect"].items():
            got = b["facts"].get(key)
            ok = str(got or "").startswith(want) if key == "job_error" else got == want
            assert ok, (c["id"], c["recipe"], key, want, got)
        if c["incident"]["delivery"] == "target":
            assert b["facts"], c["id"]


def test_no_case_metadata_reaches_an_engine(cases: list[dict[str, Any]], built: list[dict[str, Any]]) -> None:
    """Same leak scan as v1 over everything claude_v2 can be shown, plus the v2 dataset's own markers."""
    from desk.demo_api import TOKEN_EXPIRED, TOKEN_NO_SCOPE, TOKEN_VALID
    from desk.faults import ROTATED_OLD_SECRET

    fixed = [
        "semisynth", "semi-synthetic", generate.DATASET, generate_v2.DATASET, "frozen_v2", "heldout", "recipe",
        "x-desk-demo-fault", "injected", builder.WRONG_GITHUB_SECRET, ROTATED_OLD_SECRET, "whsec_eval_fixture_secret",
        "eval-fixture-secret", TOKEN_VALID, TOKEN_EXPIRED, TOKEN_NO_SCOPE, "payload_ref", "gh_hook", "stripe_hook",
        "gh_api", "ok_before", "octokit:", "stripe-fixture:", "ghapi:", "pasted:",
    ]  # fmt: skip
    for c, b in zip(cases, built, strict=True):
        seen = b["seen"].lower()
        hits = [n for n in [*fixed, c["id"], c["recipe"], c["source"]] if n.lower() in seen]
        assert not hits, (c["id"], hits)
        assert not re.search(r"\bs2-\d{4}\b", b["seen"]), c["id"]


@pytest.mark.skipif(not SOURCE_ROOT.exists(), reason="the downloaded source datasets are not on this machine")
def test_regeneration_is_byte_identical() -> None:
    cases_text, payloads_text = generate_v2.render(SOURCE_ROOT)
    assert cases_text == builder.CASES_V2_FILE.read_text(encoding="utf-8")
    assert payloads_text == builder.PAYLOADS_V2_FILE.read_text(encoding="utf-8")


@pytest.mark.skipif(not SOURCE_ROOT.exists(), reason="the downloaded source datasets are not on this machine")
def test_generate_check_flag_for_v2() -> None:
    assert generate.main(["--version", "v2", "--source", str(SOURCE_ROOT), "--check"]) == 0


# ---------- runner ----------


def test_runner_dataset_semisynth2() -> None:
    from benchmarks import run_benchmark

    assert run_benchmark.parse_args(["--dataset", "semisynth2"]).dataset == "semisynth2"
    with pytest.raises(SystemExit):
        run_benchmark.parse_args(["--dataset", "semisynth2", "--engines", "claude_v1_replay"])
    info = run_benchmark.dataset_info("semisynth2")
    assert info["dataset_name"] == "p4-semisynth-v2"
    assert info["cases_file"] == "backend/benchmarks/semisynth/frozen_v2/cases.jsonl"
    assert info["cases_sha256"] == builder.text_sha256(builder.CASES_V2_FILE)
    assert info["payloads_sha256"] == builder.text_sha256(builder.PAYLOADS_V2_FILE)
    assert run_benchmark.dataset_info("semisynth")["dataset_name"] == "p4-semisynth-v1"  # v1 unchanged
    assert len(run_benchmark.load_cases("semisynth2")) == len(builder.load_cases(builder.CASES_V2_FILE))


async def test_smoke_semisynth2_offline(clean_db: str, tmp_path: Path) -> None:
    from benchmarks import run_benchmark

    out = tmp_path / "ss2.json"
    code = await run_benchmark.main_async(
        [
            "--dataset", "semisynth2", "--engines", "offline,lookup", "--runs", "1", "--embedder", "fake",
            "--limit", "4", "--database-url", clean_db, "--out", str(out),
        ]
    )  # fmt: skip
    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["dataset_name"] == "p4-semisynth-v2"
    assert len(report["cases_sha256"]) == 64 and len(report["payloads_sha256"]) == 64
    assert len(report["rows"]) == 8
    cases = run_benchmark.load_cases("semisynth2")[:4]
    for row in report["rows"]:
        case = next(c for c in cases if c["id"] == row["case"])
        assert row["label"] == case["label"] and row["recipe"] == case["recipe"]
        assert row["error"] is None
