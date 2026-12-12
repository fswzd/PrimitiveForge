"""Offline Replay / Fake adapters (ADR-008: zero live API calls in Stage 0)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from primitiveforge.domain.contracts import (
    AdapterMode,
    CandidatePlan,
    PlanStep,
    ToolActionKind,
    ToolManifest,
    ToolSpec,
)


class Stage0LiveTransportBlockedError(Exception):
    """Raised whenever LIVE_API transport is requested while Stage-0 lock is active."""


@dataclass(frozen=True)
class ReplayScript:
    """Fixed offline replay fixture driving Challenger, Solver, and Sleep deterministically."""

    gap_family: str
    gap_params: dict[str, Any]
    dirty_candidate: CandidatePlan
    valid_compose_candidate: CandidatePlan
    pinned_replay_steps: tuple[PlanStep, ...]


class OfflineReplayAdapter:
    """Deterministic zero-cost adapter for Stage 0 verification and contract tests."""

    def __init__(self, script: ReplayScript, mode: AdapterMode = AdapterMode.OFFLINE_REPLAY) -> None:
        if mode == AdapterMode.LIVE_API:
            raise Stage0LiveTransportBlockedError(
                "LIVE_API transport is strictly disabled in Stage 0 even if API keys are present"
            )
        self.mode = mode
        self._script = script
        self.outbound_calls = 0

    def propose_gap(self, manifest: ToolManifest) -> tuple[str, dict[str, Any]]:
        _ = manifest
        return self._script.gap_family, dict(self._script.gap_params)

    def propose_candidates(self, manifest: ToolManifest) -> tuple[CandidatePlan, CandidatePlan]:
        _ = manifest
        return self._script.dirty_candidate, self._script.valid_compose_candidate

    def solve_with_pinned_manifest(
        self, manifest: ToolManifest, params: dict[str, Any]
    ) -> CandidatePlan:
        tool_ids = {t.tool_id for t in manifest.tools}
        if "reconcile_and_transfer" in tool_ids:
            return CandidatePlan(
                candidate_id="pinned-evolved-call",
                action_kind=ToolActionKind.COMPOSE_WRAP,
                steps=(PlanStep(op="call", action="reconcile_and_transfer", args=dict(params)),),
            )
        return CandidatePlan(
            candidate_id="pinned-l0-replay",
            action_kind=ToolActionKind.L0_SEED,
            steps=self._script.pinned_replay_steps,
        )


def build_adapter(
    mode: AdapterMode,
    script: ReplayScript | None = None,
    stage0_lock: bool = True,
) -> OfflineReplayAdapter:
    """Factory that fails closed on LIVE_API while Stage-0 lock is enabled."""
    if mode == AdapterMode.LIVE_API or (
        stage0_lock and mode not in (AdapterMode.OFFLINE_REPLAY, AdapterMode.OFFLINE_FAKE)
    ):
        raise Stage0LiveTransportBlockedError(
            "Stage-0 offline lock forbids constructing any live model transport"
        )
    if script is None:
        raise ValueError("ReplayScript is required for offline adapter")
    return OfflineReplayAdapter(script=script, mode=mode)


def build_evolved_manifest(
    parent: ToolManifest,
    promoted_tool: ToolSpec,
    *,
    eco_version: str | None = None,
    eco_digest: str | None = None,
) -> ToolManifest:
    """Pure helper deriving next generation manifest with one added or upgraded tool."""
    target_eco = parent.eco_version if eco_version is None else eco_version
    target_eco_digest = parent.eco_digest if eco_digest is None else eco_digest
    remaining = [t for t in parent.tools if t.tool_id != promoted_tool.tool_id]
    remaining.append(promoted_tool)
    return ToolManifest(
        generation=parent.generation + 1,
        parent_digest=parent.digest,
        router_slots=parent.router_slots,
        protocol_version=parent.protocol_version,
        tools=tuple(remaining),
        eco_version=target_eco,
        eco_digest=target_eco_digest,
        router_policy=parent.router_policy,
    )
