"""Architecture Fitness Test 5: Blind evaluation provenance & canary leak prevention (ADR-007)."""

from __future__ import annotations

import json
from pathlib import Path

from primitiveforge.cli import run_stage0_vertical_slice

APPROVED_BLIND_SUMMARY_KEYS = frozenset(
    {
        "eval_split",
        "frozen_manifest_digest",
        "total_tasks",
        "solved_tasks",
        "pass_to_fail_count",
    }
)


def validate_blind_disclosure_payload(payload: dict[str, object]) -> list[str]:
    """Ensure blind disclosure exports only aggregate approved fields, never per-task traces."""
    errors: list[str] = []
    extra = sorted(set(payload.keys()) - APPROVED_BLIND_SUMMARY_KEYS)
    missing = sorted(APPROVED_BLIND_SUMMARY_KEYS - set(payload.keys()))
    if extra:
        errors.append(f"Disallowed fields in blind disclosure: {extra}")
    if missing:
        errors.append(f"Missing required fields in blind disclosure: {missing}")
    return errors


def test_eval_provenance_blocks_canary_leak_and_per_task_disclosure(tmp_path: Path) -> None:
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

    # Canary stored in blind vault MUST never appear anywhere in dev runtime artifacts or summary.
    assert canary not in json.dumps(summary)
    for artifact in dev_runtime.rglob("*"):
        if artifact.is_file():
            raw = artifact.read_bytes()
            assert canary.encode("utf-8") not in raw

    # Disclosure schema check blocks leaking per-task traces or task prompts.
    leaky_export = {
        "eval_split": "pilot-60",
        "frozen_manifest_digest": summary["gen1_manifest_digest"],
        "total_tasks": 60,
        "solved_tasks": 42,
        "pass_to_fail_count": 0,
        "per_task_traces": [{"task_id": "blind-001", "prompt": canary}],
    }
    assert validate_blind_disclosure_payload(leaky_export)

    clean_export = {
        "eval_split": "pilot-60",
        "frozen_manifest_digest": summary["gen1_manifest_digest"],
        "total_tasks": 60,
        "solved_tasks": 42,
        "pass_to_fail_count": 0,
    }
    assert validate_blind_disclosure_payload(clean_export) == []
