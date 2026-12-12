"""Architecture Fitness Test 7: Unbiased router invariance, Tool Graph, Shuffled Graph, & API Drift."""

from __future__ import annotations

from collections import Counter

from primitiveforge.adapters.replay import build_evolved_manifest
from primitiveforge.domain.contracts import (
    EdgeKind,
    ToolActionKind,
    ToolManifest,
    ToolSpec,
    TraceStep,
)
from primitiveforge.loop.graph import (
    analyze_eco_drift,
    build_graph_view,
    propose_gaps,
    shuffle_graph_preserving_degrees,
)
from primitiveforge.router.select import build_public_menu_view, select_menu, select_tools
from primitiveforge.seeds.transfer_world import (
    build_feasible_gap_templates,
    build_l0_manifest,
    build_sample_dev_traces,
    build_valid_compose_tool,
)
from primitiveforge.world.snapshots import build_eco_v1_snapshot, build_eco_v2_snapshot


def test_router_is_strictly_invariant_to_action_kind_group_and_input_order() -> None:
    """Over 12 tied tools, flipping action_kind (L0 vs COMPOSE) & reversing order MUST NOT change menu."""
    tools_a = tuple(
        ToolSpec(
            tool_id=f"tool_{i:02d}",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED if i % 2 == 0 else ToolActionKind.COMPOSE_WRAP,
            description="Generic database reconciliation utility",
            applicable_when="When processing generic reconciliation requests",
            exclude_when="never_disabled",
            schema={"type": "object"},
            allowed_tables=("accounts",),
        )
        for i in range(12)
    )
    tools_b = tuple(
        ToolSpec(
            tool_id=f"tool_{i:02d}",
            version="1.0.0",
            # Flip EVERY tool's action_kind and reverse construction order!
            action_kind=ToolActionKind.COMPOSE_WRAP if i % 2 == 0 else ToolActionKind.L0_SEED,
            description="Generic database reconciliation utility",
            applicable_when="When processing generic reconciliation requests",
            exclude_when="never_disabled",
            schema={"type": "object"},
            allowed_tables=("accounts",),
        )
        for i in reversed(range(12))
    )

    m_a = ToolManifest(generation=0, parent_digest=None, router_slots=8, protocol_version="v2", tools=tools_a)
    m_b = ToolManifest(generation=5, parent_digest="p", router_slots=8, protocol_version="v2", tools=tools_b)

    _, dec_a = select_tools(m_a, "run generic reconciliation", slot_limit=8)
    _, dec_b = select_tools(m_b, "run generic reconciliation", slot_limit=8)

    assert len(dec_a.selected_tool_ids) == 8
    assert dec_a.selected_tool_ids == dec_b.selected_tool_ids
    assert dec_a.candidate_tool_ids == dec_b.candidate_tool_ids


