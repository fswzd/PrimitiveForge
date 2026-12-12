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
    ContractVerdict,
    EvaluationIntent,
    EvidenceBundle,
    ExecutionGrant,
    PromotionRequest,
    SandboxBackend,
    ToolManifest,
)
from primitiveforge.ledger.sqlite import (
    EpochMismatchError,
    IdempotencyConflictError,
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

    # P0-02 negative 4: Corrupted historical verdict BLOB for gen1 -> MUST BE REJECTED!
    conn = sqlite3.connect(db)
    conn.execute("UPDATE blobs SET payload = ? WHERE digest = ?;", (b'{"tampered": true}', verdict.digest))
    conn.commit()
    conn.close()
    with pytest.raises(RollbackTargetError):
        ledger.rollback(
            "rb-corrupt-verdict",
            expected_epoch=3,
            target_manifest_digest=gen1.digest,
            created_at="t",
            required_eco_version="eco-v1",
        )

    # PF-02 negative 5: Corrupted manifest BLOB bytes in SQLite -> MUST BE REJECTED!
    conn = sqlite3.connect(db)
    conn.execute("UPDATE blobs SET payload = ? WHERE digest = ?;", (b"{corrupt", gen1.digest))
    conn.commit()
    conn.close()
    with pytest.raises(RollbackTargetError):
        ledger.rollback(
            "rb-corrupt",
            expected_epoch=3,
            target_manifest_digest=gen1.digest,
            created_at="t",
            required_eco_version="eco-v1",
        )

    # Active pointer must still safely load L0 at epoch 3.
    reopened = SqliteLedger(db)
    ep, active = reopened.get_active_state()
    assert ep == 3 and active.digest == l0.digest
