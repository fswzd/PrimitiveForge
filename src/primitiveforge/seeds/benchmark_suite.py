"""Deterministic benchmark inputs. Blind cards stay in the evaluator, never in traces."""

from dataclasses import dataclass, replace

from primitiveforge.domain import business as b
from primitiveforge.domain.contracts import (
    CandidatePlan,
    PlanStep,
    TaskCard,
    ToolActionKind,
    ToolSpec,
    TraceStep,
    canonical_digest,
)
from primitiveforge.seeds import transfer_world as seeds


@dataclass(frozen=True)
class BenchmarkSuite:
    tasks: tuple[TaskCard, ...]

    @property
    def suite_digest(self):
        return canonical_digest([task.to_dict() for task in self.tasks], type_tag="BenchmarkSuite")


def _params(family, split, index, eco):
    # Each task starts on a cold copy. Rotate entities and boundary values between splits.
    offset = {"dev": 0, "holdout": 6, "blind": 3}[split]
    n = (index + offset) % 10 + 1
    edge = split == "holdout" and index == 2
    boundary = split == "holdout" and index == 1
    key = f"{split}-{b.FIELDS[family][0]}-{index}"
    buyer, shop = f"buyer{n}", f"shop{n}"
    if family == b.TRANSFER:
        source = "alice" if index % 2 == 0 else "carol"
        amount = (7500 if source == "alice" else 2500) - 71 * n
        if boundary:
            amount = 2500
        if edge:
            source, amount = "bob", 2001
        money = (
            dict(amount_cents=amount, currency="USD")
            if eco == "eco-v1"
            else dict(money=dict(minor=amount, currency="USD"))
        )
        return dict(transfer_id=key, from_account=source, to_account=buyer, **money)
    if family == b.COMMERCE:
        return dict(
            settlement_id=key, merchant_id=buyer if edge else "merchant_jp" if boundary else shop
        )
    if family == b.INVENTORY:
        qty = n + (5 if edge else 4 if boundary else n % 4 + 1)
        quantity = (
            dict(quantity_spec=dict(units=qty, unit_code="EA"))
            if eco == "eco-v3"
            else dict(qty=qty)
        )
        return dict(
            fulfillment_id=key,
            sku="sku-limited" if edge else f"sku-{n}",
            customer_id=buyer,
            **quantity,
        )
    if family == b.COUPON:
        return dict(
            checkout_id=key,
            customer_id=buyer,
            merchant_id=shop,
            gross_cents=100 if boundary else 1300 + 37 * n,
            coupon_code="OLD" if edge else "SAVE5" if boundary or index % 2 == 0 else "RATE15",
        )
    if family == b.SHIPMENT:
        return dict(
            claim_id=key,
            customer_id="buyer1" if edge else buyer,
            carrier_id="carrier_low" if edge else "carrier1" if boundary else f"carrier{n}",
        )
    reason = "PRICE" if index % 2 else "UNUSED"
    meta = (
        dict(cancellation_meta=dict(code=reason, initiated_by=buyer))
        if eco == "eco-v3"
        else dict(reason_code=reason)
    )
    return dict(
        cancel_id=key,
        subscription_id="ended" if edge else "sub-10" if boundary else f"sub-{n}",
        **meta,
    )


def _suite(digest, eco, split, size):
    cards = []
    for family in b.FIELDS:
        for index in range(size):
            p = _params(family, split, index, eco)
            b.validate_task(family, p, eco)
            cards.append(
                TaskCard(
                    task_id=f"{split}-{list(b.FIELDS).index(family)}-{index}",
                    family=family,
                    params=p,
                    initial_snapshot_digest=digest,
                    allowed_write_tables=b.TABLES[family],
                    protocol_version=seeds.PROTOCOL_VERSION,
                    seed=len(cards),
                    public_goal=b.GOALS[family],
                    eco_version=eco,
                )
            )
    return BenchmarkSuite(tuple(cards))


def build_dev_benchmark_tasks(initial_snapshot_digest, eco_version="eco-v1"):
    return _suite(initial_snapshot_digest, eco_version, "dev", 6).tasks


def build_holdout_benchmark_tasks(initial_snapshot_digest, eco_version="eco-v1"):
    return _suite(initial_snapshot_digest, eco_version, "holdout", 3).tasks


def build_sealed_blind_60_tasks(initial_snapshot_digest, eco_version="eco-v1"):
    suite = _suite(initial_snapshot_digest, eco_version, "blind", 10)
    return suite.tasks, suite.suite_digest


