"""Trusted deterministic TaskCompiler and closed-loop orchestrator (ADR-002 / ADR-004 / ADR-009).

Architectural invariants:
- Imports ONLY primitiveforge.domain + stdlib (and sibling loop.graph).
- Receives narrow capability Protocols injected by cli.py.
- Holds ZERO release authority (only proposes/compiles/evaluates; promotion stays in cli + ledger).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol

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
        "allowed_write_tables": ("accounts", "ledger_entries", "refund_queue"),
        "public_goal": "Reconcile pending refunds and settle the requested account transfer safely",
    },
    "cross_currency_order_reconcile": {
        "allowed_write_tables": ("accounts", "orders", "settlement_summaries"),
        "public_goal": "Compute cross-currency net USD settlement for open merchant orders",
    },
}


class TaskCompilationError(Exception):
    """Raised when Challenger proposes an unregistered family or invalid task parameters."""


class GapProposer(Protocol):
    def propose_gap(self, manifest: ToolManifest) -> tuple[str, dict[str, Any]]: ...


class CandidateProposer(Protocol):
    def propose_candidates(self, manifest: ToolManifest) -> tuple[CandidatePlan, CandidatePlan]: ...


class ToolRouterFn(Protocol):
    def __call__(
        self, manifest: ToolManifest, public_goal: str, slot_limit: int | None = None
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
    params: Mapping[str, Any],
    initial_snapshot_digest: str,
    protocol_version: str,
    seed: int,
    eco_version: str = "eco-v1",
    require_idempotency: bool = True,
) -> TaskCard:
    """Trusted deterministic TaskCompiler validating family, parameters, and write scope."""
    spec = REGISTERED_TASK_FAMILIES.get(family)
    if spec is None:
        raise TaskCompilationError(f"Unregistered task family: {family}")

    if family == "transfer_with_refund_reconcile":
        for req in ("from_account", "to_account", "transfer_id"):
            if req not in params:
                raise TaskCompilationError(f"Missing required param '{req}' for {family}")
        if eco_version == "eco-v2":
            money = params.get("money")
            if not isinstance(money, Mapping) or "minor" not in money or "currency" not in money:
                raise TaskCompilationError("eco-v2 transfer requires money={minor, currency}")
            amount = money["minor"]
        else:
            if "amount_cents" not in params:
                raise TaskCompilationError("eco-v1 transfer requires amount_cents")
            amount = params["amount_cents"]
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise TaskCompilationError("transfer amount must be a positive integer")
        if str(params["from_account"]) == str(params["to_account"]):
            raise TaskCompilationError("from_account and to_account must be distinct")

    elif family == "cross_currency_order_reconcile":
        for req in ("merchant_id", "settlement_id"):
            if req not in params:
                raise TaskCompilationError(f"Missing required param '{req}' for {family}")

    return TaskCard(
        task_id=task_id,
        family=family,
        params=dict(params),
        initial_snapshot_digest=initial_snapshot_digest,
        allowed_write_tables=tuple(spec["allowed_write_tables"]),
        protocol_version=protocol_version,
        seed=seed,
        public_goal=str(spec["public_goal"]),
        eco_version=eco_version,
        require_idempotency=require_idempotency,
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
    """Run Challenger -> TaskCompiler -> Unbiased Router -> Dual-Process Gate without mutating ledger."""
    family, params = gap_proposer.propose_gap(manifest)
    task = compile_task_card(
        task_id=task_id,
        family=family,
        params=params,
        initial_snapshot_digest=initial_snapshot_digest,
        protocol_version=manifest.protocol_version,
        seed=seed,
        eco_version=manifest.eco_version,
    )
    # Strictly pass public_goal (NEVER task.family!) to unbiased router.
    _, routing = router_fn(manifest, task.public_goal, manifest.router_slots)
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
