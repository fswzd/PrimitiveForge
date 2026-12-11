"""Trusted deterministic TaskCompiler and closed-loop orchestrator (ADR-002 / ADR-004).

Architectural invariants:
- Imports ONLY primitiveforge.domain + stdlib.
- Receives narrow capability Protocols injected by cli.py.
- Holds ZERO release authority (only proposes/compiles/evaluates; promotion stays in cli + ledger).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from primitiveforge.domain.contracts import (
    CandidatePlan,
    ContractVerdict,
    ExecutionGrant,
    Observation,
    RoutingDecision,
    TaskCard,
    ToolManifest,
    ToolSpec,
)

REGISTERED_TASK_FAMILIES = {
    "transfer_with_refund_reconcile": {
        "required_params": ("from_account", "to_account", "amount_cents", "transfer_id"),
        "allowed_write_tables": ("accounts", "ledger_entries", "refund_queue"),
    }
}


class TaskCompilationError(Exception):
    """Raised when Challenger proposes an unregistered family or invalid task parameters."""


class GapProposer(Protocol):
    def propose_gap(self, manifest: ToolManifest) -> tuple[str, dict[str, Any]]: ...


class CandidateProposer(Protocol):
    def propose_candidates(self, manifest: ToolManifest) -> tuple[CandidatePlan, CandidatePlan]: ...


class ToolRouterFn(Protocol):
    def __call__(
        self, manifest: ToolManifest, task_family: str, slot_limit: int | None = None
    ) -> tuple[tuple[ToolSpec, ...], RoutingDecision]: ...


class CandidateEvaluatorFn(Protocol):
    def __call__(
        self,
        manifest: ToolManifest,
        task: TaskCard,
        candidate: CandidatePlan,
        grant: ExecutionGrant,
    ) -> tuple[Observation, Observation, ContractVerdict]: ...


def compile_task_card(
    *,
    task_id: str,
    family: str,
    params: dict[str, Any],
    initial_snapshot_digest: str,
    protocol_version: str,
    seed: int,
) -> TaskCard:
    """Trusted deterministic TaskCompiler validating family, parameters, and write scope."""
    spec = REGISTERED_TASK_FAMILIES.get(family)
    if spec is None:
        raise TaskCompilationError(f"Unregistered task family: {family}")

    missing = [k for k in spec["required_params"] if k not in params]
    if missing:
        raise TaskCompilationError(f"Missing required params for {family}: {missing}")

    amount = params["amount_cents"]
    if not isinstance(amount, int) or amount <= 0:
        raise TaskCompilationError("amount_cents must be a positive integer")
    if str(params["from_account"]) == str(params["to_account"]):
        raise TaskCompilationError("from_account and to_account must be distinct")

    return TaskCard(
        task_id=task_id,
        family=family,
        params=dict(params),
        initial_snapshot_digest=initial_snapshot_digest,
        allowed_write_tables=tuple(spec["allowed_write_tables"]),
        protocol_version=protocol_version,
        seed=seed,
    )


@dataclass(frozen=True)
class LoopEvaluationOutcome:
    """Auditable result of one closed-loop evolution cycle (does not mutate ledger)."""

    task: TaskCard
    routing: RoutingDecision
    rejected_candidate: CandidatePlan
    rejected_verdict: ContractVerdict
    accepted_candidate: CandidatePlan
    accepted_verdict: ContractVerdict


def run_single_evolution_cycle(
    *,
    manifest: ToolManifest,
    initial_snapshot_digest: str,
    grant_dirty: ExecutionGrant,
    grant_valid: ExecutionGrant,
    gap_proposer: GapProposer,
    candidate_proposer: CandidateProposer,
    router_fn: ToolRouterFn,
    evaluator_fn: CandidateEvaluatorFn,
    task_id: str = "task-stage0-001",
    seed: int = 42,
) -> LoopEvaluationOutcome:
    """Run Challenger -> TaskCompiler -> Router -> Dual-Process Gate without mutating ledger."""
    family, params = gap_proposer.propose_gap(manifest)
    task = compile_task_card(
        task_id=task_id,
        family=family,
        params=params,
        initial_snapshot_digest=initial_snapshot_digest,
        protocol_version=manifest.protocol_version,
        seed=seed,
    )
    _, routing = router_fn(manifest, task.family, manifest.router_slots)
    dirty_cand, valid_cand = candidate_proposer.propose_candidates(manifest)

    _, _, dirty_verdict = evaluator_fn(manifest, task, dirty_cand, grant_dirty)
    _, _, valid_verdict = evaluator_fn(manifest, task, valid_cand, grant_valid)

    return LoopEvaluationOutcome(
        task=task,
        routing=routing,
        rejected_candidate=dirty_cand,
        rejected_verdict=dirty_verdict,
        accepted_candidate=valid_cand,
        accepted_verdict=valid_verdict,
    )
