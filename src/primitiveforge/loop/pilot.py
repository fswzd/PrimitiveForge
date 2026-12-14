"""Paired aggregate disclosure and preregistered pilot thresholds."""

from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence


def build_paired_blind_disclosure(
    *,
    eval_split: str,
    baseline_manifest_digest: str,
    frozen_manifest_digest: str,
    records: Sequence[tuple[str, bool, bool]],
    exact_mcnemar_fn: Callable[[int, int], float],
) -> dict[str, Any]:
    groups = {}
    if not records:
        raise ValueError("Empty paired sample")
    for name, base, candidate in records:
        if (
            not isinstance(name, str)
            or not name.strip()
            or type(base) is not bool
            or type(candidate) is not bool
        ):
            raise ValueError("Invalid pair")
        row = groups.setdefault(name, dict(name=name, n=0, both_pass=0, both_fail=0, b=0, c=0))
        row["n"] += 1
        cell = ("both_pass" if base else "b") if candidate else ("c" if base else "both_fail")
        row[cell] += 1

    def total(key):
        return sum(row[key] for row in groups.values())

    b, c = total("b"), total("c")
    return dict(
        schema_version="pf-blind-v2",
        eval_split=eval_split,
        baseline_manifest_digest=baseline_manifest_digest,
        frozen_manifest_digest=frozen_manifest_digest,
        total_tasks=len(records),
        both_pass=total("both_pass"),
        both_fail=total("both_fail"),
        baseline_fail_candidate_pass=b,
        baseline_pass_candidate_fail=c,
        pass_to_fail_count=c,
        net_gain=(b - c) / len(records),
        exact_mcnemar_p=exact_mcnemar_fn(b, c),
        strata=[groups[name] for name in sorted(groups)],
    )


def evaluate_pilot_decision_signals(
    *,
    real_graph_summary: Mapping[str, Any],
    shuffled_graph_summary: Mapping[str, Any],
    unknown_combo_rounds: Sequence[tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Rate pairs are (baseline, unknown), prequalified by the caller for sample size."""

    def flips(summary):
        return summary["baseline_fail_candidate_pass"] - summary["baseline_pass_candidate_fail"]

    real, shuffled = flips(real_graph_summary), flips(shuffled_graph_summary)
    n = real_graph_summary["total_tasks"]
    if n <= 0 or shuffled_graph_summary.get("total_tasks", n) != n:
        raise ValueError("Expected equal positive paired sample sizes")
    positive = sum(s["b"] > s["c"] for s in real_graph_summary["strata"])
    graph = real >= 6 and real * 10 >= n and positive >= 2 and real > shuffled
    streak = longest = 0
    for baseline, unknown in unknown_combo_rounds or ():
        qualifies = baseline > 0 and Decimal(str(unknown)) * 10 >= Decimal(str(baseline)) * 11
        streak = streak + 1 if qualifies else 0
        longest = max(longest, streak)
    if graph:
        decision = "PROCEED_CONFIRMATION_PAPER"
        rationale = "真图净增达到门槛，至少两族受益且优于打乱图。可申请独立确认实验。"
    elif longest >= 2:
        decision = "EXPLORE_UNKNOWN_COMBO_PAPER"
        rationale = "未知组合连续两轮相对提升至少 10%，可预注册独立探索实验。"
    else:
        decision = "STOP_GRAPH_CLAIM_SHIP_PRODUCT"
        rationale = "先导证据不足，停止扩大图策略主张，交付产品并报告负结果。"
    return dict(
        decision=decision,
        rationale=rationale,
        real_net_flips=real,
        real_net_gain=real / n,
        positive_families=positive,
        shuffled_net_flips=shuffled,
        shuffled_net_gain=shuffled / n,
        graph_signal_triggered=graph,
        unknown_combo_triggered=longest >= 2,
        unknown_combo_longest_streak=longest,
    )
