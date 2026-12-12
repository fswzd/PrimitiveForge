"""Contract Tests: Stage-0 4-tier proof, PF-04 properties, 5-Act MVP + HTML, & 10x determinism."""

from __future__ import annotations

from pathlib import Path

from primitiveforge.adapters.replay import build_evolved_manifest
from primitiveforge.cli import (
    _build_transfer_holdouts_and_regressions,
    evaluate_candidate_pair,
    evaluate_target_manifest_four_tier,
    run_five_act_mvp_demo,
    run_stage0_vertical_slice,
)
from primitiveforge.domain.contracts import (
    CandidatePlan,
    EvaluationIntent,
    EvidenceBundle,
    ExecutionGrant,
    Observation,
    PlanStep,
    SandboxBackend,
    ToolActionKind,
    canonical_digest,
)
from primitiveforge.gate.verify import (
    check_independent_business_properties,
    verify_candidate,
    verify_evidence_bundle,
)
from primitiveforge.loop.run import compile_task_card
from primitiveforge.seeds.transfer_world import (
    COMMERCE_TASK_FAMILY,
    L0_ACTION_NAMES,
    PROTOCOL_VERSION,
    TRANSFER_ALLOWED_TABLES,
    TRANSFER_TASK_FAMILY,
    build_l0_manifest,
    build_stage0_candidates,
    build_strong_iptc_l0_transfer_plan,
    build_valid_compose_tool,
    default_commerce_task_params,
    default_stage0_task_params,
)
from primitiveforge.world.snapshots import (
    clone_snapshot,
    create_transfer_world_snapshot,
    observe_normalized_state_with_schema,
    run_reference_isolated,
)


def test_stage0_full_vertical_slice_4tier_promotes_rejects_dirty_and_rolls_back(
    tmp_path: Path,
) -> None:
    summary = run_stage0_vertical_slice(runtime_dir=tmp_path / "slice")

    assert summary["status"] == "PASS"
    assert summary["api_cost_usd"] == 0.0
    assert summary["dirty_candidate_rejected"] is True
    assert any("state_digest_mismatch" in r for r in summary["dirty_rejection_reasons"])
    assert summary["four_tier_results"] == {"L1": True, "L2": True, "L3": True, "L4": True}
    assert summary["valid_compose_promoted"] is True
    assert summary["pinned_gen1_replay_passed"] is True
    assert summary["init_epoch"] == 1
    assert summary["promoted_epoch"] == 2
    assert summary["rollback_epoch"] == 3
    assert summary["final_epoch"] == 3
    assert summary["final_manifest_matches_l0"] is True
    assert summary["release_event_count"] == 3


