"""The frozen semi-synthetic benchmark (p4-semisynth-v1): shape, split, label validity and no leakage.

No engine runs here. Every case is built in a throwaway v1 app (SQLite only) and checked against its recipe's
expected store state; then everything an engine could see (the mirrored v2 delivery row and mirror rule v2's
receiver_records, which include the incident text) is scanned for case metadata.
"""

from __future__ import annotations

import asyncio
import collections
import json
import re
from pathlib import Path
from typing import Any

import pytest
from benchmarks.semisynth import builder, generate

LABELS = {
    "signature_mismatch", "timestamp_too_old", "auth_missing_or_expired", "insufficient_scope", "rate_limited",
    "handler_timeout", "payload_schema_changed", "wrong_endpoint", "duplicate_delivery", "handler_error",
    "needs_human",
}  # fmt: skip
SOURCE_ROOT = Path("G:/datasets/p4")


@pytest.fixture(scope="module")
def cases() -> list[dict[str, Any]]:
    return builder.load_cases()


def test_size_labels_and_provenance(cases: list[dict[str, Any]]) -> None:
    counts = collections.Counter(c["label"] for c in cases)
    assert set(counts) == LABELS
    assert all(25 <= n <= 32 for n in counts.values()), counts
    assert 280 <= len(cases) <= 320
    assert [c["id"] for c in cases] == [f"ss-{i:04d}" for i in range(1, len(cases) + 1)]  # opaque ids
    assert {c["provenance"] for c in cases} == {"semi-synthetic"}
    assert {c["lang"] for c in cases} == {"en"}
    assert {c["dataset"] for c in cases} == {generate.DATASET}
    assert {c["framing"] for c in cases} == {"delivery", "pasted", "customer_only"}
    assert len(builder.CASES_FILE.read_bytes()) + len(builder.PAYLOADS_FILE.read_bytes()) < 5_000_000


def test_split_is_by_source_and_balanced(cases: list[dict[str, Any]]) -> None:
    splits_of = collections.defaultdict(set)
    for c in cases:
        splits_of[c["source"]].add(c["split"])
    assert all(len(s) == 1 for s in splits_of.values()), "a source unit appears in both splits"
    dev = sum(c["split"] == "dev" for c in cases) / len(cases)
    assert 0.40 <= dev <= 0.50, dev
    for label in LABELS:
        assert {c["split"] for c in cases if c["label"] == label} == {"dev", "heldout"}, label
    by_split = collections.defaultdict(set)  # customer-message wording is split too
    for c in cases:
        if c["framing"] != "pasted":
            by_split[c["split"]].add(c["incident"]["customer_message"])
    assert not by_split["dev"] & by_split["heldout"]


def test_customer_message_never_names_the_label(cases: list[dict[str, Any]]) -> None:
    for c in cases:
        msg = (c["incident"].get("customer_message") or "").lower()
        for label in LABELS:
            assert label not in msg and label.replace("_", " ") not in msg, (c["id"], label)
        assert c["recipe"] not in msg


def test_apply_patch_and_stripe_envelope() -> None:
    doc = {"a": {"b": 1, "c": 2}, "d": 3}
    assert builder.apply_patch(doc, {"remove": ["a.b"], "rename": [["a.c", "z"]]}) == {"a": {"z": 2}, "d": 3}
    assert builder.apply_patch({"x": 1}, None) == {"x": 1}


async def test_unknown_step_kind_raises() -> None:
    import tempfile

    from desk.app import create_app  # v1, on sys.path via the builder
    from desk.config import load_settings
    from evals.run import eval_settings

    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(eval_settings(load_settings(env_file=None), str(Path(tmp) / "e.db"), "replay"))
        try:
            with pytest.raises(ValueError, match="exactly one"):
                await builder.build(app, [{"github": {"event": "ping"}}])  # v1's step name: not accepted here
        finally:
            app.state.db.conn.close()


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
    """Label validity: the store shows exactly the state the recipe is meant to produce (checked before freeze)."""
    for c, b in zip(cases, built, strict=True):
        for key, want in c["expect"].items():
            got = b["facts"].get(key)
            ok = str(got or "").startswith(want) if key == "job_error" else got == want
            assert ok, (c["id"], c["recipe"], key, want, got)
        if c["incident"]["delivery"] == "target":
            assert b["facts"], c["id"]


def test_no_case_metadata_reaches_an_engine(cases: list[dict[str, Any]], built: list[dict[str, Any]]) -> None:
    """Leak scan over everything claude_v2 can be shown (mirrored row + receiver_records, incident included)."""
    from desk.demo_api import TOKEN_EXPIRED, TOKEN_NO_SCOPE, TOKEN_VALID
    from desk.faults import ROTATED_OLD_SECRET

    fixed = [
        "semisynth", "semi-synthetic", generate.DATASET, "heldout", "recipe", "x-desk-demo-fault", "injected",
        builder.WRONG_GITHUB_SECRET, ROTATED_OLD_SECRET, "whsec_eval_fixture_secret", "eval-fixture-secret",
        TOKEN_VALID, TOKEN_EXPIRED, TOKEN_NO_SCOPE, "payload_ref", "gh_hook", "stripe_hook", "gh_api", "ok_before",
        "octokit:", "stripe-fixture:", "ghapi:", "pasted:",
    ]  # fmt: skip
    for c, b in zip(cases, built, strict=True):
        seen = b["seen"].lower()
        needles = [*fixed, c["id"], c["recipe"]]
        if c["source"] != "demo_api":  # "demo_api" is also a provider name in receiver_records
            needles.append(c["source"])
        hits = [n for n in needles if n.lower() in seen]
        assert not hits, (c["id"], hits)


def test_ids_in_records_are_not_case_ids(built: list[dict[str, Any]]) -> None:
    assert not any(re.search(r"ss-\d{4}", b["seen"]) for b in built)


@pytest.mark.skipif(not SOURCE_ROOT.exists(), reason="the downloaded source datasets are not on this machine")
def test_regeneration_is_byte_identical() -> None:
    cases_text, payloads_text = generate.render(SOURCE_ROOT)
    assert cases_text == builder.CASES_FILE.read_text(encoding="utf-8")
    assert payloads_text == builder.PAYLOADS_FILE.read_text(encoding="utf-8")
