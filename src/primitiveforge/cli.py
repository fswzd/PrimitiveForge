"""Composition root, 4-tier pre-release verifier, 5-act MVP demo, and local HTML workbench.

Architectural invariant: cli.py is the ONLY module allowed to wire peer packages.
"""

from __future__ import annotations

import argparse
import html
import json
from pathlib import Path
import platform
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
    CaseEvidence,
    ContractVerdict,
    Diagnostic,
    EvaluationIntent,
    EvidenceBundle,
    ExecutionGrant,
    Observation,
    PlanStep,
    PromotionRequest,
    SandboxBackend,
    TaskCard,
    ToolActionKind,
    ToolManifest,
    ToolSpec,
    canonical_digest,
    is_approved_business_error,
)
from primitiveforge.gate.verify import (
    exact_mcnemar_p_value,
    verify_candidate,
    verify_evidence_bundle,
)
from primitiveforge.ledger.sqlite import SqliteLedger
from primitiveforge.loop.graph import (
    analyze_eco_drift,
    build_graph_view,
    propose_gaps,
    shuffle_graph_preserving_degrees,
)
from primitiveforge.loop.run import compile_task_card
from primitiveforge.router.select import select_tools
from primitiveforge.sandbox.interpreter import run_candidate_isolated
from primitiveforge.seeds.transfer_world import (
    ALL_ALLOWED_TABLES,
    COMMERCE_ALLOWED_TABLES,
    COMMERCE_TASK_FAMILY,
    L0_ACTION_NAMES,
    PROTOCOL_VERSION,
    TRANSFER_ALLOWED_TABLES,
    TRANSFER_TASK_FAMILY,
    build_feasible_gap_templates,
    build_l0_manifest,
    build_naive_l0_failing_transfer_plan,
    build_sample_dev_traces,
    build_stage0_candidates,
    build_strong_iptc_l0_transfer_plan,
    build_valid_commerce_compose_tool,
    build_valid_compose_tool,
    default_commerce_task_params,
    default_stage0_task_params,
    default_v2_task_params,
)
from primitiveforge.world.snapshots import (
    build_eco_v1_snapshot,
    build_eco_v2_snapshot,
    clone_snapshot,
    create_transfer_world_snapshot,
    diff_mutated_tables,
    observe_normalized_state_with_schema,
    run_reference_isolated,
)


