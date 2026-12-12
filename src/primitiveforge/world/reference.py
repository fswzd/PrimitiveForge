"""Independent reference oracle executed strictly in its own process (ADR-004).

Architectural invariants:
- Never imported by sandbox or candidate tools.
- Fixes PF-04: transfer_id / settlement_id are strictly intent-bound (same ID + conflicting
  payload raises ConflictError with zero writes; same ID + same intent replays stably without
  double-settling or side effects).
- Independently implements both business task families (transfer+refund & cross-currency settlement).
"""

from __future__ import annotations

import json
import sqlite3
import sys
from typing import Any


class ConflictError(Exception):
    """Raised when an existing business ID is reused with conflicting intent."""


class InsufficientFundsError(Exception):
    """Raised when payer balance (after pending refunds) is below requested transfer amount."""


def _parse_transfer_amount(params: dict[str, Any], eco_version: str) -> tuple[int, str]:
    if eco_version == "eco-v2":
        money = params.get("money")
        if not isinstance(money, dict):
            raise ValueError("eco-v2 requires structured money={minor, currency}")
        if "currency" not in money or not isinstance(money["currency"], str) or not money["currency"]:
            raise ValueError("eco-v2 requires explicit currency")
        minor = money.get("minor")
        if not isinstance(minor, int) or isinstance(minor, bool) or minor <= 0:
            raise ValueError("money.minor must be a positive integer")
        return int(minor), str(money["currency"])

    amount_cents = params.get("amount_cents")
    if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents <= 0:
        raise ValueError("amount_cents must be a positive integer")
    return int(amount_cents), str(params.get("currency", "USD"))


def _execute_transfer_with_refund_reconcile(
    conn: sqlite3.Connection, params: dict[str, Any], eco_version: str
) -> dict[str, Any]:
    from_account = str(params["from_account"])
    to_account = str(params["to_account"])
    amount_cents, currency = _parse_transfer_amount(params, eco_version)
    transfer_id = str(params["transfer_id"])

    if from_account == to_account:
        raise ValueError("from_account and to_account must differ")

    conn.execute("BEGIN IMMEDIATE;")
    try:
        # PF-04 FIX: verify intent binding FIRST before causing any side effect (including refunds!).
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
                raise ConflictError(
                    f"transfer_id '{transfer_id}' already bound to different intent"
                )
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
                "amount_cents": amount_cents,
                "currency": currency,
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
                INSERT INTO ledger_entries(entry_id, from_account, to_account, amount_cents, kind, currency)
                VALUES (?, NULL, ?, ?, 'REFUND', 'USD');
                """,
                (f"refund-{refund_id}", from_account, int(refund_cents)),
            )

        src_balance = int(
            conn.execute(
                "SELECT balance_cents FROM accounts WHERE account_id = ?;", (from_account,)
            ).fetchone()[0]
        )
        if src_balance < amount_cents:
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
        remaining = src_balance - amount_cents
        conn.execute("COMMIT;")
        return {
            "status": "settled",
            "transfer_id": transfer_id,
            "amount_cents": amount_cents,
            "currency": currency,
            "remaining_balance_cents": remaining,
        }
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise


def _execute_cross_currency_order_reconcile(
    conn: sqlite3.Connection, params: dict[str, Any]
) -> dict[str, Any]:
    merchant_id = str(params["merchant_id"])
    settlement_id = str(params["settlement_id"])

    conn.execute("BEGIN IMMEDIATE;")
    try:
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
            conn.execute("COMMIT;")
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
            rate_bps = int(rate_row[0])
            net_minor = int(gross_minor) - int(refund_minor)
            if net_minor < 0:
                raise ValueError(f"Order {order_id} has refund exceeding gross")
            usd_cents = (net_minor * rate_bps) // 10000
            total_net_usd += usd_cents
            conn.execute(
                "UPDATE orders SET status = 'SETTLED' WHERE order_id = ?;", (str(order_id),)
            )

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
        conn.execute("COMMIT;")
        return {
            "status": "settled",
            "settlement_id": settlement_id,
            "merchant_id": merchant_id,
            "net_usd_cents": total_net_usd,
            "order_count": len(open_orders),
        }
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise


def main() -> int:
    raw = json.loads(sys.stdin.read())
    task = raw["task"]
    db_path = raw["db_path"]
    family = str(task["family"])
    params = dict(task["params"])
    eco_version = str(task.get("eco_version", "eco-v1"))

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        if family == "transfer_with_refund_reconcile":
            result = _execute_transfer_with_refund_reconcile(conn, params, eco_version)
        elif family == "cross_currency_order_reconcile":
            result = _execute_cross_currency_order_reconcile(conn, params)
        else:
            raise ValueError(f"Unsupported task family: {family}")

        print(
            json.dumps(
                {
                    "ok": True,
                    "return_value": result,
                    "error_type": None,
                    "error_message": None,
                    "diagnostic": None,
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
                    "diagnostic": {
                        "code": type(exc).__name__.upper(),
                        "field": None,
                        "retryable": False,
                        "allowed_next": [],
                        "effect_status": "rolled_back",
                        "message": str(exc),
                    },
                },
                sort_keys=True,
            )
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