def test_pf04_conflicting_transfer_id_rejected_and_independent_properties_catch_shared_bug(
    tmp_path: Path,
) -> None:
    seed_db = tmp_path / "seed.sqlite3"
    snap = create_transfer_world_snapshot(seed_db)
    manifest = build_l0_manifest()
    gen1 = build_evolved_manifest(manifest, build_valid_compose_tool("eco-v1"))
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )

    # First execute Alice -> Bob 6500 on a mutable snapshot copy.
    post_db = clone_snapshot(seed_db, tmp_path / "post_first.sqlite3")
    params1 = default_stage0_task_params()
    t1 = compile_task_card(
        task_id="first-tx",
        family=TRANSFER_TASK_FAMILY,
        params=params1,
        initial_snapshot_digest=snap,
        protocol_version=PROTOCOL_VERSION,
        seed=1,
    )
    from primitiveforge.sandbox.interpreter import run_candidate_isolated

    res1 = run_candidate_isolated(
        plan=CandidatePlan(
            candidate_id="first",
            action_kind=ToolActionKind.COMPOSE_WRAP,
            steps=(PlanStep(op="call", action="reconcile_and_transfer", args=params1),),
        ),
        manifest=gen1,
        grant=grant,
        candidate_db_path=post_db,
        work_dir=tmp_path / "w1",
    )
    assert res1["ok"] is True

    # Now reuse SAME transfer_id with DIFFERENT recipient (carol) & amount (1) -> BOTH sides MUST reject!
    _, post_digest, _ = observe_normalized_state_with_schema(post_db)
    conflict_params = {
        "from_account": "alice",
        "to_account": "carol",
        "amount_cents": 1,
        "currency": "USD",
        "transfer_id": params1["transfer_id"],
    }
    conflict_task = compile_task_card(
        task_id="conflict-tx",
        family=TRANSFER_TASK_FAMILY,
        params=conflict_params,
        initial_snapshot_digest=post_digest,
        protocol_version=PROTOCOL_VERSION,
        seed=2,
        require_idempotency=False,
    )
    actual, expected, verdict = evaluate_candidate_pair(
        manifest=gen1,
        task=conflict_task,
        candidate=CandidatePlan(
            candidate_id="conflict-call",
            action_kind=ToolActionKind.COMPOSE_WRAP,
            steps=(PlanStep(op="call", action="reconcile_and_transfer", args=conflict_params),),
        ),
        grant=grant,
        seed_db_path=post_db,
        work_root=tmp_path / "w_conflict",
        check_idempotency=False,
    )
    assert actual.ok is False and actual.error_type == "ConflictError"
    assert expected.ok is False and expected.error_type == "ConflictError"
    assert actual.state_digest == post_digest  # Zero writes on conflict!
    assert verdict.passed is True

    # Even if BOTH candidate and reference had a shared bug inventing money out of thin air,
    # independent business properties MUST catch property_balance_conservation_violated!
    before_state = {
        "accounts": [{"account_id": "alice", "balance_cents": 5000}, {"account_id": "bob", "balance_cents": 2000}],
        "ledger_entries": [],
        "refund_queue": [],
    }
    bad_after_state = {
        "accounts": [{"account_id": "alice", "balance_cents": 5000}, {"account_id": "bob", "balance_cents": 9999}],
        "ledger_entries": [],
        "refund_queue": [],
    }
    fake_shared_bug_obs = Observation(
        ok=True,
        return_value={"status": "settled"},
        error_type=None,
        error_message=None,
        normalized_state=bad_after_state,
        state_digest=canonical_digest(bad_after_state),
        mutated_tables=("accounts",),
        before_state=before_state,
        before_state_digest=canonical_digest(before_state),
    )
    prop_errors = check_independent_business_properties(t1, fake_shared_bug_obs)
    assert "property_balance_conservation_violated" in prop_errors

    # P1-01 negative 1: Zero-write fake success (before == after) on new transfer -> CAUGHT!
    zero_write_obs = Observation(
        ok=True,
        return_value={"status": "settled"},
        error_type=None,
        error_message=None,
        normalized_state=before_state,
        state_digest=canonical_digest(before_state),
        mutated_tables=(),
        before_state=before_state,
        before_state_digest=canonical_digest(before_state),
    )
    zw_errors = check_independent_business_properties(t1, zero_write_obs)
    assert any("expected_single_new_transfer" in e for e in zw_errors)

    # P1-01 negative 2: Conserved-sum WRONG RECIPIENT transfer (Alice -6500, Carol +6500) -> CAUGHT!
    wrong_before = {
        "accounts": [
            {"account_id": "alice", "balance_cents": 8000},
            {"account_id": "bob", "balance_cents": 2000},
            {"account_id": "carol", "balance_cents": 1000},
        ],
        "ledger_entries": [],
        "refund_queue": [],
    }
    wrong_after = {
        "accounts": [
            {"account_id": "alice", "balance_cents": 1500},
            {"account_id": "bob", "balance_cents": 2000},
            {"account_id": "carol", "balance_cents": 7500},
        ],
        "ledger_entries": [
            {
                "entry_id": "tx-stage0-001",
                "kind": "TRANSFER",
                "from_account": "alice",
                "to_account": "carol",
                "amount_cents": 6500,
                "currency": "USD",
            }
        ],
        "refund_queue": [],
    }
    wrong_recip_obs = Observation(
        ok=True,
        return_value={"status": "settled"},
        error_type=None,
        error_message=None,
        normalized_state=wrong_after,
        state_digest=canonical_digest(wrong_after),
        mutated_tables=("accounts", "ledger_entries"),
        before_state=wrong_before,
        before_state_digest=canonical_digest(wrong_before),
    )
    wr_errors = check_independent_business_properties(t1, wrong_recip_obs)
    assert "property_new_transfer_intent_mismatch" in wr_errors
    assert any("property_unrelated_account_mutated:carol" == e for e in wr_errors)

    # P1-01 negative 3: Family 2 merchant settlement with wrong net_usd_cents -> CAUGHT!
    t_comm = compile_task_card(
        task_id="comm-prop-test",
        family=COMMERCE_TASK_FAMILY,
        params=default_commerce_task_params(),
        initial_snapshot_digest="snap",
        protocol_version=PROTOCOL_VERSION,
        seed=9,
    )
    comm_before = {
        "accounts": [{"account_id": "merchant_eu", "balance_cents": 1000}],
        "orders": [
            {
                "order_id": "o1",
                "merchant_id": "merchant_eu",
                "gross_minor": 10000,
                "refund_minor": 2000,
                "currency": "EUR",
                "status": "OPEN",
            }
        ],
        "fx_rates": [{"currency": "EUR", "rate_bps": 11000}],
        "settlement_summaries": [],
    }
    comm_bad_after = {
        "accounts": [{"account_id": "merchant_eu", "balance_cents": 1100}],  # Should be 1000 + 8800 = 9800!
        "orders": [
            {
                "order_id": "o1",
                "merchant_id": "merchant_eu",
                "gross_minor": 10000,
                "refund_minor": 2000,
                "currency": "EUR",
                "status": "SETTLED",
            }
        ],
        "fx_rates": [{"currency": "EUR", "rate_bps": 11000}],
        "settlement_summaries": [
            {
                "settlement_id": "settle-eu-001",
                "merchant_id": "merchant_eu",
                "net_usd_cents": 100,
                "order_count": 1,
            }
        ],
    }
    bad_comm_obs = Observation(
        ok=True,
        return_value={"status": "settled"},
        error_type=None,
        error_message=None,
        normalized_state=comm_bad_after,
        state_digest=canonical_digest(comm_bad_after),
        mutated_tables=("accounts", "orders", "settlement_summaries"),
        before_state=comm_before,
        before_state_digest=canonical_digest(comm_before),
    )
    comm_errors = check_independent_business_properties(t_comm, bad_comm_obs)
    assert "property_settlement_summary_recomputation_mismatch" in comm_errors
    assert "property_merchant_balance_delta_mismatch" in comm_errors

    # P1-01 negative 4: Alice's pending refund wrongly credited to Bob (even with matching fake REFUND ledger entry) -> CAUGHT!
    misdirected_before = {
        "accounts": [
            {"account_id": "alice", "balance_cents": 7000},
            {"account_id": "bob", "balance_cents": 2000},
        ],
        "ledger_entries": [],
        "refund_queue": [
            {"refund_id": "ref-001", "account_id": "alice", "amount_cents": 2500, "status": "PENDING"}
        ],
    }
    misdirected_after = {
        "accounts": [
            {"account_id": "alice", "balance_cents": 500},
            {"account_id": "bob", "balance_cents": 11000},  # Bob got 6500 transfer + Alice's 2500 refund!
        ],
        "ledger_entries": [
            {
                "entry_id": "refund-ref-001",
                "kind": "REFUND",
                "from_account": "refund_pool",
                "to_account": "bob",  # Wrong owner!
                "amount_cents": 2500,
                "currency": "USD",
            },
            {
                "entry_id": "tx-stage0-001",
                "kind": "TRANSFER",
                "from_account": "alice",
                "to_account": "bob",
                "amount_cents": 6500,
                "currency": "USD",
            },
        ],
        "refund_queue": [
            {"refund_id": "ref-001", "account_id": "alice", "amount_cents": 2500, "status": "SETTLED"}
        ],
    }
    misdirected_obs = Observation(
        ok=True,
        return_value={"status": "settled"},
        error_type=None,
        error_message=None,
        normalized_state=misdirected_after,
        state_digest=canonical_digest(misdirected_after),
        mutated_tables=("accounts", "ledger_entries", "refund_queue"),
        before_state=misdirected_before,
        before_state_digest=canonical_digest(misdirected_before),
    )
    md_errors = check_independent_business_properties(t1, misdirected_obs)
    assert "property_refund_entry_owner_or_amount_mismatch" in md_errors
    assert "property_account_delta_mismatch:alice" in md_errors
    assert "property_account_delta_mismatch:bob" in md_errors


