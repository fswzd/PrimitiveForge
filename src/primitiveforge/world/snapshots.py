"""Cold snapshot creation, isolated cloning, schema+row observation, and reference launcher.

One six-family SQLite fixture with three ecosystem versions.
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
    Diagnostic,
    EcoSnapshot,
    Observation,
    TaskCard,
    canonical_digest,
)

TRANSFER_TABLES = ("accounts", "ledger_entries", "refund_queue")
COMMERCE_TABLES = (
    "accounts",
    "ledger_entries",
    "refund_queue",
    "orders",
    "fx_rates",
    "settlement_summaries",
)


ALL_WORLD_TABLES = (
    *COMMERCE_TABLES,
    "inventory_items",
    "inventory_holds",
    "fulfillments",
    "coupons",
    "coupon_redemptions",
    "checkout_payments",
    "shipments",
    "compensation_claims",
    "subscriptions",
    "subscription_cancellations",
)


def create_transfer_world_snapshot(db_path: str | Path) -> str:
    """Create deterministic initial SQLite snapshot covering all six business task families."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()

    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE accounts (
                account_id TEXT PRIMARY KEY,
                balance_cents INTEGER NOT NULL
            );

            CREATE TABLE ledger_entries (
                entry_id TEXT PRIMARY KEY,
                from_account TEXT,
                to_account TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                kind TEXT NOT NULL,
                currency TEXT NOT NULL DEFAULT 'USD'
            );

            CREATE TABLE refund_queue (
                refund_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                status TEXT NOT NULL
            );

            CREATE TABLE orders (
                order_id TEXT PRIMARY KEY,
                merchant_id TEXT NOT NULL,
                gross_minor INTEGER NOT NULL,
                refund_minor INTEGER NOT NULL,
                currency TEXT NOT NULL,
                status TEXT NOT NULL
            );

            CREATE TABLE fx_rates (
                currency TEXT PRIMARY KEY,
                rate_bps INTEGER NOT NULL
            );

            CREATE TABLE settlement_summaries (
                settlement_id TEXT PRIMARY KEY,
                merchant_id TEXT NOT NULL,
                net_usd_cents INTEGER NOT NULL,
                order_count INTEGER NOT NULL
            );

            CREATE TABLE inventory_items (sku TEXT PRIMARY KEY, available_qty INTEGER NOT NULL,
                unit_price_cents INTEGER NOT NULL);
            CREATE TABLE inventory_holds (hold_id TEXT PRIMARY KEY, sku TEXT NOT NULL,
                qty INTEGER NOT NULL, status TEXT NOT NULL);
            CREATE TABLE fulfillments (fulfillment_id TEXT PRIMARY KEY, sku TEXT NOT NULL,
                customer_id TEXT NOT NULL, qty INTEGER NOT NULL, unit_code TEXT NOT NULL DEFAULT 'EA',
                status TEXT NOT NULL);
            CREATE TABLE coupons (coupon_code TEXT PRIMARY KEY, discount_type TEXT NOT NULL,
                discount_value INTEGER NOT NULL, min_spend_cents INTEGER NOT NULL,
                max_uses INTEGER NOT NULL, uses_count INTEGER NOT NULL, status TEXT NOT NULL);
            CREATE TABLE coupon_redemptions (checkout_id TEXT PRIMARY KEY, coupon_code TEXT NOT NULL,
                customer_id TEXT NOT NULL, discount_cents INTEGER NOT NULL,
                gross_cents INTEGER NOT NULL, merchant_id TEXT NOT NULL);
            CREATE TABLE checkout_payments (checkout_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL,
                merchant_id TEXT NOT NULL, gross_cents INTEGER NOT NULL, discount_cents INTEGER NOT NULL,
                net_cents INTEGER NOT NULL, coupon_code TEXT NOT NULL);
            CREATE TABLE shipments (shipment_id TEXT PRIMARY KEY, order_ref TEXT NOT NULL,
                customer_id TEXT NOT NULL, carrier_id TEXT NOT NULL, delay_hours INTEGER NOT NULL,
                sla_threshold_hours INTEGER NOT NULL, comp_cents INTEGER NOT NULL,
                status TEXT NOT NULL, comp_status TEXT NOT NULL);
            CREATE TABLE compensation_claims (claim_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL,
                carrier_id TEXT NOT NULL, total_comp_cents INTEGER NOT NULL, shipment_count INTEGER NOT NULL);
            CREATE TABLE subscriptions (subscription_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL,
                merchant_id TEXT NOT NULL, monthly_cents INTEGER NOT NULL, days_used INTEGER NOT NULL,
                cycle_days INTEGER NOT NULL, status TEXT NOT NULL);
            CREATE TABLE subscription_cancellations (cancel_id TEXT PRIMARY KEY, subscription_id TEXT NOT NULL,
                customer_id TEXT NOT NULL, merchant_id TEXT NOT NULL, refund_cents INTEGER NOT NULL,
                reason_code TEXT NOT NULL, initiated_by TEXT NOT NULL DEFAULT '');
            """
        )
        conn.executemany(
            "INSERT INTO accounts(account_id, balance_cents) VALUES (?, ?);",
            [
                ("alice", 5000),
                ("bob", 2000),
                ("carol", 1000),
                ("merchant_eu", 10000),
                ("merchant_jp", 4000),
            ],
        )
        conn.executemany(
            "INSERT INTO refund_queue(refund_id, account_id, amount_cents, status) VALUES (?, ?, ?, ?);",
            [
                ("ref-001", "alice", 2500, "PENDING"),
                ("ref-002", "bob", 500, "SETTLED"),
                ("ref-003", "carol", 1500, "PENDING"),
            ],
        )
        conn.executemany(
            "INSERT INTO fx_rates(currency, rate_bps) VALUES (?, ?);",
            [
                ("USD", 10000),
                ("EUR", 11000),  # 1 EUR = 1.10 USD
                ("GBP", 12500),  # 1 GBP = 1.25 USD
            ],
        )
        conn.executemany(
            "INSERT INTO orders(order_id, merchant_id, gross_minor, refund_minor, currency, status) VALUES (?, ?, ?, ?, ?, ?);",
            [
                (
                    "ord-101",
                    "merchant_eu",
                    10000,
                    2000,
                    "EUR",
                    "OPEN",
                ),  # net 8000 EUR -> 8800 USD cents
                (
                    "ord-102",
                    "merchant_eu",
                    4000,
                    0,
                    "GBP",
                    "OPEN",
                ),  # net 4000 GBP -> 5000 USD cents
                ("ord-103", "merchant_eu", 3000, 3000, "USD", "CANCELLED"),
                (
                    "ord-201",
                    "merchant_jp",
                    6000,
                    1000,
                    "EUR",
                    "OPEN",
                ),  # net 5000 EUR -> 5500 USD cents
            ],
        )
        conn.executemany(
            "INSERT INTO coupons VALUES (?,?,?,?,?,?,?)",
            [
                ("SAVE5", "FLAT", 500, 100, 20, 1, "ACTIVE"),
                ("RATE15", "PCT_BPS", 1500, 500, 5, 4, "ACTIVE"),
                ("OLD", "FLAT", 100, 0, 5, 0, "EXPIRED"),
                ("FULL", "FLAT", 100, 0, 1, 1, "ACTIVE"),
            ],
        )
        conn.execute("INSERT INTO inventory_items VALUES ('sku-limited',13,999)")
        conn.execute("INSERT INTO accounts VALUES ('carrier_low',1)")
        for i in range(1, 11):
            customer, merchant, carrier = f"buyer{i}", f"shop{i}", f"carrier{i}"
            conn.executemany(
                "INSERT INTO accounts VALUES (?,?)",
                [(customer, 6000 + i * 100), (merchant, 20000), (carrier, 8000)],
            )
            conn.execute(
                "INSERT INTO orders VALUES (?,?,?,?,?, 'OPEN')",
                (f"shop-order-{i}", merchant, 1700 + 73 * i, i * 11, ("EUR", "GBP", "USD")[i % 3]),
            )
            sku = f"sku-{i}"
            conn.execute("INSERT INTO inventory_items VALUES (?,?,?)", (sku, i, 299 * i))
            conn.executemany(
                "INSERT INTO inventory_holds VALUES (?,?,?,?)",
                [
                    (f"{sku}-{j}", sku, j, status)
                    for j, status in enumerate(("EXPIRED", "ACTIVE", "EXPIRED"), 1)
                ],
            )
            for j, (delay, status, comp) in enumerate(
                [
                    (24, "DELAYED", "PENDING"),
                    (37, "DELAYED", "PENDING"),
                    (23, "DELAYED", "PENDING"),
                    (0, "DELIVERED", "NONE"),
                    (48, "DELAYED", "PAID"),
                ]
            ):
                conn.execute(
                    "INSERT INTO shipments VALUES (?,?,?,?,?,24,?,?,?)",
                    (
                        f"ship-{i}-{j}",
                        f"order-{i}-{j}",
                        customer,
                        carrier,
                        delay,
                        100 * i + j,
                        status,
                        comp,
                    ),
                )
            conn.execute(
                "INSERT INTO subscriptions VALUES (?,?,?,?,?,30,'ACTIVE')",
                (f"sub-{i}", customer, merchant, 1999 + i, 3 * i),
            )
        conn.execute(
            "INSERT INTO shipments VALUES ('late','order-late','buyer1','carrier_low',25,24,500,'DELAYED','PENDING')"
        )
        conn.execute(
            "INSERT INTO subscriptions VALUES ('ended','buyer1','shop1',900,30,30,'CANCELLED')"
        )
        conn.commit()
    finally:
        conn.close()

    _, digest, _ = observe_normalized_state_with_schema(path)
    return digest


def clone_snapshot(seed_db_path: str | Path, dest_db_path: str | Path) -> Path:
    """Clone SQLite snapshot into a private writable copy using the SQLite Backup API."""
    src = Path(seed_db_path)
    dst = Path(dest_db_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()

    src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(dst)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    return dst


def observe_normalized_state_with_schema(
    db_path: str | Path,
) -> tuple[dict[str, Any], str, str]:
    """Read business rows AND schema DDL deterministically (excluding physical page layout)."""
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        existing_tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
            ).fetchall()
        }
        managed = [t for t in ALL_WORLD_TABLES if t in existing_tables]
        state: dict[str, Any] = {}
        schema_map: dict[str, Any] = {}
        for table in managed:
            col_info = conn.execute(f"PRAGMA table_info({table});").fetchall()
            cols = [str(r[1]) for r in col_info]
            schema_map[table] = [
                {"name": str(r[1]), "type": str(r[2]), "notnull": int(r[3]), "pk": int(r[5])}
                for r in col_info
            ]
            order_col = cols[0]
            rows = conn.execute(
                f"SELECT {', '.join(cols)} FROM {table} ORDER BY {order_col} ASC;"
            ).fetchall()
            state[table] = [dict(zip(cols, row, strict=True)) for row in rows]
    finally:
        conn.close()
    schema_digest = canonical_digest(schema_map, type_tag="WorldSchema")
    state_digest = canonical_digest(
        {"schema_digest": schema_digest, "rows": state},
        type_tag="WorldState",
    )
    return state, state_digest, schema_digest


def observe_normalized_state(db_path: str | Path) -> tuple[dict[str, Any], str]:
    """Backward-compatible wrapper returning (normalized_state, state_digest)."""
    state, state_digest, _ = observe_normalized_state_with_schema(db_path)
    return state, state_digest


def diff_mutated_tables(
    before_state: dict[str, Any], after_state: dict[str, Any]
) -> tuple[str, ...]:
    """Return sorted table names whose normalized rows changed."""
    mutated = [
        table
        for table in sorted(set(before_state.keys()) | set(after_state.keys()))
        if before_state.get(table) != after_state.get(table)
    ]
    return tuple(mutated)


def build_eco_v1_snapshot(fixture_digest: str) -> EcoSnapshot:
    """V1 ecosystem: post_transfer expects flat amount_cents: int."""
    return EcoSnapshot(
        eco_version="eco-v1",
        service_versions={
            "ledger_api": "1.0.0",
            "commerce_api": "1.0.0",
            "inventory_api": "1.0.0",
            "subscription_api": "1.0.0",
            "coupon_api": "1.0.0",
            "shipment_api": "1.0.0",
        },
        operation_fingerprints={
            "check_transfer_intent": "op-intent-v1",
            "check_fulfillment_intent": "op-fulfillment-intent-v1",
            "release_expired_holds": "op-release-v1",
            "reserve_and_fulfill_stock": "op-fulfill-v1",
            "validate_and_redeem_coupon": "op-redeem-v1",
            "post_checkout_payment": "op-checkout-v1",
            "inspect_delayed_shipments": "op-inspect-delay-v1",
            "settle_delay_compensation": "op-comp-v1",
            "inspect_subscription_proration": "op-proration-v1",
            "cancel_subscription_with_refund": "op-cancel-v1",
            "get_account_balance": "op-balance-v1",
            "settle_pending_refunds": "op-refund-v1",
            "post_transfer": "op-transfer-v1-amount-cents",
            "list_open_orders": "op-orders-v1",
            "get_fx_rate": "op-fx-v1",
            "post_merchant_settlement": "op-settlement-v1",
        },
        fixture_digest=fixture_digest,
        probe_digest="probe-v1-ok",
    )


def build_eco_v2_snapshot(fixture_digest: str) -> EcoSnapshot:
    """V2 ecosystem drift (ADR-011): post_transfer replaces amount_cents with money={minor, currency}."""
    previous = build_eco_v1_snapshot(fixture_digest)
    return EcoSnapshot(
        eco_version="eco-v2",
        service_versions={**previous.service_versions, "ledger_api": "2.0.0"},
        operation_fingerprints={
            **previous.operation_fingerprints,
            "post_transfer": "op-transfer-v2-money-object-currency",
        },
        fixture_digest=fixture_digest,
        probe_digest="probe-v2-breaking-post-transfer",
    )


def build_eco_v3_snapshot(fixture_digest: str) -> EcoSnapshot:
    previous = build_eco_v2_snapshot(fixture_digest)
    return EcoSnapshot(
        eco_version="eco-v3",
        service_versions={**previous.service_versions,"inventory_api":"2.0.0","subscription_api":"2.0.0"},
        operation_fingerprints={**previous.operation_fingerprints,
            "check_fulfillment_intent":"op-fulfillment-intent-v2-spec",
            "reserve_and_fulfill_stock":"op-fulfill-v2-spec",
            "cancel_subscription_with_refund":"op-cancel-v2-meta"},
        fixture_digest=fixture_digest, probe_digest="probe-v3-inventory-subscription",
    )


def run_reference_isolated(
    task: TaskCard,
    seed_db_path: str | Path,
    work_dir: str | Path,
    timeout_sec: float = 5.0,
) -> Observation:
    """Execute independent reference oracle in its own OS process on private copy B.

    Verifies actual cloned copy B initial state digest BEFORE launching child process (PF-06).
    """
    work_path = Path(work_dir)
    work_path.mkdir(parents=True, exist_ok=True)
    ref_db = clone_snapshot(seed_db_path, work_path / "reference_copy.sqlite3")
    before_state, before_digest, before_schema = observe_normalized_state_with_schema(ref_db)

    if before_digest != task.initial_snapshot_digest:
        return Observation(
            ok=False,
            return_value=None,
            error_type="InitialSnapshotMismatchError",
            error_message=(
                f"Copy B digest {before_digest[:12]} != task {task.initial_snapshot_digest[:12]}"
            ),
            normalized_state=before_state,
            state_digest=before_digest,
            mutated_tables=(),
            before_state=before_state,
            before_state_digest=before_digest,
            schema_digest=before_schema,
        )

    src_root = str(Path(__file__).resolve().parents[2])
    minimal_env = {
        "PYTHONPATH": src_root,
        "PYTHONIOENCODING": "utf-8",
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "PATH": os.environ.get("PATH", ""),
    }

    payload = json.dumps({"task": task.to_dict(), "db_path": str(ref_db)})
    try:
        proc = subprocess.run(
            [sys.executable, "-s", "-m", "primitiveforge.world.reference"],
            input=payload,
            text=True,
            capture_output=True,
            cwd=str(work_path),
            env=minimal_env,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        after_state, digest, schema_digest = observe_normalized_state_with_schema(ref_db)
        return Observation(
            ok=False,
            return_value=None,
            error_type="TimeoutExpired",
            error_message="Reference oracle timed out",
            normalized_state=after_state,
            state_digest=digest,
            mutated_tables=diff_mutated_tables(before_state, after_state),
            timed_out=True,
            before_state=before_state,
            before_state_digest=before_digest,
            schema_digest=schema_digest,
        )

    after_state, digest, schema_digest = observe_normalized_state_with_schema(ref_db)
    mutated = diff_mutated_tables(before_state, after_state)
    if proc.returncode != 0:
        return Observation(
            ok=False,
            return_value=None,
            error_type="ReferenceProcessError",
            error_message=proc.stderr.strip() or f"exit={proc.returncode}",
            normalized_state=after_state,
            state_digest=digest,
            mutated_tables=mutated,
            before_state=before_state,
            before_state_digest=before_digest,
            schema_digest=schema_digest,
        )

    result = json.loads(proc.stdout)
    diag = Diagnostic.from_dict(result["diagnostic"]) if result.get("diagnostic") else None
    return Observation(
        ok=bool(result["ok"]),
        return_value=result.get("return_value"),
        error_type=result.get("error_type"),
        error_message=result.get("error_message"),
        normalized_state=after_state,
        state_digest=digest,
        mutated_tables=mutated,
        before_state=before_state,
        before_state_digest=before_digest,
        schema_digest=schema_digest,
        diagnostic=diag,
        write_count=int(result["write_count"]),
    )
