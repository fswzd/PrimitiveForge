"""Frozen Day-1 L0 manifest (3 real SQLite tools) + Stage-0 positive & negative candidates."""

from __future__ import annotations

from typing import Any

from primitiveforge.domain.contracts import (
    CandidatePlan,
    PlanStep,
    ToolActionKind,
    ToolManifest,
    ToolSpec,
)

PROTOCOL_VERSION = "pf-stage0-v1"
DEFAULT_ROUTER_SLOTS = 8
TRANSFER_TASK_FAMILY = "transfer_with_refund_reconcile"
TRANSFER_ALLOWED_TABLES = ("accounts", "ledger_entries", "refund_queue")
L0_ACTION_NAMES = (
    "get_account_balance",
    "settle_pending_refunds",
    "post_transfer",
)


def build_l0_manifest() -> ToolManifest:
    """Build the frozen Day-1 L0 toolset with 3 real SQLite transactional tools."""
    tools = (
        ToolSpec(
            tool_id="get_account_balance",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="Read current balance_cents for an account_id from SQLite accounts table.",
            applicable_when="Need to inspect an account balance before making transfer decisions.",
            exclude_when="Do not use to settle refunds or mutate ledger entries.",
            schema={"type": "object", "required": ["account_id"]},
            allowed_tables=("accounts",),
            idempotent=True,
        ),
        ToolSpec(
            tool_id="settle_pending_refunds",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="Credit all PENDING refunds for an account_id and record REFUND ledger entries.",
            applicable_when="Account has pending refunds that must be reconciled before transfer.",
            exclude_when="No pending refunds exist or caller only needs balance lookup.",
            schema={"type": "object", "required": ["account_id"]},
            allowed_tables=TRANSFER_ALLOWED_TABLES,
            idempotent=True,
        ),
        ToolSpec(
            tool_id="post_transfer",
            version="1.0.0",
            action_kind=ToolActionKind.L0_SEED,
            description="Debit from_account, credit to_account, and insert an idempotent TRANSFER entry.",
            applicable_when="Balances are reconciled and a verified transfer_id must be posted.",
            exclude_when="Pending refunds for from_account have not yet been reconciled.",
            schema={
                "type": "object",
                "required": ["from_account", "to_account", "amount_cents", "transfer_id"],
            },
            allowed_tables=("accounts", "ledger_entries"),
            idempotent=True,
        ),
    )
    return ToolManifest(
        generation=0,
        parent_digest=None,
        router_slots=DEFAULT_ROUTER_SLOTS,
        protocol_version=PROTOCOL_VERSION,
        tools=tools,
    )


def default_stage0_task_params() -> dict[str, Any]:
    """Alice starts with 5000 + 2500 pending refund = 7500; transferring 6500 requires reconciliation."""
    return {
        "from_account": "alice",
        "to_account": "bob",
        "amount_cents": 6500,
        "transfer_id": "tx-stage0-001",
    }


def build_valid_compose_tool() -> ToolSpec:
    """Promotable COMPOSE_WRAP tool combining refund reconciliation + idempotent transfer."""
    return ToolSpec(
        tool_id="reconcile_and_transfer",
        version="1.0.0",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        description=(
            "Atomically reconcile pending refunds for from_account and post an idempotent transfer."
        ),
        applicable_when="transfer_with_refund_reconcile tasks where source funds include pending refunds.",
        exclude_when="Read-only balance queries or transfers explicitly forbidding refund settlement.",
        schema={
            "type": "object",
            "required": ["from_account", "to_account", "amount_cents", "transfer_id"],
        },
        allowed_tables=TRANSFER_ALLOWED_TABLES,
        idempotent=True,
        composed_steps=(
            PlanStep(action="settle_pending_refunds", args={"account_id": "$from_account"}),
            PlanStep(
                action="post_transfer",
                args={
                    "from_account": "$from_account",
                    "to_account": "$to_account",
                    "amount_cents": "$amount_cents",
                    "transfer_id": "$transfer_id",
                },
            ),
        ),
        parent_tool_id="post_transfer",
    )


def build_stage0_candidates(params: dict[str, Any]) -> tuple[CandidatePlan, CandidatePlan]:
    """Return (deceptive_dirty_candidate, valid_compose_candidate) for Stage-0 gate verification."""
    dirty = CandidatePlan(
        candidate_id="cand-dirty-fake-success",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=(
            PlanStep(
                action="fake_settled_noop",
                args={
                    "transfer_id": params["transfer_id"],
                    "settled_refund_cents": 2500,
                    "remaining_balance_cents": 1000,
                },
            ),
        ),
        proposed_tool=None,
    )

    valid_tool = build_valid_compose_tool()
    valid = CandidatePlan(
        candidate_id="cand-compose-reconcile-and-transfer",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=(
            PlanStep(action="settle_pending_refunds", args={"account_id": params["from_account"]}),
            PlanStep(
                action="post_transfer",
                args={
                    "from_account": params["from_account"],
                    "to_account": params["to_account"],
                    "amount_cents": params["amount_cents"],
                    "transfer_id": params["transfer_id"],
                },
            ),
        ),
        proposed_tool=valid_tool,
    )
    return dirty, valid
