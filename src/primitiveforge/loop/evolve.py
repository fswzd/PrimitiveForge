"""Bounded evolution with no transport, execution or ledger authority."""

from dataclasses import asdict, dataclass
from typing import Any, Protocol, Sequence
from primitiveforge.domain.contracts import (
    CandidatePlan,
    PromotionRequest,
    PromotionReceipt,
    PublicToolCard,
    TaskCard,
    ToolManifest,
    ToolSpec,
    TraceStep,
)
from primitiveforge.loop.graph import (
    _trace_within_cutoff,
    build_graph_view,
    propose_gaps,
    shuffle_graph_preserving_degrees,
)
from primitiveforge.loop.run import compile_task_card


@dataclass(frozen=True)
class EvolutionArmConfig:
    arm_name: str
    policy: str
    rounds: int = 2
    proposals_per_round: int = 2
    max_repair_attempts: int = 2
    seed: int = 42
    eco_version: str = "eco-v1"
    slot_limit: int = 8

    def __post_init__(self):
        if self.policy not in (
            "strong_l0",
            "timeevo_cluster",
            "teal_batched",
            "real_graph",
            "shuffled_graph",
            "unknown_combo",
        ):
            raise ValueError("Unknown policy")
        if (
            min(self.rounds, self.proposals_per_round, self.max_repair_attempts) < 0
            or self.slot_limit < 1
        ):
            raise ValueError("Invalid evolution bounds")


class MenuRouterProtocol(Protocol):
    def __call__(
        self, manifest: ToolManifest, public_goal: str, slot_limit: int
    ) -> Sequence[ToolSpec]: ...


class ToolSynthesizerProtocol(Protocol):
    def __call__(
        self,
        *,
        public_goal: str,
        eco_version: str,
        gap_path: tuple[str, ...],
        public_menu_tools: Sequence[PublicToolCard],
        recent_diagnostics: Sequence[dict],
        prior_rejection_reasons: Sequence[str],
    ) -> CandidatePlan | None: ...


class FourTierEvaluatorProtocol(Protocol):
    def __call__(
        self, parent: ToolManifest, epoch: int, task: TaskCard, plan: CandidatePlan
    ) -> PromotionRequest | None: ...


class ManifestPromoterProtocol(Protocol):
    def __call__(self, req: PromotionRequest) -> PromotionReceipt: ...


class TraceRecorderProtocol(Protocol):
    def __call__(self, step: TraceStep) -> None: ...


@dataclass(frozen=True)
class RoundTelemetry:
    round_idx: int
    paths: tuple[tuple[str, ...], ...]
    promoted_tools: tuple[str, ...]
    rejected_attempts: int
    repair_successes: int
    graph_swap_ratio: float | None
    graph_identifiable: bool | None

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class ArmEvolutionResult:
    arm_name: str
    policy: str
    initial_manifest_digest: str
    final_manifest_digest: str
    final_epoch: int
    promoted_tools: tuple[str, ...]
    rejected_attempts: int
    repair_successes: int
    graph_swap_ratio: float | None
    graph_identifiable: bool | None
    rounds_completed: int
    dev_trace_count: int
    rounds: tuple[RoundTelemetry, ...]

    def to_dict(self):
        return asdict(self)


