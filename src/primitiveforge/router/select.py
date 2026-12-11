"""Deterministic fixed-slot tool selector (ADR-005).

Both L0 and evolved manifests use this exact router with identical slot budget (default k=8)
so capability comparisons remain unconfounded and tool-inertia funnels can be audited.
"""

from __future__ import annotations

from primitiveforge.domain.contracts import (
    RoutingDecision,
    ToolActionKind,
    ToolManifest,
    ToolSpec,
)

STRATEGY_VERSION = "deterministic-fixed-slot-v1"


def select_tools(
    manifest: ToolManifest,
    task_family: str,
    slot_limit: int | None = None,
) -> tuple[tuple[ToolSpec, ...], RoutingDecision]:
    """Deterministically rank and cap active tool schemas to fixed slots."""
    k = manifest.router_slots if slot_limit is None else slot_limit
    if k <= 0:
        raise ValueError("slot_limit must be positive")

    tokens = {tok for tok in task_family.lower().replace("-", "_").split("_") if tok}

    def score_key(tool: ToolSpec) -> tuple[int, int, str]:
        haystack = f"{tool.tool_id} {tool.description} {tool.applicable_when}".lower()
        overlap = sum(1 for tok in tokens if tok in haystack)
        # Prefer evolved tools only slightly on tie while keeping L0 tools reachable.
        evolved_tiebreak = 1 if tool.action_kind != ToolActionKind.L0_SEED else 0
        return (-overlap, -evolved_tiebreak, tool.tool_id)

    ordered = sorted(manifest.tools, key=score_key)
    selected = tuple(ordered[:k])
    decision = RoutingDecision(
        slot_limit=k,
        candidate_tool_ids=tuple(t.tool_id for t in ordered),
        selected_tool_ids=tuple(t.tool_id for t in selected),
        strategy_version=STRATEGY_VERSION,
    )
    return selected, decision
