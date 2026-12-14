"""Canonical 16-tool SQLite manifest for six families and three ecosystem versions."""

from __future__ import annotations

from typing import Any

from primitiveforge.domain.contracts import (
    CandidatePlan,
    PlanStep,
    ToolActionKind,
    ToolManifest,
    ToolSpec,
    TraceStep,
)

from primitiveforge.domain import business

PROTOCOL_VERSION = "pf-v2-stage0"
DEFAULT_ROUTER_SLOTS = 8
TRANSFER_TASK_FAMILY = business.TRANSFER
COMMERCE_TASK_FAMILY = business.COMMERCE
INVENTORY_TASK_FAMILY = business.INVENTORY
COUPON_TASK_FAMILY = business.COUPON
SHIPMENT_TASK_FAMILY = business.SHIPMENT
SUBSCRIPTION_TASK_FAMILY = business.SUBSCRIPTION

TRANSFER_ALLOWED_TABLES = business.TABLES[business.TRANSFER]
COMMERCE_ALLOWED_TABLES = business.TABLES[business.COMMERCE]
INVENTORY_ALLOWED_TABLES = business.TABLES[business.INVENTORY]
COUPON_ALLOWED_TABLES = business.TABLES[business.COUPON]
SHIPMENT_ALLOWED_TABLES = business.TABLES[business.SHIPMENT]
SUBSCRIPTION_ALLOWED_TABLES = business.TABLES[business.SUBSCRIPTION]
ALL_ALLOWED_TABLES = tuple(dict.fromkeys(t for tables in business.TABLES.values() for t in tables))

NEW_ACTIONS = {
    INVENTORY_TASK_FAMILY: (
        "check_fulfillment_intent",
        "release_expired_holds",
        "reserve_and_fulfill_stock",
    ),
    COUPON_TASK_FAMILY: ("validate_and_redeem_coupon", "post_checkout_payment"),
    SHIPMENT_TASK_FAMILY: ("inspect_delayed_shipments", "settle_delay_compensation"),
    SUBSCRIPTION_TASK_FAMILY: ("inspect_subscription_proration", "cancel_subscription_with_refund"),
}

L0_ACTION_NAMES = (
    "get_account_balance",
    "check_transfer_intent",
    "settle_pending_refunds",
    "post_transfer",
    "list_open_orders",
    "get_fx_rate",
    "post_merchant_settlement",
    *(action for actions in NEW_ACTIONS.values() for action in actions),
)


def input_schema(names):
    props = {}
    for name in names:
        if name in business.NESTED:
            props[name] = input_schema(business.NESTED[name])
        elif name in business.NUMBERS or name.startswith("expected_"):
            props[name] = {"type": "integer", "minimum": 0 if name.startswith("expected_") else 1}
        else:
            props[name] = {"type": "string", "minLength": 1}
    return {"type": "object", "required": list(names), "properties": props}