def test_five_act_mvp_demo_and_html_workbench_generation(tmp_path: Path) -> None:
    html_out = tmp_path / "workbench.html"
    report = run_five_act_mvp_demo(runtime_dir=tmp_path / "mvp_run", output_html=html_out)

    assert report["status"] == "PASS"
    assert report["api_cost_usd"] == 0.0
    assert report["act1_exposure"]["naive_l0_passed"] is False
    assert report["act1_exposure"]["naive_diagnostic_code"] == "INSUFFICIENT_FUNDS"
    assert report["act1_exposure"]["strong_l0_passed"] is True
    assert report["act4_gate"]["dirty_blocked"] is True
    assert report["act4_gate"]["gen1_tiers"] == {"L1": True, "L2": True, "L3": True, "L4": True}
    assert report["act4_gate"]["gen2_tiers"] == {"L1": True, "L2": True, "L3": True, "L4": True}
    assert report["act5_drift"]["strong_l0_unseen_passed"] is True
    assert report["act5_drift"]["evolved_unseen_passed"] is True
    assert report["act5_drift"]["strong_l0_vs_evolved_c"] == 0
    assert report["act5_drift"]["paired_b"] == 1
    assert report["act5_drift"]["paired_c"] == 0
    assert "reconcile_and_transfer" in report["act5_drift"]["impact"]["blocked_tools"]
    assert report["act5_drift"]["v2_repair_tiers"] == {"L1": True, "L2": True, "L3": True, "L4": True}
    assert report["act5_drift"]["final_epoch"] == 5

    assert html_out.exists()
    content = html_out.read_text(encoding="utf-8")
    assert "PrimitiveForge v2" in content
    assert "<svg" in content
    assert "reconcile_merchant_fx_settlement" in content

    # P1-07: Verify HTML dynamically renders failure state (zero hardcoded "通过"/"均通过"!).
    from primitiveforge.cli import _render_workbench_html

    failed_report = dict(report)
    failed_report["act1_exposure"] = dict(report["act1_exposure"], strong_l0_passed=False)
    failed_report["act5_drift"] = dict(report["act5_drift"], strong_l0_unseen_passed=False)
    failed_html = _render_workbench_html(failed_report)
    assert "公平主对照 · 强 I-PTC L0 失败" in failed_html
    assert "公平主对照 · 强 I-PTC L0 通过" not in failed_html
    assert "强 L0 <b>失败</b>" in failed_html