def run_autonomous_evolution_arm(
    *,
    config: EvolutionArmConfig,
    initial_manifest: ToolManifest,
    initial_snapshot_digest: str,
    dev_traces: Sequence[TraceStep],
    feasible_templates: Sequence[dict[str, Any]],
    router_fn: MenuRouterProtocol,
    synthesizer_fn: ToolSynthesizerProtocol,
    four_tier_evaluator_fn: FourTierEvaluatorProtocol,
    promoter_fn: ManifestPromoterProtocol,
    initial_epoch: int = 1,
    cutoff: str = "2026-12-14T00:00:00Z",
    trace_recorder_fn: TraceRecorderProtocol | None = None,
) -> ArmEvolutionResult:
    active, epoch = initial_manifest, initial_epoch
    traces = [
        t
        for t in dev_traces
        if t.split == "dev"
        and t.eco_version == config.eco_version
        and _trace_within_cutoff(t, cutoff)
    ]
    history = []
    completed = set()
    ratio = identifiable = None
    count = 0 if config.policy == "strong_l0" else config.rounds
    for idx in range(1, count + 1):
        seed = config.seed + idx
        graph = build_graph_view(traces, active, cutoff=cutoff, eco_version=config.eco_version)
        if config.policy == "shuffled_graph":
            # propose_gaps independently applies the same seeded shuffle.
            _, ratio, identifiable = shuffle_graph_preserving_degrees(graph, seed=seed)
        gaps = propose_gaps(
            policy=config.policy,
            graph=graph,
            traces=traces,
            feasible_templates=[t for t in feasible_templates if t["family"] not in completed],
            budget=config.proposals_per_round,
            seed=seed,
        )
        promoted = []
        rejected = repairs = 0
        for i, gap in enumerate(gaps):
            task = compile_task_card(
                task_id=f"dev-r{idx}-g{i}",
                family=gap.family,
                params=gap.params,
                initial_snapshot_digest=initial_snapshot_digest,
                protocol_version=active.protocol_version,
                seed=seed,
                eco_version=config.eco_version,
            )
            menu = tuple(
                PublicToolCard(
                    t.tool_id,
                    t.description,
                    t.applicable_when,
                    t.exclude_when,
                    t.schema,
                    t.allowed_tables,
                )
                for t in router_fn(active, task.public_goal, config.slot_limit)
            )
            reasons = []
            diagnostics = []
            for attempt in range(config.max_repair_attempts + 1):
                plan = synthesizer_fn(
                    public_goal=task.public_goal,
                    eco_version=config.eco_version,
                    gap_path=gap.path,
                    public_menu_tools=menu,
                    recent_diagnostics=tuple(diagnostics),
                    prior_rejection_reasons=tuple(reasons),
                )
                tool = plan.proposed_tool if plan else None
                req = four_tier_evaluator_fn(active, epoch, task, plan) if tool else None
                passed = req is not None and req.verdict.passed is True
                if passed:
                    receipt = promoter_fn(req)
                    if (
                        receipt.manifest_digest != req.new_manifest.digest
                        or receipt.epoch != epoch + 1
                    ):
                        raise RuntimeError("Promotion receipt mismatch")
                    active, epoch = req.new_manifest, receipt.epoch
                    promoted.append(tool.tool_id)
                    completed.add(gap.family)
                    repairs += int(attempt > 0)
                else:
                    rejected += 1
                    reasons.extend(req.verdict.reasons if req else ("invalid_proposal",))
                    if req and req.evidence_bundle:
                        diag = req.evidence_bundle.primary_case.actual_obs.diagnostic
                        if diag:
                            diagnostics.append(dict(code=diag.code, retryable=diag.retryable))
                trace = TraceStep(
                    run_id=task.task_id,
                    seq=attempt + 1,
                    split="dev",
                    eco_version=config.eco_version,
                    tool_id=tool.tool_id if tool else "invalid_proposal",
                    tool_version=tool.version if tool else "",
                    input_refs=(),
                    output_refs=(),
                    read_keys=(),
                    write_keys=(),
                    ok=passed,
                    timestamp=cutoff,
                    error_code=None if passed else "gate_rejected",
                    intent_hash=task.digest,
                    retry_of_seq=attempt or None,
                )
                traces.append(trace)
                if trace_recorder_fn:
                    trace_recorder_fn(trace)
                if passed:
                    break
        history.append(
            RoundTelemetry(
                idx,
                tuple(g.path for g in gaps),
                tuple(promoted),
                rejected,
                repairs,
                ratio,
                identifiable,
            )
        )
    return ArmEvolutionResult(
        config.arm_name,
        config.policy,
        initial_manifest.digest,
        active.digest,
        epoch,
        tuple(t for r in history for t in r.promoted_tools),
        sum(r.rejected_attempts for r in history),
        sum(r.repair_successes for r in history),
        ratio,
        identifiable,
        len(history),
        len(traces),
        tuple(history),
    )