def test_tool_dependency_graph_shuffled_control_unknown_combo_and_v1_v2_drift() -> None:
    l0 = build_l0_manifest()
    traces = build_sample_dev_traces()
    graph = build_graph_view(traces, l0, cutoff="2026-12-12T00:00:00Z")

    # Deterministic data, state, and retry edges must all be mined from traces.
    kinds = {e.edge_kind for e in graph.edges}
    assert EdgeKind.DATA in kinds
    assert EdgeKind.STATE in kinds
    assert EdgeKind.RETRY in kinds

    # Degree-preserving 2-edge swap keeps identical in-degree AND out-degree multisets per edge_kind!
    shuffled, swap_ratio, identifiable = shuffle_graph_preserving_degrees(graph, seed=42)
    assert swap_ratio > 0.0 and identifiable is True
    for kind in (EdgeKind.DATA, EdgeKind.STATE):
        orig_in = Counter(e.dst_tool for e in graph.edges if e.edge_kind == kind)
        shuf_in = Counter(e.dst_tool for e in shuffled.edges if e.edge_kind == kind)
        orig_out = Counter(e.src_tool for e in graph.edges if e.edge_kind == kind)
        shuf_out = Counter(e.src_tool for e in shuffled.edges if e.edge_kind == kind)
        assert orig_in == shuf_in
        assert orig_out == shuf_out

    # All 5 proposal strategies run cleanly through the single unified interface.
    templates = build_feasible_gap_templates()
    p_real = propose_gaps(policy="real_graph", graph=graph, traces=traces, feasible_templates=templates, budget=2, seed=42)
    p_shuf = propose_gaps(policy="shuffled_graph", graph=graph, traces=traces, feasible_templates=templates, budget=2, seed=42)
    p_te = propose_gaps(policy="timeevo_cluster", graph=graph, traces=traces, feasible_templates=templates, budget=2, seed=42)
    p_teal = propose_gaps(policy="teal_batched", graph=graph, traces=traces, feasible_templates=templates, budget=2, seed=42)
    p_unk = propose_gaps(policy="unknown_combo", graph=graph, traces=traces, feasible_templates=templates, budget=2, seed=42)

    assert p_real and p_shuf and p_te and p_teal and p_unk
    assert p_real[0].path == ("get_account_balance", "post_transfer")
    assert all(p.is_hypothesis for p in p_unk)
    assert p_unk[0].path == ("check_transfer_intent", "settle_pending_refunds", "post_transfer")

    # P1-09: Directional API V1 -> V2 drift flags post_transfer & reconcile_and_transfer RED
    # WITHOUT falsely flagging upstream data producer get_account_balance!
    gen1 = build_evolved_manifest(l0, build_valid_compose_tool("eco-v1"))
    graph_gen1 = build_graph_view(traces, gen1, cutoff="2026-12-12T00:01:00Z")
    impact = analyze_eco_drift(
        build_eco_v1_snapshot("snap"), build_eco_v2_snapshot("snap"), gen1, graph_gen1
    )
    assert impact.changed_ops["post_transfer"] == "red"
    assert set(impact.blocked_tools) == {"post_transfer", "reconcile_and_transfer"}
    assert "get_account_balance" not in impact.blocked_tools
    assert "list_open_orders" not in impact.blocked_tools


def test_p107_router_strict_token_cap_and_disabled_exclusion_flags() -> None:
    l0 = build_l0_manifest()
    gen1 = build_evolved_manifest(l0, build_valid_compose_tool("eco-v1"))

    # 1. token_cap=1 must return empty tuple (never bypass cap for the 1st tool!).
    tiny_view = build_public_menu_view(gen1, public_goal="transfer balance", token_cap=1)
    selected_tiny, dec_tiny = select_menu(tiny_view)
    assert selected_tiny == ()
    assert all(reason == "token_cap_exceeded" for reason in dec_tiny.skipped_reasons.values())

    # 2. visible_state={"transfers_disabled": True} excludes tools with exclude_when="transfers_disabled".
    _, dec_disabled = select_tools(
        gen1, "transfer balance", visible_state={"transfers_disabled": True}
    )
    assert "post_transfer" not in dec_disabled.selected_tool_ids
    assert "reconcile_and_transfer" not in dec_disabled.selected_tool_ids
    assert dec_disabled.skipped_reasons["post_transfer"] == "excluded_by_visible_state"
    assert dec_disabled.skipped_reasons["reconcile_and_transfer"] == "excluded_by_visible_state"

    # 3. visible_state={"transfers_disabled": False} does NOT exclude transfer tools.
    _, dec_enabled = select_tools(
        gen1, "transfer balance", visible_state={"transfers_disabled": False}
    )
    assert "post_transfer" in dec_enabled.selected_tool_ids
    assert "reconcile_and_transfer" in dec_enabled.selected_tool_ids


