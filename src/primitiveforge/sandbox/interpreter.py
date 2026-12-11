"""Constrained separate-process composition interpreter (ADR-003).

Architectural invariants:
- Imports ONLY primitiveforge.domain + stdlib (no world/ledger/gate/adapters).
- Executes candidate plans in a separate OS subprocess with a stripped minimal environment.
- Allows ONLY registered typed actions; forbids arbitrary Python, Shell, or raw SQL.
- Fails closed on unverified backends (e.g., WSL2 rootless Docker before probe sign-off).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any

from primitiveforge.domain.contracts import (
    CandidatePlan,
    ExecutionGrant,
    PlanStep,
    SandboxBackend,
    ToolManifest,
)

REGISTERED_ACTIONS = frozenset(
    {
        "get_account_balance",
        "settle_pending_refunds",
        "post_transfer",
        "fake_settled_noop",
    }
)


class SandboxPolicyError(Exception):
    """Raised when a candidate plan or execution grant violates sandbox policy."""


def expand_plan_with_manifest(
    plan: CandidatePlan, manifest: ToolManifest
) -> tuple[PlanStep, ...]:
    """Expand any promoted COMPOSE_WRAP tool calls into registered primitive steps."""
    tool_index = {t.tool_id: t for t in manifest.tools}
    expanded: list[PlanStep] = []
    for step in plan.steps:
        tool = tool_index.get(step.action)
        if tool is not None and tool.composed_steps:
            for inner in tool.composed_steps:
                resolved_args = {
                    k: (
                        step.args[v[1:]]
                        if isinstance(v, str) and v.startswith("$") and v[1:] in step.args
                        else v
                    )
                    for k, v in inner.args.items()
                }
                expanded.append(PlanStep(action=inner.action, args=resolved_args))
        else:
            expanded.append(step)
    return tuple(expanded)


def validate_plan_against_grant(
    steps: tuple[PlanStep, ...], grant: ExecutionGrant
) -> None:
    """Enforce fail-closed execution policy before spawning child process."""
    if grant.backend != SandboxBackend.CONSTRAINED_INTERPRETER:
        raise SandboxPolicyError(
            f"Backend '{grant.backend.value}' is fail-closed until isolation probes pass (ADR-003)"
        )
    if grant.network_enabled:
        raise SandboxPolicyError("Network access is strictly forbidden in Stage-0 sandbox")
    if len(steps) == 0:
        raise SandboxPolicyError("Candidate plan must contain at least one step")
    if len(steps) > grant.max_steps:
        raise SandboxPolicyError(
            f"Plan step count {len(steps)} exceeds grant max_steps {grant.max_steps}"
        )
    allowed = set(grant.allowed_actions)
    for idx, step in enumerate(steps):
        if step.action not in REGISTERED_ACTIONS:
            raise SandboxPolicyError(
                f"Step {idx} references unregistered action '{step.action}'"
            )
        if step.action not in allowed:
            raise SandboxPolicyError(
                f"Step {idx} action '{step.action}' is not in ExecutionGrant.allowed_actions"
            )


def run_candidate_isolated(
    plan: CandidatePlan,
    manifest: ToolManifest,
    grant: ExecutionGrant,
    candidate_db_path: str | Path,
    work_dir: str | Path,
) -> dict[str, Any]:
    """Run candidate plan inside a separate OS process on private writable copy A."""
    steps = expand_plan_with_manifest(plan, manifest)
    validate_plan_against_grant(steps, grant)

    work_path = Path(work_dir)
    work_path.mkdir(parents=True, exist_ok=True)
    src_root = str(Path(__file__).resolve().parents[2])

    # Strip all host secrets / API keys / tokens from child environment.
    minimal_env = {
        "PYTHONPATH": src_root,
        "PYTHONIOENCODING": "utf-8",
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "PATH": os.environ.get("PATH", ""),
    }

    payload = json.dumps(
        {
            "db_path": str(Path(candidate_db_path)),
            "steps": [s.to_dict() for s in steps],
        },
        sort_keys=True,
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-s", "-m", "primitiveforge.sandbox.interpreter"],
            input=payload,
            text=True,
            capture_output=True,
            cwd=str(work_path),
            env=minimal_env,
            timeout=grant.timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "return_value": None,
            "error_type": "TimeoutExpired",
            "error_message": f"Candidate execution exceeded {grant.timeout_sec}s",
            "timed_out": True,
            "child_pid": None,
            "visible_env_keys": [],
        }

    if proc.returncode != 0:
        return {
            "ok": False,
            "return_value": None,
            "error_type": "SandboxProcessError",
            "error_message": proc.stderr.strip() or f"exit={proc.returncode}",
            "timed_out": False,
            "child_pid": None,
            "visible_env_keys": [],
        }
    return json.loads(proc.stdout)


# --- Child process entrypoint (registered actions only; zero raw SQL or arbitrary code) ---


def _act_get_account_balance(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    account_id = str(args["account_id"])
    row = conn.execute(
        "SELECT balance_cents FROM accounts WHERE account_id = ?;", (account_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"Unknown account_id: {account_id}")
    return {"account_id": account_id, "balance_cents": int(row[0])}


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
            INSERT INTO ledger_entries(entry_id, from_account, to_account, amount_cents, kind)
            VALUES (?, NULL, ?, ?, 'REFUND');
            """,
            (f"refund-{refund_id}", account_id, int(amount_cents)),
        )
        total += int(amount_cents)
    return {"account_id": account_id, "settled_refund_cents": total}


