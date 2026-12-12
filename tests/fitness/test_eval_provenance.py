"""Architecture Fitness Test 5: Blind evaluation provenance, McNemar exactness, & disclosure."""

from __future__ import annotations

import json
from pathlib import Path

from primitiveforge.cli import run_stage0_vertical_slice
from primitiveforge.gate.verify import (
    exact_mcnemar_p_value,
    validate_blind_disclosure_v2,
)


def test_exact_mcnemar_flip_p_values_match_binomial_ground_truth() -> None:
    import pytest

    assert exact_mcnemar_p_value(0, 0) == 1.0
    assert abs(exact_mcnemar_p_value(6, 0) - 0.03125) < 1e-12
    assert abs(exact_mcnemar_p_value(0, 6) - 0.03125) < 1e-12
    assert abs(exact_mcnemar_p_value(7, 1) - 0.0703125) < 1e-12
    assert abs(exact_mcnemar_p_value(12, 6) - 0.237884521484375) < 1e-12
    # Large-n log-space stability & DoS upper bound checks (P1-05 / P2-2)
    assert exact_mcnemar_p_value(500, 500) == 1.0
    assert exact_mcnemar_p_value(2000, 1000) < 1e-10
    with pytest.raises(ValueError):
        exact_mcnemar_p_value(60_000, 60_000)


def test_eval_provenance_blocks_canary_leak_small_strata_and_count_mismatch(
    tmp_path: Path,
) -> None:
    blind_dir = tmp_path / "blind_vault"
    blind_dir.mkdir()
    canary = "PF_BLIND_CANARY_9F3A7C1D"
    (blind_dir / "sealed_tasks.json").write_text(
        json.dumps({"task_id": "blind-001", "canary": canary}),
        encoding="utf-8",
    )

    dev_runtime = tmp_path / "dev_runtime"
    summary = run_stage0_vertical_slice(runtime_dir=dev_runtime)
    assert summary["status"] == "PASS"

    assert canary not in json.dumps(summary)
    for artifact in dev_runtime.rglob("*"):
        if artifact.is_file():
            assert canary.encode("utf-8") not in artifact.read_bytes()

    clean_export = {
        "schema_version": "pf-blind-v2",
        "eval_split": "pilot-60",
        "frozen_manifest_digest": summary["gen1_manifest_digest"],
        "baseline_manifest_digest": summary["l0_manifest_digest"],
        "total_tasks": 60,
        "both_pass": 30,
        "both_fail": 24,
        "baseline_fail_candidate_pass": 6,
        "baseline_pass_candidate_fail": 0,
        "net_gain": 6 / 60,
        "exact_mcnemar_p": exact_mcnemar_p_value(6, 0),
        "pass_to_fail_count": 0,
        "strata": [
            {"name": "family_a", "n": 30, "both_pass": 15, "both_fail": 12, "b": 3, "c": 0},
            {"name": "family_b", "n": 30, "both_pass": 15, "both_fail": 12, "b": 3, "c": 0},
        ],
    }
    assert validate_blind_disclosure_v2(clean_export) == []

    # 1. Per-task trace leakage rejected.
    leaky = dict(clean_export, per_task_traces=[{"task_id": "blind-001", "prompt": canary}])
    assert validate_blind_disclosure_v2(leaky)

    # 2. Small stratum (< 5) rejected.
    small_stratum = dict(
        clean_export,
        strata=[
            {"name": "tiny", "n": 3, "both_pass": 2, "both_fail": 1, "b": 0, "c": 0},
            {"name": "rest", "n": 57, "both_pass": 28, "both_fail": 23, "b": 6, "c": 0},
        ],
    )
    assert any("min_stratum_size" in e for e in validate_blind_disclosure_v2(small_stratum))

    # 3. Strata sum mismatch rejected.
    bad_sum = dict(
        clean_export,
        strata=[{"name": "only_half", "n": 30, "both_pass": 15, "both_fail": 12, "b": 3, "c": 0}],
    )
    assert any("Strata total" in e for e in validate_blind_disclosure_v2(bad_sum))

    # 4. P1-05: Nested forbidden key inside a stratum dict rejected!
    nested_leak = dict(
        clean_export,
        strata=[
            {"name": "family_a", "n": 30, "both_pass": 15, "both_fail": 12, "b": 3, "c": 0, "trace": [canary]},
            {"name": "family_b", "n": 30, "both_pass": 15, "both_fail": 12, "b": 3, "c": 0},
        ],
    )
    nested_errs = validate_blind_disclosure_v2(nested_leak)
    assert nested_errs and any("trace" in e for e in nested_errs)

    # 5. P1-05: Cell-level reconciliation mismatch (both_pass doesn't match strata sum) rejected!
    cell_mismatch = dict(
        clean_export,
        strata=[
            {"name": "family_a", "n": 30, "both_pass": 14, "both_fail": 13, "b": 3, "c": 0},
            {"name": "family_b", "n": 30, "both_pass": 15, "both_fail": 12, "b": 3, "c": 0},
        ],
    )
    assert any("Strata cell sums" in e for e in validate_blind_disclosure_v2(cell_mismatch))

    # 6. P1-05: Wrong net_gain, wrong pass_to_fail_count, empty strata, bool-as-int, & nested metadata leak rejected!
    assert any("net_gain" in e for e in validate_blind_disclosure_v2(dict(clean_export, net_gain=0.99)))
    assert any("pass_to_fail_count" in e for e in validate_blind_disclosure_v2(dict(clean_export, pass_to_fail_count=5)))
    assert any("non-empty" in e for e in validate_blind_disclosure_v2(dict(clean_export, strata=[])))
    assert any("non-negative integer" in e for e in validate_blind_disclosure_v2(dict(clean_export, both_pass=True)))
    meta_leak = dict(clean_export, schema_version={"trace": [canary]})
    assert any("Metadata field 'schema_version'" in e for e in validate_blind_disclosure_v2(meta_leak))