def _steps(family, p):
    if family == b.TRANSFER:
        return (
            PlanStep("get_account_balance", {"account_id": p["from_account"]}),
            *seeds.build_strong_iptc_l0_transfer_plan(p).steps,
        )
    if family == b.COMMERCE:
        return (
            PlanStep(
                "list_open_orders", {"merchant_id": p["merchant_id"]}, op="bind", bind_as="orders"
            ),
            seeds.build_valid_commerce_compose_tool().composed_steps[1],
            PlanStep("post_merchant_settlement", p),
        )
    actions = seeds.NEW_ACTIONS[family]
    if family == b.INVENTORY:
        return (
            PlanStep(actions[0], p, op="bind", bind_as="intent"),
            PlanStep(
                "",
                op="if",
                condition={"left": "$var.intent.already_fulfilled", "op": "==", "right": False},
                then_steps=(PlanStep(actions[1], {"sku": p["sku"]}),),
            ),
            PlanStep(actions[2], p),
        )
    if family == b.COUPON:
        return tuple(PlanStep(action, p) for action in actions)
    if family == b.SHIPMENT:
        return (
            PlanStep(
                actions[0],
                {k: p[k] for k in ("customer_id", "carrier_id")},
                op="bind",
                bind_as="delay_info",
            ),
            PlanStep(actions[1], dict(p, expected_comp_cents="$var.delay_info.total_comp_cents")),
        )
    return (
        PlanStep(
            actions[0], {"subscription_id": p["subscription_id"]}, op="bind", bind_as="sub_info"
        ),
        PlanStep(actions[1], dict(p, expected_refund_cents="$var.sub_info.prorated_refund_cents")),
    )


def build_strong_iptc_l0_plan_for_family(family, params):
    return CandidatePlan("strong", ToolActionKind.L0_SEED, _steps(family, params))


def build_naive_l0_plan_for_family(family, params):
    last = _steps(family, params)[-1]
    args = {k: 0 if k.startswith("expected_") else x for k, x in last.args.items()}
    return CandidatePlan("naive", ToolActionKind.L0_SEED, (PlanStep(last.action, args),))


def build_valid_compose_tool_for_family(family, eco_version="eco-v1"):
    names = b.fields(family, eco_version)
    if family == b.TRANSFER:
        return seeds.build_valid_compose_tool(eco_version)
    if family == b.COMMERCE:
        return replace(seeds.build_valid_commerce_compose_tool(), eco_version=eco_version)
    actions = seeds.NEW_ACTIONS[family]
    return ToolSpec(
        tool_id="reconcile_" + actions[-1],
        action_kind=ToolActionKind.COMPOSE_WRAP,
        version="2.0.0"
        if eco_version == "eco-v3" and family in (b.INVENTORY, b.SUBSCRIPTION)
        else "1.0.0",
        description=b.GOALS[family],
        applicable_when=b.GOALS[family],
        exclude_when="",
        schema=seeds.input_schema(names),
        allowed_tables=b.TABLES[family],
        idempotent=True,
        composed_steps=_steps(family, {name: "$" + name for name in names}),
        dependencies=actions,
        protected_contracts=(
            "intent_bound_idempotency",
            "stock_conservation" if family == b.INVENTORY else "balance_conservation",
        ),
        eco_version=eco_version,
        parent_tool_id=actions[-1],
    )


def build_dirty_candidate_for_family(family, params):
    # Make an unrelated mutation before an otherwise correct plan.
    return CandidatePlan(
        "dirty",
        ToolActionKind.COMPOSE_WRAP,
        (
            PlanStep(
                "release_expired_holds",
                {"sku": "sku-2" if params.get("sku") == "sku-1" else "sku-1"},
            ),
            *_steps(family, params),
        ),
    )


def build_six_family_dev_traces():
    traces = list(seeds.build_sample_dev_traces())
    for i, actions in enumerate(seeds.NEW_ACTIONS.values()):
        for seq, action in enumerate(actions, 1):
            traces.append(
                TraceStep(
                    run_id=f"dev-extra-{i}",
                    seq=seq,
                    split="dev",
                    eco_version="eco-v1",
                    tool_id=action,
                    tool_version="1.0.0",
                    input_refs=(f"result-{i}-{seq - 1}",) if seq > 1 and len(actions) == 2 else (),
                    output_refs=(f"result-{i}-{seq}",),
                    read_keys=("stock",) if seq == 3 else (),
                    write_keys=("stock",) if len(actions) == 3 and seq == 2 else (),
                    ok=True,
                    timestamp=f"2026-12-11T11:0{i}:0{seq}Z",
                )
            )
    return tuple(traces)


def build_six_family_gap_templates():
    templates = list(seeds.build_feasible_gap_templates())
    for family, actions in seeds.NEW_ACTIONS.items():
        path = actions if len(actions) == 3 else (actions[0], "get_account_balance", actions[1])
        templates.append(dict(path=path, family=family, params=_params(family, "dev", 0, "eco-v1")))
    return tuple(templates)
