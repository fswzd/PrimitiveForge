"""Deterministic trace-mined Tool Dependency Graph, 5 proposal strategies, and API drift analysis.

Implements ADR-009 (ToolSpace + GATE + HardGen + TimeEvo + Unknown-Combo Exploration)
and ADR-011 (Δτ-Bench / Steward ecosystem drift impact closure).
Architectural invariant: imports ONLY primitiveforge.domain + stdlib.
"""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timezone
import math
import random
from typing import Any, Sequence

from primitiveforge.domain.contracts import (
    DriftImpact,
    DriftSeverity,
    EcoSnapshot,
    EdgeKind,
    GapProposal,
    GraphEdge,
    GraphView,
    PlanStep,
    ToolManifest,
    TraceStep,
    canonical_digest,
)

GRAPH_RULES_VERSION = "pf-graph-rules-v2"


def _parse_iso_timestamp(ts: str) -> datetime | None:
    """Parse ISO-8601 timestamp into timezone-aware UTC datetime; returns None if empty/invalid."""
    if not ts or not isinstance(ts, str) or not ts.strip():
        return None
    raw = ts.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _trace_within_cutoff(step: TraceStep, cutoff: str) -> bool:
    """Fail-closed chronological cutoff filter using parsed UTC datetimes (P1-09)."""
    if not cutoff or not cutoff.strip():
        return True
    cutoff_dt = _parse_iso_timestamp(cutoff)
    step_dt = _parse_iso_timestamp(step.timestamp)
    if cutoff_dt is None or step_dt is None:
        return False
    return step_dt <= cutoff_dt


def _collect_plan_actions(steps: Sequence[PlanStep]) -> set[str]:
    actions: set[str] = set()
    for step in steps:
        if step.action:
            actions.add(step.action)
        if step.then_steps:
            actions.update(_collect_plan_actions(step.then_steps))
        if step.else_steps:
            actions.update(_collect_plan_actions(step.else_steps))
    return actions