def _additional_tools(eco):
    def spec(family, index, description, names, tables, *codes):
        return ToolSpec(
            tool_id=NEW_ACTIONS[family][index],
            version="2.0.0"
            if {"quantity_spec", "cancellation_meta"}.intersection(names)
            else "1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description=description,
            applicable_when=business.GOALS[family],
            exclude_when="",
            schema=input_schema(names),
            allowed_tables=tables,
            idempotent=True,
            eco_version=eco,
            diagnostic_codes=codes,
        )

    inv = business.fields(business.INVENTORY, eco)
    coupon = business.fields(business.COUPON, eco)
    return (
        spec(
            business.INVENTORY,
            0,
            "Check fulfillment intent before releasing holds.",
            inv,
            ("fulfillments",),
            "INTENT_CONFLICT",
            "ECO_SCHEMA_MISMATCH",
        ),
        spec(
            business.INVENTORY,
            1,
            "Reclaim expired inventory holds for a SKU.",
            ("sku",),
            ("inventory_items", "inventory_holds"),
        ),
        spec(
            business.INVENTORY,
            2,
            "Reserve available stock and record fulfillment.",
            inv,
            ("inventory_items", "fulfillments"),
            "INSUFFICIENT_INVENTORY",
            "INTENT_CONFLICT",
            "ECO_SCHEMA_MISMATCH",
        ),
        spec(
            business.COUPON,
            0,
            "Validate spend and redeem a flat or percentage coupon.",
            coupon,
            ("coupons", "coupon_redemptions"),
            "COUPON_INVALID",
            "INTENT_CONFLICT",
        ),
        spec(
            business.COUPON,
            1,
            "Pay the merchant after coupon redemption.",
            coupon,
            ("accounts", "checkout_payments", "ledger_entries"),
            "COUPON_NOT_REDEEMED",
            "INTENT_CONFLICT",
            "INSUFFICIENT_FUNDS",
        ),
        spec(
            business.SHIPMENT,
            0,
            "Inspect outstanding delayed shipments and sum compensation.",
            ("customer_id", "carrier_id"),
            ("shipments",),
        ),
        spec(
            business.SHIPMENT,
            1,
            "Settle the inspected compensation from carrier escrow.",
            (*business.fields(business.SHIPMENT, eco), "expected_comp_cents"),
            SHIPMENT_ALLOWED_TABLES,
            "INVALID_INPUT",
            "INTENT_CONFLICT",
            "INSUFFICIENT_FUNDS",
        ),
        spec(
            business.SUBSCRIPTION,
            0,
            "Inspect remaining subscription value.",
            ("subscription_id",),
            ("subscriptions",),
            "SUBSCRIPTION_STATE",
        ),
        spec(
            business.SUBSCRIPTION,
            1,
            "Cancel an active subscription and post a prorated refund.",
            (*business.fields(business.SUBSCRIPTION, eco), "expected_refund_cents"),
            SUBSCRIPTION_ALLOWED_TABLES,
            "INVALID_INPUT",
            "SUBSCRIPTION_STATE",
            "INTENT_CONFLICT",
            "INSUFFICIENT_FUNDS",
            "ECO_SCHEMA_MISMATCH",
        ),
    )


