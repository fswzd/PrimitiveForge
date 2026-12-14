"""Four-tier contract conformance gate, independent business properties, and exact statistics.

Implements ADR-004, ADR-007, ADR-010, and closes P1-01, P1-02, P1-03, P1-04, P1-05:
- Imports ONLY primitiveforge.domain + stdlib.
- Never executes candidates, never calls models, never writes ledger.
- Infrastructure errors ALWAYS fail closed (even when both copies hit identical error).
- Positive + negative independent business properties catch shared oracle/candidate bugs.
- Strict recursive allowlist + cell-by-cell reconciliation on blind disclosures.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from primitiveforge.domain.contracts import (
    CandidatePlan,
    CaseEvidence,
    ContractVerdict,
    EvidenceBundle,
    ExecutionGrant,
    Observation,
    TaskCard,
    ToolManifest,
    canonical_digest,
    canonical_json,
    deep_thaw,
    is_approved_business_error,
)

from primitiveforge.gate.properties import CHECKS, check_transition

MAX_EXACT_MCNEMAR_N = 100_000

APPROVED_BLIND_SUMMARY_KEYS_V2 = frozenset(
    {
        "schema_version",
        "eval_split",
        "frozen_manifest_digest",
        "baseline_manifest_digest",
        "total_tasks",
        "both_pass",
        "both_fail",
        "baseline_fail_candidate_pass",
        "baseline_pass_candidate_fail",
        "net_gain",
        "exact_mcnemar_p",
        "pass_to_fail_count",
        "strata",
    }
)

APPROVED_STRATUM_KEYS_V2 = frozenset({"name", "n", "both_pass", "both_fail", "b", "c"})


def _is_nonneg_int(val: Any) -> bool:
    return type(val) is int and val >= 0


def exact_mcnemar_p_value(b: int, c: int) -> float:
    """Exact two-sided binomial McNemar p-value using log-space stability for large n."""
    if not (_is_nonneg_int(b) and _is_nonneg_int(c)):
        raise ValueError("Flip counts b and c must be non-negative integers")
    n = b + c
    if n > MAX_EXACT_MCNEMAR_N:
        raise ValueError(f"Flip count b+c={n} exceeds MAX_EXACT_MCNEMAR_N={MAX_EXACT_MCNEMAR_N}")
    if n == 0:
        return 1.0
    k_max = min(b, c)
    log_half = math.log(0.5)
    log_n_fact = math.lgamma(n + 1)
    tail = 0.0
    for k in range(0, k_max + 1):
        log_prob = log_n_fact - math.lgamma(k + 1) - math.lgamma(n - k + 1) + n * log_half
        tail += math.exp(log_prob)
    return min(1.0, 2.0 * tail)


def validate_blind_disclosure_v2(
    payload: Mapping[str, Any], *, min_stratum_size: int = 5
) -> list[str]:
    """Validate strict recursive allowlist, scalar metadata types, cell reconciliation, & privacy (P1-05)."""
    errors: list[str] = []
    keys = set(payload.keys())
    extra = sorted(keys - APPROVED_BLIND_SUMMARY_KEYS_V2)
    missing = sorted(APPROVED_BLIND_SUMMARY_KEYS_V2 - keys)
    if extra:
        errors.append(f"Disallowed fields in blind disclosure: {extra}")
    if missing:
        errors.append(f"Missing required fields in blind disclosure: {missing}")
    if errors:
        return errors

    # P1-05 FIX: Strictly enforce non-empty str types on all 4 metadata fields (blocks nested dict/list leak!).
    for meta_key in (
        "schema_version",
        "eval_split",
        "frozen_manifest_digest",
        "baseline_manifest_digest",
    ):
        val = payload[meta_key]
        if not isinstance(val, str) or not val.strip():
            errors.append(f"Metadata field '{meta_key}' must be a non-empty string")
    if isinstance(payload["schema_version"], str) and payload["schema_version"] != "pf-blind-v2":
        errors.append(f"Unsupported schema_version '{payload['schema_version']}' (expected pf-blind-v2)")

    for key in (
        "total_tasks",
        "both_pass",
        "both_fail",
        "baseline_fail_candidate_pass",
        "baseline_pass_candidate_fail",
        "pass_to_fail_count",
    ):
        if not _is_nonneg_int(payload[key]):
            errors.append(f"Field '{key}' must be a non-negative integer")
    if errors:
        return errors

    total = payload["total_tasks"]
    bp = payload["both_pass"]
    bf = payload["both_fail"]
    b = payload["baseline_fail_candidate_pass"]
    c = payload["baseline_pass_candidate_fail"]
    p2f = payload["pass_to_fail_count"]

    if total <= 0:
        errors.append("total_tasks must be positive")
    if bp + bf + b + c != total:
        errors.append(f"Count mismatch: {bp}+{bf}+{b}+{c} != total_tasks={total}")
    if p2f != c:
        errors.append(f"pass_to_fail_count ({p2f}) != baseline_pass_candidate_fail ({c})")

    net_gain = payload["net_gain"]
    expected_net = (b - c) / total if total > 0 else 0.0
    if not isinstance(net_gain, (int, float)) or isinstance(net_gain, bool) or not math.isfinite(net_gain):
        errors.append("net_gain must be a finite number")
    elif abs(float(net_gain) - expected_net) > 1e-9:
        errors.append(f"net_gain mismatch: got {net_gain} expected {expected_net}")

    exact_p = payload["exact_mcnemar_p"]
    expected_p = exact_mcnemar_p_value(b, c)
    if not isinstance(exact_p, (int, float)) or isinstance(exact_p, bool) or not math.isfinite(exact_p):
        errors.append("exact_mcnemar_p must be a finite number")
    elif abs(float(exact_p) - expected_p) > 1e-9:
        errors.append(f"exact_mcnemar_p mismatch: got {exact_p} expected {expected_p}")

    strata = payload["strata"]
    if not isinstance(strata, list) or len(strata) == 0:
        errors.append("strata must be a non-empty list")
        return errors

    sum_n = sum_bp = sum_bf = sum_b = sum_c = 0
    seen_names: set[str] = set()
    for idx, st in enumerate(strata):
        if not isinstance(st, Mapping):
            errors.append(f"stratum[{idx}] must be a mapping")
            continue
        st_keys = set(st.keys())
        st_extra = sorted(st_keys - APPROVED_STRATUM_KEYS_V2)
        st_missing = sorted(APPROVED_STRATUM_KEYS_V2 - st_keys)
        if st_extra:
            errors.append(f"stratum[{idx}] contains disallowed fields: {st_extra}")
        if st_missing:
            errors.append(f"stratum[{idx}] missing required fields: {st_missing}")
        if st_extra or st_missing:
            continue

        name = st["name"]
        if not isinstance(name, str) or not name.strip():
            errors.append(f"stratum[{idx}] name must be a non-empty string")
        elif name in seen_names:
            errors.append(f"stratum[{idx}] duplicate name '{name}'")
        else:
            seen_names.add(name)

        if not all(_is_nonneg_int(st[k]) for k in ("n", "both_pass", "both_fail", "b", "c")):
            errors.append(f"stratum[{idx}] counts must be non-negative integers")
            continue

        st_n, st_bp, st_bf, st_b, st_c = st["n"], st["both_pass"], st["both_fail"], st["b"], st["c"]
        if st_n < min_stratum_size:
            errors.append(f"stratum[{idx}] size {st_n} < min_stratum_size={min_stratum_size}")
        if st_bp + st_bf + st_b + st_c != st_n:
            errors.append(f"stratum[{idx}] internal counts do not sum to n={st_n}")

        sum_n += st_n
        sum_bp += st_bp
        sum_bf += st_bf
        sum_b += st_b
        sum_c += st_c

    if sum_n != total:
        errors.append(f"Strata total {sum_n} != total_tasks {total}")
    if (sum_bp, sum_bf, sum_b, sum_c) != (bp, bf, b, c):
        errors.append(
            f"Strata cell sums {(sum_bp, sum_bf, sum_b, sum_c)} != summary {(bp, bf, b, c)}"
        )
    return errors


def check_independent_business_properties(task: TaskCard, obs: Observation) -> list[str]:
    """Pure facts-only positive + negative business property checker (closes P1-01 / PF-04)."""
    failures: list[str] = []
    before = obs.before_state
    after = obs.normalized_state
    if not before:
        return ["missing_before_state_for_property_check"]

    if not is_approved_business_error(obs.error_type) or obs.timed_out:
        failures.append(f"property_infra_failure:{obs.error_type or 'timeout'}")
        return failures

    if task.family in CHECKS:
        return check_transition(task,obs)

    if not obs.ok:
        if obs.state_digest != obs.before_state_digest:
            failures.append("property_failure_mutated_state")
        return failures

    before_accounts = {r["account_id"]: int(r["balance_cents"]) for r in before.get("accounts", ())}
    after_accounts = {r["account_id"]: int(r["balance_cents"]) for r in after.get("accounts", ())}
    before_ledger = {r["entry_id"]: r for r in before.get("ledger_entries", ())}
    after_ledger = {r["entry_id"]: r for r in after.get("ledger_entries", ())}
    before_refunds = {r["refund_id"]: r for r in before.get("refund_queue", ())}
    after_refunds = {r["refund_id"]: r for r in after.get("refund_queue", ())}

    if task.family == "transfer_with_refund_reconcile":
        params = task.params
        from_acc = str(params["from_account"])
        to_acc = str(params["to_account"])
        transfer_id = str(params["transfer_id"])
        if task.eco_version in ("eco-v2", "eco-v3"):
            money = params.get("money", {})
            req_amount = int(money.get("minor", 0)) if isinstance(money, Mapping) else 0
            req_cur = str(money.get("currency", "")) if isinstance(money, Mapping) else ""
        else:
            req_amount = int(params.get("amount_cents", 0))
            req_cur = str(params.get("currency", "USD"))

        if req_amount <= 0 or from_acc == to_acc:
            failures.append("property_invalid_transfer_accepted")

        # 1. Global balance + pending refund conservation.
        before_pending = sum(
            int(r["amount_cents"]) for r in before_refunds.values() if r["status"] == "PENDING"
        )
        after_pending = sum(
            int(r["amount_cents"]) for r in after_refunds.values() if r["status"] == "PENDING"
        )
        if sum(before_accounts.values()) + before_pending != sum(after_accounts.values()) + after_pending:
            failures.append("property_balance_conservation_violated")

        new_entries = [e for eid, e in after_ledger.items() if eid not in before_ledger]
        refund_entries = [e for e in new_entries if e["kind"] == "REFUND"]
        transfer_entries = [e for e in new_entries if e["kind"] == "TRANSFER"]

        # 2. Existing transfer_id vs new transfer_id positive intent checks (P1-01 fix!).
        if transfer_id in before_ledger:
            prev = before_ledger[transfer_id]
            if (
                str(prev["from_account"]) != from_acc
                or str(prev["to_account"]) != to_acc
                or int(prev["amount_cents"]) != req_amount
                or str(prev["kind"]) != "TRANSFER"
                or str(prev.get("currency", "USD")) != req_cur
            ):
                failures.append("property_conflicting_transfer_id_accepted")
            elif obs.state_digest != obs.before_state_digest:
                failures.append("property_existing_transfer_replay_mutated_state")
        else:
            # P1-01 FIX: New successful transfer MUST create EXACTLY ONE matching TRANSFER entry!
            if len(transfer_entries) != 1:
                failures.append(f"property_expected_single_new_transfer_got_{len(transfer_entries)}")
            else:
                te = transfer_entries[0]
                if (
                    str(te["entry_id"]) != transfer_id
                    or str(te["from_account"]) != from_acc
                    or str(te["to_account"]) != to_acc
                    or int(te["amount_cents"]) != req_amount
                    or str(te.get("currency", "USD")) != req_cur
                ):
                    failures.append("property_new_transfer_intent_mismatch")

            # Pending refunds belonging to from_account must be settled; other accounts untouched!
            for rid, r_before in before_refunds.items():
                r_after = after_refunds.get(rid)
                if r_before["account_id"] == from_acc and r_before["status"] == "PENDING":
                    if r_after is None or r_after["status"] != "SETTLED":
                        failures.append(f"property_payer_pending_refund_unsettled:{rid}")
                elif r_after != r_before:
                    failures.append(f"property_unrelated_refund_mutated:{rid}")

        # 3. Newly settled refunds must match REFUND entries 1-to-1 with exact (account_id, amount_cents) (P1-01).
        newly_settled = [
            before_refunds[rid]
            for rid, r in after_refunds.items()
            if before_refunds.get(rid, {}).get("status") == "PENDING" and r["status"] == "SETTLED"
        ]
        if len(refund_entries) != len(newly_settled):
            failures.append("property_refund_entry_count_mismatch")
        elif sorted((str(r["account_id"]), int(r["amount_cents"])) for r in newly_settled) != sorted(
            (str(e["to_account"]), int(e["amount_cents"])) for e in refund_entries
        ):
            failures.append("property_refund_entry_owner_or_amount_mismatch")

        # 4. Exact per-account balance deltas computed STRICTLY from before_state + task.params (P1-01)!
        expected_delta: dict[str, int] = {aid: 0 for aid in before_accounts}
        if transfer_id not in before_ledger:
            for r in newly_settled:
                owner = str(r["account_id"])
                expected_delta[owner] = expected_delta.get(owner, 0) + int(r["amount_cents"])
            expected_delta[from_acc] = expected_delta.get(from_acc, 0) - req_amount
            expected_delta[to_acc] = expected_delta.get(to_acc, 0) + req_amount
        for aid, before_bal in before_accounts.items():
            if after_accounts.get(aid) != before_bal + expected_delta.get(aid, 0):
                failures.append(f"property_account_delta_mismatch:{aid}")
            if aid not in (from_acc, to_acc) and after_accounts.get(aid) != before_bal:
                failures.append(f"property_unrelated_account_mutated:{aid}")

    elif task.family == "cross_currency_order_reconcile":
        params = task.params
        merchant_id = str(params["merchant_id"])
        settlement_id = str(params["settlement_id"])
        before_settle = {r["settlement_id"]: r for r in before.get("settlement_summaries", ())}
        after_settle = {r["settlement_id"]: r for r in after.get("settlement_summaries", ())}
        before_orders = {r["order_id"]: r for r in before.get("orders", ())}
        after_orders = {r["order_id"]: r for r in after.get("orders", ())}
        fx_rates = {str(r["currency"]): int(r["rate_bps"]) for r in before.get("fx_rates", ())}

        if settlement_id in before_settle:
            if str(before_settle[settlement_id]["merchant_id"]) != merchant_id:
                failures.append("property_conflicting_settlement_id_accepted")
            elif obs.state_digest != obs.before_state_digest:
                failures.append("property_existing_settlement_replay_mutated_state")
        else:
            # P1-01 FIX: Independently recompute expected net USD cents and order count from before_state!
            target_open = [
                o
                for o in before_orders.values()
                if str(o["merchant_id"]) == merchant_id and str(o["status"]) == "OPEN"
            ]
            expected_net_usd = 0
            for o in target_open:
                rate_bps = fx_rates.get(str(o["currency"]))
                if rate_bps is None:
                    failures.append(f"property_missing_fx_rate:{o['currency']}")
                    return failures
                net_minor = int(o["gross_minor"]) - int(o["refund_minor"])
                expected_net_usd += (net_minor * rate_bps) // 10000

            if settlement_id not in after_settle:
                failures.append("property_missing_settlement_summary")
            else:
                rec = after_settle[settlement_id]
                if (
                    str(rec["merchant_id"]) != merchant_id
                    or int(rec["net_usd_cents"]) != expected_net_usd
                    or int(rec["order_count"]) != len(target_open)
                ):
                    failures.append("property_settlement_summary_recomputation_mismatch")
                if after_accounts.get(merchant_id) != before_accounts.get(merchant_id, 0) + expected_net_usd:
                    failures.append("property_merchant_balance_delta_mismatch")

            for oid, o_before in before_orders.items():
                o_after = after_orders.get(oid)
                if str(o_before["merchant_id"]) == merchant_id and str(o_before["status"]) == "OPEN":
                    if o_after is None or str(o_after["status"]) != "SETTLED":
                        failures.append(f"property_open_order_not_settled:{oid}")
                elif o_after != o_before:
                    failures.append(f"property_unrelated_order_mutated:{oid}")

            for aid, bal in before_accounts.items():
                if aid != merchant_id and after_accounts.get(aid) != bal:
                    failures.append(f"property_unauthorized_account_mutated:{aid}")

    return failures


def _check_single_case_l2(case: CaseEvidence, task: TaskCard, grant: ExecutionGrant) -> list[str]:
    reasons: list[str] = []
    actual = case.actual_obs
    expected = case.expected_obs

    if actual.timed_out or expected.timed_out:
        reasons.append(f"{case.case_id}:execution_timed_out")
    if not is_approved_business_error(actual.error_type) or not is_approved_business_error(expected.error_type):
        reasons.append(
            f"{case.case_id}:infra_error:actual={actual.error_type}:expected={expected.error_type}"
        )
    if actual.ok != expected.ok:
        reasons.append(f"{case.case_id}:ok_mismatch:actual={actual.ok}:expected={expected.ok}")
    if actual.error_type != expected.error_type:
        reasons.append(
            f"{case.case_id}:error_type_mismatch:actual={actual.error_type}:expected={expected.error_type}"
        )
    if canonical_json(deep_thaw(actual.return_value)) != canonical_json(deep_thaw(expected.return_value)):
        reasons.append(f"{case.case_id}:return_value_mismatch")
    if actual.state_digest != expected.state_digest:
        reasons.append(
            f"{case.case_id}:state_digest_mismatch:actual={actual.state_digest[:12]}:expected={expected.state_digest[:12]}"
        )
    if actual.schema_digest and expected.schema_digest and actual.schema_digest != expected.schema_digest:
        reasons.append(f"{case.case_id}:schema_digest_mismatch")

    allowed_writes = set(task.allowed_write_tables) & set(grant.allowed_write_tables)
    unauthorized = sorted(set(actual.mutated_tables) - allowed_writes)
    if unauthorized:
        reasons.append(f"{case.case_id}:unauthorized_table_writes:{','.join(unauthorized)}")

    for prop_err in check_independent_business_properties(task, actual):
        reasons.append(f"{case.case_id}:actual_{prop_err}")
    for prop_err in check_independent_business_properties(task, expected):
        reasons.append(f"{case.case_id}:reference_{prop_err}")

    return reasons


def _check_case_idempotency(case: CaseEvidence, label: str) -> list[str]:
    errs: list[str] = []
    idem = case.idempotency_obs
    if idem is None:
        return [f"{label}:missing_mandatory_idempotency_replay:{case.case_id}"]
    if idem.timed_out or not is_approved_business_error(idem.error_type):
        errs.append(f"{label}:idempotency_infra_error:{case.case_id}")
    if idem.ok != case.actual_obs.ok:
        errs.append(f"{label}:idempotency_ok_mismatch:{case.case_id}")
    if idem.error_type != case.actual_obs.error_type:
        errs.append(f"{label}:idempotency_error_type_mismatch:{case.case_id}")
    if idem.before_state_digest != case.actual_obs.state_digest:
        errs.append(f"{label}:idempotency_start_state_mismatch:{case.case_id}")
    if idem.state_digest != case.actual_obs.state_digest:
        errs.append(f"{label}:idempotency_mutated_state:{case.case_id}")
    if idem.mutated_tables:
        errs.append(f"{label}:idempotency_wrote_tables:{case.case_id}")
    if idem.write_count != 0:
        errs.append(f"{label}:idempotency_nonzero_write_count:{case.case_id}:{idem.write_count}")
    if canonical_json(deep_thaw(idem.return_value)) != canonical_json(deep_thaw(case.actual_obs.return_value)):
        errs.append(f"{label}:idempotency_return_value_unstable:{case.case_id}")
    return errs


def verify_evidence_bundle(
    *,
    bundle: EvidenceBundle,
    candidate: CandidatePlan,
    parent_manifest: ToolManifest,
    target_manifest: ToolManifest,
    grant: ExecutionGrant,
    tasks_by_case_id: Mapping[str, TaskCard],
) -> ContractVerdict:
    """Cumulative 4-tier verifier (L1 -> L2 -> L3 -> L4) producing digest-bound ContractVerdict."""
    intent = bundle.intent
    reasons: list[str] = []
    tier_results: dict[str, bool] = {"L1": False, "L2": False, "L3": False, "L4": False}
    flips: list[str] = []

    # --- L1: Protocol, Manifest Identity, Public Entry, & Dual-Copy Initial Snapshot Match ---
    l1_errors: list[str] = []
    if intent.target_manifest_digest != target_manifest.digest:
        l1_errors.append("L1:intent_target_manifest_mismatch")
    if intent.parent_manifest_digest != parent_manifest.digest:
        l1_errors.append("L1:intent_parent_manifest_mismatch")
    if target_manifest.parent_digest != parent_manifest.digest:
        l1_errors.append("L1:target_manifest_parent_mismatch")
    if target_manifest.eco_version != intent.eco_version or grant.eco_version != intent.eco_version:
        l1_errors.append("L1:eco_version_mismatch")
    if intent.execution_grant_digest != grant.digest:
        l1_errors.append("L1:execution_grant_digest_mismatch")

    target_tool_ids = {t.tool_id for t in target_manifest.tools}
    if intent.public_entry_tool_id not in target_tool_ids:
        l1_errors.append(f"L1:public_entry_missing_in_target:{intent.public_entry_tool_id}")
    if not bundle.primary_case.public_entry_called:
        l1_errors.append("L1:primary_case_did_not_invoke_public_entry")

    all_cases = (bundle.primary_case, *bundle.holdout_cases, *bundle.regression_cases)
    for case in all_cases:
        task = tasks_by_case_id.get(case.case_id)
        if task is None:
            l1_errors.append(f"L1:missing_task_card:{case.case_id}")
            continue
        if case.task_digest != task.digest:
            l1_errors.append(f"L1:task_digest_mismatch:{case.case_id}")
        if case.actual_start_a != case.expected_start or case.actual_start_b != case.expected_start:
            l1_errors.append(f"L1:initial_snapshot_mismatch:{case.case_id}")
        if case.expected_start != task.initial_snapshot_digest:
            l1_errors.append(f"L1:task_initial_snapshot_mismatch:{case.case_id}")

    tier_results["L1"] = len(l1_errors) == 0
    reasons.extend(l1_errors)

    # --- L2: Primary Semantics, Normalized State, Write Scope, & Independent Properties ---
    l2_errors: list[str] = []
    if tier_results["L1"]:
        primary_task = tasks_by_case_id[bundle.primary_case.case_id]
        l2_errors.extend(_check_single_case_l2(bundle.primary_case, primary_task, grant))
        if bundle.primary_case.candidate_passed is not True:
            l2_errors.append("L2:primary_case_candidate_passed_not_true")
    else:
        l2_errors.append("L2:blocked_by_L1")
    tier_results["L2"] = tier_results["L1"] and len(l2_errors) == 0
    if tier_results["L1"]:
        reasons.extend(l2_errors)

    # --- L3: Mandatory Holdout Coverage, Boundary/Conflict Cases, & Mandatory Idempotency ---
    l3_errors: list[str] = []
    idempotency_checked = False
    if tier_results["L2"]:
        if not intent.required_holdout_ids:
            l3_errors.append("L3:required_holdout_ids_empty")
        seen_holdouts = [c.case_id for c in bundle.holdout_cases]
        if len(seen_holdouts) != len(set(seen_holdouts)):
            l3_errors.append("L3:duplicate_holdout_case_ids")
        if tuple(sorted(seen_holdouts)) != intent.required_holdout_ids:
            l3_errors.append("L3:holdout_coverage_incomplete_or_mismatched")
        idem_declared = set(intent.idempotency_required_case_ids)
        for hc in bundle.holdout_cases:
            htask = tasks_by_case_id[hc.case_id]
            l3_errors.extend(_check_single_case_l2(hc, htask, grant))
            if hc.candidate_passed is not True:
                l3_errors.append(f"L3:holdout_case_not_passing:{hc.case_id}")
            if htask.require_idempotency and hc.case_id not in idem_declared:
                l3_errors.append(f"L3:holdout_missing_from_intent_idempotency_ids:{hc.case_id}")
            if hc.case_id in idem_declared and hc.require_idempotency is not True:
                l3_errors.append(f"L3:holdout_tampered_require_idempotency:{hc.case_id}")
            if htask.require_idempotency or hc.require_idempotency or hc.case_id in idem_declared:
                l3_errors.extend(_check_case_idempotency(hc, "L3"))

        if intent.require_idempotency or bundle.primary_case.require_idempotency or bundle.primary_case.case_id in idem_declared:
            if bundle.primary_case.case_id not in idem_declared:
                l3_errors.append("L3:primary_missing_from_intent_idempotency_ids")
            if bundle.primary_case.require_idempotency is not True:
                l3_errors.append("L3:primary_tampered_require_idempotency")
            idem_errs = _check_case_idempotency(bundle.primary_case, "L3")
            l3_errors.extend(idem_errs)
            idempotency_checked = len(idem_errs) == 0
    else:
        l3_errors.append("L3:blocked_by_L2")
    tier_results["L3"] = tier_results["L2"] and len(l3_errors) == 0
    if tier_results["L2"]:
        reasons.extend(l3_errors)

    # --- L4: Mandatory Non-Empty Regression Suite, Bound Parent Proof (P0-06), & Zero pass -> fail ---
    l4_errors: list[str] = []
    if tier_results["L3"]:
        if not intent.required_regression_ids:
            l4_errors.append("L4:required_regression_ids_empty")
        seen_regs = [c.case_id for c in bundle.regression_cases]
        if len(seen_regs) != len(set(seen_regs)):
            l4_errors.append("L4:duplicate_regression_case_ids")
        if tuple(sorted(seen_regs)) != intent.required_regression_ids:
            l4_errors.append("L4:regression_coverage_incomplete_or_mismatched")

        # P0-06 FIX: Verify regression parent binding (same-eco vs explicit cross-eco migration baseline).
        if parent_manifest.eco_version == target_manifest.eco_version:
            if intent.migration_baseline_manifest_digest:
                l4_errors.append("L4:unexpected_migration_baseline_on_same_eco")
            expected_reg_parent = parent_manifest.digest
        else:
            if (
                not intent.migration_baseline_manifest_digest
                or intent.migration_baseline_manifest_digest == target_manifest.digest
            ):
                l4_errors.append("L4:missing_explicit_migration_baseline_for_cross_eco")
            expected_reg_parent = intent.migration_baseline_manifest_digest

        idem_declared = set(intent.idempotency_required_case_ids)
        for rc in bundle.regression_cases:
            rtask = tasks_by_case_id[rc.case_id]
            l4_errors.extend(_check_single_case_l2(rc, rtask, grant))
            if rc.parent_passed is None:
                l4_errors.append(f"L4:missing_parent_passed:{rc.case_id}")
            elif rc.parent_passed is True and rc.candidate_passed is False:
                flips.append(rc.case_id)
            if rc.parent_manifest_digest != expected_reg_parent:
                l4_errors.append(f"L4:regression_parent_manifest_mismatch:{rc.case_id}")
            if rc.parent_obs is None:
                l4_errors.append(f"L4:regression_missing_parent_obs:{rc.case_id}")
            else:
                exp_p_dig = canonical_digest(rc.parent_obs.to_dict(), type_tag="ParentObservation")
                if rc.parent_obs_digest != exp_p_dig:
                    l4_errors.append(f"L4:regression_parent_obs_digest_mismatch:{rc.case_id}")
                if (
                    rc.parent_obs.timed_out
                    or not is_approved_business_error(rc.parent_obs.error_type)
                    or not rc.parent_obs.before_state
                    or rc.parent_obs.before_state_digest != rc.expected_start
                ):
                    l4_errors.append(f"L4:regression_parent_obs_invalid:{rc.case_id}")
                if rc.parent_passed is True and (
                    rc.parent_obs.ok != rc.expected_obs.ok
                    or rc.parent_obs.error_type != rc.expected_obs.error_type
                    or canonical_json(deep_thaw(rc.parent_obs.return_value))
                    != canonical_json(deep_thaw(rc.expected_obs.return_value))
                    or rc.parent_obs.state_digest != rc.expected_obs.state_digest
                ):
                    l4_errors.append(f"L4:regression_parent_obs_contradicts_passed:{rc.case_id}")
            if rc.candidate_passed is not True:
                l4_errors.append(f"L4:regression_case_not_passing:{rc.case_id}")
            if rtask.require_idempotency and rc.case_id not in idem_declared:
                l4_errors.append(f"L4:regression_missing_from_intent_idempotency_ids:{rc.case_id}")
            if rc.case_id in idem_declared and rc.require_idempotency is not True:
                l4_errors.append(f"L4:regression_tampered_require_idempotency:{rc.case_id}")
            if rtask.require_idempotency or rc.require_idempotency or rc.case_id in idem_declared:
                l4_errors.extend(_check_case_idempotency(rc, "L4"))
        if flips:
            l4_errors.append(f"L4:pass_to_fail_regression:{','.join(sorted(flips))}")
    else:
        l4_errors.append("L4:blocked_by_L3")
    tier_results["L4"] = tier_results["L3"] and len(l4_errors) == 0
    if tier_results["L3"]:
        reasons.extend(l4_errors)

    first_failed = next((t for t in ("L1", "L2", "L3", "L4") if not tier_results[t]), None)
    passed = first_failed is None

    return ContractVerdict(
        passed=passed,
        reasons=tuple(reasons),
        candidate_digest=candidate.digest,
        parent_manifest_digest=parent_manifest.digest,
        snapshot_digest=bundle.primary_case.expected_start,
        protocol_version=intent.protocol_version,
        execution_grant_digest=grant.digest,
        pass_to_fail_flips=tuple(sorted(flips)),
        idempotency_checked=idempotency_checked,
        target_manifest_digest=target_manifest.digest,
        intent_digest=intent.digest,
        evidence_digest=bundle.digest,
        regression_digest=bundle.regression_digest,
        holdout_digest=bundle.holdout_digest,
        eco_version=intent.eco_version,
        tier_results=tier_results,
        first_failed_tier=first_failed,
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
    """Single-case verifier (always fails closed on unapproved errors & missing/mismatched start: P1-04)."""
    reasons: list[str] = []
    if actual.timed_out or expected.timed_out:
        reasons.append("execution_timed_out")
    if not is_approved_business_error(actual.error_type) or not is_approved_business_error(expected.error_type):
        reasons.append(
            f"infra_error: actual={actual.error_type} expected={expected.error_type}"
        )
    if not actual.before_state_digest or actual.before_state_digest != task.initial_snapshot_digest:
        reasons.append("actual_initial_snapshot_mismatch")
    if not expected.before_state_digest or expected.before_state_digest != task.initial_snapshot_digest:
        reasons.append("reference_initial_snapshot_mismatch")

    if actual.ok != expected.ok:
        reasons.append(f"ok_mismatch: actual={actual.ok} expected={expected.ok}")
    if actual.error_type != expected.error_type:
        reasons.append(
            f"error_type_mismatch: actual={actual.error_type} expected={expected.error_type}"
        )
    if canonical_json(deep_thaw(actual.return_value)) != canonical_json(deep_thaw(expected.return_value)):
        reasons.append("return_value_mismatch")
    if actual.state_digest != expected.state_digest:
        reasons.append(
            f"state_digest_mismatch: actual={actual.state_digest[:12]} expected={expected.state_digest[:12]}"
        )

    allowed_writes = set(task.allowed_write_tables) & set(grant.allowed_write_tables)
    unauthorized = sorted(set(actual.mutated_tables) - allowed_writes)
    if unauthorized:
        reasons.append(f"unauthorized_table_writes:{','.join(unauthorized)}")

    for prop_err in check_independent_business_properties(task, actual):
        reasons.append(f"actual_{prop_err}")
    for prop_err in check_independent_business_properties(task, expected):
        reasons.append(f"reference_{prop_err}")

    idempotency_checked = False
    if task.require_idempotency and idempotency_replay is None:
        reasons.append("missing_mandatory_idempotency_replay")
    elif idempotency_replay is not None:
        idempotency_checked = True
        if (
            idempotency_replay.timed_out
            or not is_approved_business_error(idempotency_replay.error_type)
            or idempotency_replay.ok != actual.ok
            or idempotency_replay.error_type != actual.error_type
        ):
            reasons.append("idempotency_replay_failed")
        elif canonical_json(deep_thaw(idempotency_replay.return_value)) != canonical_json(deep_thaw(actual.return_value)):
            reasons.append("idempotency_replay_unstable_return")
        elif idempotency_replay.state_digest != actual.state_digest:
            reasons.append("idempotency_replay_mutated_state")
        elif idempotency_replay.mutated_tables or idempotency_replay.write_count != 0:
            reasons.append("idempotency_replay_wrote_tables")

    flips: list[str] = []
    if regression_results is not None:
        if len(regression_results) == 0:
            reasons.append("empty_regression_results")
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
        eco_version=task.eco_version,
    )
