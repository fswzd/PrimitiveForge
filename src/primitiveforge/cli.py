"""Composition root and CLI entrypoint (the ONLY module allowed to wire peer packages)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import platform
import sys
import tempfile
from typing import Any

from primitiveforge.adapters.replay import (
    OfflineReplayAdapter,
    ReplayScript,
    build_evolved_manifest,
)
from primitiveforge.domain.contracts import (
    AdapterMode,
    CandidatePlan,
    ContractVerdict,
    ExecutionGrant,
    Observation,
    PlanStep,
    PromotionRequest,
    SandboxBackend,
    TaskCard,
    ToolManifest,
)
from primitiveforge.gate.verify import verify_candidate
from primitiveforge.ledger.sqlite import SqliteLedger
from primitiveforge.loop.run import run_single_evolution_cycle
from primitiveforge.router.select import select_tools
from primitiveforge.sandbox.interpreter import run_candidate_isolated
from primitiveforge.seeds.transfer_world import (
    L0_ACTION_NAMES,
    TRANSFER_ALLOWED_TABLES,
    TRANSFER_TASK_FAMILY,
    build_l0_manifest,
    build_stage0_candidates,
    default_stage0_task_params,
)
from primitiveforge.world.snapshots import (
    clone_snapshot,
    create_transfer_world_snapshot,
    diff_mutated_tables,
    observe_normalized_state,
    run_reference_isolated,
)


def evaluate_candidate_pair(
    *,
    manifest: ToolManifest,
    task: TaskCard,
    candidate: CandidatePlan,
    grant: ExecutionGrant,
    seed_db_path: Path,
    work_root: Path,
    check_idempotency: bool = True,
) -> tuple[Observation, Observation, ContractVerdict]:
    """Run candidate (copy A) and reference oracle (copy B) in separate OS processes, then gate."""
    cand_dir = work_root / f"cand_{candidate.candidate_id}"
    ref_dir = work_root / f"ref_{candidate.candidate_id}"
    cand_db = clone_snapshot(seed_db_path, cand_dir / "candidate_copy.sqlite3")
    before_state, _ = observe_normalized_state(cand_db)

    raw_cand = run_candidate_isolated(
        plan=candidate,
        manifest=manifest,
        grant=grant,
        candidate_db_path=cand_db,
        work_dir=cand_dir,
    )
    after_state, after_digest = observe_normalized_state(cand_db)
    actual_obs = Observation(
        ok=bool(raw_cand["ok"]),
        return_value=raw_cand.get("return_value"),
        error_type=raw_cand.get("error_type"),
        error_message=raw_cand.get("error_message"),
        normalized_state=after_state,
        state_digest=after_digest,
        mutated_tables=diff_mutated_tables(before_state, after_state),
        timed_out=bool(raw_cand.get("timed_out", False)),
    )

    idempotency_obs: Observation | None = None
    if check_idempotency and actual_obs.ok and not actual_obs.timed_out:
        replay_raw = run_candidate_isolated(
            plan=candidate,
            manifest=manifest,
            grant=grant,
            candidate_db_path=cand_db,
            work_dir=cand_dir / "idempotency_replay",
        )
        replay_state, replay_digest = observe_normalized_state(cand_db)
        idempotency_obs = Observation(
            ok=bool(replay_raw["ok"]),
            return_value=replay_raw.get("return_value"),
            error_type=replay_raw.get("error_type"),
            error_message=replay_raw.get("error_message"),
            normalized_state=replay_state,
            state_digest=replay_digest,
            mutated_tables=diff_mutated_tables(after_state, replay_state),
            timed_out=bool(replay_raw.get("timed_out", False)),
        )

    expected_obs = run_reference_isolated(
        task=task,
        seed_db_path=seed_db_path,
        work_dir=ref_dir,
        timeout_sec=grant.timeout_sec,
    )

    verdict = verify_candidate(
        candidate=candidate,
        parent_manifest=manifest,
        task=task,
        grant=grant,
        actual=actual_obs,
        expected=expected_obs,
        idempotency_replay=idempotency_obs,
    )
    return actual_obs, expected_obs, verdict


def run_stage0_vertical_slice(runtime_dir: Path | None = None) -> dict[str, Any]:
    """Execute the full $0 Stage-0 proof chain and return an auditable JSON summary."""
    managed_tmp = tempfile.TemporaryDirectory(prefix="pf_stage0_") if runtime_dir is None else None
    root = Path(managed_tmp.name) if managed_tmp is not None else Path(runtime_dir)
    root.mkdir(parents=True, exist_ok=True)
    try:
        ledger = SqliteLedger(root / "ledger.sqlite3", budget_cap_microusd=0)
        seed_db = root / "seed_world.sqlite3"
        snapshot_digest = create_transfer_world_snapshot(seed_db)

        l0 = build_l0_manifest()
        init_receipt = ledger.initialize_l0(l0, created_at="2026-12-11T00:00:00Z")

        params = default_stage0_task_params()
        dirty_cand, valid_cand = build_stage0_candidates(params)
        script = ReplayScript(
            gap_family=TRANSFER_TASK_FAMILY,
            gap_params=params,
            dirty_candidate=dirty_cand,
            valid_compose_candidate=valid_cand,
            pinned_replay_steps=valid_cand.steps,
        )
        adapter = OfflineReplayAdapter(script=script, mode=AdapterMode.OFFLINE_REPLAY)

        grant_dirty = ExecutionGrant(
            backend=SandboxBackend.CONSTRAINED_INTERPRETER,
            allowed_actions=(*L0_ACTION_NAMES, "fake_settled_noop"),
            allowed_write_tables=TRANSFER_ALLOWED_TABLES,
        )
        grant_valid = ExecutionGrant(
            backend=SandboxBackend.CONSTRAINED_INTERPRETER,
            allowed_actions=L0_ACTION_NAMES,
            allowed_write_tables=TRANSFER_ALLOWED_TABLES,
        )

        epoch_l0, active_l0 = ledger.get_active_state()
        outcome = run_single_evolution_cycle(
            manifest=active_l0,
            initial_snapshot_digest=snapshot_digest,
            grant_dirty=grant_dirty,
            grant_valid=grant_valid,
            gap_proposer=adapter,
            candidate_proposer=adapter,
            router_fn=select_tools,
            evaluator_fn=lambda m, t, c, g: evaluate_candidate_pair(
                manifest=m,
                task=t,
                candidate=c,
                grant=g,
                seed_db_path=seed_db,
                work_root=root / "eval",
            ),
        )

        if outcome.rejected_verdict.passed:
            raise RuntimeError("Stage-0 failure: dirty candidate unexpectedly passed gate")
        if not outcome.accepted_verdict.passed or outcome.accepted_candidate.proposed_tool is None:
            raise RuntimeError(
                f"Stage-0 failure: valid Compose candidate rejected: {outcome.accepted_verdict.reasons}"
            )

        evolved_manifest = build_evolved_manifest(
            active_l0, outcome.accepted_candidate.proposed_tool
        )
        promo_receipt = ledger.promote(
            PromotionRequest(
                request_id="stage0-promote-reconcile-and-transfer",
                expected_epoch=epoch_l0,
                parent_manifest_digest=active_l0.digest,
                new_manifest=evolved_manifest,
                verdict=outcome.accepted_verdict,
                created_at="2026-12-11T00:01:00Z",
            )
        )

        # Pin newly promoted generation and replay using the promoted Compose tool.
        epoch_gen1, active_gen1 = ledger.get_active_state()
        pinned_plan = adapter.solve_with_pinned_manifest(active_gen1, params)
        _, _, pinned_verdict = evaluate_candidate_pair(
            manifest=active_gen1,
            task=outcome.task,
            candidate=pinned_plan,
            grant=grant_valid,
            seed_db_path=seed_db,
            work_root=root / "pinned_replay",
        )
        if not pinned_verdict.passed:
            raise RuntimeError(f"Pinned Gen-1 replay failed: {pinned_verdict.reasons}")

        # Roll back atomically to frozen L0 and verify epoch incremented + manifest restored.
        rb_receipt = ledger.rollback(
            request_id="stage0-rollback-to-l0",
            expected_epoch=epoch_gen1,
            target_manifest_digest=l0.digest,
            created_at="2026-12-11T00:02:00Z",
        )
        final_epoch, final_manifest = ledger.get_active_state()
        _, l0_routing = select_tools(final_manifest, TRANSFER_TASK_FAMILY)
        _, gen1_routing = select_tools(active_gen1, TRANSFER_TASK_FAMILY)

        return {
            "status": "PASS",
            "api_cost_usd": 0.0,
            "snapshot_digest": snapshot_digest,
            "l0_manifest_digest": l0.digest,
            "gen1_manifest_digest": active_gen1.digest,
            "init_epoch": init_receipt.epoch,
            "promoted_epoch": promo_receipt.epoch,
            "rollback_epoch": rb_receipt.epoch,
            "final_epoch": final_epoch,
            "final_manifest_matches_l0": final_manifest.digest == l0.digest,
            "dirty_candidate_rejected": not outcome.rejected_verdict.passed,
            "dirty_rejection_reasons": list(outcome.rejected_verdict.reasons),
            "valid_compose_promoted": promo_receipt.manifest_digest == evolved_manifest.digest,
            "pinned_gen1_replay_passed": pinned_verdict.passed,
            "gen1_selected_tools": list(gen1_routing.selected_tool_ids),
            "restored_l0_selected_tools": list(l0_routing.selected_tool_ids),
            "release_event_count": len(ledger.list_release_events()),
        }
    finally:
        if managed_tmp is not None:
            managed_tmp.cleanup()


def cmd_preflight() -> int:
    info = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "recommended_acceptance_runtime": "WSL2 Ubuntu + Python 3.12",
        "stage0_live_api_blocked": True,
        "default_router_slots": 8,
    }
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return 0


def cmd_verify_stage0(runtime_dir: str | None) -> int:
    summary = run_stage0_vertical_slice(Path(runtime_dir) if runtime_dir else None)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def cmd_replay(runtime_dir: str) -> int:
    root = Path(runtime_dir)
    ledger = SqliteLedger(root / "ledger.sqlite3")
    epoch, manifest = ledger.get_active_state()
    print(
        json.dumps(
            {
                "epoch": epoch,
                "generation": manifest.generation,
                "manifest_digest": manifest.digest,
                "tools": [t.tool_id for t in manifest.tools],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_diff(runtime_dir: str) -> int:
    root = Path(runtime_dir)
    ledger = SqliteLedger(root / "ledger.sqlite3")
    print(json.dumps({"release_events": ledger.list_release_events()}, indent=2, ensure_ascii=False))
    return 0


def cmd_rollback(runtime_dir: str, target_digest: str, request_id: str) -> int:
    root = Path(runtime_dir)
    ledger = SqliteLedger(root / "ledger.sqlite3")
    epoch, _ = ledger.get_active_state()
    receipt = ledger.rollback(
        request_id=request_id,
        expected_epoch=epoch,
        target_manifest_digest=target_digest,
        created_at="manual-rollback",
    )
    print(
        json.dumps(
            {
                "request_id": receipt.request_id,
                "epoch": receipt.epoch,
                "manifest_digest": receipt.manifest_digest,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="primitiveforge")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("preflight", help="Check runtime environment and Stage-0 safety posture")

    p_verify = sub.add_parser("verify-stage0", help="Run full $0 Stage-0 vertical slice proof")
    p_verify.add_argument("--runtime-dir", default=None)

    p_replay = sub.add_parser("replay", help="Inspect pinned active manifest in a runtime ledger")
    p_replay.add_argument("--runtime-dir", required=True)

    p_diff = sub.add_parser("diff", help="Show append-only release events and version history")
    p_diff.add_argument("--runtime-dir", required=True)

    p_rb = sub.add_parser("rollback", help="Atomically roll back active manifest pointer")
    p_rb.add_argument("--runtime-dir", required=True)
    p_rb.add_argument("--target-digest", required=True)
    p_rb.add_argument("--request-id", required=True)

    args = parser.parse_args(argv)
    if args.command == "preflight":
        return cmd_preflight()
    if args.command == "verify-stage0":
        return cmd_verify_stage0(args.runtime_dir)
    if args.command == "replay":
        return cmd_replay(args.runtime_dir)
    if args.command == "diff":
        return cmd_diff(args.runtime_dir)
    if args.command == "rollback":
        return cmd_rollback(args.runtime_dir, args.target_digest, args.request_id)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