def build_graph_view(
    traces: Sequence[TraceStep],
    manifest: ToolManifest,
    *,
    cutoff: str,
    eco_version: str | None = None,
) -> GraphView:
    """Deterministically project sanitized dev traces (<= cutoff) + declared deps into GraphView."""
    target_eco = manifest.eco_version if eco_version is None else eco_version
    filtered = [
        t
        for t in traces
        if t.split == "dev"
        and t.eco_version == target_eco
        and _trace_within_cutoff(t, cutoff)
    ]
    traces_digest = canonical_digest([t.to_dict() for t in filtered], type_tag="DevTraceSlice")

    nodes: set[str] = {t.tool_id for t in manifest.tools}
    node_exp: dict[str, int] = defaultdict(int)
    node_fail: dict[str, int] = defaultdict(int)
    edge_exp: dict[tuple[str, str, EdgeKind], int] = defaultdict(int)
    edge_fail: dict[tuple[str, str, EdgeKind], int] = defaultdict(int)
    edge_harm: dict[tuple[str, str, EdgeKind], int] = defaultdict(int)
    edge_runs: dict[tuple[str, str, EdgeKind], set[str]] = defaultdict(set)

    # 1. Declared hierarchical composition edges (GATE).
    for tool in manifest.tools:
        declared_deps = set(tool.dependencies) | _collect_plan_actions(tool.composed_steps)
        declared_deps.discard(tool.tool_id)
        for dep in sorted(declared_deps):
            nodes.add(dep)
            key = (tool.tool_id, dep, EdgeKind.CONTAINS)
            edge_exp[key] = max(edge_exp[key], 0)

    # 2. Deterministic trace mining per run (ToolSpace: data / state / intent-bound retry).
    by_run: dict[str, list[TraceStep]] = defaultdict(list)
    for step in filtered:
        by_run[step.run_id].append(step)

    for run_id, steps in sorted(by_run.items()):
        ordered = sorted(steps, key=lambda s: s.seq)

        output_producer: dict[str, str] = {}
        last_writer: dict[str, str] = {}
        by_seq: dict[int, TraceStep] = {}
        edge_failed_in_run: dict[tuple[str, str, EdgeKind], bool] = {}
        edge_harm_in_run: dict[tuple[str, str, EdgeKind], bool] = {}
        node_failed_in_run: dict[str, bool] = {}

        def _record_edge(key: tuple[str, str, EdgeKind], step_failed: bool, step_harm: bool) -> None:
            edge_failed_in_run[key] = edge_failed_in_run.get(key, False) or step_failed
            edge_harm_in_run[key] = edge_harm_in_run.get(key, False) or step_harm

        for step in ordered:
            nodes.add(step.tool_id)
            step_failed = not step.ok
            step_harm = step.parent_passed is True and not step.ok
            node_failed_in_run[step.tool_id] = node_failed_in_run.get(step.tool_id, False) or step_failed

            # Data dependency: upstream output ref consumed by downstream input ref.
            for ref in step.input_refs:
                prod = output_producer.get(ref)
                if prod and prod != step.tool_id:
                    _record_edge((prod, step.tool_id, EdgeKind.DATA), step_failed, step_harm)

            # State dependency: downstream reads key written by upstream.
            for rkey in step.read_keys:
                writer = last_writer.get(rkey)
                if writer and writer != step.tool_id:
                    _record_edge((writer, step.tool_id, EdgeKind.STATE), step_failed, step_harm)

            # Retry dependency: explicit retry after failed earlier seq with matching non-empty intent_hash.
            if step.retry_of_seq is not None and step.retry_of_seq in by_seq:
                prev = by_seq[step.retry_of_seq]
                if not prev.ok and prev.intent_hash and prev.intent_hash == step.intent_hash:
                    _record_edge((prev.tool_id, step.tool_id, EdgeKind.RETRY), step_failed, step_harm)

            for oref in step.output_refs:
                output_producer[oref] = step.tool_id
            for wkey in step.write_keys:
                last_writer[wkey] = step.tool_id
            by_seq[step.seq] = step

        for node_id, failed in node_failed_in_run.items():
            node_exp[node_id] += 1
            if failed:
                node_fail[node_id] += 1

        for edge_key, failed in edge_failed_in_run.items():
            edge_exp[edge_key] += 1
            if failed:
                edge_fail[edge_key] += 1
            if edge_harm_in_run.get(edge_key, False):
                edge_harm[edge_key] += 1
            edge_runs[edge_key].add(run_id)

    edges = tuple(
        GraphEdge(
            src_tool=src,
            dst_tool=dst,
            edge_kind=kind,
            exposures=edge_exp[(src, dst, kind)],
            failures=edge_fail[(src, dst, kind)],
            silent_harms=edge_harm[(src, dst, kind)],
            witness_runs=tuple(sorted(edge_runs[(src, dst, kind)])),
        )
        for (src, dst, kind) in sorted(edge_exp.keys(), key=lambda x: (x[0], x[1], x[2].value))
    )

    return GraphView(
        cutoff=cutoff,
        traces_digest=traces_digest,
        rules_version=GRAPH_RULES_VERSION,
        eco_version=target_eco,
        nodes=tuple(sorted(nodes)),
        edges=edges,
        node_exposures=dict(node_exp),
        node_failures=dict(node_fail),
    )