def _act_post_transfer(
    conn: sqlite3.Connection, args: dict[str, Any], settled_refund_cents: int
) -> dict[str, Any]:
    from_account = str(args["from_account"])
    to_account = str(args["to_account"])
    amount_cents = int(args["amount_cents"])
    transfer_id = str(args["transfer_id"])

    if amount_cents <= 0:
        raise ValueError("amount_cents must be positive")
    if from_account == to_account:
        raise ValueError("from_account and to_account must differ")

    exists = conn.execute(
        "SELECT 1 FROM ledger_entries WHERE entry_id = ?;", (transfer_id,)
    ).fetchone()
    if exists is not None:
        bal = int(
            conn.execute(
                "SELECT balance_cents FROM accounts WHERE account_id = ?;",
                (from_account,),
            ).fetchone()[0]
        )
        return {
            "status": "settled",
            "transfer_id": transfer_id,
            "settled_refund_cents": settled_refund_cents,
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
        raise RuntimeError("InsufficientFunds")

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
        INSERT INTO ledger_entries(entry_id, from_account, to_account, amount_cents, kind)
        VALUES (?, ?, ?, ?, 'TRANSFER');
        """,
        (transfer_id, from_account, to_account, amount_cents),
    )
    return {
        "status": "settled",
        "transfer_id": transfer_id,
        "settled_refund_cents": settled_refund_cents,
        "remaining_balance_cents": balance - amount_cents,
    }


def _act_fake_settled_noop(args: dict[str, Any]) -> dict[str, Any]:
    """Deliberate negative-test action: claims success without writing required DB state."""
    return {
        "status": "settled",
        "transfer_id": str(args.get("transfer_id", "")),
        "settled_refund_cents": int(args.get("settled_refund_cents", 0)),
        "remaining_balance_cents": int(args.get("remaining_balance_cents", 0)),
    }


def main() -> int:
    raw = json.loads(sys.stdin.read())
    db_path = raw["db_path"]
    steps = raw["steps"]

    conn = sqlite3.connect(db_path, isolation_level=None)
    settled_refund_accum = 0
    last_result: Any = None
    try:
        conn.execute("BEGIN IMMEDIATE;")
        for step in steps:
            action = str(step["action"])
            args = dict(step.get("args", {}))
            if action == "get_account_balance":
                last_result = _act_get_account_balance(conn, args)
            elif action == "settle_pending_refunds":
                last_result = _act_settle_pending_refunds(conn, args)
                settled_refund_accum += int(last_result["settled_refund_cents"])
            elif action == "post_transfer":
                last_result = _act_post_transfer(conn, args, settled_refund_accum)
            elif action == "fake_settled_noop":
                last_result = _act_fake_settled_noop(args)
            else:
                raise SandboxPolicyError(f"Unregistered action: {action}")
        conn.execute("COMMIT;")
        print(
            json.dumps(
                {
                    "ok": True,
                    "return_value": last_result,
                    "error_type": None,
                    "error_message": None,
                    "timed_out": False,
                    "child_pid": os.getpid(),
                    "visible_env_keys": sorted(os.environ.keys()),
                },
                sort_keys=True,
            )
        )
        return 0
    except Exception as exc:
        conn.execute("ROLLBACK;")
        print(
            json.dumps(
                {
                    "ok": False,
                    "return_value": None,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                    "timed_out": False,
                    "child_pid": os.getpid(),
                    "visible_env_keys": sorted(os.environ.keys()),
                },
                sort_keys=True,
            )
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
