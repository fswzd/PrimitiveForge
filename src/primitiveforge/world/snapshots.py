"""Cold snapshot creation, isolated cloning, state normalization, and reference launcher."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any

from primitiveforge.domain.contracts import Observation, TaskCard, canonical_digest

MANAGED_TABLES = ("accounts", "ledger_entries", "refund_queue")


def create_transfer_world_snapshot(db_path: str | Path) -> str:
    """Create a deterministic initial SQLite snapshot for the transfer+refund family."""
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
                kind TEXT NOT NULL
            );

            CREATE TABLE refund_queue (
                refund_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                status TEXT NOT NULL
            );
            """
        )
        conn.executemany(
            "INSERT INTO accounts(account_id, balance_cents) VALUES (?, ?);",
            [
                ("alice", 5000),
                ("bob", 2000),
                ("carol", 1000),
            ],
        )
        conn.executemany(
            "INSERT INTO refund_queue(refund_id, account_id, amount_cents, status) VALUES (?, ?, ?, ?);",
            [
                ("ref-001", "alice", 2500, "PENDING"),
                ("ref-002", "bob", 500, "SETTLED"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    _, digest = observe_normalized_state(path)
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


def observe_normalized_state(db_path: str | Path) -> tuple[dict[str, Any], str]:
    """Read business rows deterministically (excluding physical page layout or timestamps)."""
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        state: dict[str, Any] = {}
        for table in MANAGED_TABLES:
            cols = [
                str(r[1])
                for r in conn.execute(f"PRAGMA table_info({table});").fetchall()
            ]
            order_col = cols[0]
            rows = conn.execute(
                f"SELECT {', '.join(cols)} FROM {table} ORDER BY {order_col} ASC;"
            ).fetchall()
            state[table] = [dict(zip(cols, row, strict=True)) for row in rows]
    finally:
        conn.close()
    return state, canonical_digest(state)


def diff_mutated_tables(before_state: dict[str, Any], after_state: dict[str, Any]) -> tuple[str, ...]:
    """Return sorted table names whose normalized rows changed."""
    mutated = [
        table
        for table in sorted(set(before_state.keys()) | set(after_state.keys()))
        if before_state.get(table) != after_state.get(table)
    ]
    return tuple(mutated)


def run_reference_isolated(
    task: TaskCard,
    seed_db_path: str | Path,
    work_dir: str | Path,
    timeout_sec: float = 5.0,
) -> Observation:
    """Execute the independent reference oracle in its own OS process on private copy B."""
    work_path = Path(work_dir)
    work_path.mkdir(parents=True, exist_ok=True)
    ref_db = clone_snapshot(seed_db_path, work_path / "reference_copy.sqlite3")
    before_state, _ = observe_normalized_state(ref_db)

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
        after_state, digest = observe_normalized_state(ref_db)
        return Observation(
            ok=False,
            return_value=None,
            error_type="TimeoutExpired",
            error_message="Reference oracle timed out",
            normalized_state=after_state,
            state_digest=digest,
            mutated_tables=diff_mutated_tables(before_state, after_state),
            timed_out=True,
        )

    after_state, digest = observe_normalized_state(ref_db)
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
        )

    result = json.loads(proc.stdout)
    return Observation(
        ok=bool(result["ok"]),
        return_value=result.get("return_value"),
        error_type=result.get("error_type"),
        error_message=result.get("error_message"),
        normalized_state=after_state,
        state_digest=digest,
        mutated_tables=mutated,
    )