def shuffle_graph_preserving_degrees(
    graph: GraphView, *, seed: int
) -> tuple[GraphView, float, bool]:
    """Atomic 2-edge degree-preserving swap per edge_kind; returns (view, swap_ratio, identifiable)."""
    rng = random.Random(seed)
    by_kind: dict[EdgeKind, list[GraphEdge]] = defaultdict(list)
    for edge in graph.edges:
        by_kind[edge.edge_kind].append(edge)

    new_edges: list[GraphEdge] = []
    changed = 0
    total_observed = 0

    for kind, group in sorted(by_kind.items(), key=lambda kv: kv[0].value):
        if kind == EdgeKind.CONTAINS or len(group) < 2:
            new_edges.extend(group)
            continue
        total_observed += len(group)
        orig_pairs = [(e.src_tool, e.dst_tool) for e in group]
        work = list(group)
        existing_pairs = set(orig_pairs)

        def _try_swap_indices(i: int, j: int) -> bool:
            e1, e2 = work[i], work[j]
            if e1.src_tool == e2.src_tool or e1.dst_tool == e2.dst_tool:
                return False
            cand1 = (e1.src_tool, e2.dst_tool)
            cand2 = (e2.src_tool, e1.dst_tool)
            if cand1[0] == cand1[1] or cand2[0] == cand2[1] or cand1 == cand2:
                return False
            if cand1 in existing_pairs or cand2 in existing_pairs:
                return False
            existing_pairs.remove((e1.src_tool, e1.dst_tool))
            existing_pairs.remove((e2.src_tool, e2.dst_tool))
            existing_pairs.add(cand1)
            existing_pairs.add(cand2)
            work[i] = GraphEdge(
                src_tool=e1.src_tool,
                dst_tool=e2.dst_tool,
                edge_kind=e1.edge_kind,
                exposures=e1.exposures,
                failures=e1.failures,
                silent_harms=e1.silent_harms,
                witness_runs=e1.witness_runs,
            )
            work[j] = GraphEdge(
                src_tool=e2.src_tool,
                dst_tool=e1.dst_tool,
                edge_kind=e2.edge_kind,
                exposures=e2.exposures,
                failures=e2.failures,
                silent_harms=e2.silent_harms,
                witness_runs=e2.witness_runs,
            )
            return True

        # P1-08 FIX: For len==2 do at most 1 swap (avoid even-count self-cancellation!);
        # for len>2 run MCMC swaps, and if random walk cancels back to 0 changes, perform 1 valid swap.
        if len(work) == 2:
            _try_swap_indices(0, 1)
        else:
            attempts = max(32, 8 * len(work))
            for _ in range(attempts):
                i, j = rng.sample(range(len(work)), 2)
                _try_swap_indices(i, j)
            if all((work[k].src_tool, work[k].dst_tool) == orig_pairs[k] for k in range(len(work))):
                swapped_once = False
                for i in range(len(work)):
                    for j in range(i + 1, len(work)):
                        if _try_swap_indices(i, j):
                            swapped_once = True
                            break
                    if swapped_once:
                        break

        for idx, edge in enumerate(work):
            if (edge.src_tool, edge.dst_tool) != orig_pairs[idx]:
                changed += 1
        new_edges.extend(work)

    swap_ratio = (changed / total_observed) if total_observed > 0 else 0.0
    identifiable = swap_ratio > 0.0
    shuffled_view = GraphView(
        cutoff=graph.cutoff,
        traces_digest=graph.traces_digest,
        rules_version=f"{graph.rules_version}:shuffled-seed-{seed}",
        eco_version=graph.eco_version,
        nodes=graph.nodes,
        edges=tuple(sorted(new_edges, key=lambda e: (e.src_tool, e.dst_tool, e.edge_kind.value))),
        node_exposures=dict(graph.node_exposures),
        node_failures=dict(graph.node_failures),
    )
    return shuffled_view, round(swap_ratio, 4), identifiable