def test_ten_cold_snapshot_replays_are_100_percent_deterministic(tmp_path: Path) -> None:
    l0 = build_l0_manifest()
    gen1 = build_evolved_manifest(l0, build_valid_compose_tool("eco-v1"))
    params = default_stage0_task_params()
    _, valid_cand = build_stage0_candidates(params, eco_version="eco-v1")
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
            manifest=gen1,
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


def test_gate_blocks_missing_regression_missing_idempotency_and_pass_to_fail(tmp_path: Path) -> None:
    l0 = build_l0_manifest()
    gen1 = build_evolved_manifest(l0, build_valid_compose_tool("eco-v1"))
    params = default_stage0_task_params()
    _, valid_cand = build_stage0_candidates(params, eco_version="eco-v1")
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
        manifest=gen1,
        task=task,
        candidate=valid_cand,
        grant=grant,
        seed_db_path=seed_db,
        work_root=tmp_path / "work",
    )

    # 1. Missing mandatory idempotency replay rejected (BOTH on passing AND failing tasks: P1-03!).
    no_idem = verify_candidate(
        candidate=valid_cand,
        parent_manifest=l0,
        task=task,
        grant=grant,
        actual=actual,
        expected=expected,
        idempotency_replay=None,
    )
    assert no_idem.passed is False
    assert "missing_mandatory_idempotency_replay" in no_idem.reasons

    fail_obs = Observation(
        ok=False,
        return_value=None,
        error_type="InsufficientFundsError",
        error_message="InsufficientFunds",
        normalized_state=actual.before_state,
        state_digest=snap_digest,
        mutated_tables=(),
        before_state=actual.before_state,
        before_state_digest=snap_digest,
    )
    no_idem_fail = verify_candidate(
        candidate=valid_cand,
        parent_manifest=l0,
        task=task,
        grant=grant,
        actual=fail_obs,
        expected=fail_obs,
        idempotency_replay=None,
    )
    assert no_idem_fail.passed is False
    assert "missing_mandatory_idempotency_replay" in no_idem_fail.reasons

    # 2. Empty regression dict rejected.
    empty_reg = verify_candidate(
        candidate=valid_cand,
        parent_manifest=l0,
        task=task,
        grant=grant,
        actual=actual,
        expected=expected,
        idempotency_replay=actual,
        regression_results={},
    )
    assert empty_reg.passed is False
    assert "empty_regression_results" in empty_reg.reasons

    # 3. pass -> fail flip rejected.
    flip_verdict = verify_candidate(
        candidate=valid_cand,
        parent_manifest=l0,
        task=task,
        grant=grant,
        actual=actual,
        expected=expected,
        idempotency_replay=actual,
        regression_results={"legacy_case_1": (True, True), "legacy_case_2": (True, False)},
    )
    assert flip_verdict.passed is False
    assert flip_verdict.pass_to_fail_flips == ("legacy_case_2",)

    # 4. Empty regression list rejected both by evaluator (ValueError) AND directly by L4 bundle gate.
    import pytest

    holdouts, regs = _build_transfer_holdouts_and_regressions(
        snapshot_digest=snap_digest, eco_version="eco-v1", entry_tool_id="reconcile_and_transfer"
    )
    with pytest.raises(ValueError):
        evaluate_target_manifest_four_tier(
            parent_manifest=l0,
            expected_epoch=1,
            target_manifest=gen1,
            candidate=valid_cand,
            public_entry_tool_id="reconcile_and_transfer",
            primary_task=task,
            holdout_tasks=holdouts,
            regression_tasks=[],
            grant=grant,
            seed_db_path=seed_db,
            work_root=tmp_path / "empty_l4",
        )

    full_intent, full_bundle, full_verdict = evaluate_target_manifest_four_tier(
        parent_manifest=l0,
        expected_epoch=1,
        target_manifest=gen1,
        candidate=valid_cand,
        public_entry_tool_id="reconcile_and_transfer",
        primary_task=task,
        holdout_tasks=holdouts,
        regression_tasks=regs,
        grant=grant,
        seed_db_path=seed_db,
        work_root=tmp_path / "full_l4",
    )
    assert full_verdict.passed is True
    empty_reg_intent = EvaluationIntent(
        parent_manifest_digest=full_intent.parent_manifest_digest,
        expected_epoch=full_intent.expected_epoch,
        target_manifest_digest=full_intent.target_manifest_digest,
        public_entry_tool_id=full_intent.public_entry_tool_id,
        eco_version=full_intent.eco_version,
        protocol_version=full_intent.protocol_version,
        execution_grant_digest=full_intent.execution_grant_digest,
        required_regression_ids=(),
        required_holdout_ids=full_intent.required_holdout_ids,
        require_idempotency=full_intent.require_idempotency,
        idempotency_required_case_ids=tuple(
            x for x in full_intent.idempotency_required_case_ids if x not in full_intent.required_regression_ids
        ),
    )
    empty_reg_bundle = EvidenceBundle(
        intent=empty_reg_intent,
        primary_case=full_bundle.primary_case,
        holdout_cases=full_bundle.holdout_cases,
        regression_cases=(),
    )
    empty_l4 = verify_evidence_bundle(
        bundle=empty_reg_bundle,
        candidate=valid_cand,
        parent_manifest=l0,
        target_manifest=gen1,
        grant=grant,
        tasks_by_case_id={task.task_id: task, **{cid: t for cid, t, _ in holdouts}},
    )
    assert empty_l4.passed is False
    assert empty_l4.first_failed_tier == "L4"