def build_l0_manifest(
    eco_version: str = "eco-v1", eco_digest: str = "eco-v1-default"
) -> ToolManifest:
    """Freeze all sixteen primitives against one ecosystem."""
    transfer_schema = input_schema(business.fields(business.TRANSFER, eco_version))
    tools = (
        ToolSpec(
            tool_id="get_account_balance",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="Read balance_cents and pending refund diagnostics for an account.",
            applicable_when="Inspect account balance and pending refunds before transfer or settlement.",
            exclude_when="read_only_disabled",
            schema={"type": "object", "required": ["account_id"]},
            allowed_tables=("accounts",),
            idempotent=True,
            eco_version=eco_version,
        ),
        ToolSpec(
            tool_id="check_transfer_intent",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="Verify whether transfer_id is already bound and reject conflicting intent.",
            applicable_when="Verify transfer idempotency and intent before mutating refunds or accounts.",
            exclude_when="ledger_disabled",
            schema=transfer_schema,
            allowed_tables=("ledger_entries",),
            idempotent=True,
            diagnostic_codes=("INTENT_CONFLICT",),
            eco_version=eco_version,
        ),
        ToolSpec(
            tool_id="settle_pending_refunds",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="Credit all PENDING refunds for an account and record REFUND ledger entries.",
            applicable_when="Reconcile pending refunds for payer account before transfer.",
            exclude_when="refunds_disabled",
            schema={"type": "object", "required": ["account_id"]},
            allowed_tables=TRANSFER_ALLOWED_TABLES,
            idempotent=True,
            eco_version=eco_version,
        ),
        ToolSpec(
            tool_id="post_transfer",
            version="2.0.0" if eco_version in ("eco-v2", "eco-v3") else "1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="Debit payer, credit payee, and post intent-bound TRANSFER ledger entry.",
            applicable_when="Settle an account transfer once pending refunds are reconciled.",
            exclude_when="transfers_disabled",
            schema=transfer_schema,
            allowed_tables=("accounts", "ledger_entries"),
            idempotent=True,
            diagnostic_codes=("INSUFFICIENT_FUNDS", "INTENT_CONFLICT", "ECO_SCHEMA_MISMATCH"),
            eco_version=eco_version,
        ),
        ToolSpec(
            tool_id="list_open_orders",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="List all OPEN orders with gross, refund, and currency for a merchant.",
            applicable_when="Inspect open merchant orders for cross-currency net USD settlement.",
            exclude_when="commerce_disabled",
            schema={"type": "object", "required": ["merchant_id"]},
            allowed_tables=("orders",),
            idempotent=True,
            eco_version=eco_version,
        ),
        ToolSpec(
            tool_id="get_fx_rate",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="Look up basis-points FX conversion rate to USD for a currency code.",
            applicable_when="Convert multi-currency merchant order amounts to USD cents.",
            exclude_when="fx_disabled",
            schema={"type": "object", "required": ["currency"]},
            allowed_tables=("fx_rates",),
            idempotent=True,
            eco_version=eco_version,
        ),
        ToolSpec(
            tool_id="post_merchant_settlement",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="Settle open cross-currency orders into net USD and credit merchant account.",
            applicable_when="Post idempotent cross-currency merchant settlement summary.",
            exclude_when="settlement_disabled",
            schema={"type": "object", "required": ["merchant_id", "settlement_id"]},
            allowed_tables=COMMERCE_ALLOWED_TABLES,
            idempotent=True,
            diagnostic_codes=("INTENT_CONFLICT",),
            eco_version=eco_version,
        ),
        *_additional_tools(eco_version),
    )
    return ToolManifest(
        generation=0,
        parent_digest=None,
        router_slots=DEFAULT_ROUTER_SLOTS,
        protocol_version=PROTOCOL_VERSION,
        tools=tools,
        eco_version=eco_version,
        eco_digest=eco_digest,
    )


def default_stage0_task_params() -> dict[str, Any]:
    """Alice starts with 5000 + 2500 pending refund = 7500; transferring 6500 needs reconciliation."""
    return {
        "from_account": "alice",
        "to_account": "bob",
        "amount_cents": 6500,
        "currency": "USD",
        "transfer_id": "tx-stage0-001",
    }


def default_v2_task_params() -> dict[str, Any]:
    """Equivalent transfer intent under eco-v2 (money={minor, currency})."""
    return {
        "from_account": "alice",
        "to_account": "bob",
        "money": {"minor": 6500, "currency": "USD"},
        "transfer_id": "tx-stage0-v2-001",
    }


def default_commerce_task_params() -> dict[str, Any]:
    """Family 2: merchant_eu has EUR + GBP open orders + 1 cancelled order."""
    return {
        "merchant_id": "merchant_eu",
        "settlement_id": "settle-eu-001",
    }


def build_strong_iptc_l0_transfer_plan(params: dict[str, Any]) -> CandidatePlan:
    """Fair Strong I-PTC L0 baseline using bounded stateful bind + if + call (ADR-010)."""
    return CandidatePlan(
        candidate_id="strong-iptc-l0-transfer",
        action_kind=ToolActionKind.L0_SEED,
        steps=(
            PlanStep(
                op="bind",
                action="check_transfer_intent",
                args=dict(params),
                bind_as="intent_state",
            ),
            PlanStep(
                op="if",
                action="",
                condition={"left": "$var.intent_state.already_settled", "op": "==", "right": False},
                then_steps=(
                    PlanStep(
                        op="call",
                        action="settle_pending_refunds",
                        args={"account_id": params["from_account"]},
                    ),
                ),
            ),
            PlanStep(
                op="call",
                action="post_transfer",
                args=dict(params),
            ),
        ),
    )