def propose_gaps(
    *,
    policy: str,
    graph: GraphView,
    traces: Sequence[TraceStep],
    feasible_templates: Sequence[dict[str, Any]],
    budget: int = 3,
    seed: int = 42,
    uncertainty_weight: float = 0.5,
) -> tuple[GapProposal, ...]:
    """Unified research & product strategy interface (ADR-009).

    Supported policies:
    - real_graph: highest smoothed failure rate observed dependency edges.
    - shuffled_graph: same ranker run over degree-preserving shuffled graph view.
    - timeevo_cluster: failure clustering by (error_code, tool_id) blind to graph topology.
    - teal_batched: deterministic batch rotation over templates blind to graph topology.
    - unknown_combo: scores feasible unseen depth 2-3 paths by risk + weight * uncertainty.
    """
    if budget <= 0 or not feasible_templates:
        return ()

    active_graph = graph
    is_identifiable = True
    if policy == "shuffled_graph":
        active_graph, _, is_identifiable = shuffle_graph_preserving_degrees(graph, seed=seed)

    if policy in ("real_graph", "shuffled_graph"):
        edge_map: dict[tuple[str, str], GraphEdge] = {}
        for e in active_graph.edges:
            if e.edge_kind == EdgeKind.CONTAINS:
                continue
            pair = (e.src_tool, e.dst_tool)
            prev = edge_map.get(pair)
            if prev is None or e.smoothed_failure_rate > prev.smoothed_failure_rate:
                edge_map[pair] = e

        scored: list[tuple[float, int, str, GapProposal]] = []
        for tpl in feasible_templates:
            path = tuple(str(x) for x in tpl["path"])
            matched_edges = [
                edge_map[(path[i], path[i + 1])]
                for i in range(len(path) - 1)
                if (path[i], path[i + 1]) in edge_map
            ]
            if matched_edges:
                risk = max(e.smoothed_failure_rate for e in matched_edges)
                harms = sum(e.silent_harms for e in matched_edges)
                exp_cnt = sum(e.exposures for e in matched_edges)
                witnesses = tuple(sorted({w for e in matched_edges for w in e.witness_runs}))
            else:
                risk = 0.25
                harms = 0
                exp_cnt = 0
                witnesses = ()
            proposal = GapProposal(
                policy=policy,
                seed=seed,
                path=path,
                observed_count=exp_cnt,
                risk=risk,
                uncertainty=1.0 / math.sqrt(1.0 + exp_cnt),
                family=str(tpl["family"]),
                params=dict(tpl["params"]),
                witness_refs=witnesses,
                is_hypothesis=(exp_cnt == 0),
                identifiable=is_identifiable,
            )
            scored.append((-risk, -harms, "->".join(path), proposal))
        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        return tuple(item[3] for item in scored[:budget])

    if policy == "timeevo_cluster":
        # Cluster failures by (tool_id, error_code) — strictly blind to graph edges, respects cutoff/eco!
        cluster_counts: dict[tuple[str, str], int] = defaultdict(int)
        for step in traces:
            if (
                step.split == "dev"
                and step.eco_version == graph.eco_version
                and _trace_within_cutoff(step, graph.cutoff)
                and not step.ok
            ):
                cluster_counts[(step.tool_id, step.error_code or "UNKNOWN")] += 1
        scored_te: list[tuple[int, int, str, GapProposal]] = []
        for tpl in feasible_templates:
            path = tuple(str(x) for x in tpl["path"])
            path_set = set(path)
            matched_clusters = [
                (k, cnt) for k, cnt in cluster_counts.items() if k[0] in path_set
            ]
            total_fails = sum(cnt for _, cnt in matched_clusters)
            distinct_clusters = len(matched_clusters)
            prop = GapProposal(
                policy=policy,
                seed=seed,
                path=path,
                observed_count=total_fails,
                risk=(total_fails + 1) / (total_fails + 2),
                uncertainty=1.0 / math.sqrt(1.0 + total_fails),
                family=str(tpl["family"]),
                params=dict(tpl["params"]),
                witness_refs=tuple(sorted(f"{t}:{err}={cnt}" for (t, err), cnt in matched_clusters)),
                is_hypothesis=False,
            )
            scored_te.append((-total_fails, -distinct_clusters, "->".join(path), prop))
        scored_te.sort(key=lambda x: (x[0], x[1], x[2]))
        return tuple(x[3] for x in scored_te[:budget])

    if policy == "teal_batched":
        rng = random.Random(seed)
        indices = list(range(len(feasible_templates)))
        rng.shuffle(indices)
        out = []
        for idx in indices[:budget]:
            tpl = feasible_templates[idx]
            path = tuple(str(x) for x in tpl["path"])
            out.append(
                GapProposal(
                    policy=policy,
                    seed=seed,
                    path=path,
                    observed_count=0,
                    risk=0.5,
                    uncertainty=1.0,
                    family=str(tpl["family"]),
                    params=dict(tpl["params"]),
                    is_hypothesis=False,
                )
            )
        return tuple(out)

    if policy == "unknown_combo":
        # Mine full observed contiguous multi-step paths within single dev runs (<= cutoff).
        observed_full_paths: set[tuple[str, ...]] = set()
        by_run: dict[str, list[TraceStep]] = defaultdict(list)
        for step in traces:
            if (
                step.split == "dev"
                and step.eco_version == graph.eco_version
                and _trace_within_cutoff(step, graph.cutoff)
            ):
                by_run[step.run_id].append(step)
        for steps in by_run.values():
            seq_tools = tuple(s.tool_id for s in sorted(steps, key=lambda x: x.seq))
            for length in range(2, min(len(seq_tools), 5) + 1):
                for start in range(len(seq_tools) - length + 1):
                    observed_full_paths.add(seq_tools[start : start + length])

        all_obs_edges = [e for e in graph.edges if e.edge_kind != EdgeKind.CONTAINS and e.exposures > 0]
        dev_prior = (
            sum(e.smoothed_failure_rate for e in all_obs_edges) / len(all_obs_edges)
            if all_obs_edges
            else 0.5
        )
        rng = random.Random(seed)
        candidates: list[tuple[float, float, GapProposal]] = []
        for tpl in feasible_templates:
            path = tuple(str(x) for x in tpl["path"])
            if path in observed_full_paths:
                continue  # Full path was directly observed in a single dev run; focus on unseen combos!
            path_set = set(path)
            neighbors = [
                e for e in all_obs_edges if e.src_tool in path_set or e.dst_tool in path_set
            ]
            risk = (
                sum(e.smoothed_failure_rate for e in neighbors) / len(neighbors)
                if neighbors
                else dev_prior
            )
            neighbor_exp = sum(e.exposures for e in neighbors)
            uncertainty = 1.0 / math.sqrt(1.0 + neighbor_exp)
            priority = risk + uncertainty_weight * uncertainty
            prop = GapProposal(
                policy=policy,
                seed=seed,
                path=path,
                observed_count=0,
                risk=risk,
                uncertainty=uncertainty,
                family=str(tpl["family"]),
                params=dict(tpl["params"]),
                is_hypothesis=True,
            )
            candidates.append((-priority, rng.random(), prop))
        candidates.sort(key=lambda x: (x[0], x[1]))
        return tuple(x[2] for x in candidates[:budget])

    raise ValueError(f"Unknown gap proposal policy: {policy}")


