"""Contract Test: Full $0 Stage-0 vertical slice, 10x cold-snapshot determinism, and regression gate."""

from __future__ import annotations

from pathlib import Path

from primitiveforge.cli import evaluate_candidate_pair, run_stage0_vertical_slice
from primitiveforge.domain.contracts import (
    ExecutionGrant,
    SandboxBackend,
)
from primitiveforge.gate.verify import verify_candidate
from primitiveforge.loop.run import compile_task_card
from primitiveforge.seeds.transfer_world import (
    L0_ACTION_NAMES,
    PROTOCOL_VERSION,
    TRANSFER_ALLOWED_TABLES,
    TRANSFER_TASK_FAMILY,
    build_l0_manifest,
    build_stage0_candidates,
    default_stage0_task_params,
)
from primitiveforge.world.snapshots import create_transfer_world_snapshot


def test_stage0_full_vertical_slice_promotes_compose_rejects_dirty_and_rolls_back(
    tmp_path: Path,
) -> None:
    summary = run_stage0_vertical_slice(runtime_dir=tmp_path / "slice")

    assert summary["status"] == "PASS"
    assert summary["api_cost_usd"] == 0.0
    assert summary["dirty_candidate_rejected"] is True
    assert any("state_digest_mismatch" in r for r in summary["dirty_rejection_reasons"])
    assert summary["valid_compose_promoted"] is True
    assert summary["pinned_gen1_replay_passed"] is True
    assert summary["init_epoch"] == 1
    assert summary["promoted_epoch"] == 2
    assert summary["rollback_epoch"] == 3
    assert summary["final_epoch"] == 3
    assert summary["final_manifest_matches_l0"] is True
    assert "reconcile_and_transfer" in summary["gen1_selected_tools"]
    assert "reconcile_and_transfer" not in summary["restored_l0_selected_tools"]
    assert summary["release_event_count"] == 3


def test_ten_cold_snapshot_replays_are_100_percent_deterministic(tmp_path: Path) -> None:
    manifest = build_l0_manifest()
    params = default_stage0_task_params()
    _, valid_cand = build_stage0_candidates(params)
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )

    state_digests: set[str] = set()
    verdict_digests: set[str] = set()
    for run_idx in range(10):
        run_root = tmp_path / f"cold_{run_idx}"
        seed_db = run_root / "seed.sqlite3"
        snap_digest = create_transfer_world_snapshot(seed_db)
        task = compile_task_card(
            task_id="cold-determinism-task",
            family=TRANSFER_TASK_FAMILY,
            params=params,
            initial_snapshot_digest=snap_digest,
            protocol_version=PROTOCOL_VERSION,
            seed=42,
        )
        actual, expected, verdict = evaluate_candidate_pair(
            manifest=manifest,
            task=task,
            candidate=valid_cand,
            grant=grant,
            seed_db_path=seed_db,
            work_root=run_root / "work",
        )
        assert verdict.passed is True
        assert actual.state_digest == expected.state_digest
        state_digests.add(actual.state_digest)
        verdict_digests.add(verdict.digest)

    assert len(state_digests) == 1
    assert len(verdict_digests) == 1


def test_gate_blocks_any_pass_to_fail_regression_flip(tmp_path: Path) -> None:
    manifest = build_l0_manifest()
    params = default_stage0_task_params()
    _, valid_cand = build_stage0_candidates(params)
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )
    seed_db = tmp_path / "seed.sqlite3"
    snap_digest = create_transfer_world_snapshot(seed_db)
    task = compile_task_card(
        task_id="reg-check",
        family=TRANSFER_TASK_FAMILY,
        params=params,
        initial_snapshot_digest=snap_digest,
        protocol_version=PROTOCOL_VERSION,
        seed=42,
    )
    actual, expected, _ = evaluate_candidate_pair(
        manifest=manifest,
        task=task,
        candidate=valid_cand,
        grant=grant,
        seed_db_path=seed_db,
        work_root=tmp_path / "work",
    )
    verdict = verify_candidate(
        candidate=valid_cand,
        parent_manifest=manifest,
        task=task,
        grant=grant,
        actual=actual,
        expected=expected,
        regression_results={"legacy_case_1": (True, True), "legacy_case_2": (True, False)},
    )
    assert verdict.passed is False
    assert verdict.pass_to_fail_flips == ("legacy_case_2",)
    assert any("pass_to_fail_regression" in r for r in verdict.reasons)