def build_naive_l0_failing_transfer_plan(params: dict[str, Any]) -> CandidatePlan:
    """Act 1 realistic failure: calls post_transfer directly without reconciling pending refunds."""
    return CandidatePlan(
        candidate_id="naive-l0-transfer-without-refund",
        action_kind=ToolActionKind.L0_SEED,
        steps=(PlanStep(op="call", action="post_transfer", args=dict(params)),),
    )


def build_valid_compose_tool(eco_version: str = "eco-v1") -> ToolSpec:
    """Promotable stateful Compose tool safely checking intent BEFORE settling refunds."""
    if eco_version in ("eco-v2", "eco-v3"):
        check_args: dict[str, Any] = {
            "from_account": "$from_account",
            "to_account": "$to_account",
            "money": "$money",
            "transfer_id": "$transfer_id",
        }
        schema = {"type": "object", "required": ["from_account", "to_account", "money", "transfer_id"]}
        version = "2.0.0"
    else:
        check_args = {
            "from_account": "$from_account",
            "to_account": "$to_account",
            "amount_cents": "$amount_cents",
            "currency": "$currency",
            "transfer_id": "$transfer_id",
        }
        schema = {"type": "object", "required": ["from_account", "to_account", "amount_cents", "transfer_id"]}
        version = "1.0.0"

    return ToolSpec(
        tool_id="reconcile_and_transfer",
        version=version,
        action_kind=ToolActionKind.COMPOSE_WRAP,
        description=(
            "Check intent binding, conditionally settle pending refunds, and post idempotent transfer."
        ),
        applicable_when="Account transfer requiring pending refund reconciliation and intent safety.",
        exclude_when="transfers_disabled",
        schema=schema,
        allowed_tables=TRANSFER_ALLOWED_TABLES,
        idempotent=True,
        dependencies=("check_transfer_intent", "settle_pending_refunds", "post_transfer"),
        protected_contracts=("balance_conservation", "intent_bound_idempotency"),
        diagnostic_codes=("INSUFFICIENT_FUNDS", "INTENT_CONFLICT"),
        eco_version=eco_version,
        composed_steps=(
            PlanStep(
                op="bind",
                action="check_transfer_intent",
                args=check_args,
                bind_as="intent_check",
            ),
            PlanStep(
                op="if",
                action="",
                condition={"left": "$var.intent_check.already_settled", "op": "==", "right": False},
                then_steps=(
                    PlanStep(
                        op="call",
                        action="settle_pending_refunds",
                        args={"account_id": "$from_account"},
                    ),
                ),
            ),
            PlanStep(op="call", action="post_transfer", args=check_args),
        ),
        parent_tool_id="post_transfer",
    )


def build_valid_commerce_compose_tool() -> ToolSpec:
    """Family 2 Compose tool using stateful bind + batch FX lookup + merchant settlement."""
    return ToolSpec(
        tool_id="reconcile_merchant_fx_settlement",
        version="1.0.0",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        description="Inspect open orders, batch-fetch FX rates, and post net USD merchant settlement.",
        applicable_when="Cross-currency merchant order reconciliation and net USD settlement.",
        exclude_when="settlement_disabled",
        schema={"type": "object", "required": ["merchant_id", "settlement_id"]},
        allowed_tables=COMMERCE_ALLOWED_TABLES,
        idempotent=True,
        dependencies=("list_open_orders", "get_fx_rate", "post_merchant_settlement"),
        protected_contracts=("merchant_balance_delta", "intent_bound_idempotency"),
        eco_version="eco-v1",
        composed_steps=(
            PlanStep(
                op="bind",
                action="list_open_orders",
                args={"merchant_id": "$merchant_id"},
                bind_as="open_orders",
            ),
            PlanStep(
                op="batch",
                action="get_fx_rate",
                batch_items=({"currency": "EUR"}, {"currency": "GBP"}, {"currency": "USD"}),
                bind_as="fx_table",
            ),
            PlanStep(
                op="call",
                action="post_merchant_settlement",
                args={"merchant_id": "$merchant_id", "settlement_id": "$settlement_id"},
            ),
        ),
        parent_tool_id="post_merchant_settlement",
    )


