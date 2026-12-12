"""Architecture Fitness Test 2: Atomic release proof binding (PF-01) & verified rollback (PF-02)."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from primitiveforge.adapters.replay import build_evolved_manifest
from primitiveforge.cli import (
    _build_transfer_holdouts_and_regressions,
    evaluate_target_manifest_four_tier,
)
from primitiveforge.domain.contracts import (
    CaseEvidence,
    ContractVerdict,
    EvaluationIntent,
    EvidenceBundle,
    ExecutionGrant,
    Observation,
    PromotionRequest,
    SandboxBackend,
    ToolManifest,
    canonical_json,
)
from primitiveforge.gate.verify import verify_evidence_bundle
from primitiveforge.ledger.sqlite import (
    EpochMismatchError,
    IdempotencyConflictError,
    LedgerError,
    RollbackTargetError,
    SqliteLedger,
    VerdictBindingError,
)
from primitiveforge.loop.run import compile_task_card
from primitiveforge.seeds.transfer_world import (
    L0_ACTION_NAMES,
    PROTOCOL_VERSION,
    TRANSFER_ALLOWED_TABLES,
    TRANSFER_TASK_FAMILY,
    build_l0_manifest,
    build_stage0_candidates,
    build_valid_compose_tool,
    default_stage0_task_params,
)
from primitiveforge.world.snapshots import build_eco_v1_snapshot, create_transfer_world_snapshot


def _build_valid_gen1_proof(tmp_path: Path):
    seed_db = tmp_path / "seed.sqlite3"
    snap = create_transfer_world_snapshot(seed_db)
    eco = build_eco_v1_snapshot(snap)
    l0 = build_l0_manifest(eco_version="eco-v1", eco_digest=eco.digest)
    gen1 = build_evolved_manifest(l0, build_valid_compose_tool("eco-v1"))
    params = default_stage0_task_params()
    _, valid_cand = build_stage0_candidates(params, eco_version="eco-v1")
    task = compile_task_card(
        task_id="t-pf01",
        family=TRANSFER_TASK_FAMILY,
        params=params,
        initial_snapshot_digest=snap,
        protocol_version=PROTOCOL_VERSION,
        seed=1,
    )
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )
    holdouts, regs = _build_transfer_holdouts_and_regressions(
        snapshot_digest=snap, eco_version="eco-v1", entry_tool_id="reconcile_and_transfer"
    )
    intent, bundle, verdict = evaluate_target_manifest_four_tier(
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
        work_root=tmp_path / "eval",
    )
    assert verdict.passed, f"Expected passing proof, got {verdict.reasons}"
    return l0, gen1, intent, bundle, verdict


def test_pf01_rejects_unrelated_manifest_deleting_l0_tool_or_missing_evidence(tmp_path: Path) -> None:
    l0, gen1, intent, bundle, verdict = _build_valid_gen1_proof(tmp_path)
    ledger = SqliteLedger(tmp_path / "ledger.sqlite3")
    ledger.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")

    # PF-01 negative 1: Swap in a manifest that silently drops an L0 tool -> MUST BE REJECTED!
    dropped_l0_manifest = ToolManifest(
        generation=gen1.generation,
        parent_digest=l0.digest,
        router_slots=gen1.router_slots,
        protocol_version=gen1.protocol_version,
        tools=tuple(t for t in gen1.tools if t.tool_id != "get_account_balance"),
        eco_version=gen1.eco_version,
        eco_digest=gen1.eco_digest,
    )
    with pytest.raises(VerdictBindingError):
        ledger.promote(
            PromotionRequest(
                request_id="req-pf01-swapped",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=dropped_l0_manifest,
                verdict=verdict,
                created_at="2026-12-12T00:01:00Z",
                intent=intent,
                evidence_bundle=bundle,
            )
        )

    # PF-01 negative 2: Missing EvidenceBundle / EvaluationIntent -> MUST BE REJECTED!
    with pytest.raises(VerdictBindingError):
        ledger.promote(
            PromotionRequest(
                request_id="req-pf01-no-bundle",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=verdict,
                created_at="2026-12-12T00:01:00Z",
                intent=None,
                evidence_bundle=None,
            )
        )

    # P0-01 negative 3: Forged self-consistent PromotionRequest with EMPTY holdouts & regressions -> REJECTED!
    empty_intent = EvaluationIntent(
        parent_manifest_digest=l0.digest,
        expected_epoch=1,
        target_manifest_digest=gen1.digest,
        public_entry_tool_id="reconcile_and_transfer",
        eco_version=gen1.eco_version,
        protocol_version=gen1.protocol_version,
        execution_grant_digest=intent.execution_grant_digest,
        required_regression_ids=(),
        required_holdout_ids=(),
        require_idempotency=True,
    )
    empty_bundle = EvidenceBundle(
        intent=empty_intent,
        primary_case=bundle.primary_case,
        holdout_cases=(),
        regression_cases=(),
    )
    forged_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest="forged",
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=empty_intent.digest,
        evidence_digest=empty_bundle.digest,
        regression_digest=empty_bundle.regression_digest,
        holdout_digest=empty_bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError):
        ledger.promote(
            PromotionRequest(
                request_id="req-p001-forged-empty-suites",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=forged_verdict,
                created_at="2026-12-12T00:01:05Z",
                intent=empty_intent,
                evidence_bundle=empty_bundle,
            )
        )

    # P0-01 negative 4: Self-consistent forged proof silently dropping an L0 tool -> REJECTED!
    dropped_intent = EvaluationIntent(
        parent_manifest_digest=l0.digest,
        expected_epoch=1,
        target_manifest_digest=dropped_l0_manifest.digest,
        public_entry_tool_id="reconcile_and_transfer",
        eco_version=dropped_l0_manifest.eco_version,
        protocol_version=dropped_l0_manifest.protocol_version,
        execution_grant_digest=intent.execution_grant_digest,
        required_regression_ids=intent.required_regression_ids,
        required_holdout_ids=intent.required_holdout_ids,
        require_idempotency=True,
    )
    dropped_bundle = EvidenceBundle(
        intent=dropped_intent,
        primary_case=bundle.primary_case,
        holdout_cases=bundle.holdout_cases,
        regression_cases=bundle.regression_cases,
    )
    dropped_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest="forged-drop",
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=dropped_l0_manifest.digest,
        intent_digest=dropped_intent.digest,
        evidence_digest=dropped_bundle.digest,
        regression_digest=dropped_bundle.regression_digest,
        holdout_digest=dropped_bundle.holdout_digest,
        eco_version=dropped_l0_manifest.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError):
        ledger.promote(
            PromotionRequest(
                request_id="req-p001-forged-dropped-l0",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=dropped_l0_manifest,
                verdict=dropped_verdict,
                created_at="2026-12-12T00:01:10Z",
                intent=dropped_intent,
                evidence_bundle=dropped_bundle,
            )
        )


def test_pf02_release_atomicity_and_rejects_rollback_to_verdict_or_orphan_or_corrupt_blob(
    tmp_path: Path,
) -> None:
    l0, gen1, intent, bundle, verdict = _build_valid_gen1_proof(tmp_path)
    db = tmp_path / "ledger.sqlite3"
    ledger = SqliteLedger(db)
    ledger.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")

    req = PromotionRequest(
        request_id="req-promote-1",
        expected_epoch=1,
        parent_manifest_digest=l0.digest,
        new_manifest=gen1,
        verdict=verdict,
        created_at="2026-12-12T00:01:00Z",
        intent=intent,
        evidence_bundle=bundle,
    )
    r1 = ledger.promote(req)
    assert r1.epoch == 2 and not r1.replayed_idempotent

    # Idempotent retry while active epoch == 2 returns original receipt.
    r1_retry = ledger.promote(req)
    assert r1_retry.epoch == 2 and r1_retry.replayed_idempotent

    # Same request_id with altered payload -> IdempotencyConflictError.
    with pytest.raises(IdempotencyConflictError):
        ledger.promote(
            PromotionRequest(
                request_id="req-promote-1",
                expected_epoch=2,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=verdict,
                created_at="2026-12-12T00:01:30Z",
                intent=intent,
                evidence_bundle=bundle,
            )
        )

    # P0-02 negative 0: Empty required_eco_version -> MUST BE REJECTED!
    with pytest.raises(RollbackTargetError):
        ledger.rollback(
            "rb-empty-eco",
            expected_epoch=2,
            target_manifest_digest=l0.digest,
            created_at="t",
            required_eco_version="",
        )

    # PF-02 negative 1: Rollback to verdict BLOB digest -> MUST BE REJECTED!
    with pytest.raises(RollbackTargetError):
        ledger.rollback(
            "rb-verdict",
            expected_epoch=2,
            target_manifest_digest=verdict.digest,
            created_at="t",
            required_eco_version="eco-v1",
        )

    # PF-02 negative 2: Rollback to plain JSON orphan BLOB -> MUST BE REJECTED!
    orphan_digest = ledger.put_blob({"hello": "world"})
    with pytest.raises(RollbackTargetError):
        ledger.rollback(
            "rb-orphan",
            expected_epoch=2,
            target_manifest_digest=orphan_digest,
            created_at="t",
            required_eco_version="eco-v1",
        )

    # PF-02 negative 3: Rollback to incompatible eco_version -> MUST BE REJECTED!
    with pytest.raises(RollbackTargetError):
        ledger.rollback(
            "rb-bad-eco",
            expected_epoch=2,
            target_manifest_digest=l0.digest,
            created_at="t",
            required_eco_version="eco-v2",
        )

    # Valid rollback to L0 succeeds and advances epoch 2 -> 3.
    rb = ledger.rollback(
        "rb-valid-l0",
        expected_epoch=2,
        target_manifest_digest=l0.digest,
        created_at="2026-12-12T00:02:00Z",
        required_eco_version="eco-v1",
    )
    assert rb.epoch == 3 and rb.manifest_digest == l0.digest

    # Expired idempotent retry of req-promote-1 after epoch moved to 3 -> EpochMismatchError!
    with pytest.raises(EpochMismatchError):
        ledger.promote(req)

    # Active pointer must still safely load L0 at epoch 3.
    reopened = SqliteLedger(db)
    ep, active = reopened.get_active_state()
    assert ep == 3 and active.digest == l0.digest


def test_p001_p002_p004_p006_isolated_corruption_crossbind_and_regression_parent_checks(
    tmp_path: Path,
) -> None:
    l0, gen1, intent, bundle, verdict = _build_valid_gen1_proof(tmp_path / "proof")

    # 1. P0-01: Regression case with write_count=7 on idempotency replay MUST be rejected by ledger.promote()!
    bad_reg_dir = tmp_path / "p001_reg_write"
    bad_reg_dir.mkdir()
    l_reg = SqliteLedger(bad_reg_dir / "ledger.sqlite3")
    l_reg.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")
    rc0 = bundle.regression_cases[0]
    assert rc0.idempotency_obs is not None
    dirty_idem = Observation(
        ok=rc0.idempotency_obs.ok,
        return_value=rc0.idempotency_obs.return_value,
        error_type=rc0.idempotency_obs.error_type,
        error_message=rc0.idempotency_obs.error_message,
        normalized_state=rc0.idempotency_obs.normalized_state,
        state_digest=rc0.idempotency_obs.state_digest,
        mutated_tables=(),
        before_state=rc0.idempotency_obs.before_state,
        before_state_digest=rc0.idempotency_obs.before_state_digest,
        schema_digest=rc0.idempotency_obs.schema_digest,
        write_count=7,
    )
    bad_rc = CaseEvidence(
        case_id=rc0.case_id,
        task_digest=rc0.task_digest,
        actual_start_a=rc0.actual_start_a,
        actual_start_b=rc0.actual_start_b,
        expected_start=rc0.expected_start,
        actual_obs=rc0.actual_obs,
        expected_obs=rc0.expected_obs,
        idempotency_obs=dirty_idem,
        public_entry_called=rc0.public_entry_called,
        parent_passed=rc0.parent_passed,
        candidate_passed=True,
        require_idempotency=True,
        parent_manifest_digest=rc0.parent_manifest_digest,
        parent_obs_digest=rc0.parent_obs_digest,
        parent_obs=rc0.parent_obs,
    )
    bad_reg_bundle = EvidenceBundle(
        intent=intent,
        primary_case=bundle.primary_case,
        holdout_cases=bundle.holdout_cases,
        regression_cases=(bad_rc,),
    )
    bad_reg_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest=verdict.candidate_digest,
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=intent.digest,
        evidence_digest=bad_reg_bundle.digest,
        regression_digest=bad_reg_bundle.regression_digest,
        holdout_digest=bad_reg_bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError, match="Idempotency replay invariants failed"):
        l_reg.promote(
            PromotionRequest(
                request_id="req-p001-reg-wc7",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=bad_reg_verdict,
                created_at="2026-12-12T00:01:00Z",
                intent=intent,
                evidence_bundle=bad_reg_bundle,
            )
        )

    # 2. P0-02 (isolated fixture A): Swapping historical PROMOTE verdict_digest to another valid-digest FAILED verdict -> REJECTED!
    dir_p002a = tmp_path / "p002_crossbind"
    dir_p002a.mkdir()
    db_a = dir_p002a / "ledger.sqlite3"
    la = SqliteLedger(db_a)
    la.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")
    la.promote(
        PromotionRequest(
            request_id="p-a",
            expected_epoch=1,
            parent_manifest_digest=l0.digest,
            new_manifest=gen1,
            verdict=verdict,
            created_at="2026-12-12T00:01:00Z",
            intent=intent,
            evidence_bundle=bundle,
        )
    )
    la.rollback("rb-a", expected_epoch=2, target_manifest_digest=l0.digest, created_at="t", required_eco_version="eco-v1")
    fake_failed_verdict = ContractVerdict(
        passed=False,
        reasons=("forged_fail",),
        candidate_digest="other",
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        target_manifest_digest="other_target",
        intent_digest="other_intent",
        evidence_digest="other_ev",
        eco_version="eco-v1",
    )
    fv_raw = canonical_json(fake_failed_verdict.to_dict()).encode("utf-8")
    conn = sqlite3.connect(db_a)
    conn.execute(
        "INSERT OR REPLACE INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
        (fake_failed_verdict.digest, "application/vnd.primitiveforge.verdict+json", sqlite3.Binary(fv_raw)),
    )
    conn.execute(
        "UPDATE release_events SET verdict_digest = ? WHERE request_id = 'p-a';",
        (fake_failed_verdict.digest,),
    )
    conn.commit()
    conn.close()
    with pytest.raises(RollbackTargetError, match="cross-binding"):
        la.rollback("rb-bad-v", expected_epoch=3, target_manifest_digest=gen1.digest, created_at="t", required_eco_version="eco-v1")

    # 3. P0-02 (isolated fixture B): Corrupted manifest BLOB bytes ONLY (uncontaminated by verdict tampering) -> REJECTED!
    dir_p002b = tmp_path / "p002_manifest_corrupt"
    dir_p002b.mkdir()
    db_b = dir_p002b / "ledger.sqlite3"
    lb = SqliteLedger(db_b)
    lb.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")
    lb.promote(
        PromotionRequest(
            request_id="p-b",
            expected_epoch=1,
            parent_manifest_digest=l0.digest,
            new_manifest=gen1,
            verdict=verdict,
            created_at="2026-12-12T00:01:00Z",
            intent=intent,
            evidence_bundle=bundle,
        )
    )
    lb.rollback("rb-b", expected_epoch=2, target_manifest_digest=l0.digest, created_at="t", required_eco_version="eco-v1")
    conn = sqlite3.connect(db_b)
    conn.execute("UPDATE blobs SET payload = ? WHERE digest = ?;", (b"{corrupt", gen1.digest))
    conn.commit()
    conn.close()
    with pytest.raises(RollbackTargetError, match="strict manifest decode"):
        lb.rollback("rb-bad-m", expected_epoch=3, target_manifest_digest=gen1.digest, created_at="t", required_eco_version="eco-v1")

    # 4. P0-04: Overwriting historical Gen-1 BLOB with valid L0 bytes MUST be caught on re-promote AND on get_active_state!
    dir_p004 = tmp_path / "p004_blob_poison"
    dir_p004.mkdir()
    db_4 = dir_p004 / "ledger.sqlite3"
    l4 = SqliteLedger(db_4)
    l4.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")
    l4.promote(
        PromotionRequest(
            request_id="p-4-first",
            expected_epoch=1,
            parent_manifest_digest=l0.digest,
            new_manifest=gen1,
            verdict=verdict,
            created_at="2026-12-12T00:01:00Z",
            intent=intent,
            evidence_bundle=bundle,
        )
    )
    l4.rollback("rb-4", expected_epoch=2, target_manifest_digest=l0.digest, created_at="t", required_eco_version="eco-v1")
    l0_raw = canonical_json(l0.to_dict()).encode("utf-8")
    conn = sqlite3.connect(db_4)
    conn.execute("UPDATE blobs SET payload = ? WHERE digest = ?;", (sqlite3.Binary(l0_raw), gen1.digest))
    conn.commit()
    conn.close()

    re_intent = EvaluationIntent(
        parent_manifest_digest=l0.digest,
        expected_epoch=3,
        target_manifest_digest=gen1.digest,
        public_entry_tool_id=intent.public_entry_tool_id,
        eco_version=intent.eco_version,
        protocol_version=intent.protocol_version,
        execution_grant_digest=intent.execution_grant_digest,
        required_regression_ids=intent.required_regression_ids,
        required_holdout_ids=intent.required_holdout_ids,
        require_idempotency=intent.require_idempotency,
        idempotency_required_case_ids=intent.idempotency_required_case_ids,
    )
    re_bundle = EvidenceBundle(
        intent=re_intent,
        primary_case=bundle.primary_case,
        holdout_cases=bundle.holdout_cases,
        regression_cases=bundle.regression_cases,
    )
    re_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest=verdict.candidate_digest,
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=re_intent.digest,
        evidence_digest=re_bundle.digest,
        regression_digest=re_bundle.regression_digest,
        holdout_digest=re_bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(LedgerError, match="Existing BLOB corruption"):
        l4.promote(
            PromotionRequest(
                request_id="p-4-repromote",
                expected_epoch=3,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=re_verdict,
                created_at="2026-12-12T00:03:00Z",
                intent=re_intent,
                evidence_bundle=re_bundle,
            )
        )
    # Poison active L0 BLOB directly -> get_active_state() MUST reject!
    gen1_raw = canonical_json(gen1.to_dict()).encode("utf-8")
    conn = sqlite3.connect(db_4)
    conn.execute("UPDATE blobs SET payload = ? WHERE digest = ?;", (sqlite3.Binary(gen1_raw), l0.digest))
    conn.commit()
    conn.close()
    with pytest.raises(LedgerError, match="Active manifest BLOB corruption"):
        l4.get_active_state()

    # 5. P0-06: Regression CaseEvidence with substituted parent_manifest_digest MUST be rejected by ledger.promote()!
    dir_p006 = tmp_path / "p006_parent_sub"
    dir_p006.mkdir()
    l6 = SqliteLedger(dir_p006 / "ledger.sqlite3")
    l6.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")
    sub_rc = CaseEvidence(
        case_id=rc0.case_id,
        task_digest=rc0.task_digest,
        actual_start_a=rc0.actual_start_a,
        actual_start_b=rc0.actual_start_b,
        expected_start=rc0.expected_start,
        actual_obs=rc0.actual_obs,
        expected_obs=rc0.expected_obs,
        idempotency_obs=rc0.idempotency_obs,
        public_entry_called=rc0.public_entry_called,
        parent_passed=rc0.parent_passed,
        candidate_passed=True,
        require_idempotency=rc0.require_idempotency,
        parent_manifest_digest="substituted_fake_parent_digest",
        parent_obs_digest=rc0.parent_obs_digest,
        parent_obs=rc0.parent_obs,
    )
    sub_bundle = EvidenceBundle(
        intent=intent,
        primary_case=bundle.primary_case,
        holdout_cases=bundle.holdout_cases,
        regression_cases=(sub_rc,),
    )
    sub_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest=verdict.candidate_digest,
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=intent.digest,
        evidence_digest=sub_bundle.digest,
        regression_digest=sub_bundle.regression_digest,
        holdout_digest=sub_bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError, match="parent_manifest_digest mismatch"):
        l6.promote(
            PromotionRequest(
                request_id="p-6-sub",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=sub_verdict,
                created_at="2026-12-12T00:01:00Z",
                intent=intent,
                evidence_bundle=sub_bundle,
            )
        )

    # 6. P0-06 (forged parent_obs_digest="x"): MUST be rejected by ledger.promote()!
    forged_pobs_rc = CaseEvidence(
        case_id=rc0.case_id,
        task_digest=rc0.task_digest,
        actual_start_a=rc0.actual_start_a,
        actual_start_b=rc0.actual_start_b,
        expected_start=rc0.expected_start,
        actual_obs=rc0.actual_obs,
        expected_obs=rc0.expected_obs,
        idempotency_obs=rc0.idempotency_obs,
        public_entry_called=rc0.public_entry_called,
        parent_passed=rc0.parent_passed,
        candidate_passed=True,
        require_idempotency=rc0.require_idempotency,
        parent_manifest_digest=l0.digest,
        parent_obs_digest="x",
        parent_obs=rc0.parent_obs,
    )
    forged_pobs_bundle = EvidenceBundle(
        intent=intent,
        primary_case=bundle.primary_case,
        holdout_cases=bundle.holdout_cases,
        regression_cases=(forged_pobs_rc,),
    )
    forged_pobs_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest=verdict.candidate_digest,
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=intent.digest,
        evidence_digest=forged_pobs_bundle.digest,
        regression_digest=forged_pobs_bundle.regression_digest,
        holdout_digest=forged_pobs_bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError, match="parent_obs_digest does not match"):
        l6.promote(
            PromotionRequest(
                request_id="p-6-forged-pobs",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=forged_pobs_verdict,
                created_at="2026-12-12T00:01:01Z",
                intent=intent,
                evidence_bundle=forged_pobs_bundle,
            )
        )

    # 7. P0-01: Tampering CaseEvidence.require_idempotency=False against intent.idempotency_required_case_ids -> REJECTED!
    tampered_idem_rc = CaseEvidence(
        case_id=rc0.case_id,
        task_digest=rc0.task_digest,
        actual_start_a=rc0.actual_start_a,
        actual_start_b=rc0.actual_start_b,
        expected_start=rc0.expected_start,
        actual_obs=rc0.actual_obs,
        expected_obs=rc0.expected_obs,
        idempotency_obs=None,
        public_entry_called=rc0.public_entry_called,
        parent_passed=rc0.parent_passed,
        candidate_passed=True,
        require_idempotency=False,
        parent_manifest_digest=l0.digest,
        parent_obs_digest=rc0.parent_obs_digest,
        parent_obs=rc0.parent_obs,
    )
    t_idem_bundle = EvidenceBundle(
        intent=intent,
        primary_case=bundle.primary_case,
        holdout_cases=bundle.holdout_cases,
        regression_cases=(tampered_idem_rc,),
    )
    t_idem_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest=verdict.candidate_digest,
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=intent.digest,
        evidence_digest=t_idem_bundle.digest,
        regression_digest=t_idem_bundle.regression_digest,
        holdout_digest=t_idem_bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError, match="tampered require_idempotency"):
        l6.promote(
            PromotionRequest(
                request_id="p-1-tamper-idem",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=t_idem_verdict,
                created_at="2026-12-12T00:01:02Z",
                intent=intent,
                evidence_bundle=t_idem_bundle,
            )
        )

    # 8. NEW-01: Truthy non-bool passed="false", wrong intent.parent_manifest_digest, & mismatched return_value -> REJECTED!
    nonbool_verdict = ContractVerdict(
        passed="false",  # type: ignore[arg-type]
        reasons=(),
        candidate_digest=verdict.candidate_digest,
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=intent.digest,
        evidence_digest=bundle.digest,
        regression_digest=bundle.regression_digest,
        holdout_digest=bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError, match="verdict.passed is True"):
        l6.promote(
            PromotionRequest(
                request_id="p-new01-nonbool",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=nonbool_verdict,
                created_at="2026-12-12T00:01:03Z",
                intent=intent,
                evidence_bundle=bundle,
            )
        )

    bad_ret_actual = Observation(
        ok=bundle.primary_case.actual_obs.ok,
        return_value={"status": "forged_return"},
        error_type=None,
        error_message=None,
        normalized_state=bundle.primary_case.actual_obs.normalized_state,
        state_digest=bundle.primary_case.actual_obs.state_digest,
        mutated_tables=bundle.primary_case.actual_obs.mutated_tables,
        before_state=bundle.primary_case.actual_obs.before_state,
        before_state_digest=bundle.primary_case.actual_obs.before_state_digest,
        schema_digest=bundle.primary_case.actual_obs.schema_digest,
    )
    bad_ret_prim = CaseEvidence(
        case_id=bundle.primary_case.case_id,
        task_digest=bundle.primary_case.task_digest,
        actual_start_a=bundle.primary_case.actual_start_a,
        actual_start_b=bundle.primary_case.actual_start_b,
        expected_start=bundle.primary_case.expected_start,
        actual_obs=bad_ret_actual,
        expected_obs=bundle.primary_case.expected_obs,
        idempotency_obs=bundle.primary_case.idempotency_obs,
        public_entry_called=True,
        candidate_passed=True,
        require_idempotency=True,
    )
    bad_ret_bundle = EvidenceBundle(
        intent=intent,
        primary_case=bad_ret_prim,
        holdout_cases=bundle.holdout_cases,
        regression_cases=bundle.regression_cases,
    )
    bad_ret_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest=verdict.candidate_digest,
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=intent.digest,
        evidence_digest=bad_ret_bundle.digest,
        regression_digest=bad_ret_bundle.regression_digest,
        holdout_digest=bad_ret_bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError, match="return_value mismatch"):
        l6.promote(
            PromotionRequest(
                request_id="p-new01-ret",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=bad_ret_verdict,
                created_at="2026-12-12T00:01:04Z",
                intent=intent,
                evidence_bundle=bad_ret_bundle,
            )
        )

    # 9. P0-02 (empty intent_digest on BOTH sides): MUST NOT pass rollback via "" == ""!
    dir_empty_id = tmp_path / "p002_empty_intent"
    dir_empty_id.mkdir()
    db_e = dir_empty_id / "ledger.sqlite3"
    le = SqliteLedger(db_e)
    le.initialize_l0(l0, created_at="2026-12-12T00:00:00Z")
    le.promote(
        PromotionRequest(
            request_id="p-e",
            expected_epoch=1,
            parent_manifest_digest=l0.digest,
            new_manifest=gen1,
            verdict=verdict,
            created_at="2026-12-12T00:01:00Z",
            intent=intent,
            evidence_bundle=bundle,
        )
    )
    le.rollback("rb-e", expected_epoch=2, target_manifest_digest=l0.digest, created_at="t", required_eco_version="eco-v1")
    from primitiveforge.domain.contracts import canonical_digest

    empty_ev_obj = {"intent_digest": ""}
    empty_ev_raw = canonical_json(empty_ev_obj).encode("utf-8")
    empty_ev_dig = canonical_digest(empty_ev_obj, type_tag="EvidenceBundle")
    empty_v_obj = {
        "passed": True,
        "target_manifest_digest": gen1.digest,
        "evidence_digest": empty_ev_dig,
        "intent_digest": "",
        "eco_version": "eco-v1",
    }
    empty_v_raw = canonical_json(empty_v_obj).encode("utf-8")
    empty_v_dig = canonical_digest(empty_v_obj, type_tag="ContractVerdict")
    conn = sqlite3.connect(db_e)
    conn.execute(
        "INSERT OR REPLACE INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
        (empty_ev_dig, "application/vnd.primitiveforge.evidence+json", sqlite3.Binary(empty_ev_raw)),
    )
    conn.execute(
        "INSERT OR REPLACE INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
        (empty_v_dig, "application/vnd.primitiveforge.verdict+json", sqlite3.Binary(empty_v_raw)),
    )
    conn.execute(
        "UPDATE release_events SET verdict_digest = ?, evidence_digest = ? WHERE request_id = 'p-e';",
        (empty_v_dig, empty_ev_dig),
    )
    conn.commit()
    conn.close()
    with pytest.raises(RollbackTargetError, match="cross-binding"):
        le.rollback("rb-empty-id", expected_epoch=3, target_manifest_digest=gen1.digest, created_at="t", required_eco_version="eco-v1")

    # 10. P0-02 (JSON null intent_digest on BOTH sides): MUST NOT pass via str(None) == "None"!
    null_ev_obj = {"intent_digest": None}
    null_ev_raw = canonical_json(null_ev_obj).encode("utf-8")
    null_ev_dig = canonical_digest(null_ev_obj, type_tag="EvidenceBundle")
    null_v_obj = {
        "passed": True,
        "target_manifest_digest": gen1.digest,
        "evidence_digest": null_ev_dig,
        "intent_digest": None,
        "eco_version": "eco-v1",
    }
    null_v_raw = canonical_json(null_v_obj).encode("utf-8")
    null_v_dig = canonical_digest(null_v_obj, type_tag="ContractVerdict")
    conn = sqlite3.connect(db_e)
    conn.execute(
        "INSERT OR REPLACE INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
        (null_ev_dig, "application/vnd.primitiveforge.evidence+json", sqlite3.Binary(null_ev_raw)),
    )
    conn.execute(
        "INSERT OR REPLACE INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
        (null_v_dig, "application/vnd.primitiveforge.verdict+json", sqlite3.Binary(null_v_raw)),
    )
    conn.execute(
        "UPDATE release_events SET verdict_digest = ?, evidence_digest = ? WHERE request_id = 'p-e';",
        (null_v_dig, null_ev_dig),
    )
    conn.commit()
    conn.close()
    with pytest.raises(RollbackTargetError, match="cross-binding"):
        le.rollback("rb-null-id", expected_epoch=3, target_manifest_digest=gen1.digest, created_at="t", required_eco_version="eco-v1")

    # 11. P0-06 isolated tests: (a) dataclasses.replace(before_state=...) changes digest,
    # and (b) contradictory parent_obs with valid parent_obs_digest is rejected by BOTH Gate L4 & Ledger promote()!
    import dataclasses

    assert rc0.parent_obs is not None
    mutated_pobs = dataclasses.replace(
        rc0.parent_obs,
        before_state={"accounts": [{"account_id": "tampered", "balance_cents": 1}]},
    )
    assert canonical_digest(mutated_pobs.to_dict(), type_tag="ParentObservation") != rc0.parent_obs_digest

    # Contradictory parent_obs (parent_passed=True, valid parent_obs_digest, but wrong return_value) -> Gate L4 & Ledger BOTH reject!
    contradictory_pobs = dataclasses.replace(
        rc0.parent_obs,
        return_value={"status": "contradictory_parent_return"},
    )
    contradictory_pobs_digest = canonical_digest(
        contradictory_pobs.to_dict(), type_tag="ParentObservation"
    )
    contradictory_rc = dataclasses.replace(
        rc0,
        parent_passed=True,
        parent_obs=contradictory_pobs,
        parent_obs_digest=contradictory_pobs_digest,
    )
    contradictory_bundle = EvidenceBundle(
        intent=intent,
        primary_case=bundle.primary_case,
        holdout_cases=bundle.holdout_cases,
        regression_cases=(contradictory_rc,),
    )
    contradictory_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest=verdict.candidate_digest,
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=intent.digest,
        evidence_digest=contradictory_bundle.digest,
        regression_digest=contradictory_bundle.regression_digest,
        holdout_digest=contradictory_bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError, match="contradicts parent_passed=True"):
        l6.promote(
            PromotionRequest(
                request_id="p-6-contradictory-pobs",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=contradictory_verdict,
                created_at="2026-12-12T00:01:04Z",
                intent=intent,
                evidence_bundle=contradictory_bundle,
            )
        )

    # Gate L4 check for contradictory parent_obs (using real task map & grant):
    snap = bundle.primary_case.expected_start
    params = default_stage0_task_params()
    _, valid_cand = build_stage0_candidates(params, eco_version="eco-v1")
    task_p = compile_task_card(
        task_id="t-pf01",
        family=TRANSFER_TASK_FAMILY,
        params=params,
        initial_snapshot_digest=snap,
        protocol_version=PROTOCOL_VERSION,
        seed=1,
    )
    holdouts, regs = _build_transfer_holdouts_and_regressions(
        snapshot_digest=snap, eco_version="eco-v1", entry_tool_id="reconcile_and_transfer"
    )
    tasks_map = {
        task_p.task_id: task_p,
        **{cid: t for cid, t, _ in holdouts},
        **{cid: t for cid, t, _, _ in regs},
    }
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )
    gate_contradict_v = verify_evidence_bundle(
        bundle=contradictory_bundle,
        candidate=valid_cand,
        parent_manifest=l0,
        target_manifest=gen1,
        grant=grant,
        tasks_by_case_id=tasks_map,
    )
    assert gate_contradict_v.passed is False
    assert gate_contradict_v.first_failed_tier == "L4"
    assert any("regression_parent_obs_contradicts_passed" in r for r in gate_contradict_v.reasons)

    # NEW-01: True vs 1 type confusion in return_value MUST be rejected by ledger.promote()!
    bool_obs = Observation(
        ok=True,
        return_value={"already_settled": True},
        error_type=None,
        error_message=None,
        normalized_state=bundle.primary_case.actual_obs.normalized_state,
        state_digest=bundle.primary_case.actual_obs.state_digest,
        mutated_tables=bundle.primary_case.actual_obs.mutated_tables,
        before_state=bundle.primary_case.actual_obs.before_state,
        before_state_digest=bundle.primary_case.actual_obs.before_state_digest,
        schema_digest=bundle.primary_case.actual_obs.schema_digest,
    )
    int_obs = Observation(
        ok=True,
        return_value={"already_settled": 1},
        error_type=None,
        error_message=None,
        normalized_state=bundle.primary_case.expected_obs.normalized_state,
        state_digest=bundle.primary_case.expected_obs.state_digest,
        mutated_tables=bundle.primary_case.expected_obs.mutated_tables,
        before_state=bundle.primary_case.expected_obs.before_state,
        before_state_digest=bundle.primary_case.expected_obs.before_state_digest,
        schema_digest=bundle.primary_case.expected_obs.schema_digest,
    )
    tc_prim = CaseEvidence(
        case_id=bundle.primary_case.case_id,
        task_digest=bundle.primary_case.task_digest,
        actual_start_a=bundle.primary_case.actual_start_a,
        actual_start_b=bundle.primary_case.actual_start_b,
        expected_start=bundle.primary_case.expected_start,
        actual_obs=bool_obs,
        expected_obs=int_obs,
        idempotency_obs=bundle.primary_case.idempotency_obs,
        public_entry_called=True,
        candidate_passed=True,
        require_idempotency=True,
    )
    tc_bundle = EvidenceBundle(
        intent=intent,
        primary_case=tc_prim,
        holdout_cases=bundle.holdout_cases,
        regression_cases=bundle.regression_cases,
    )
    tc_verdict = ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest=verdict.candidate_digest,
        parent_manifest_digest=l0.digest,
        snapshot_digest=verdict.snapshot_digest,
        protocol_version=verdict.protocol_version,
        execution_grant_digest=verdict.execution_grant_digest,
        idempotency_checked=True,
        target_manifest_digest=gen1.digest,
        intent_digest=intent.digest,
        evidence_digest=tc_bundle.digest,
        regression_digest=tc_bundle.regression_digest,
        holdout_digest=tc_bundle.holdout_digest,
        eco_version=gen1.eco_version,
        tier_results={"L1": True, "L2": True, "L3": True, "L4": True},
    )
    with pytest.raises(VerdictBindingError, match="return_value mismatch"):
        l6.promote(
            PromotionRequest(
                request_id="p-new01-bool-vs-int",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=tc_verdict,
                created_at="2026-12-12T00:01:05Z",
                intent=intent,
                evidence_bundle=tc_bundle,
            )
        )

    # P0-01 Gate check: tampering require_idempotency=False while KEEPING valid replay MUST fail Gate L4!
    tampered_keep_replay_rc = dataclasses.replace(
        rc0,
        require_idempotency=False,
    )
    gate_v = verify_evidence_bundle(
        bundle=EvidenceBundle(
            intent=intent,
            primary_case=bundle.primary_case,
            holdout_cases=bundle.holdout_cases,
            regression_cases=(tampered_keep_replay_rc,),
        ),
        candidate=valid_cand,
        parent_manifest=l0,
        target_manifest=gen1,
        grant=grant,
        tasks_by_case_id=tasks_map,
    )
    assert gate_v.passed is False
    assert any("regression_tampered_require_idempotency" in r for r in gate_v.reasons)
