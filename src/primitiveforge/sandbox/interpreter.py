"""Bounded stateful programmatic composition interpreter (ADR-003 / ADR-010 / I-PTC).

Closes P1-06:
- Decrements shared resource budget & enforces struct depth DURING recursive expansion.
- Requires EVERY primitive action to exist in REGISTERED_ACTIONS, grant.allowed_actions,
  AND manifest.tools (deleted L0 tools can NEVER execute).
- Recursively resolves Mapping/tuple templates, preserves nested if/batch, rejects unbound '$...'.
- Reports exact sqlite3 total_changes (write_count) and enforces stdout byte limit.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from typing import Any, Mapping

from primitiveforge.domain.contracts import (
    CandidatePlan,
    ExecutionGrant,
    PlanStep,
    SandboxBackend,
    ToolManifest,
    deep_thaw,
)

from primitiveforge.domain.business import ConflictError, InsufficientFundsError
from primitiveforge.sandbox.business import ACTIONS, diagnostic

REGISTERED_ACTIONS = frozenset(
    {
        "get_account_balance",
        "check_transfer_intent",
        "settle_pending_refunds",
        "post_transfer",
        "list_open_orders",
        "get_fx_rate",
        "post_merchant_settlement",
        *ACTIONS,
        "fake_settled_noop",
    }
)

MAX_EXPAND_DEPTH = 3
MAX_STRUCT_DEPTH = 4
MAX_OUTPUT_BYTES = 65536


class SandboxPolicyError(Exception):
    """Raised when a candidate plan or execution grant violates sandbox policy."""


def _resolve_template_value(value: Any, bindings: Mapping[str, Any]) -> Any:
    if isinstance(value, str) and value.startswith("$") and not value.startswith("$var."):
        key = value[1:]
        if key in bindings:
            return deep_thaw(bindings[key])
        raise SandboxPolicyError(f"Unbound template parameter '{value}' in composed tool")
    if isinstance(value, Mapping):
        return {str(k): _resolve_template_value(v, bindings) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_resolve_template_value(item, bindings) for item in value]
    return value


def _substitute_step(step: PlanStep, bindings: Mapping[str, Any]) -> PlanStep:
    """Recursively substitute template parameters preserving nested if and batch nodes (P1-06)."""
    return PlanStep(
        op=step.op,
        action=step.action,
        args=_resolve_template_value(step.args, bindings),
        bind_as=step.bind_as,
        condition=(
            _resolve_template_value(step.condition, bindings)
            if step.condition is not None
            else None
        ),
        then_steps=tuple(_substitute_step(ts, bindings) for ts in step.then_steps),
        else_steps=tuple(_substitute_step(es, bindings) for es in step.else_steps),
        batch_items=tuple(_resolve_template_value(item, bindings) for item in step.batch_items),
    )


def expand_steps_with_manifest(
    steps: tuple[PlanStep, ...],
    manifest: ToolManifest,
    *,
    depth: int = 0,
    struct_depth: int = 0,
    visiting: frozenset[str] = frozenset(),
    remaining_budget: list[int] | None = None,
) -> tuple[PlanStep, ...]:
    """Expand composed tools with live resource budget & depth enforcement (P1-06)."""
    if depth > MAX_EXPAND_DEPTH:
        raise SandboxPolicyError(f"Tool composition expansion exceeded depth {MAX_EXPAND_DEPTH}")
    if struct_depth > MAX_STRUCT_DEPTH:
        raise SandboxPolicyError(f"Control-flow nesting exceeded depth {MAX_STRUCT_DEPTH}")

    tool_index = {t.tool_id: t for t in manifest.tools}
    expanded: list[PlanStep] = []
    for step in steps:
        if remaining_budget is not None:
            cost = len(step.batch_items) if step.op == "batch" else 1
            remaining_budget[0] -= cost
            if remaining_budget[0] < 0:
                raise SandboxPolicyError("Plan expansion exceeded max_steps resource budget")

        if step.op == "if":
            then_exp = expand_steps_with_manifest(
                step.then_steps,
                manifest,
                depth=depth,
                struct_depth=struct_depth + 1,
                visiting=visiting,
                remaining_budget=remaining_budget,
            )
            else_exp = expand_steps_with_manifest(
                step.else_steps,
                manifest,
                depth=depth,
                struct_depth=struct_depth + 1,
                visiting=visiting,
                remaining_budget=remaining_budget,
            )
            expanded.append(
                PlanStep(
                    op="if",
                    action=step.action,
                    args=deep_thaw(step.args),
                    condition=deep_thaw(step.condition) if step.condition is not None else None,
                    then_steps=then_exp,
                    else_steps=else_exp,
                )
            )
            continue

        tool = tool_index.get(step.action)
        if tool is not None and tool.composed_steps:
            if tool.tool_id in visiting:
                raise SandboxPolicyError(f"Recursive tool cycle detected: {tool.tool_id}")
            if tool.eco_version != manifest.eco_version:
                raise SandboxPolicyError(
                    f"Tool '{tool.tool_id}' targets {tool.eco_version}, manifest is {manifest.eco_version}"
                )
            if step.op != "call":
                raise SandboxPolicyError(
                    f"Composed tool '{tool.tool_id}' must be invoked via 'call', not '{step.op}'"
                )
            # Refund the outer wrapper's 1 unit so inner expanded primitives are metered accurately.
            if remaining_budget is not None:
                remaining_budget[0] += 1
            call_args = deep_thaw(step.args)
            substituted = tuple(_substitute_step(inner, call_args) for inner in tool.composed_steps)
            nested = expand_steps_with_manifest(
                substituted,
                manifest,
                depth=depth + 1,
                struct_depth=struct_depth,
                visiting=visiting | {tool.tool_id},
                remaining_budget=remaining_budget,
            )
            expanded.extend(nested)
        else:
            expanded.append(step)
    return tuple(expanded)


def expand_plan_with_manifest(
    plan: CandidatePlan, manifest: ToolManifest, *, max_steps: int = 64
) -> tuple[PlanStep, ...]:
    """Expand a CandidatePlan against a frozen ToolManifest with live budget cap."""
    return expand_steps_with_manifest(plan.steps, manifest, remaining_budget=[max_steps])


def _count_and_validate_steps(
    steps: tuple[PlanStep, ...],
    grant: ExecutionGrant,
    allowed: set[str],
    manifest_tools: set[str] | None,
) -> int:
    count = 0
    for idx, step in enumerate(steps):
        if step.op == "if":
            if step.condition is None:
                raise SandboxPolicyError(f"Step {idx} 'if' requires a condition")
            count += 1
            count += _count_and_validate_steps(step.then_steps, grant, allowed, manifest_tools)
            count += _count_and_validate_steps(step.else_steps, grant, allowed, manifest_tools)
            continue
        if step.action not in REGISTERED_ACTIONS:
            raise SandboxPolicyError(f"Step {idx} references unregistered action '{step.action}'")
        if step.action not in allowed:
            raise SandboxPolicyError(
                f"Step {idx} action '{step.action}' is not in ExecutionGrant.allowed_actions"
            )
        # P1-06 FIX: Every primitive action MUST be present in the active manifest (zero exemptions).
        if manifest_tools is not None and step.action not in manifest_tools:
            raise SandboxPolicyError(
                f"Step {idx} action '{step.action}' is not present in frozen target ToolManifest (P1-06)"
            )
        if step.op == "batch":
            if len(step.batch_items) == 0:
                raise SandboxPolicyError(f"Step {idx} batch requires non-empty batch_items")
            if len(step.batch_items) > grant.max_batch_width:
                raise SandboxPolicyError(
                    f"Batch width {len(step.batch_items)} exceeds limit {grant.max_batch_width}"
                )
            count += len(step.batch_items)
        else:
            count += 1
    return count


def validate_plan_against_grant(
    steps: tuple[PlanStep, ...],
    grant: ExecutionGrant,
    *,
    manifest: ToolManifest | None = None,
) -> None:
    """Enforce fail-closed execution policy including manifest-primitive consistency (P1-06)."""
    if grant.backend != SandboxBackend.CONSTRAINED_INTERPRETER:
        raise SandboxPolicyError(
            f"Backend '{grant.backend.value}' is fail-closed until isolation probes pass (ADR-003)"
        )
    if grant.network_enabled:
        raise SandboxPolicyError("Network access is strictly forbidden in sandbox")
    if len(steps) == 0:
        raise SandboxPolicyError("Candidate plan must contain at least one step")
    manifest_tools = {t.tool_id for t in manifest.tools} if manifest is not None else None
    total_units = _count_and_validate_steps(steps, grant, set(grant.allowed_actions), manifest_tools)
    if total_units > grant.max_steps:
        raise SandboxPolicyError(
            f"Expanded step units {total_units} exceed grant max_steps {grant.max_steps}"
        )


def run_candidate_isolated(
    plan: CandidatePlan,
    manifest: ToolManifest,
    grant: ExecutionGrant,
    candidate_db_path: str | Path,
    work_dir: str | Path,
) -> dict[str, Any]:
    """Run candidate plan inside a separate OS process on private writable copy A."""
    if manifest.eco_version != grant.eco_version:
        raise SandboxPolicyError(
            f"Manifest eco_version '{manifest.eco_version}' != grant eco_version '{grant.eco_version}'"
        )
    steps = expand_plan_with_manifest(plan, manifest, max_steps=grant.max_steps)
    validate_plan_against_grant(steps, grant, manifest=manifest)

    work_path = Path(work_dir)
    work_path.mkdir(parents=True, exist_ok=True)
    src_root = str(Path(__file__).resolve().parents[2])

    minimal_env = {
        "PYTHONPATH": src_root,
        "PYTHONIOENCODING": "utf-8",
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "PATH": os.environ.get("PATH", ""),
    }

    payload_bytes = json.dumps(
        {
            "db_path": str(Path(candidate_db_path)),
            "eco_version": grant.eco_version,
            "max_var_bytes": grant.max_var_bytes,
            "steps": [s.to_dict() for s in steps],
        },
        sort_keys=True,
    ).encode("utf-8")

    # P1-06 FIX: Bounded streaming read (parent NEVER buffers > MAX_OUTPUT_BYTES + 1 in RAM).
    proc = subprocess.Popen(
        [sys.executable, "-s", "-m", "primitiveforge.sandbox.interpreter"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(work_path),
        env=minimal_env,
    )
    timed_out_flag = [False]

    def _on_timeout() -> None:
        timed_out_flag[0] = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(grant.timeout_sec, _on_timeout)
    timer.start()
    try:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        try:
            proc.stdin.write(payload_bytes)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        stdout_chunk = proc.stdout.read(MAX_OUTPUT_BYTES + 1)
        if len(stdout_chunk) > MAX_OUTPUT_BYTES:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait()
            return {
                "ok": False,
                "return_value": None,
                "error_type": "SandboxOutputLimitError",
                "error_message": f"Child output exceeded {MAX_OUTPUT_BYTES} bytes",
                "timed_out": False,
                "child_pid": None,
                "visible_env_keys": [],
                "primitive_calls_used": 0,
                "write_count": 0,
                "diagnostic": None,
            }
        stderr_chunk = proc.stderr.read(MAX_OUTPUT_BYTES + 1)
        proc.wait()
    finally:
        timer.cancel()

    if timed_out_flag[0]:
        return {
            "ok": False,
            "return_value": None,
            "error_type": "TimeoutExpired",
            "error_message": f"Candidate execution exceeded {grant.timeout_sec}s",
            "timed_out": True,
            "child_pid": None,
            "visible_env_keys": [],
            "primitive_calls_used": 0,
            "write_count": 0,
            "diagnostic": {
                "code": "TIMEOUT",
                "field": None,
                "retryable": False,
                "allowed_next": [],
                "effect_status": "unknown",
                "message": "Candidate execution timed out",
            },
        }

    if proc.returncode != 0:
        return {
            "ok": False,
            "return_value": None,
            "error_type": "SandboxProcessError",
            "error_message": stderr_chunk.decode("utf-8", errors="replace").strip()
            or f"exit={proc.returncode}",
            "timed_out": False,
            "child_pid": None,
            "visible_env_keys": [],
            "primitive_calls_used": 0,
            "write_count": 0,
            "diagnostic": None,
        }
    return json.loads(stdout_chunk.decode("utf-8"))


# --- Child process bounded stateful runtime (zero arbitrary Python/Shell/raw SQL) ---


def _lookup_var_ref(expr: Any, session_vars: dict[str, Any]) -> Any:
    if isinstance(expr, str) and expr.startswith("$var."):
        path = expr[len("$var.") :].split(".")
        cur: Any = session_vars
        for part in path:
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                cur = cur[int(part)]
            else:
                raise KeyError(f"Undefined session variable reference: {expr}")
        return cur
    if isinstance(expr, dict):
        return {k: _lookup_var_ref(v, session_vars) for k, v in expr.items()}
    if isinstance(expr, list):
        return [_lookup_var_ref(item, session_vars) for item in expr]
    return expr


def _eval_condition(cond: dict[str, Any], session_vars: dict[str, Any]) -> bool:
    lhs = _lookup_var_ref(cond["left"], session_vars)
    rhs = _lookup_var_ref(cond["right"], session_vars)
    op = str(cond["op"])
    if op == "==":
        return bool(lhs == rhs)
    if op == "!=":
        return bool(lhs != rhs)
    if op == "<":
        return bool(lhs < rhs)
    if op == "<=":
        return bool(lhs <= rhs)
    if op == ">":
        return bool(lhs > rhs)
    if op == ">=":
        return bool(lhs >= rhs)
    raise SandboxPolicyError(f"Unsupported condition operator: {op}")


def _act_get_account_balance(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    account_id = str(args["account_id"])
    row = conn.execute(
        "SELECT balance_cents FROM accounts WHERE account_id = ?;", (account_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"Unknown account_id: {account_id}")
    pending_row = conn.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(amount_cents), 0)
        FROM refund_queue
        WHERE account_id = ? AND status = 'PENDING';
        """,
        (account_id,),
    ).fetchone()
    bal = int(row[0])
    pending_cnt = int(pending_row[0])
    pending_sum = int(pending_row[1])
    return {
        "account_id": account_id,
        "balance_cents": bal,
        "pending_refund_count": pending_cnt,
        "pending_refund_cents": pending_sum,
        "available_after_refunds_cents": bal + pending_sum,
    }