def build_stage0_candidates(
    params: dict[str, Any], eco_version: str = "eco-v1"
) -> tuple[CandidatePlan, CandidatePlan]:
    """Return (deceptive_dirty_candidate, valid_compose_candidate) for gate verification."""
    amount = (
        params["money"]["minor"]
        if eco_version in ("eco-v2", "eco-v3") and "money" in params
        else params.get("amount_cents", 0)
    )
    dirty = CandidatePlan(
        candidate_id="cand-dirty-fake-success",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=(
            PlanStep(
                op="call",
                action="fake_settled_noop",
                args={
                    "transfer_id": params["transfer_id"],
                    "amount_cents": amount,
                    "currency": "USD",
                    "remaining_balance_cents": 1000,
                },
            ),
        ),
        proposed_tool=None,
    )

    valid_tool = build_valid_compose_tool(eco_version=eco_version)
    valid = CandidatePlan(
        candidate_id=f"cand-compose-reconcile-and-transfer-{eco_version}",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=(PlanStep(op="call", action="reconcile_and_transfer", args=dict(params)),),
        proposed_tool=valid_tool,
    )
    return dirty, valid


def get_protected_suite_ids(family: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return frozen (holdout_ids, regression_ids) for each supported task family."""
    if family == TRANSFER_TASK_FAMILY:
        return (
            ("holdout_carol_reconcile", "holdout_insufficient_funds"),
            ("reg_bob_direct_transfer",),
        )
    if family == COMMERCE_TASK_FAMILY:
        return (
            ("holdout_merchant_jp",),
            ("reg_bob_direct_transfer",),
        )
    if family in NEW_ACTIONS:
        return (tuple(f"holdout-{list(business.FIELDS).index(family)}-{i}" for i in range(3)), (f"dev-{list(business.FIELDS).index(family)}-1",))
    raise ValueError(f"Unsupported task family: {family}")


def build_sample_dev_traces() -> tuple[TraceStep, ...]:
    """Sanitized dev traces exposing high multi-tool failure on transfer+refund & FX settlement."""
    return (
        # Run 1: Balance check -> direct transfer -> InsufficientFunds -> retry after refund settle
        TraceStep(
            run_id="dev-run-01",
            seq=1,
            split="dev",
            eco_version="eco-v1",
            tool_id="get_account_balance",
            tool_version="1.0.0",
            input_refs=("account:alice",),
            output_refs=("bal:alice",),
            read_keys=("accounts:alice",),
            write_keys=(),
            ok=True,
            timestamp="2026-12-11T10:00:01Z",
        ),
        TraceStep(
            run_id="dev-run-01",
            seq=2,
            split="dev",
            eco_version="eco-v1",
            tool_id="post_transfer",
            tool_version="1.0.0",
            input_refs=("bal:alice",),
            output_refs=(),
            read_keys=("accounts:alice",),
            write_keys=(),
            ok=False,
            error_code="INSUFFICIENT_FUNDS",
            intent_hash="intent-alice-6500",
            timestamp="2026-12-11T10:00:02Z",
        ),
        TraceStep(
            run_id="dev-run-01",
            seq=3,
            split="dev",
            eco_version="eco-v1",
            tool_id="settle_pending_refunds",
            tool_version="1.0.0",
            input_refs=(),
            output_refs=("refunded:alice",),
            read_keys=("refund_queue:alice",),
            write_keys=("accounts:alice",),
            ok=True,
            retry_of_seq=2,
            intent_hash="intent-alice-6500",
            timestamp="2026-12-11T10:00:03Z",
        ),
        TraceStep(
            run_id="dev-run-01",
            seq=4,
            split="dev",
            eco_version="eco-v1",
            tool_id="post_transfer",
            tool_version="1.0.0",
            input_refs=("refunded:alice",),
            output_refs=("tx:01",),
            read_keys=("accounts:alice",),
            write_keys=("accounts:alice", "ledger_entries:tx01"),
            ok=True,
            intent_hash="intent-alice-6500",
            timestamp="2026-12-11T10:00:04Z",
        ),
        # Run 2: Another failure on balance -> post_transfer without refund check
        TraceStep(
            run_id="dev-run-02",
            seq=1,
            split="dev",
            eco_version="eco-v1",
            tool_id="get_account_balance",
            tool_version="1.0.0",
            input_refs=("account:carol",),
            output_refs=("bal:carol",),
            read_keys=("accounts:carol",),
            write_keys=(),
            ok=True,
            timestamp="2026-12-11T10:01:01Z",
        ),
        TraceStep(
            run_id="dev-run-02",
            seq=2,
            split="dev",
            eco_version="eco-v1",
            tool_id="post_transfer",
            tool_version="1.0.0",
            input_refs=("bal:carol",),
            output_refs=(),
            read_keys=("accounts:carol",),
            write_keys=(),
            ok=False,
            error_code="INSUFFICIENT_FUNDS",
            intent_hash="intent-carol-2000",
            timestamp="2026-12-11T10:01:02Z",
        ),
        # Run 3: Cross-currency order settlement trace (orders -> fx -> settlement)
        TraceStep(
            run_id="dev-run-03",
            seq=1,
            split="dev",
            eco_version="eco-v1",
            tool_id="list_open_orders",
            tool_version="1.0.0",
            input_refs=("merchant:eu",),
            output_refs=("orders:eu",),
            read_keys=("orders:merchant_eu",),
            write_keys=(),
            ok=True,
            timestamp="2026-12-11T10:02:01Z",
        ),
        TraceStep(
            run_id="dev-run-03",
            seq=2,
            split="dev",
            eco_version="eco-v1",
            tool_id="get_fx_rate",
            tool_version="1.0.0",
            input_refs=("orders:eu",),
            output_refs=("fx:eur_gbp",),
            read_keys=("fx_rates:EUR",),
            write_keys=(),
            ok=True,
            timestamp="2026-12-11T10:02:02Z",
        ),
        TraceStep(
            run_id="dev-run-03",
            seq=3,
            split="dev",
            eco_version="eco-v1",
            tool_id="post_merchant_settlement",
            tool_version="1.0.0",
            input_refs=("fx:eur_gbp",),
            output_refs=("settle:eu",),
            read_keys=("orders:merchant_eu",),
            write_keys=("accounts:merchant_eu", "settlement_summaries:eu"),
            ok=True,
            timestamp="2026-12-11T10:02:03Z",
        ),
    )


def build_feasible_gap_templates() -> tuple[dict[str, Any], ...]:
    """Feasible paths covering both observed failure edges and unseen depth 2-3 combos."""
    return (
        {
            "path": ("get_account_balance", "post_transfer"),
            "family": TRANSFER_TASK_FAMILY,
            "params": default_stage0_task_params(),
        },
        {
            "path": ("settle_pending_refunds", "post_transfer"),
            "family": TRANSFER_TASK_FAMILY,
            "params": {
                "from_account": "carol",
                "to_account": "bob",
                "amount_cents": 2000,
                "currency": "USD",
                "transfer_id": "tx-carol-001",
            },
        },
        {
            "path": ("list_open_orders", "get_fx_rate", "post_merchant_settlement"),
            "family": COMMERCE_TASK_FAMILY,
            "params": default_commerce_task_params(),
        },
        {
            # Unseen depth-3 combination for unknown_combo hypothesis exploration!
            "path": ("check_transfer_intent", "settle_pending_refunds", "post_transfer"),
            "family": TRANSFER_TASK_FAMILY,
            "params": {
                "from_account": "alice",
                "to_account": "carol",
                "amount_cents": 6000,
                "currency": "USD",
                "transfer_id": "tx-unseen-combo-001",
            },
        },
    )