def test_p108_p109_2edge_swap_chain_cutoff_filter_and_full_path_unknown_combo() -> None:
    l0 = build_l0_manifest()
    # Construct a 2-edge chain A->B (run1) and B->C (run2) plus a future trace after cutoff.
    chain_traces = (
        TraceStep(
            run_id="r1", seq=1, split="dev", eco_version="eco-v1",
            tool_id="get_account_balance", tool_version="1.0.0",
            input_refs=(), output_refs=("x1",), read_keys=(), write_keys=(),
            ok=True, timestamp="2026-12-11T09:00:00Z",
        ),
        TraceStep(
            run_id="r1", seq=2, split="dev", eco_version="eco-v1",
            tool_id="settle_pending_refunds", tool_version="1.0.0",
            input_refs=("x1",), output_refs=(), read_keys=(), write_keys=(),
            ok=True, timestamp="2026-12-11T09:00:01Z",
        ),
        TraceStep(
            run_id="r2", seq=1, split="dev", eco_version="eco-v1",
            tool_id="settle_pending_refunds", tool_version="1.0.0",
            input_refs=(), output_refs=("x2",), read_keys=(), write_keys=(),
            ok=True, timestamp="2026-12-11T09:01:00Z",
        ),
        TraceStep(
            run_id="r2", seq=2, split="dev", eco_version="eco-v1",
            tool_id="post_transfer", tool_version="1.0.0",
            input_refs=("x2",), output_refs=(), read_keys=(), write_keys=(),
            ok=False, error_code="INSUFFICIENT_FUNDS",
            timestamp="2026-12-11T09:01:01Z",
        ),
        # Future trace AFTER cutoff by +500ms -> MUST be filtered out via parsed UTC datetime (P1-09)!
        TraceStep(
            run_id="r_future_ms", seq=1, split="dev", eco_version="eco-v1",
            tool_id="list_open_orders", tool_version="1.0.0",
            input_refs=(), output_refs=("f1",), read_keys=(), write_keys=(),
            ok=True, timestamp="2026-12-12T00:00:00.500Z",
        ),
        TraceStep(
            run_id="r_future_ms", seq=2, split="dev", eco_version="eco-v1",
            tool_id="get_fx_rate", tool_version="1.0.0",
            input_refs=("f1",), output_refs=(), read_keys=(), write_keys=(),
            ok=False, timestamp="2026-12-12T00:00:00.501Z",
        ),
        # Empty timestamp with non-empty cutoff -> MUST fail closed (P1-09)!
        TraceStep(
            run_id="r_empty_ts", seq=1, split="dev", eco_version="eco-v1",
            tool_id="get_fx_rate", tool_version="1.0.0",
            input_refs=(), output_refs=("e1",), read_keys=(), write_keys=(),
            ok=True, timestamp="",
        ),
        TraceStep(
            run_id="r_empty_ts", seq=2, split="dev", eco_version="eco-v1",
            tool_id="post_merchant_settlement", tool_version="1.0.0",
            input_refs=("e1",), output_refs=(), read_keys=(), write_keys=(),
            ok=False, timestamp="",
        ),
    )

    graph = build_graph_view(chain_traces, l0, cutoff="2026-12-12T00:00:00Z")
    data_edges = [(e.src_tool, e.dst_tool) for e in graph.edges if e.edge_kind == EdgeKind.DATA]
    # Both +500ms future edge AND empty-timestamp edge MUST be excluded by cutoff!
    assert ("list_open_orders", "get_fx_rate") not in data_edges
    assert ("get_fx_rate", "post_merchant_settlement") not in data_edges
    assert set(data_edges) == {
        ("get_account_balance", "settle_pending_refunds"),
        ("settle_pending_refunds", "post_transfer"),
    }

    # P1-09: Empty cutoff MUST fail closed (admitting ZERO traces, even with empty timestamps)!
    empty_cutoff_graph = build_graph_view(chain_traces, l0, cutoff="")
    assert [e for e in empty_cutoff_graph.edges if e.edge_kind != EdgeKind.CONTAINS] == []

    # P1-08: On 2-edge chain A->B, B->C, no simple 2-edge swap exists without self-loop (B->B).
    # Must preserve BOTH in-degree & out-degree and report identifiable=False (incl. in propose_gaps)!
    shuffled, swap_ratio, identifiable = shuffle_graph_preserving_degrees(graph, seed=7)
    assert swap_ratio == 0.0 and identifiable is False
    assert Counter(e.dst_tool for e in shuffled.edges if e.edge_kind == EdgeKind.DATA) == Counter(
        e.dst_tool for e in graph.edges if e.edge_kind == EdgeKind.DATA
    )
    assert Counter(e.src_tool for e in shuffled.edges if e.edge_kind == EdgeKind.DATA) == Counter(
        e.src_tool for e in graph.edges if e.edge_kind == EdgeKind.DATA
    )

    # P1-08: On 2 DISJOINT swappable edges (A->B, C->D), MUST perform 1 swap (NOT 32 cancelling swaps!)
    disjoint_traces = (
        TraceStep(
            run_id="d1", seq=1, split="dev", eco_version="eco-v1",
            tool_id="get_account_balance", tool_version="1.0.0",
            input_refs=(), output_refs=("a1",), read_keys=(), write_keys=(),
            ok=True, timestamp="2026-12-11T09:00:00Z",
        ),
        TraceStep(
            run_id="d1", seq=2, split="dev", eco_version="eco-v1",
            tool_id="post_transfer", tool_version="1.0.0",
            input_refs=("a1",), output_refs=(), read_keys=(), write_keys=(),
            ok=False, timestamp="2026-12-11T09:00:01Z",
        ),
        TraceStep(
            run_id="d2", seq=1, split="dev", eco_version="eco-v1",
            tool_id="list_open_orders", tool_version="1.0.0",
            input_refs=(), output_refs=("c1",), read_keys=(), write_keys=(),
            ok=True, timestamp="2026-12-11T09:01:00Z",
        ),
        TraceStep(
            run_id="d2", seq=2, split="dev", eco_version="eco-v1",
            tool_id="get_fx_rate", tool_version="1.0.0",
            input_refs=("c1",), output_refs=(), read_keys=(), write_keys=(),
            ok=True, timestamp="2026-12-11T09:01:01Z",
        ),
    )
    disjoint_graph = build_graph_view(disjoint_traces, l0, cutoff="2026-12-12T00:00:00Z")
    disjoint_shuf, d_ratio, d_ident = shuffle_graph_preserving_degrees(disjoint_graph, seed=42)
    assert d_ratio == 1.0 and d_ident is True
    assert Counter(e.dst_tool for e in disjoint_shuf.edges if e.edge_kind == EdgeKind.DATA) == Counter(
        e.dst_tool for e in disjoint_graph.edges if e.edge_kind == EdgeKind.DATA
    )
    assert Counter(e.src_tool for e in disjoint_shuf.edges if e.edge_kind == EdgeKind.DATA) == Counter(
        e.src_tool for e in disjoint_graph.edges if e.edge_kind == EdgeKind.DATA
    )

    # P1-09: Even though A->B and B->C were seen in SEPARATE runs, full path A->B->C was NEVER seen
    # in a single run -> unknown_combo MUST still propose A->B->C!
    templates = (
        {
            "path": ("get_account_balance", "settle_pending_refunds", "post_transfer"),
            "family": "transfer_with_refund_reconcile",
            "params": {},
        },
        {
            "path": ("get_account_balance", "settle_pending_refunds"),
            "family": "transfer_with_refund_reconcile",
            "params": {},
        },
    )
    shuf_props = propose_gaps(
        policy="shuffled_graph", graph=graph, traces=chain_traces, feasible_templates=templates, budget=2, seed=7
    )
    assert shuf_props and all(p.identifiable is False for p in shuf_props)
    proposals = propose_gaps(
        policy="unknown_combo", graph=graph, traces=chain_traces, feasible_templates=templates, budget=2, seed=42
    )
    assert len(proposals) == 1
    assert proposals[0].path == ("get_account_balance", "settle_pending_refunds", "post_transfer")
    assert proposals[0].is_hypothesis is True