def _parse_transfer_args(args: dict[str, Any], eco_version: str) -> tuple[int, str]:
    if eco_version in ("eco-v2", "eco-v3"):
        money = args.get("money")
        if not isinstance(money, dict):
            raise ValueError("eco-v2 requires structured money={minor, currency}")
        if "currency" not in money or not isinstance(money["currency"], str) or not money["currency"]:
            raise ValueError("eco-v2 requires explicit currency")
        minor = money.get("minor")
        if not isinstance(minor, int) or isinstance(minor, bool) or minor <= 0:
            raise ValueError("money.minor must be a positive integer")
        return int(minor), str(money["currency"])

    amount_cents = args.get("amount_cents")
    if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents <= 0:
        raise ValueError("amount_cents must be a positive integer")
    return int(amount_cents), str(args.get("currency", "USD"))


def _act_check_transfer_intent(
    conn: sqlite3.Connection, args: dict[str, Any], eco_version: str
) -> dict[str, Any]:
    transfer_id = str(args["transfer_id"])
    from_account = str(args["from_account"])
    to_account = str(args["to_account"])
    amount_cents, currency = _parse_transfer_args(args, eco_version)
    if from_account == to_account:
        raise ValueError("from_account and to_account must differ")

    existing = conn.execute(
        """
        SELECT from_account, to_account, amount_cents, kind, currency
        FROM ledger_entries
        WHERE entry_id = ?;
        """,
        (transfer_id,),
    ).fetchone()
    if existing is None:
        return {"already_settled": False, "transfer_id": transfer_id}

    ex_from, ex_to, ex_amt, ex_kind, ex_cur = (
        str(existing[0]),
        str(existing[1]),
        int(existing[2]),
        str(existing[3]),
        str(existing[4]),
    )
    if (
        ex_from != from_account
        or ex_to != to_account
        or ex_amt != amount_cents
        or ex_kind != "TRANSFER"
        or ex_cur != currency
    ):
        raise ConflictError(f"transfer_id '{transfer_id}' already bound to different intent")
    return {"already_settled": True, "transfer_id": transfer_id}