def analyze_eco_drift(
    source_eco: EcoSnapshot,
    target_eco: EcoSnapshot,
    manifest: ToolManifest,
    graph: GraphView,
) -> DriftImpact:
    """Detect V1 -> V2 API changes and compute directional impact closure of affected tools (ADR-011).

    Directional propagation:
    - CONTAINS (parent -> dependency): propagate REVERSE (dep -> parent) so wrappers over a broken
      child tool are flagged RED.
    - DATA / STATE (producer -> consumer): propagate FORWARD (producer -> consumer) so downstream
      consumers of a broken producer are flagged RED, without falsely flagging upstream producers.
    """
    changed_ops: dict[str, str] = {}
    all_ops = set(source_eco.operation_fingerprints.keys()) | set(
        target_eco.operation_fingerprints.keys()
    )
    for op in sorted(all_ops):
        old_fp = source_eco.operation_fingerprints.get(op)
        new_fp = target_eco.operation_fingerprints.get(op)
        if old_fp == new_fp:
            continue
        if new_fp is None or old_fp is None or "breaking" in str(new_fp) or old_fp != new_fp:
            changed_ops[op] = DriftSeverity.RED.value

    impact_adj: dict[str, set[str]] = defaultdict(set)
    for tool in manifest.tools:
        declared_deps = set(tool.dependencies) | _collect_plan_actions(tool.composed_steps)
        declared_deps.discard(tool.tool_id)
        for dep in declared_deps:
            impact_adj[dep].add(tool.tool_id)
    for edge in graph.edges:
        if edge.edge_kind == EdgeKind.CONTAINS:
            impact_adj[edge.dst_tool].add(edge.src_tool)
        elif edge.edge_kind in (EdgeKind.DATA, EdgeKind.STATE):
            impact_adj[edge.src_tool].add(edge.dst_tool)

    affected: set[str] = set()
    blocked: set[str] = set()
    queue: deque[str] = deque(changed_ops.keys())
    while queue:
        cur = queue.popleft()
        if cur in affected:
            continue
        affected.add(cur)
        blocked.add(cur)
        for impacted in impact_adj.get(cur, ()):
            if impacted not in affected:
                queue.append(impacted)

    invalid_digests = (manifest.digest,) if affected and manifest.eco_version != target_eco.eco_version else ()
    return DriftImpact(
        source_eco=source_eco.eco_version,
        target_eco=target_eco.eco_version,
        changed_ops=changed_ops,
        affected_tools=tuple(sorted(affected)),
        blocked_tools=tuple(sorted(blocked)),
        invalid_manifest_digests=invalid_digests,
    )
