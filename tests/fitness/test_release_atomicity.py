"""Architecture Fitness Test 2: Atomic release, idempotent retries, epoch fencing, and rollback."""

from __future__ import annotations

from pathlib import Path

import pytest

from primitiveforge.adapters.replay import build_evolved_manifest
from primitiveforge.domain.contracts import (
    ContractVerdict,
    PromotionRequest,
)
from primitiveforge.ledger.sqlite import (
    EpochMismatchError,
    IdempotencyConflictError,
    SqliteLedger,
    VerdictBindingError,
)
from primitiveforge.seeds.transfer_world import (
    PROTOCOL_VERSION,
    build_l0_manifest,
    build_valid_compose_tool,
)


def _passing_verdict(parent_digest: str, candidate_digest: str = "cand-digest-1") -> ContractVerdict:
    return ContractVerdict(
        passed=True,
        reasons=(),
        candidate_digest=candidate_digest,
        parent_manifest_digest=parent_digest,
        snapshot_digest="snap-digest-1",
        protocol_version=PROTOCOL_VERSION,
        execution_grant_digest="grant-digest-1",
        idempotency_checked=True,
    )


def test_release_atomicity_idempotency_and_stale_epoch_after_rollback(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite3"
    ledger = SqliteLedger(db, budget_cap_microusd=0)
    l0 = build_l0_manifest()
    ledger.initialize_l0(l0, created_at="2026-12-11T00:00:00Z")

    gen1 = build_evolved_manifest(l0, build_valid_compose_tool())
    verdict = _passing_verdict(l0.digest)
    req = PromotionRequest(
        request_id="req-promote-1",
        expected_epoch=1,
        parent_manifest_digest=l0.digest,
        new_manifest=gen1,
        verdict=verdict,
        created_at="2026-12-11T00:01:00Z",
    )

    # 1. Promote succeeds and advances epoch 1 -> 2.
    r1 = ledger.promote(req)
    assert r1.epoch == 2
    assert not r1.replayed_idempotent

    # 2. Lost receipt retry with identical request_id + intent returns original receipt idempotently.
    r1_retry = ledger.promote(req)
    assert r1_retry.epoch == 2
    assert r1_retry.manifest_digest == gen1.digest
    assert r1_retry.replayed_idempotent

    # 3. Same request_id with altered payload MUST fail with IdempotencyConflictError.
    bad_same_key = PromotionRequest(
        request_id="req-promote-1",
        expected_epoch=1,
        parent_manifest_digest=l0.digest,
        new_manifest=gen1,
        verdict=_passing_verdict(l0.digest, candidate_digest="different-cand"),
        created_at="2026-12-11T00:01:30Z",
    )
    with pytest.raises(IdempotencyConflictError):
        ledger.promote(bad_same_key)

    # 4. Concurrent competing publisher using stale epoch=1 fails.
    competing = PromotionRequest(
        request_id="req-promote-competing",
        expected_epoch=1,
        parent_manifest_digest=l0.digest,
        new_manifest=gen1,
        verdict=verdict,
        created_at="2026-12-11T00:02:00Z",
    )
    with pytest.raises(EpochMismatchError):
        ledger.promote(competing)

    # 5. Rollback to L0 increments epoch 2 -> 3 and restores L0 pointer.
    rb = ledger.rollback(
        request_id="req-rollback-1",
        expected_epoch=2,
        target_manifest_digest=l0.digest,
        created_at="2026-12-11T00:03:00Z",
    )
    assert rb.epoch == 3
    assert rb.manifest_digest == l0.digest

    # 6. Stale promotion targeting pre-rollback epoch=1 is rejected even though active is L0 again!
    stale_post_rollback = PromotionRequest(
        request_id="req-stale-after-rollback",
        expected_epoch=1,
        parent_manifest_digest=l0.digest,
        new_manifest=gen1,
        verdict=verdict,
        created_at="2026-12-11T00:04:00Z",
    )
    with pytest.raises(EpochMismatchError):
        ledger.promote(stale_post_rollback)

    # 7. Reopening ledger from disk recovers exact epoch=3 and L0 manifest.
    reopened = SqliteLedger(db, budget_cap_microusd=0)
    epoch, active = reopened.get_active_state()
    assert epoch == 3
    assert active.digest == l0.digest
    assert len(reopened.list_release_events()) == 3


def test_failed_or_unbound_verdict_is_rejected(tmp_path: Path) -> None:
    ledger = SqliteLedger(tmp_path / "ledger.sqlite3")
    l0 = build_l0_manifest()
    ledger.initialize_l0(l0, created_at="2026-12-11T00:00:00Z")
    gen1 = build_evolved_manifest(l0, build_valid_compose_tool())

    failed_verdict = ContractVerdict(
        passed=False,
        reasons=("state_digest_mismatch",),
        candidate_digest="cand-bad",
        parent_manifest_digest=l0.digest,
        snapshot_digest="snap-1",
        protocol_version=PROTOCOL_VERSION,
        execution_grant_digest="grant-1",
    )
    with pytest.raises(VerdictBindingError):
        ledger.promote(
            PromotionRequest(
                request_id="req-fail-verdict",
                expected_epoch=1,
                parent_manifest_digest=l0.digest,
                new_manifest=gen1,
                verdict=failed_verdict,
                created_at="2026-12-11T00:01:00Z",
            )
        )