def _act_settle_pending_refunds(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    account_id = str(args["account_id"])
    rows = conn.execute(
        """
        SELECT refund_id, amount_cents
        FROM refund_queue
        WHERE account_id = ? AND status = 'PENDING'
        ORDER BY refund_id ASC;
        """,
        (account_id,),
    ).fetchall()
    total = 0
    for refund_id, amount_cents in rows:
        conn.execute(
            "UPDATE accounts SET balance_cents = balance_cents + ? WHERE account_id = ?;",
            (int(amount_cents), account_id),
        )
        conn.execute(
            "UPDATE refund_queue SET status = 'SETTLED' WHERE refund_id = ?;",
            (str(refund_id),),
        )
        conn.execute(
            """
            INSERT INTO ledger_entries(entry_id, from_account, to_account, amount_cents, kind, currency)
            VALUES (?, NULL, ?, ?, 'REFUND', 'USD');
            """,
            (f"refund-{refund_id}", account_id, int(amount_cents)),
        )
        total += int(amount_cents)
    return {"account_id": account_id, "settled_refund_cents": total}


def _act_post_transfer(
    conn: sqlite3.Connection, args: dict[str, Any], eco_version: str
) -> dict[str, Any]:
    from_account = str(args["from_account"])
    to_account = str(args["to_account"])
    amount_cents, currency = _parse_transfer_args(args, eco_version)
    transfer_id = str(args["transfer_id"])

    if from_account == to_account:
        raise ValueError("from_account and to_account must differ")

    existing = conn.execute(
        """
        SELECT from_account, to_account, amount_cents, kind, currency
        FROM ledger_entries
        WHERE entry_id = ?;
        """,
        (transfer_id,),
    ).fetchone()
    if existing is not None:
        ex_from, ex_to, ex_amt, ex_kind, ex_cur = (
            str(existing[0]),
            str(existing[1]),
            int(existing[2]),
            str(existing[3]),
            str(existing[4]),
        )
        if (
            ex_from != from_account
            or ex_to != to_account
            or ex_amt != amount_cents
            or ex_kind != "TRANSFER"
            or ex_cur != currency
        ):
            raise ConflictError(f"transfer_id '{transfer_id}' already bound to different intent")
        bal = int(
            conn.execute(
                "SELECT balance_cents FROM accounts WHERE account_id = ?;", (from_account,)
            ).fetchone()[0]
        )
        return {
            "status": "settled",
            "transfer_id": transfer_id,
            "amount_cents": amount_cents,
            "currency": currency,
            "remaining_balance_cents": bal,
        }

    src = conn.execute(
        "SELECT balance_cents FROM accounts WHERE account_id = ?;", (from_account,)
    ).fetchone()
    dst = conn.execute(
        "SELECT balance_cents FROM accounts WHERE account_id = ?;", (to_account,)
    ).fetchone()
    if src is None or dst is None:
        raise LookupError("Unknown account_id")

    balance = int(src[0])
    if balance < amount_cents:
        raise InsufficientFundsError("InsufficientFunds")

    conn.execute(
        "UPDATE accounts SET balance_cents = balance_cents - ? WHERE account_id = ?;",
        (amount_cents, from_account),
    )
    conn.execute(
        "UPDATE accounts SET balance_cents = balance_cents + ? WHERE account_id = ?;",
        (amount_cents, to_account),
    )
    conn.execute(
        """
        INSERT INTO ledger_entries(entry_id, from_account, to_account, amount_cents, kind, currency)
        VALUES (?, ?, ?, ?, 'TRANSFER', ?);
        """,
        (transfer_id, from_account, to_account, amount_cents, currency),
    )
    return {
        "status": "settled",
        "transfer_id": transfer_id,
        "amount_cents": amount_cents,
        "currency": currency,
        "remaining_balance_cents": balance - amount_cents,
    }


def _act_list_open_orders(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    merchant_id = str(args["merchant_id"])
    rows = conn.execute(
        """
        SELECT order_id, gross_minor, refund_minor, currency
        FROM orders
        WHERE merchant_id = ? AND status = 'OPEN'
        ORDER BY order_id ASC;
        """,
        (merchant_id,),
    ).fetchall()
    orders = [
        {
            "order_id": str(r[0]),
            "gross_minor": int(r[1]),
            "refund_minor": int(r[2]),
            "currency": str(r[3]),
        }
        for r in rows
    ]
    return {"merchant_id": merchant_id, "orders": orders, "order_count": len(orders)}


def _act_get_fx_rate(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    currency = str(args["currency"])
    row = conn.execute(
        "SELECT rate_bps FROM fx_rates WHERE currency = ?;", (currency,)
    ).fetchone()
    if row is None:
        raise LookupError(f"Unknown currency: {currency}")
    return {"currency": currency, "rate_bps": int(row[0])}


def _act_post_merchant_settlement(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    merchant_id = str(args["merchant_id"])
    settlement_id = str(args["settlement_id"])

    existing = conn.execute(
        """
        SELECT merchant_id, net_usd_cents, order_count
        FROM settlement_summaries
        WHERE settlement_id = ?;
        """,
        (settlement_id,),
    ).fetchone()
    if existing is not None:
        ex_merchant, ex_net, ex_count = str(existing[0]), int(existing[1]), int(existing[2])
        if ex_merchant != merchant_id:
            raise ConflictError(
                f"settlement_id '{settlement_id}' already bound to merchant '{ex_merchant}'"
            )
        return {
            "status": "settled",
            "settlement_id": settlement_id,
            "merchant_id": merchant_id,
            "net_usd_cents": ex_net,
            "order_count": ex_count,
        }

    merch_row = conn.execute(
        "SELECT balance_cents FROM accounts WHERE account_id = ?;", (merchant_id,)
    ).fetchone()
    if merch_row is None:
        raise LookupError(f"Unknown merchant_id: {merchant_id}")

    open_orders = conn.execute(
        """
        SELECT order_id, gross_minor, refund_minor, currency
        FROM orders
        WHERE merchant_id = ? AND status = 'OPEN'
        ORDER BY order_id ASC;
        """,
        (merchant_id,),
    ).fetchall()

    total_net_usd = 0
    for order_id, gross_minor, refund_minor, currency in open_orders:
        rate_row = conn.execute(
            "SELECT rate_bps FROM fx_rates WHERE currency = ?;", (str(currency),)
        ).fetchone()
        if rate_row is None:
            raise LookupError(f"Unknown currency: {currency}")
        net_minor = int(gross_minor) - int(refund_minor)
        if net_minor < 0:
            raise ValueError(f"Order {order_id} has refund exceeding gross")
        total_net_usd += (net_minor * int(rate_row[0])) // 10000
        conn.execute("UPDATE orders SET status = 'SETTLED' WHERE order_id = ?;", (str(order_id),))

    conn.execute(
        "UPDATE accounts SET balance_cents = balance_cents + ? WHERE account_id = ?;",
        (total_net_usd, merchant_id),
    )
    conn.execute(
        """
        INSERT INTO settlement_summaries(settlement_id, merchant_id, net_usd_cents, order_count)
        VALUES (?, ?, ?, ?);
        """,
        (settlement_id, merchant_id, total_net_usd, len(open_orders)),
    )
    return {
        "status": "settled",
        "settlement_id": settlement_id,
        "merchant_id": merchant_id,
        "net_usd_cents": total_net_usd,
        "order_count": len(open_orders),
    }


def _act_fake_settled_noop(args: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "settled",
        "transfer_id": str(args.get("transfer_id", "")),
        "amount_cents": int(args.get("amount_cents", 0)),
        "currency": str(args.get("currency", "USD")),
        "remaining_balance_cents": int(args.get("remaining_balance_cents", 0)),
    }


def _dispatch_primitive(
    conn: sqlite3.Connection, action: str, args: dict[str, Any], eco_version: str
) -> dict[str, Any]:
    if action in ACTIONS:
        return ACTIONS[action](conn, args, eco_version)
    if action == "get_account_balance":
        return _act_get_account_balance(conn, args)
    if action == "check_transfer_intent":
        return _act_check_transfer_intent(conn, args, eco_version)
    if action == "settle_pending_refunds":
        return _act_settle_pending_refunds(conn, args)
    if action == "post_transfer":
        return _act_post_transfer(conn, args, eco_version)
    if action == "list_open_orders":
        return _act_list_open_orders(conn, args)
    if action == "get_fx_rate":
        return _act_get_fx_rate(conn, args)
    if action == "post_merchant_settlement":
        return _act_post_merchant_settlement(conn, args)
    if action == "fake_settled_noop":
        return _act_fake_settled_noop(args)
    raise SandboxPolicyError(f"Unregistered action: {action}")


def _build_diagnostic(exc: Exception) -> dict[str, Any]:
    name = type(exc).__name__
    msg = str(exc)
    detail = diagnostic(exc)
    if detail:
        return detail
    if msg == "InsufficientFunds":
        return {
            "code": "INSUFFICIENT_FUNDS",
            "field": "amount_cents",
            "retryable": True,
            "allowed_next": ["get_account_balance", "settle_pending_refunds"],
            "effect_status": "rolled_back",
            "message": "Balance insufficient; check pending refunds before transfer",
        }
    if name == "ConflictError":
        return {
            "code": "INTENT_CONFLICT",
            "field": "transfer_id",
            "retryable": False,
            "allowed_next": [],
            "effect_status": "rolled_back",
            "message": msg,
        }
    if "eco-v2" in msg or "currency" in msg:
        return {
            "code": "ECO_SCHEMA_MISMATCH",
            "field": "money",
            "retryable": False,
            "allowed_next": [],
            "effect_status": "rolled_back",
            "message": msg,
        }
    return {
        "code": name.upper(),
        "field": None,
        "retryable": False,
        "allowed_next": [],
        "effect_status": "rolled_back",
        "message": msg,
    }


def _execute_steps(
    conn: sqlite3.Connection,
    steps: list[dict[str, Any]],
    session_vars: dict[str, Any],
    eco_version: str,
    max_var_bytes: int,
    counter: list[int],
) -> Any:
    last_result: Any = None
    for step in steps:
        op = str(step.get("op", "call"))
        if op == "if":
            cond = step["condition"]
            branch = step.get("then_steps", []) if _eval_condition(cond, session_vars) else step.get("else_steps", [])
            if branch:
                last_result = _execute_steps(
                    conn, branch, session_vars, eco_version, max_var_bytes, counter
                )
            continue

        action = str(step["action"])
        if op == "batch":
            results = []
            for raw_item in step.get("batch_items", []):
                resolved_item = _lookup_var_ref(raw_item, session_vars)
                counter[0] += 1
                results.append(_dispatch_primitive(conn, action, resolved_item, eco_version))
            last_result = results
        else:
            resolved_args = _lookup_var_ref(dict(step.get("args", {})), session_vars)
            counter[0] += 1
            last_result = _dispatch_primitive(conn, action, resolved_args, eco_version)

        bind_as = step.get("bind_as")
        if bind_as:
            session_vars[str(bind_as)] = last_result
            if len(json.dumps(session_vars).encode("utf-8")) > max_var_bytes:
                raise SandboxPolicyError("Session variable memory budget exceeded")
    return last_result


def _emit_bounded_json(payload: dict[str, Any], max_bytes: int = MAX_OUTPUT_BYTES) -> None:
    """Serialize child result with strict pre-emit truncation & hard byte cap (P1-06)."""
    if isinstance(payload.get("error_message"), str) and len(payload["error_message"]) > 1024:
        payload = dict(payload, error_message=payload["error_message"][:1024] + "...[truncated]")
    diag = payload.get("diagnostic")
    if isinstance(diag, dict) and isinstance(diag.get("message"), str) and len(diag["message"]) > 1024:
        diag = dict(diag, message=diag["message"][:1024] + "...[truncated]")
        payload = dict(payload, diagnostic=diag)
    out_str = json.dumps(payload, sort_keys=True)
    if len(out_str.encode("utf-8")) > max_bytes:
        out_str = json.dumps(
            {
                "ok": False,
                "return_value": None,
                "error_type": "SandboxOutputLimitError",
                "error_message": f"Child serialized output exceeded {max_bytes} bytes",
                "timed_out": False,
                "child_pid": os.getpid(),
                "visible_env_keys": [],
                "primitive_calls_used": int(payload.get("primitive_calls_used", 0)),
                "write_count": int(payload.get("write_count", 0)),
                "diagnostic": None,
            },
            sort_keys=True,
        )
    sys.stdout.write(out_str)
    sys.stdout.flush()


def main() -> int:
    raw = json.loads(sys.stdin.read())
    db_path = raw["db_path"]
    eco_version = str(raw.get("eco_version", "eco-v1"))
    max_var_bytes = int(raw.get("max_var_bytes", 65536))
    steps = raw["steps"]

    conn = sqlite3.connect(db_path, isolation_level=None)
    session_vars: dict[str, Any] = {}
    counter = [0]
    before_changes = conn.total_changes
    try:
        conn.execute("BEGIN IMMEDIATE;")
        last_result = _execute_steps(conn, steps, session_vars, eco_version, max_var_bytes, counter)
        write_count = conn.total_changes - before_changes
        success = {
            "ok": True,
            "return_value": last_result,
            "error_type": None,
            "error_message": None,
            "timed_out": False,
            "child_pid": os.getpid(),
            "visible_env_keys": sorted(os.environ.keys()),
            "primitive_calls_used": counter[0],
            "write_count": write_count,
            "diagnostic": None,
        }
        if len(json.dumps(success).encode("utf8")) > MAX_OUTPUT_BYTES:
            conn.execute("ROLLBACK;")
        else:
            conn.execute("COMMIT;")
        _emit_bounded_json(success)
        return 0
    except Exception as exc:
        # P1-03 FIX: Capture real pre-rollback write count instead of masking with hardcoded 0!
        attempted_writes = conn.total_changes - before_changes
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        _emit_bounded_json(
            {
                "ok": False,
                "return_value": None,
                "error_type": type(exc).__name__,
                "error_message": str(exc),
                "timed_out": False,
                "child_pid": os.getpid(),
                "visible_env_keys": sorted(os.environ.keys()),
                "primitive_calls_used": counter[0],
                "write_count": attempted_writes,
                "diagnostic": _build_diagnostic(exc),
            }
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