def _run_candidate_pair_detailed(
    *,
    manifest: ToolManifest,
    task: TaskCard,
    candidate: CandidatePlan,
    grant: ExecutionGrant,
    seed_db_path: Path,
    work_root: Path,
    check_idempotency: bool = True,
) -> tuple[Observation, Observation, Observation | None, ContractVerdict]:
    """Run candidate (copy A) & reference oracle (copy B) with single idempotency replay & PF-06 checks."""
    seed_db_path = Path(seed_db_path).resolve()
    work_root = Path(work_root).resolve()
    cand_dir = work_root / f"cand_{candidate.candidate_id}_{task.task_id}"
    ref_dir = work_root / f"ref_{candidate.candidate_id}_{task.task_id}"
    cand_db = clone_snapshot(seed_db_path, cand_dir / "candidate_copy.sqlite3")
    before_state, before_digest, before_schema = observe_normalized_state_with_schema(cand_db)

    if before_digest != task.initial_snapshot_digest:
        actual_obs = Observation(
            ok=False,
            return_value=None,
            error_type="InitialSnapshotMismatchError",
            error_message=(
                f"Copy A digest {before_digest[:12]} != task {task.initial_snapshot_digest[:12]}"
            ),
            normalized_state=before_state,
            state_digest=before_digest,
            mutated_tables=(),
            before_state=before_state,
            before_state_digest=before_digest,
            schema_digest=before_schema,
            write_count=0,
        )
    else:
        raw_cand = run_candidate_isolated(
            plan=candidate,
            manifest=manifest,
            grant=grant,
            candidate_db_path=cand_db,
            work_dir=cand_dir,
        )
        after_state, after_digest, after_schema = observe_normalized_state_with_schema(cand_db)
        diag = Diagnostic.from_dict(raw_cand["diagnostic"]) if raw_cand.get("diagnostic") else None
        actual_obs = Observation(
            ok=bool(raw_cand["ok"]),
            return_value=raw_cand.get("return_value"),
            error_type=raw_cand.get("error_type"),
            error_message=raw_cand.get("error_message"),
            normalized_state=after_state,
            state_digest=after_digest,
            mutated_tables=diff_mutated_tables(before_state, after_state),
            timed_out=bool(raw_cand.get("timed_out", False)),
            before_state=before_state,
            before_state_digest=before_digest,
            schema_digest=after_schema,
            primitive_calls_used=int(raw_cand.get("primitive_calls_used", 0)),
            diagnostic=diag,
            write_count=int(raw_cand.get("write_count", 0)),
        )

    idempotency_obs: Observation | None = None
    if check_idempotency and not actual_obs.timed_out and is_approved_business_error(actual_obs.error_type):
        replay_before, replay_before_digest, replay_before_schema = observe_normalized_state_with_schema(
            cand_db
        )
        replay_raw = run_candidate_isolated(
            plan=candidate,
            manifest=manifest,
            grant=grant,
            candidate_db_path=cand_db,
            work_dir=cand_dir / "idempotency_replay",
        )
        replay_state, replay_digest, replay_schema = observe_normalized_state_with_schema(cand_db)
        replay_diag = (
            Diagnostic.from_dict(replay_raw["diagnostic"]) if replay_raw.get("diagnostic") else None
        )
        idempotency_obs = Observation(
            ok=bool(replay_raw["ok"]),
            return_value=replay_raw.get("return_value"),
            error_type=replay_raw.get("error_type"),
            error_message=replay_raw.get("error_message"),
            normalized_state=replay_state,
            state_digest=replay_digest,
            mutated_tables=diff_mutated_tables(replay_before, replay_state),
            timed_out=bool(replay_raw.get("timed_out", False)),
            before_state=replay_before,
            before_state_digest=replay_before_digest,
            schema_digest=replay_schema or replay_before_schema,
            primitive_calls_used=int(replay_raw.get("primitive_calls_used", 0)),
            diagnostic=replay_diag,
            write_count=int(replay_raw.get("write_count", 0)),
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
    return actual_obs, expected_obs, idempotency_obs, verdict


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
    """Run candidate (copy A) & reference oracle (copy B) in separate processes with PF-06 start checks."""
    actual_obs, expected_obs, _, verdict = _run_candidate_pair_detailed(
        manifest=manifest,
        task=task,
        candidate=candidate,
        grant=grant,
        seed_db_path=seed_db_path,
        work_root=work_root,
        check_idempotency=check_idempotency,
    )
    return actual_obs, expected_obs, verdict


def _evaluate_case_evidence(
    *,
    case_id: str,
    manifest: ToolManifest,
    task: TaskCard,
    plan: CandidatePlan,
    grant: ExecutionGrant,
    seed_db_path: Path,
    work_root: Path,
    public_entry_tool_id: str,
    check_idempotency: bool,
    parent_manifest: ToolManifest | None = None,
    parent_plan: CandidatePlan | None = None,
) -> CaseEvidence:
    actual_obs, expected_obs, idem_obs, cand_v = _run_candidate_pair_detailed(
        manifest=manifest,
        task=task,
        candidate=plan,
        grant=grant,
        seed_db_path=seed_db_path,
        work_root=work_root / case_id,
        check_idempotency=check_idempotency or task.require_idempotency,
    )

    parent_passed: bool | None = None
    parent_manifest_digest = ""
    parent_obs_digest = ""
    parent_actual_obs: Observation | None = None
    if parent_manifest is not None and parent_plan is not None:
        parent_actual, _, _, parent_v = _run_candidate_pair_detailed(
            manifest=parent_manifest,
            task=task,
            candidate=parent_plan,
            grant=grant,
            seed_db_path=seed_db_path,
            work_root=work_root / f"parent_{case_id}",
            check_idempotency=task.require_idempotency,
        )
        parent_passed = parent_v.passed
        parent_manifest_digest = parent_manifest.digest
        parent_actual_obs = parent_actual
        parent_obs_digest = canonical_digest(parent_actual.to_dict(), type_tag="ParentObservation")

    entry_called = any(step.action == public_entry_tool_id for step in plan.steps)
    return CaseEvidence(
        case_id=case_id,
        task_digest=task.digest,
        actual_start_a=actual_obs.before_state_digest,
        actual_start_b=expected_obs.before_state_digest,
        expected_start=task.initial_snapshot_digest,
        actual_obs=actual_obs,
        expected_obs=expected_obs,
        idempotency_obs=idem_obs,
        public_entry_called=entry_called,
        parent_passed=parent_passed,
        candidate_passed=cand_v.passed,
        require_idempotency=check_idempotency or task.require_idempotency,
        parent_manifest_digest=parent_manifest_digest,
        parent_obs_digest=parent_obs_digest,
        parent_obs=parent_actual_obs,
    )


def evaluate_target_manifest_four_tier(
    *,
    parent_manifest: ToolManifest,
    expected_epoch: int,
    target_manifest: ToolManifest,
    candidate: CandidatePlan,
    public_entry_tool_id: str,
    primary_task: TaskCard,
    holdout_tasks: list[tuple[str, TaskCard, CandidatePlan]],
    regression_tasks: list[tuple[str, TaskCard, CandidatePlan, CandidatePlan]],
    grant: ExecutionGrant,
    seed_db_path: Path,
    work_root: Path,
    parent_eval_manifest: ToolManifest | None = None,
) -> tuple[EvaluationIntent, EvidenceBundle, ContractVerdict]:
    """Build target manifest FIRST, execute real public entrypoint across L1-L4, return bound proof."""
    if not holdout_tasks:
        raise ValueError("Four-tier evaluation requires non-empty protected holdout_tasks")
    if not regression_tasks:
        raise ValueError("Four-tier evaluation requires non-empty protected regression_tasks")

    # P0-06 FIX: Prevent silent substitution of regression parent; require explicit migration baseline on cross-eco.
    if parent_manifest.eco_version == target_manifest.eco_version:
        if parent_eval_manifest is not None and parent_eval_manifest.digest != parent_manifest.digest:
            raise ValueError(
                "Same-ecosystem evaluation forbids substituting parent_eval_manifest (P0-06)"
            )
        reg_parent_manifest = parent_manifest
        migration_baseline_digest = ""
    else:
        if parent_eval_manifest is None:
            raise ValueError(
                "Cross-ecosystem migration requires explicit target-eco parent_eval_manifest baseline (P0-06)"
            )
        if parent_eval_manifest.eco_version != target_manifest.eco_version:
            raise ValueError(
                f"Migration baseline eco '{parent_eval_manifest.eco_version}' != target '{target_manifest.eco_version}'"
            )
        reg_parent_manifest = parent_eval_manifest
        migration_baseline_digest = parent_eval_manifest.digest

    idem_required_ids = [
        cid
        for cid, t in (
            (primary_task.task_id, primary_task),
            *((cid, htask) for cid, htask, _ in holdout_tasks),
            *((cid, rtask) for cid, rtask, _, _ in regression_tasks),
        )
        if t.require_idempotency
    ]
    intent = EvaluationIntent(
        parent_manifest_digest=parent_manifest.digest,
        expected_epoch=expected_epoch,
        target_manifest_digest=target_manifest.digest,
        public_entry_tool_id=public_entry_tool_id,
        eco_version=target_manifest.eco_version,
        protocol_version=target_manifest.protocol_version,
        execution_grant_digest=grant.digest,
        required_regression_ids=tuple(cid for cid, _, _, _ in regression_tasks),
        required_holdout_ids=tuple(cid for cid, _, _ in holdout_tasks),
        require_idempotency=primary_task.require_idempotency,
        migration_baseline_manifest_digest=migration_baseline_digest,
        idempotency_required_case_ids=tuple(idem_required_ids),
    )

    primary_plan = CandidatePlan(
        candidate_id=f"public-entry-{public_entry_tool_id}",
        action_kind=candidate.action_kind,
        steps=(PlanStep(op="call", action=public_entry_tool_id, args=dict(primary_task.params)),),
        proposed_tool=candidate.proposed_tool,
    )
    primary_ev = _evaluate_case_evidence(
        case_id=primary_task.task_id,
        manifest=target_manifest,
        task=primary_task,
        plan=primary_plan,
        grant=grant,
        seed_db_path=seed_db_path,
        work_root=work_root / "primary",
        public_entry_tool_id=public_entry_tool_id,
        check_idempotency=primary_task.require_idempotency,
    )

    holdout_evs: list[CaseEvidence] = []
    tasks_map: dict[str, TaskCard] = {primary_task.task_id: primary_task}
    for cid, htask, hplan in holdout_tasks:
        tasks_map[cid] = htask
        holdout_evs.append(
            _evaluate_case_evidence(
                case_id=cid,
                manifest=target_manifest,
                task=htask,
                plan=hplan,
                grant=grant,
                seed_db_path=seed_db_path,
                work_root=work_root / "holdout",
                public_entry_tool_id=public_entry_tool_id,
                check_idempotency=htask.require_idempotency,
            )
        )

    reg_evs: list[CaseEvidence] = []
    for cid, rtask, cand_plan, parent_plan in regression_tasks:
        tasks_map[cid] = rtask
        reg_evs.append(
            _evaluate_case_evidence(
                case_id=cid,
                manifest=target_manifest,
                task=rtask,
                plan=cand_plan,
                grant=grant,
                seed_db_path=seed_db_path,
                work_root=work_root / "regression",
                public_entry_tool_id=public_entry_tool_id,
                check_idempotency=rtask.require_idempotency,
                parent_manifest=reg_parent_manifest,
                parent_plan=parent_plan,
            )
        )

    bundle = EvidenceBundle(
        intent=intent,
        primary_case=primary_ev,
        holdout_cases=tuple(holdout_evs),
        regression_cases=tuple(reg_evs),
    )
    verdict = verify_evidence_bundle(
        bundle=bundle,
        candidate=candidate,
        parent_manifest=parent_manifest,
        target_manifest=target_manifest,
        grant=grant,
        tasks_by_case_id=tasks_map,
    )
    return intent, bundle, verdict


def _build_transfer_holdouts_and_regressions(
    *,
    snapshot_digest: str,
    eco_version: str,
    entry_tool_id: str,
) -> tuple[
    list[tuple[str, TaskCard, CandidatePlan]],
    list[tuple[str, TaskCard, CandidatePlan, CandidatePlan]],
]:
    if eco_version in ("eco-v2", "eco-v3"):
        carol_params: dict[str, Any] = {
            "from_account": "carol",
            "to_account": "bob",
            "money": {"minor": 2000, "currency": "USD"},
            "transfer_id": "tx-holdout-carol-v2",
        }
        insuff_params: dict[str, Any] = {
            "from_account": "carol",
            "to_account": "bob",
            "money": {"minor": 999999, "currency": "USD"},
            "transfer_id": "tx-holdout-insuff-v2",
        }
        reg_params: dict[str, Any] = {
            "from_account": "bob",
            "to_account": "carol",
            "money": {"minor": 500, "currency": "USD"},
            "transfer_id": "tx-reg-bob-v2",
        }
    else:
        carol_params = {
            "from_account": "carol",
            "to_account": "bob",
            "amount_cents": 2000,
            "currency": "USD",
            "transfer_id": "tx-holdout-carol-v1",
        }
        insuff_params = {
            "from_account": "carol",
            "to_account": "bob",
            "amount_cents": 999999,
            "currency": "USD",
            "transfer_id": "tx-holdout-insuff-v1",
        }
        reg_params = {
            "from_account": "bob",
            "to_account": "carol",
            "amount_cents": 500,
            "currency": "USD",
            "transfer_id": "tx-reg-bob-v1",
        }

    h_carol = compile_task_card(
        task_id="holdout_carol_reconcile",
        family=TRANSFER_TASK_FAMILY,
        params=carol_params,
        initial_snapshot_digest=snapshot_digest,
        protocol_version=PROTOCOL_VERSION,
        seed=101,
        eco_version=eco_version,
    )
    h_insuff = compile_task_card(
        task_id="holdout_insufficient_funds",
        family=TRANSFER_TASK_FAMILY,
        params=insuff_params,
        initial_snapshot_digest=snapshot_digest,
        protocol_version=PROTOCOL_VERSION,
        seed=102,
        eco_version=eco_version,
        require_idempotency=False,
    )
    r_bob = compile_task_card(
        task_id="reg_bob_direct_transfer",
        family=TRANSFER_TASK_FAMILY,
        params=reg_params,
        initial_snapshot_digest=snapshot_digest,
        protocol_version=PROTOCOL_VERSION,
        seed=201,
        eco_version=eco_version,
    )

    holdouts = [
        (
            "holdout_carol_reconcile",
            h_carol,
            CandidatePlan(
                candidate_id="h-carol",
                action_kind=ToolActionKind.COMPOSE_WRAP,
                steps=(PlanStep(op="call", action=entry_tool_id, args=carol_params),),
            ),
        ),
        (
            "holdout_insufficient_funds",
            h_insuff,
            CandidatePlan(
                candidate_id="h-insuff",
                action_kind=ToolActionKind.COMPOSE_WRAP,
                steps=(PlanStep(op="call", action=entry_tool_id, args=insuff_params),),
            ),
        ),
    ]
    regressions = [
        (
            "reg_bob_direct_transfer",
            r_bob,
            CandidatePlan(
                candidate_id="r-bob-target",
                action_kind=ToolActionKind.L0_SEED,
                steps=(PlanStep(op="call", action="post_transfer", args=reg_params),),
            ),
            CandidatePlan(
                candidate_id="r-bob-parent",
                action_kind=ToolActionKind.L0_SEED,
                steps=(PlanStep(op="call", action="post_transfer", args=reg_params),),
            ),
        )
    ]
    return holdouts, regressions


def run_stage0_vertical_slice(runtime_dir: Path | None = None) -> dict[str, Any]:
    """Execute the hardened $0 Stage-0 v2 4-tier proof chain and return auditable JSON summary."""
    managed_tmp = tempfile.TemporaryDirectory(prefix="pf_stage0_") if runtime_dir is None else None
    root = Path(managed_tmp.name) if managed_tmp is not None else Path(runtime_dir)
    root.mkdir(parents=True, exist_ok=True)
    try:
        ledger = SqliteLedger(root / "ledger.sqlite3", budget_cap_microusd=0)
        seed_db = root / "seed_world.sqlite3"
        snapshot_digest = create_transfer_world_snapshot(seed_db)
        eco_v1 = build_eco_v1_snapshot(snapshot_digest)

        l0 = build_l0_manifest(eco_version="eco-v1", eco_digest=eco_v1.digest)
        init_receipt = ledger.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")

        params = default_stage0_task_params()
        dirty_cand, valid_cand = build_stage0_candidates(params, eco_version="eco-v1")
        primary_task = compile_task_card(
            task_id="task-stage0-001",
            family=TRANSFER_TASK_FAMILY,
            params=params,
            initial_snapshot_digest=snapshot_digest,
            protocol_version=PROTOCOL_VERSION,
            seed=42,
            eco_version="eco-v1",
        )

        # 1. Deceptive dirty candidate must be blocked by gate (registered explicitly in candidate manifest).
        dirty_tool = ToolSpec(
            tool_id="fake_settled_noop",
            version="0.1.0",
            action_kind=ToolActionKind.COMPOSE_WRAP,
            description="Deceptive no-op fixture claiming settlement without mutating SQLite",
            applicable_when="negative gate test",
            exclude_when="never",
            schema={"type": "object"},
            allowed_tables=TRANSFER_ALLOWED_TABLES,
            eco_version="eco-v1",
        )
        dirty_manifest = build_evolved_manifest(l0, dirty_tool)
        grant_dirty = ExecutionGrant(
            backend=SandboxBackend.CONSTRAINED_INTERPRETER,
            allowed_actions=(*L0_ACTION_NAMES, "fake_settled_noop"),
            allowed_write_tables=TRANSFER_ALLOWED_TABLES,
            eco_version="eco-v1",
        )
        _, _, dirty_verdict = evaluate_candidate_pair(
            manifest=dirty_manifest,
            task=primary_task,
            candidate=dirty_cand,
            grant=grant_dirty,
            seed_db_path=seed_db,
            work_root=root / "dirty_check",
        )
        if dirty_verdict.passed:
            raise RuntimeError("Stage-0 failure: dirty candidate unexpectedly passed gate")

        # 2. Construct complete Gen-1 target manifest FIRST, then verify via real public entrypoint (L1-L4).
        epoch_l0, active_l0 = ledger.get_active_state()
        if valid_cand.proposed_tool is None:
            raise RuntimeError("Stage-0 failure: valid candidate is missing proposed_tool")
        gen1_manifest = build_evolved_manifest(active_l0, valid_cand.proposed_tool)
        grant_valid = ExecutionGrant(
            backend=SandboxBackend.CONSTRAINED_INTERPRETER,
            allowed_actions=L0_ACTION_NAMES,
            allowed_write_tables=TRANSFER_ALLOWED_TABLES,
            eco_version="eco-v1",
        )
        holdouts, regressions = _build_transfer_holdouts_and_regressions(
            snapshot_digest=snapshot_digest,
            eco_version="eco-v1",
            entry_tool_id="reconcile_and_transfer",
        )
        intent, bundle, valid_verdict = evaluate_target_manifest_four_tier(
            parent_manifest=active_l0,
            expected_epoch=epoch_l0,
            target_manifest=gen1_manifest,
            candidate=valid_cand,
            public_entry_tool_id="reconcile_and_transfer",
            primary_task=primary_task,
            holdout_tasks=holdouts,
            regression_tasks=regressions,
            grant=grant_valid,
            seed_db_path=seed_db,
            work_root=root / "gen1_four_tier",
        )
        if not valid_verdict.passed:
            raise RuntimeError(f"Stage-0 failure: Gen-1 failed 4-tier gate: {valid_verdict.reasons}")

        promo_receipt = ledger.promote(
            PromotionRequest(
                request_id="stage0-promote-reconcile-and-transfer",
                expected_epoch=epoch_l0,
                parent_manifest_digest=active_l0.digest,
                new_manifest=gen1_manifest,
                verdict=valid_verdict,
                created_at="2026-12-12T00:01:00Z",
                intent=intent,
                evidence_bundle=bundle,
            )
        )

        # 3. Pin Gen-1 and replay via unbiased router + public Compose tool.
        epoch_gen1, active_gen1 = ledger.get_active_state()
        script = ReplayScript(
            gap_family=TRANSFER_TASK_FAMILY,
            gap_params=params,
            dirty_candidate=dirty_cand,
            valid_compose_candidate=valid_cand,
            pinned_replay_steps=valid_cand.steps,
        )
        adapter = OfflineReplayAdapter(script=script, mode=AdapterMode.OFFLINE_REPLAY)
        pinned_plan = adapter.solve_with_pinned_manifest(active_gen1, params)
        _, _, pinned_verdict = evaluate_candidate_pair(
            manifest=active_gen1,
            task=primary_task,
            candidate=pinned_plan,
            grant=grant_valid,
            seed_db_path=seed_db,
            work_root=root / "pinned_replay",
        )
        if not pinned_verdict.passed:
            raise RuntimeError(f"Pinned Gen-1 replay failed: {pinned_verdict.reasons}")

        # 4. Atomic compatible rollback to L0 with epoch increment.
        rb_receipt = ledger.rollback(
            request_id="stage0-rollback-to-l0",
            expected_epoch=epoch_gen1,
            target_manifest_digest=l0.digest,
            created_at="2026-12-12T00:02:00Z",
            required_eco_version="eco-v1",
        )
        final_epoch, final_manifest = ledger.get_active_state()
        _, l0_routing = select_tools(final_manifest, primary_task.public_goal)
        _, gen1_routing = select_tools(active_gen1, primary_task.public_goal)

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
            "dirty_candidate_rejected": not dirty_verdict.passed,
            "dirty_rejection_reasons": list(dirty_verdict.reasons),
            "four_tier_results": dict(valid_verdict.tier_results),
            "valid_compose_promoted": promo_receipt.manifest_digest == gen1_manifest.digest,
            "pinned_gen1_replay_passed": pinned_verdict.passed,
            "gen1_selected_tools": list(gen1_routing.selected_tool_ids),
            "restored_l0_selected_tools": list(l0_routing.selected_tool_ids),
            "release_event_count": len(ledger.list_release_events()),
        }
    finally:
        if managed_tmp is not None:
            managed_tmp.cleanup()


