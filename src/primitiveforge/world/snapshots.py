"""Cold snapshot creation, isolated cloning, schema+row observation, and reference launcher.

Supports two real compositional SQLite business worlds:
1. transfer_with_refund_reconcile (accounts + pending refunds + idempotent intent-bound transfers)
2. cross_currency_order_reconcile (orders + FX rates + pending refunds + settlement ledger)
Plus V1 -> V2 ecosystem drift snapshots (ADR-011).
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


def create_transfer_world_snapshot(db_path: str | Path) -> str:
    """Create deterministic initial SQLite snapshot covering BOTH business task families."""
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
                ("ord-101", "merchant_eu", 10000, 2000, "EUR", "OPEN"),  # net 8000 EUR -> 8800 USD cents
                ("ord-102", "merchant_eu", 4000, 0, "GBP", "OPEN"),      # net 4000 GBP -> 5000 USD cents
                ("ord-103", "merchant_eu", 3000, 3000, "USD", "CANCELLED"),
                ("ord-201", "merchant_jp", 6000, 1000, "EUR", "OPEN"),   # net 5000 EUR -> 5500 USD cents
            ],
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
        managed = [t for t in COMMERCE_TABLES if t in existing_tables]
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
        service_versions={"ledger_api": "1.0.0", "commerce_api": "1.0.0"},
        operation_fingerprints={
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
    return EcoSnapshot(
        eco_version="eco-v2",
        service_versions={"ledger_api": "2.0.0", "commerce_api": "1.0.0"},
        operation_fingerprints={
            "get_account_balance": "op-balance-v1",
            "settle_pending_refunds": "op-refund-v1",
            "post_transfer": "op-transfer-v2-money-object-currency",
            "list_open_orders": "op-orders-v1",
            "get_fx_rate": "op-fx-v1",
            "post_merchant_settlement": "op-settlement-v1",
        },
        fixture_digest=fixture_digest,
        probe_digest="probe-v2-breaking-post-transfer",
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
    )
