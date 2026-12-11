"""Trusted contract conformance & regression verifier (ADR-004).

Architectural invariants:
- Imports ONLY primitiveforge.domain + stdlib.
- Never executes candidates, never calls models, never writes the ledger directly.
- Fails closed on timeout, missing evidence, state mismatch, unauthorized writes, or regressions.
"""

from __future__ import annotations

from primitiveforge.domain.contracts import (
    CandidatePlan,
    ContractVerdict,
    ExecutionGrant,
    Observation,
    TaskCard,
    ToolManifest,
)


def verify_candidate(
    *,
    candidate: CandidatePlan,
    parent_manifest: ToolManifest,
    task: TaskCard,
    grant: ExecutionGrant,
    actual: Observation,
    expected: Observation,
    idempotency_replay: Observation | None = None,
    regression_results: dict[str, tuple[bool, bool]] | None = None,
) -> ContractVerdict:
    """Compare actual candidate observation against independent reference oracle and regressions.

    regression_results maps case_id -> (parent_passed, candidate_passed).
    Any pass -> fail flip blocks promotion.
    """
    reasons: list[str] = []

    if actual.timed_out or expected.timed_out:
        reasons.append("execution_timed_out")

    if actual.ok != expected.ok:
        reasons.append(f"ok_mismatch: actual={actual.ok} expected={expected.ok}")

    if actual.error_type != expected.error_type:
        reasons.append(
            f"error_type_mismatch: actual={actual.error_type} expected={expected.error_type}"
        )

    if actual.return_value != expected.return_value:
        reasons.append("return_value_mismatch")

    if actual.state_digest != expected.state_digest:
        reasons.append(
            f"state_digest_mismatch: actual={actual.state_digest[:12]} expected={expected.state_digest[:12]}"
        )

    allowed_writes = set(task.allowed_write_tables) & set(grant.allowed_write_tables)
    unauthorized = sorted(set(actual.mutated_tables) - allowed_writes)
    if unauthorized:
        reasons.append(f"unauthorized_table_writes:{','.join(unauthorized)}")

    idempotency_checked = False
    if idempotency_replay is not None:
        idempotency_checked = True
        if idempotency_replay.timed_out or not idempotency_replay.ok:
            reasons.append("idempotency_replay_failed")
        elif idempotency_replay.state_digest != actual.state_digest:
            reasons.append("idempotency_replay_mutated_state")

    flips: list[str] = []
    if regression_results:
        for case_id, (parent_ok, cand_ok) in sorted(regression_results.items()):
            if parent_ok and not cand_ok:
                flips.append(case_id)
        if flips:
            reasons.append(f"pass_to_fail_regression:{','.join(flips)}")

    return ContractVerdict(
        passed=len(reasons) == 0,
        reasons=tuple(reasons),
        candidate_digest=candidate.digest,
        parent_manifest_digest=parent_manifest.digest,
        snapshot_digest=task.initial_snapshot_digest,
        protocol_version=task.protocol_version,
        execution_grant_digest=grant.digest,
        pass_to_fail_flips=tuple(flips),
        idempotency_checked=idempotency_checked,
    )