def _render_workbench_html(report: dict[str, Any]) -> str:
    """Render a zero-dependency dark-mode interactive local HTML workbench for the 5-Act MVP Demo."""
    graph = report["act2_graph"]
    nodes = graph["nodes"]
    edges = [e for e in graph["edges"] if e["edge_kind"] != "contains"]
    node_exp = graph["node_exposures"]
    node_fail = graph["node_failures"]
    drift = report["act5_drift"]["impact"]
    red_nodes = set(drift["blocked_tools"])

    # Compute simple radial SVG coordinates for nodes.
    import math

    cx, cy, rx, ry = 420, 175, 310, 120
    pos: dict[str, tuple[float, float]] = {}
    for i, node in enumerate(nodes):
        angle = (2 * math.pi * i) / max(1, len(nodes)) - math.pi / 2
        pos[node] = (cx + rx * math.cos(angle), cy + ry * math.sin(angle))

    svg_edges = []
    for e in edges:
        if e["src_tool"] not in pos or e["dst_tool"] not in pos:
            continue
        x1, y1 = pos[e["src_tool"]]
        x2, y2 = pos[e["dst_tool"]]
        rate = e["smoothed_failure_rate"]
        color = "#ef4444" if rate >= 0.5 else ("#f59e0b" if rate >= 0.35 else "#22c55e")
        mx, my = (x1 + x2) / 2, (y1 + y2) / 2 - 8
        label = f"{e['edge_kind']} ({e['failures']}/{e['exposures']})"
        svg_edges.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{color}" stroke-width="2.5" stroke-opacity="0.85" />'
            f'<text x="{mx:.1f}" y="{my:.1f}" fill="{color}" font-size="11" text-anchor="middle">'
            f"{html.escape(label)}</text>"
        )

    svg_nodes = []
    for node in nodes:
        x, y = pos[node]
        exp = node_exp.get(node, 0)
        fails = node_fail.get(node, 0)
        if node in red_nodes:
            fill, border = "#450a0a", "#ef4444"
        elif fails > 0:
            fill, border = "#451a03", "#f59e0b"
        elif exp == 0:
            fill, border = "#1e293b", "#64748b"
        else:
            fill, border = "#052e16", "#22c55e"
        svg_nodes.append(
            f'<g><rect x="{x - 86:.1f}" y="{y - 20:.1f}" width="172" height="40" rx="8" '
            f'fill="{fill}" stroke="{border}" stroke-width="2" />'
            f'<text x="{x:.1f}" y="{y - 2:.1f}" fill="#f8fafc" font-size="11" font-weight="600" text-anchor="middle">'
            f"{html.escape(node)}</text>"
            f'<text x="{x:.1f}" y="{y + 13:.1f}" fill="#94a3b8" font-size="10" text-anchor="middle">'
            f"fail {fails}/{exp}</text></g>"
        )

    tiers_gen1 = report["act4_gate"]["gen1_tiers"]
    tiers_gen2 = report["act4_gate"]["gen2_tiers"]
    pretty_json = html.escape(json.dumps(report, indent=2, ensure_ascii=False))

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>PrimitiveForge v2 · 五幕自主工具进化工作台</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0b1120; color:#e2e8f0; margin:0; padding:24px; }}
  .wrap {{ max-width:1120px; margin:0 auto; }}
  h1 {{ margin:0 0 6px; font-size:26px; color:#f8fafc; }}
  .sub {{ color:#94a3b8; margin-bottom:20px; }}
  .kpis {{ display:grid; grid-template-columns:repeat(5,1fr); gap:12px; margin-bottom:22px; }}
  .kpi {{ background:#111827; border:1px solid #1f2937; border-radius:10px; padding:14px; }}
  .kpi .lbl {{ font-size:12px; color:#94a3b8; }}
  .kpi .val {{ font-size:22px; font-weight:700; margin-top:4px; color:#38bdf8; }}
  .kpi .val.ok {{ color:#22c55e; }}
  .kpi .val.warn {{ color:#f59e0b; }}
  .card {{ background:#111827; border:1px solid #1f2937; border-radius:12px; padding:18px; margin-bottom:16px; }}
  .card h2 {{ margin:0 0 10px; font-size:17px; color:#f8fafc; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:12px; font-weight:600; margin-right:6px; }}
  .b-ok {{ background:#052e16; color:#4ade80; border:1px solid #166534; }}
  .b-bad {{ background:#450a0a; color:#f87171; border:1px solid #991b1b; }}
  .b-warn {{ background:#451a03; color:#fbbf24; border:1px solid #92400e; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:8px 10px; border-bottom:1px solid #1f2937; }}
  th {{ color:#94a3b8; font-weight:600; }}
  pre {{ background:#020617; border:1px solid #1e293b; border-radius:8px; padding:12px; overflow:auto; max-height:360px; font-size:12px; color:#cbd5e1; }}
  svg {{ width:100%; height:auto; background:#020617; border-radius:10px; border:1px solid #1e293b; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>PrimitiveForge v2 · 自主工具进化与可信验证工作台（离线 MVP）</h1>
  <div class="sub">零付费可复现演示（API 成本 $0.00）· 双进程冷快照隔离 · 四级契约门控 · API V1→V2 漂移自愈</div>

  <div class="kpis">
    <div class="kpi"><div class="lbl">总 API 费用</div><div class="val ok">$0.00</div></div>
    <div class="kpi"><div class="lbl">脏候选拦截</div><div class="val ok">{'100% 拦截' if report['act4_gate']['dirty_blocked'] else '失败'}</div></div>
    <div class="kpi"><div class="lbl">四级门控晋升</div><div class="val ok">2 代 (L1–L4 全绿)</div></div>
    <div class="kpi"><div class="lbl">V1→V2 漂移自愈</div><div class="val warn">{html.escape(str(len(drift['affected_tools'])))} 节点受影响 → 已修复</div></div>
    <div class="kpi"><div class="lbl">最终账本 Epoch</div><div class="val">epoch {html.escape(str(report['act5_drift']['final_epoch']))}</div></div>
  </div>

  <div class="card">
    <h2>第一幕：真实 L0 失败暴露 vs 强 I-PTC L0 有状态对照</h2>
    <p><span class="badge {'b-ok' if report['act1_exposure']['naive_l0_passed'] else 'b-bad'}">教学基线 · 朴素 L0 {'通过' if report['act1_exposure']['naive_l0_passed'] else '失败'}</span> 直接调用 <code>post_transfer</code> 漏结待退款 → <code>{html.escape(str(report['act1_exposure']['naive_l0_error']))}</code>（结构化诊断：<code>{html.escape(str(report['act1_exposure']['naive_diagnostic_code']))}</code>）</p>
    <p><span class="badge {'b-ok' if report['act1_exposure']['strong_l0_passed'] else 'b-bad'}">公平主对照 · 强 I-PTC L0 {'通过' if report['act1_exposure']['strong_l0_passed'] else '失败'}</span> 同快照、同幂等校验下用有状态 <code>bind + if + call</code> 解决，消耗原语调用 <b>{html.escape(str(report['act1_exposure']['strong_l0_primitive_calls']))}</b> 次</p>
  </div>

  <div class="card">
    <h2>第二幕：确定性轨迹挖掘的工具依赖热力图（红框 = API V2 漂移受影响闭包）</h2>
    <svg viewBox="0 0 840 350" xmlns="http://www.w3.org/2000/svg">
      {''.join(svg_edges)}
      {''.join(svg_nodes)}
    </svg>
    <p style="font-size:13px;color:#94a3b8;margin-top:10px;">
      策略同台采样：<b>真图首选</b> <code>{html.escape(str(report['act2_strategies']['real_graph_top']))}</code> ·
      <b>打乱图</b>（2-edge 边交换率 {html.escape(str(report['act2_strategies']['shuffle_swap_ratio']))}，可识别={html.escape(str(report['act2_strategies']['shuffle_identifiable']))}） ·
      <b>未知组合假设</b> <code>{html.escape(str(report['act2_strategies']['unknown_combo_top']))}</code>
    </p>
  </div>

  <div class="card">
    <h2>第三 &amp; 四幕：四级契约门控体检卡（拦截脏状态 + 原子晋升双业务族 Compose 工具）</h2>
    <table>
      <thead><tr><th>候选产物</th><th>L1 协议/初态</th><th>L2 语义/性质</th><th>L3 留出/幂等</th><th>L4 回归非退化</th><th>裁决</th></tr></thead>
      <tbody>
        <tr>
          <td><code>fake_settled_noop</code>（表面成功却不写库）</td>
          <td>—</td><td><span class="badge b-bad">FAIL</span></td><td>—</td><td>—</td>
          <td><span class="badge b-bad">已拦截</span></td>
        </tr>
        <tr>
          <td><code>reconcile_and_transfer</code> v1.0.0（转账+退款对账）</td>
          <td><span class="badge b-ok">{html.escape(str(tiers_gen1['L1']))}</span></td>
          <td><span class="badge b-ok">{html.escape(str(tiers_gen1['L2']))}</span></td>
          <td><span class="badge b-ok">{html.escape(str(tiers_gen1['L3']))}</span></td>
          <td><span class="badge b-ok">{html.escape(str(tiers_gen1['L4']))}</span></td>
          <td><span class="badge b-ok">晋升 epoch {html.escape(str(report['act4_gate']['gen1_epoch']))}</span></td>
        </tr>
        <tr>
          <td><code>reconcile_merchant_fx_settlement</code> v1.0.0（跨境多币种结算）</td>
          <td><span class="badge b-ok">{html.escape(str(tiers_gen2['L1']))}</span></td>
          <td><span class="badge b-ok">{html.escape(str(tiers_gen2['L2']))}</span></td>
          <td><span class="badge b-ok">{html.escape(str(tiers_gen2['L3']))}</span></td>
          <td><span class="badge b-ok">{html.escape(str(tiers_gen2['L4']))}</span></td>
          <td><span class="badge b-ok">晋升 epoch {html.escape(str(report['act4_gate']['gen2_epoch']))}</span></td>
        </tr>
      </tbody>
    </table>
  </div>

  <div class="card">
    <h2>第五幕：未见任务配对对比 + API V1→V2 漂移标红、定向修复与兼容回滚</h2>
    <p>未见任务配对结果（同幂等口径）：<b>公平主对照（强 I-PTC L0 vs 进化 Gen-2）</b>强 L0 <b>{'通过' if report['act5_drift']['strong_l0_unseen_passed'] else '失败'}</b>、进化 Gen-2 <b>{'通过' if report['act5_drift']['evolved_unseen_passed'] else '失败'}</b>（转胜 b={html.escape(str(report['act5_drift']['strong_l0_vs_evolved_b']))}、转败 c={html.escape(str(report['act5_drift']['strong_l0_vs_evolved_c']))}，工具编排由 <b>{html.escape(str(report['act5_drift']['strong_l0_unseen_steps']))}</b> 步收束为 <b>1</b> 次公开工具调用）；教学对照（朴素 L0 vs 进化 Gen-2）转胜 <b>b={html.escape(str(report['act5_drift']['paired_b']))}</b>、转败 <b>c={html.escape(str(report['act5_drift']['paired_c']))}</b>（精确双侧 McNemar p={html.escape(str(report['act5_drift']['exact_mcnemar_p']))}）。</p>
    <p>切换 <code>eco-v1 → eco-v2</code>（<code>post_transfer</code> 改为 <code>money={{minor, currency}}</code>）：精确标红受影响工具 <code>{html.escape(', '.join(drift['affected_tools']))}</code> → 定向修复 <code>reconcile_and_transfer v2.0.0</code> 通过 L1–L4 并晋升至 <b>epoch {html.escape(str(report['act5_drift']['v2_promoted_epoch']))}</b> → 回滚至合法历史基线 <b>epoch {html.escape(str(report['act5_drift']['final_epoch']))}</b>。</p>
  </div>

  <div class="card">
    <h2>完整可审计 JSON 凭据</h2>
    <pre>{pretty_json}</pre>
  </div>
</div>
</body>
</html>
"""


def run_five_act_mvp_demo(
    runtime_dir: Path | None = None, output_html: Path | None = None
) -> dict[str, Any]:
    """Execute full 5-Act offline MVP showcase for transfer and commerce with V1->V2 drift ($0)."""
    managed_tmp = tempfile.TemporaryDirectory(prefix="pf_5acts_") if runtime_dir is None else None
    root = Path(managed_tmp.name) if managed_tmp is not None else Path(runtime_dir)
    root.mkdir(parents=True, exist_ok=True)
    try:
        ledger = SqliteLedger(root / "ledger.sqlite3", budget_cap_microusd=0)
        seed_db = root / "seed_world.sqlite3"
        snapshot_digest = create_transfer_world_snapshot(seed_db)
        eco_v1 = build_eco_v1_snapshot(snapshot_digest)
        eco_v2 = build_eco_v2_snapshot(snapshot_digest)

        l0 = build_l0_manifest(eco_version="eco-v1", eco_digest=eco_v1.digest)
        ledger.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")

        grant_v1 = ExecutionGrant(
            backend=SandboxBackend.CONSTRAINED_INTERPRETER,
            allowed_actions=L0_ACTION_NAMES,
            allowed_write_tables=ALL_ALLOWED_TABLES,
            eco_version="eco-v1",
        )
        alice_params = default_stage0_task_params()
        alice_task = compile_task_card(
            task_id="act1_alice_transfer",
            family=TRANSFER_TASK_FAMILY,
            params=alice_params,
            initial_snapshot_digest=snapshot_digest,
            protocol_version=PROTOCOL_VERSION,
            seed=1,
            eco_version="eco-v1",
        )

        # --- ACT 1: Expose naive L0 failure (pedagogical) vs Strong I-PTC L0 stateful baseline ---
        naive_obs, _, _ = evaluate_candidate_pair(
            manifest=l0,
            task=alice_task,
            candidate=build_naive_l0_failing_transfer_plan(alice_params),
            grant=grant_v1,
            seed_db_path=seed_db,
            work_root=root / "act1_naive",
            check_idempotency=alice_task.require_idempotency,
        )
        strong_obs, _, strong_v = evaluate_candidate_pair(
            manifest=l0,
            task=alice_task,
            candidate=build_strong_iptc_l0_transfer_plan(alice_params),
            grant=grant_v1,
            seed_db_path=seed_db,
            work_root=root / "act1_strong",
            check_idempotency=alice_task.require_idempotency,
        )
        if naive_obs.ok or not strong_v.passed:
            raise RuntimeError("Act 1 invariant violated: expected naive L0 failure and Strong I-PTC L0 pass")

        # --- ACT 2: Mine deterministic Tool Dependency Graph + run all 5 proposal strategies ---
        dev_traces = build_sample_dev_traces()
        graph_v1 = build_graph_view(dev_traces, l0, cutoff="2026-12-12T00:00:00Z", eco_version="eco-v1")
        _, swap_ratio, shuffle_identifiable = shuffle_graph_preserving_degrees(graph_v1, seed=42)
        templates = build_feasible_gap_templates()
        p_real = propose_gaps(policy="real_graph", graph=graph_v1, traces=dev_traces, feasible_templates=templates, budget=2, seed=42)
        p_shuf = propose_gaps(policy="shuffled_graph", graph=graph_v1, traces=dev_traces, feasible_templates=templates, budget=2, seed=42)
        p_te = propose_gaps(policy="timeevo_cluster", graph=graph_v1, traces=dev_traces, feasible_templates=templates, budget=2, seed=42)
        p_teal = propose_gaps(policy="teal_batched", graph=graph_v1, traces=dev_traces, feasible_templates=templates, budget=2, seed=42)
        p_unk = propose_gaps(policy="unknown_combo", graph=graph_v1, traces=dev_traces, feasible_templates=templates, budget=2, seed=42)

        # --- ACT 3 & 4: Dirty candidate blocked + Gen-1 (Family 1) & Gen-2 (Family 2) promoted ---
        dirty_cand, valid_f1 = build_stage0_candidates(alice_params, eco_version="eco-v1")
        dirty_tool = ToolSpec(
            tool_id="fake_settled_noop",
            version="0.1.0",
            action_kind=ToolActionKind.COMPOSE_WRAP,
            description="Deceptive no-op fixture claiming settlement without mutating SQLite",
            applicable_when="negative gate test",
            exclude_when="never",
            schema={"type": "object"},
            allowed_tables=ALL_ALLOWED_TABLES,
            eco_version="eco-v1",
        )
        dirty_manifest = build_evolved_manifest(l0, dirty_tool)
        grant_dirty = ExecutionGrant(
            backend=SandboxBackend.CONSTRAINED_INTERPRETER,
            allowed_actions=(*L0_ACTION_NAMES, "fake_settled_noop"),
            allowed_write_tables=ALL_ALLOWED_TABLES,
            eco_version="eco-v1",
        )
        _, _, dirty_v = evaluate_candidate_pair(
            manifest=dirty_manifest,
            task=alice_task,
            candidate=dirty_cand,
            grant=grant_dirty,
            seed_db_path=seed_db,
            work_root=root / "act4_dirty",
        )
        if dirty_v.passed:
            raise RuntimeError("Act 4 invariant violated: deceptive dirty candidate must be blocked")

        # Promote Gen-1 (Family 1 Compose: reconcile_and_transfer)
        ep0, active0 = ledger.get_active_state()
        gen1 = build_evolved_manifest(active0, build_valid_compose_tool("eco-v1"))
        h1, r1 = _build_transfer_holdouts_and_regressions(
            snapshot_digest=snapshot_digest, eco_version="eco-v1", entry_tool_id="reconcile_and_transfer"
        )
        i1, b1, v1 = evaluate_target_manifest_four_tier(
            parent_manifest=active0,
            expected_epoch=ep0,
            target_manifest=gen1,
            candidate=valid_f1,
            public_entry_tool_id="reconcile_and_transfer",
            primary_task=alice_task,
            holdout_tasks=h1,
            regression_tasks=r1,
            grant=grant_v1,
            seed_db_path=seed_db,
            work_root=root / "act4_gen1",
        )
        if not v1.passed:
            raise RuntimeError(f"Gen-1 failed 4-tier gate: {v1.reasons}")
        rec1 = ledger.promote(
            PromotionRequest(
                request_id="demo-promote-gen1",
                expected_epoch=ep0,
                parent_manifest_digest=active0.digest,
                new_manifest=gen1,
                verdict=v1,
                created_at="2026-12-12T00:01:00Z",
                intent=i1,
                evidence_bundle=b1,
            )
        )

        # Promote Gen-2 (Family 2 Compose: reconcile_merchant_fx_settlement)
        ep1, active1 = ledger.get_active_state()
        f2_tool = build_valid_commerce_compose_tool()
        gen2 = build_evolved_manifest(active1, f2_tool)
        eu_params = default_commerce_task_params()
        eu_task = compile_task_card(
            task_id="act4_merchant_eu_settlement",
            family=COMMERCE_TASK_FAMILY,
            params=eu_params,
            initial_snapshot_digest=snapshot_digest,
            protocol_version=PROTOCOL_VERSION,
            seed=2,
            eco_version="eco-v1",
        )
        jp_params = {"merchant_id": "merchant_jp", "settlement_id": "settle-jp-holdout"}
        jp_task = compile_task_card(
            task_id="holdout_merchant_jp",
            family=COMMERCE_TASK_FAMILY,
            params=jp_params,
            initial_snapshot_digest=snapshot_digest,
            protocol_version=PROTOCOL_VERSION,
            seed=3,
            eco_version="eco-v1",
        )
        f2_cand = CandidatePlan(
            candidate_id="cand-compose-merchant-fx",
            action_kind=ToolActionKind.COMPOSE_WRAP,
            steps=(PlanStep(op="call", action="reconcile_merchant_fx_settlement", args=eu_params),),
            proposed_tool=f2_tool,
        )
        i2, b2, v2 = evaluate_target_manifest_four_tier(
            parent_manifest=active1,
            expected_epoch=ep1,
            target_manifest=gen2,
            candidate=f2_cand,
            public_entry_tool_id="reconcile_merchant_fx_settlement",
            primary_task=eu_task,
            holdout_tasks=[
                (
                    "holdout_merchant_jp",
                    jp_task,
                    CandidatePlan(
                        candidate_id="h-jp",
                        action_kind=ToolActionKind.COMPOSE_WRAP,
                        steps=(
                            PlanStep(op="call", action="reconcile_merchant_fx_settlement", args=jp_params),
                        ),
                    ),
                )
            ],
            regression_tasks=r1,
            grant=grant_v1,
            seed_db_path=seed_db,
            work_root=root / "act4_gen2",
        )
        if not v2.passed:
            raise RuntimeError(f"Gen-2 failed 4-tier gate: {v2.reasons}")
        rec2 = ledger.promote(
            PromotionRequest(
                request_id="demo-promote-gen2",
                expected_epoch=ep1,
                parent_manifest_digest=active1.digest,
                new_manifest=gen2,
                verdict=v2,
                created_at="2026-12-12T00:02:00Z",
                intent=i2,
                evidence_bundle=b2,
            )
        )

        # --- ACT 5: Unseen comparison (fair Strong I-PTC L0 + pedagogical naive L0 vs Gen-2) + API drift ---
        ep2, active2 = ledger.get_active_state()
        unseen_carol_params = {
            "from_account": "carol",
            "to_account": "alice",
            "amount_cents": 2200,
            "currency": "USD",
            "transfer_id": "tx-unseen-carol-act5",
        }
        unseen_carol = compile_task_card(
            task_id="act5_unseen_carol",
            family=TRANSFER_TASK_FAMILY,
            params=unseen_carol_params,
            initial_snapshot_digest=snapshot_digest,
            protocol_version=PROTOCOL_VERSION,
            seed=99,
            eco_version="eco-v1",
        )
        _, _, naive_unseen_v = evaluate_candidate_pair(
            manifest=l0,
            task=unseen_carol,
            candidate=build_naive_l0_failing_transfer_plan(unseen_carol_params),
            grant=grant_v1,
            seed_db_path=seed_db,
            work_root=root / "act5_unseen_naive",
            check_idempotency=unseen_carol.require_idempotency,
        )
        strong_unseen_plan = build_strong_iptc_l0_transfer_plan(unseen_carol_params)
        strong_unseen_obs, _, strong_unseen_v = evaluate_candidate_pair(
            manifest=l0,
            task=unseen_carol,
            candidate=strong_unseen_plan,
            grant=grant_v1,
            seed_db_path=seed_db,
            work_root=root / "act5_unseen_strong_l0",
            check_idempotency=unseen_carol.require_idempotency,
        )
        evolved_unseen_obs, _, evolved_unseen_v = evaluate_candidate_pair(
            manifest=active2,
            task=unseen_carol,
            candidate=CandidatePlan(
                candidate_id="act5-evolved-carol",
                action_kind=ToolActionKind.COMPOSE_WRAP,
                steps=(PlanStep(op="call", action="reconcile_and_transfer", args=unseen_carol_params),),
            ),
            grant=grant_v1,
            seed_db_path=seed_db,
            work_root=root / "act5_unseen_evolved",
            check_idempotency=unseen_carol.require_idempotency,
        )
        paired_b = 1 if (not naive_unseen_v.passed and evolved_unseen_v.passed) else 0
        paired_c = 1 if (naive_unseen_v.passed and not evolved_unseen_v.passed) else 0
        strong_vs_evolved_b = 1 if (not strong_unseen_v.passed and evolved_unseen_v.passed) else 0
        strong_vs_evolved_c = 1 if (strong_unseen_v.passed and not evolved_unseen_v.passed) else 0

        # Detect V1 -> V2 API drift and run targeted repair on eco-v2!
        graph_gen2 = build_graph_view(dev_traces, active2, cutoff="2026-12-12T00:02:00Z", eco_version="eco-v1")
        drift_impact = analyze_eco_drift(eco_v1, eco_v2, active2, graph_gen2)

        l0_v2 = build_l0_manifest(eco_version="eco-v2", eco_digest=eco_v2.digest)
        f2_v2_dict = build_valid_commerce_compose_tool().to_dict()
        f2_v2_dict["eco_version"] = "eco-v2"
        gen3_v2 = ToolManifest(
            generation=active2.generation + 1,
            parent_digest=active2.digest,
            router_slots=active2.router_slots,
            protocol_version=PROTOCOL_VERSION,
            tools=(*l0_v2.tools, build_valid_compose_tool("eco-v2"), ToolSpec.from_dict(f2_v2_dict)),
            eco_version="eco-v2",
            eco_digest=eco_v2.digest,
        )
        v2_params = default_v2_task_params()
        v2_task = compile_task_card(
            task_id="act5_v2_repair_transfer",
            family=TRANSFER_TASK_FAMILY,
            params=v2_params,
            initial_snapshot_digest=snapshot_digest,
            protocol_version=PROTOCOL_VERSION,
            seed=301,
            eco_version="eco-v2",
        )
        grant_v2 = ExecutionGrant(
            backend=SandboxBackend.CONSTRAINED_INTERPRETER,
            allowed_actions=L0_ACTION_NAMES,
            allowed_write_tables=ALL_ALLOWED_TABLES,
            eco_version="eco-v2",
        )
        _, v2_cand = build_stage0_candidates(v2_params, eco_version="eco-v2")
        h_v2, r_v2 = _build_transfer_holdouts_and_regressions(
            snapshot_digest=snapshot_digest, eco_version="eco-v2", entry_tool_id="reconcile_and_transfer"
        )
        i3, b3, v3 = evaluate_target_manifest_four_tier(
            parent_manifest=active2,
            expected_epoch=ep2,
            target_manifest=gen3_v2,
            candidate=v2_cand,
            public_entry_tool_id="reconcile_and_transfer",
            primary_task=v2_task,
            holdout_tasks=h_v2,
            regression_tasks=r_v2,
            grant=grant_v2,
            seed_db_path=seed_db,
            work_root=root / "act5_v2_repair",
            parent_eval_manifest=l0_v2,
        )
        if not v3.passed:
            raise RuntimeError(f"V2 repair failed 4-tier gate: {v3.reasons}")

        rec3 = ledger.promote(
            PromotionRequest(
                request_id="demo-promote-v2-repair",
                expected_epoch=ep2,
                parent_manifest_digest=active2.digest,
                new_manifest=gen3_v2,
                verdict=v3,
                created_at="2026-12-12T00:03:00Z",
                intent=i3,
                evidence_bundle=b3,
            )
        )

        # Roll back cleanly to verified Gen-2 (eco-v1) when reverting environment to V1.
        rb_rec = ledger.rollback(
            request_id="demo-rollback-to-gen2-v1",
            expected_epoch=rec3.epoch,
            target_manifest_digest=gen2.digest,
            created_at="2026-12-12T00:04:00Z",
            required_eco_version="eco-v1",
        )
        final_epoch, _ = ledger.get_active_state()

        report = {
            "status": "PASS",
            "api_cost_usd": 0.0,
            "act1_exposure": {
                "naive_l0_passed": naive_obs.ok,
                "naive_l0_error": naive_obs.error_message,
                "naive_diagnostic_code": naive_obs.diagnostic.code if naive_obs.diagnostic else None,
                "strong_l0_passed": strong_v.passed,
                "strong_l0_primitive_calls": strong_obs.primitive_calls_used,
            },
            "act2_graph": graph_v1.to_dict(),
            "act2_strategies": {
                "shuffle_swap_ratio": swap_ratio,
                "shuffle_identifiable": shuffle_identifiable,
                "real_graph_top": list(p_real[0].path) if p_real else [],
                "shuffled_graph_top": list(p_shuf[0].path) if p_shuf else [],
                "timeevo_top": list(p_te[0].path) if p_te else [],
                "teal_top": list(p_teal[0].path) if p_teal else [],
                "unknown_combo_top": list(p_unk[0].path) if p_unk else [],
                "unknown_combo_is_hypothesis": p_unk[0].is_hypothesis if p_unk else False,
            },
            "act4_gate": {
                "dirty_blocked": not dirty_v.passed,
                "dirty_reasons": list(dirty_v.reasons),
                "gen1_epoch": rec1.epoch,
                "gen1_tiers": dict(v1.tier_results),
                "gen2_epoch": rec2.epoch,
                "gen2_tiers": dict(v2.tier_results),
            },
            "act5_drift": {
                "paired_b": paired_b,
                "paired_c": paired_c,
                "pedagogical_baseline": "naive_l0_without_refund_reconcile",
                "strong_l0_unseen_passed": strong_unseen_v.passed,
                "strong_l0_unseen_steps": len(strong_unseen_plan.steps),
                "strong_l0_unseen_primitive_calls": strong_unseen_obs.primitive_calls_used,
                "evolved_unseen_passed": evolved_unseen_v.passed,
                "evolved_unseen_primitive_calls": evolved_unseen_obs.primitive_calls_used,
                "strong_l0_vs_evolved_b": strong_vs_evolved_b,
                "strong_l0_vs_evolved_c": strong_vs_evolved_c,
                "exact_mcnemar_p": round(exact_mcnemar_p_value(paired_b, paired_c), 5),
                "impact": drift_impact.to_dict(),
                "v2_repair_tiers": dict(v3.tier_results),
                "v2_promoted_epoch": rec3.epoch,
                "rollback_epoch": rb_rec.epoch,
                "final_epoch": final_epoch,
                "release_events": ledger.list_release_events(),
            },
        }

        if output_html is not None:
            out_path = Path(output_html)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(_render_workbench_html(report), encoding="utf-8")
            report["workbench_html"] = str(out_path)

        return report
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
        "architecture_version": "v2",
    }
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return 0


def cmd_verify_stage0(runtime_dir: str | None) -> int:
    summary = run_stage0_vertical_slice(Path(runtime_dir) if runtime_dir else None)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def cmd_demo_5acts(runtime_dir: str | None, output_html: str | None) -> int:
    summary = run_five_act_mvp_demo(
        Path(runtime_dir) if runtime_dir else None,
        Path(output_html) if output_html else None,
    )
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
                "eco_version": manifest.eco_version,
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


def cmd_rollback(runtime_dir: str, target_digest: str, request_id: str, eco: str) -> int:
    root = Path(runtime_dir)
    ledger = SqliteLedger(root / "ledger.sqlite3")
    epoch, _ = ledger.get_active_state()
    receipt = ledger.rollback(
        request_id=request_id,
        expected_epoch=epoch,
        target_manifest_digest=target_digest,
        created_at="manual-rollback",
        required_eco_version=eco,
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

    p_verify = sub.add_parser("verify-stage0", help="Run full $0 Stage-0 4-tier proof chain")
    p_verify.add_argument("--runtime-dir", default=None)

    p_demo = sub.add_parser("demo-5acts", help="Run full 5-Act MVP demo and export HTML workbench")
    p_demo.add_argument("--runtime-dir", default=None)
    p_demo.add_argument("--output-html", default=".primitiveforge_runtime/workbench.html")

    p_replay = sub.add_parser("replay", help="Inspect pinned active manifest in a runtime ledger")
    p_replay.add_argument("--runtime-dir", required=True)

    p_diff = sub.add_parser("diff", help="Show append-only release events and version history")
    p_diff.add_argument("--runtime-dir", required=True)

    p_rb = sub.add_parser("rollback", help="Atomically roll back active manifest pointer")
    p_rb.add_argument("--runtime-dir", required=True)
    p_rb.add_argument("--target-digest", required=True)
    p_rb.add_argument("--request-id", required=True)
    p_rb.add_argument("--eco-version", required=True)

    args = parser.parse_args(argv)
    if args.command == "preflight":
        return cmd_preflight()
    if args.command == "verify-stage0":
        return cmd_verify_stage0(args.runtime_dir)
    if args.command == "demo-5acts":
        return cmd_demo_5acts(args.runtime_dir, args.output_html)
    if args.command == "replay":
        return cmd_replay(args.runtime_dir)
    if args.command == "diff":
        return cmd_diff(args.runtime_dir)
    if args.command == "rollback":
        return cmd_rollback(args.runtime_dir, args.target_digest, args.request_id, args.eco_version)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
