"""Independent reference oracle executed strictly in its own process (ADR-004).

Architectural invariant:
- Never imported by sandbox or candidate tools.
- Independently implements business semantics for registered task families.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from typing import Any


def _execute_transfer_with_refund_reconcile(
    conn: sqlite3.Connection, params: dict[str, Any]
) -> dict[str, Any]:
    from_account = str(params["from_account"])
    to_account = str(params["to_account"])
    amount_cents = int(params["amount_cents"])
    transfer_id = str(params["transfer_id"])

    if amount_cents <= 0:
        raise ValueError("amount_cents must be positive")
    if from_account == to_account:
        raise ValueError("from_account and to_account must differ")

    conn.execute("BEGIN IMMEDIATE;")
    try:
        already = conn.execute(
            "SELECT 1 FROM ledger_entries WHERE entry_id = ?;", (transfer_id,)
        ).fetchone()

        # 1. Independently settle any pending refunds belonging to from_account.
        pending_rows = conn.execute(
            """
            SELECT refund_id, amount_cents
            FROM refund_queue
            WHERE account_id = ? AND status = 'PENDING'
            ORDER BY refund_id ASC;
            """,
            (from_account,),
        ).fetchall()
        settled_refund_cents = 0
        for refund_id, refund_cents in pending_rows:
            conn.execute(
                "UPDATE accounts SET balance_cents = balance_cents + ? WHERE account_id = ?;",
                (int(refund_cents), from_account),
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
                (f"refund-{refund_id}", from_account, int(refund_cents)),
            )
            settled_refund_cents += int(refund_cents)

        # 2. If transfer already posted, treat idempotently without double-debiting.
        if already is not None:
            bal = int(
                conn.execute(
                    "SELECT balance_cents FROM accounts WHERE account_id = ?;",
                    (from_account,),
                ).fetchone()[0]
            )
            conn.execute("COMMIT;")
            return {
                "status": "settled",
                "transfer_id": transfer_id,
                "settled_refund_cents": settled_refund_cents,
                "remaining_balance_cents": bal,
            }

        src_row = conn.execute(
            "SELECT balance_cents FROM accounts WHERE account_id = ?;", (from_account,)
        ).fetchone()
        dst_row = conn.execute(
            "SELECT balance_cents FROM accounts WHERE account_id = ?;", (to_account,)
        ).fetchone()
        if src_row is None or dst_row is None:
            raise LookupError("Unknown account_id")

        src_balance = int(src_row[0])
        if src_balance < amount_cents:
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
        remaining = src_balance - amount_cents
        conn.execute("COMMIT;")
        return {
            "status": "settled",
            "transfer_id": transfer_id,
            "settled_refund_cents": settled_refund_cents,
            "remaining_balance_cents": remaining,
        }
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def main() -> int:
    raw = json.loads(sys.stdin.read())
    task = raw["task"]
    db_path = raw["db_path"]
    family = str(task["family"])
    params = dict(task["params"])

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        if family != "transfer_with_refund_reconcile":
            raise ValueError(f"Unsupported task family: {family}")
        result = _execute_transfer_with_refund_reconcile(conn, params)
        print(
            json.dumps(
                {
                    "ok": True,
                    "return_value": result,
                    "error_type": None,
                    "error_message": None,
                },
                sort_keys=True,
            )
        )
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "return_value": None,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                },
                sort_keys=True,
            )
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
