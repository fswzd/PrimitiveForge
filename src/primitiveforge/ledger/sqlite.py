"""SQLite atomic ledger for tool manifests, content-addressed BLOBs, epochs, and budgets.

Implements ADR-001 (atomic BLOB + pointer commit) and ADR-008 (shared upfront budget ledger).
"""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import Any

from primitiveforge.domain.contracts import (
    BudgetReservation,
    PromotionReceipt,
    PromotionRequest,
    ReservationStatus,
    ToolManifest,
    canonical_digest,
    canonical_json,
)


class LedgerError(Exception):
    """Base error raised by the atomic release and budget ledger."""


class EpochMismatchError(LedgerError):
    """Raised when expected_epoch or parent_manifest_digest is stale."""


class IdempotencyConflictError(LedgerError):
    """Raised when a request_id is reused with a different payload digest."""


class VerdictBindingError(LedgerError):
    """Raised when promotion verdict failed or does not bind the manifest/parent."""


class BudgetExceededError(LedgerError):
    """Raised when upfront worst-case reservation would exceed the shared cap."""


class PricingMissingError(LedgerError):
    """Raised when pricing digest is absent or invalid (fail-closed per ADR-008)."""


class SqliteLedger:
    """Single-file SQLite ledger holding manifests, BLOB artifacts, release events, and budgets."""

    def __init__(self, db_path: str | Path, budget_cap_microusd: int = 0) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema(budget_cap_microusd=budget_cap_microusd)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_schema(self, budget_cap_microusd: int) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS blobs (
                    digest TEXT PRIMARY KEY,
                    media_type TEXT NOT NULL,
                    payload BLOB NOT NULL
                );

                CREATE TABLE IF NOT EXISTS active_pointer (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    manifest_digest TEXT NOT NULL REFERENCES blobs(digest),
                    epoch INTEGER NOT NULL CHECK (epoch >= 1)
                );

                CREATE TABLE IF NOT EXISTS release_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    epoch INTEGER NOT NULL,
                    parent_digest TEXT,
                    manifest_digest TEXT NOT NULL REFERENCES blobs(digest),
                    verdict_digest TEXT,
                    intent_digest TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS budget_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    cap_microusd INTEGER NOT NULL CHECK (cap_microusd >= 0)
                );

                CREATE TABLE IF NOT EXISTS budget_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    role TEXT NOT NULL,
                    pricing_digest TEXT NOT NULL,
                    reserved_microusd INTEGER NOT NULL CHECK (reserved_microusd >= 0),
                    settled_microusd INTEGER NOT NULL CHECK (settled_microusd >= 0),
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO budget_config(id, cap_microusd)
                    VALUES (1, ?);
                    """,
                    (int(budget_cap_microusd),),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def put_blob(self, payload: dict[str, Any], media_type: str = "application/json") -> str:
        """Store small JSON artifact as content-addressed BLOB and return SHA-256 digest."""
        raw = canonical_json(payload).encode("utf-8")
        digest = canonical_digest(payload)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
                    (digest, media_type, sqlite3.Binary(raw)),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        return digest

    def get_blob_json(self, digest: str) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT payload FROM blobs WHERE digest = ?;", (digest,)
            ).fetchone()
        if row is None:
            raise LedgerError(f"Blob not found: {digest}")
        return json.loads(bytes(row[0]).decode("utf-8"))

    def initialize_l0(self, manifest: ToolManifest, created_at: str) -> PromotionReceipt:
        """Freeze and persist initial L0 manifest at epoch 1 (idempotent if identical)."""
        request_id = f"init-l0-{manifest.digest[:16]}"
        intent_digest = canonical_digest({"event": "INIT_L0", "manifest": manifest.digest})
        raw = canonical_json(manifest.to_dict()).encode("utf-8")
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT manifest_digest, epoch FROM active_pointer WHERE id = 1;"
                ).fetchone()
                if existing is not None:
                    if existing[0] == manifest.digest and existing[1] == 1:
                        conn.execute("COMMIT;")
                        return PromotionReceipt(
                            request_id=request_id,
                            event_type="INIT_L0",
                            epoch=1,
                            manifest_digest=manifest.digest,
                            intent_digest=intent_digest,
                            replayed_idempotent=True,
                        )
                    raise EpochMismatchError("Ledger already initialized with a different manifest")
                conn.execute(
                    "INSERT OR IGNORE INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
                    (manifest.digest, "application/vnd.primitiveforge.manifest+json", sqlite3.Binary(raw)),
                )
                conn.execute(
                    "INSERT INTO active_pointer(id, manifest_digest, epoch) VALUES (1, ?, 1);",
                    (manifest.digest,),
                )
                conn.execute(
                    """
                    INSERT INTO release_events(
                        request_id, event_type, epoch, parent_digest,
                        manifest_digest, verdict_digest, intent_digest, created_at
                    ) VALUES (?, 'INIT_L0', 1, NULL, ?, NULL, ?, ?);
                    """,
                    (request_id, manifest.digest, intent_digest, created_at),
                )
                conn.execute("COMMIT;")
                return PromotionReceipt(
                    request_id=request_id,
                    event_type="INIT_L0",
                    epoch=1,
                    manifest_digest=manifest.digest,
                    intent_digest=intent_digest,
                    replayed_idempotent=False,
                )
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def get_active_state(self) -> tuple[int, ToolManifest]:
        """Read current epoch and active frozen ToolManifest."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT p.epoch, b.payload
                FROM active_pointer p
                JOIN blobs b ON b.digest = p.manifest_digest
                WHERE p.id = 1;
                """
            ).fetchone()
        if row is None:
            raise LedgerError("Active manifest pointer is not initialized")
        epoch = int(row[0])
        manifest = ToolManifest.from_dict(json.loads(bytes(row[1]).decode("utf-8")))
        return epoch, manifest

    def promote(self, req: PromotionRequest) -> PromotionReceipt:
        """Atomically persist manifest + verdict evidence + event + incremented epoch pointer."""
        if not req.verdict.passed:
            raise VerdictBindingError("Cannot promote candidate with failed ContractVerdict")
        if req.verdict.parent_manifest_digest != req.parent_manifest_digest:
            raise VerdictBindingError("Verdict parent_manifest_digest does not match promotion request")
        if req.new_manifest.parent_digest != req.parent_manifest_digest:
            raise VerdictBindingError("New manifest parent_digest does not match promotion request")
        if not req.verdict.candidate_digest or not req.verdict.snapshot_digest:
            raise VerdictBindingError("Verdict is missing required candidate or snapshot digest")

        manifest_raw = canonical_json(req.new_manifest.to_dict()).encode("utf-8")
        verdict_raw = canonical_json(req.verdict.to_dict()).encode("utf-8")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                prev = conn.execute(
                    """
                    SELECT event_type, epoch, manifest_digest, intent_digest
                    FROM release_events
                    WHERE request_id = ?;
                    """,
                    (req.request_id,),
                ).fetchone()
                if prev is not None:
                    if prev[3] != req.intent_digest:
                        raise IdempotencyConflictError(
                            f"request_id '{req.request_id}' reused with mismatched payload"
                        )
                    conn.execute("COMMIT;")
                    return PromotionReceipt(
                        request_id=req.request_id,
                        event_type=str(prev[0]),
                        epoch=int(prev[1]),
                        manifest_digest=str(prev[2]),
                        intent_digest=str(prev[3]),
                        replayed_idempotent=True,
                    )

                ptr = conn.execute(
                    "SELECT manifest_digest, epoch FROM active_pointer WHERE id = 1;"
                ).fetchone()
                if ptr is None:
                    raise LedgerError("Ledger has no active pointer")
                current_digest, current_epoch = str(ptr[0]), int(ptr[1])
                if current_epoch != req.expected_epoch:
                    raise EpochMismatchError(
                        f"Stale epoch: expected {req.expected_epoch}, active is {current_epoch}"
                    )
                if current_digest != req.parent_manifest_digest:
                    raise EpochMismatchError(
                        f"Parent digest mismatch: expected {req.parent_manifest_digest}, active is {current_digest}"
                    )

                next_epoch = current_epoch + 1
                conn.execute(
                    "INSERT OR IGNORE INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
                    (
                        req.new_manifest.digest,
                        "application/vnd.primitiveforge.manifest+json",
                        sqlite3.Binary(manifest_raw),
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
                    (
                        req.verdict.digest,
                        "application/vnd.primitiveforge.verdict+json",
                        sqlite3.Binary(verdict_raw),
                    ),
                )
                conn.execute(
                    "UPDATE active_pointer SET manifest_digest = ?, epoch = ? WHERE id = 1;",
                    (req.new_manifest.digest, next_epoch),
                )
                conn.execute(
                    """
                    INSERT INTO release_events(
                        request_id, event_type, epoch, parent_digest,
                        manifest_digest, verdict_digest, intent_digest, created_at
                    ) VALUES (?, 'PROMOTE', ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        req.request_id,
                        next_epoch,
                        req.parent_manifest_digest,
                        req.new_manifest.digest,
                        req.verdict.digest,
                        req.intent_digest,
                        req.created_at,
                    ),
                )
                conn.execute("COMMIT;")
                return PromotionReceipt(
                    request_id=req.request_id,
                    event_type="PROMOTE",
                    epoch=next_epoch,
                    manifest_digest=req.new_manifest.digest,
                    intent_digest=req.intent_digest,
                    replayed_idempotent=False,
                )
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def rollback(
        self,
        request_id: str,
        expected_epoch: int,
        target_manifest_digest: str,
        created_at: str,
    ) -> PromotionReceipt:
        """Atomically roll back active pointer to a previously stored manifest and increment epoch."""
        intent_digest = canonical_digest(
            {
                "event": "ROLLBACK",
                "expected_epoch": expected_epoch,
                "target_manifest_digest": target_manifest_digest,
            }
        )
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                prev = conn.execute(
                    """
                    SELECT event_type, epoch, manifest_digest, intent_digest
                    FROM release_events
                    WHERE request_id = ?;
                    """,
                    (request_id,),
                ).fetchone()
                if prev is not None:
                    if prev[3] != intent_digest:
                        raise IdempotencyConflictError(
                            f"rollback request_id '{request_id}' reused with different target"
                        )
                    conn.execute("COMMIT;")
                    return PromotionReceipt(
                        request_id=request_id,
                        event_type=str(prev[0]),
                        epoch=int(prev[1]),
                        manifest_digest=str(prev[2]),
                        intent_digest=str(prev[3]),
                        replayed_idempotent=True,
                    )

                ptr = conn.execute(
                    "SELECT manifest_digest, epoch FROM active_pointer WHERE id = 1;"
                ).fetchone()
                if ptr is None:
                    raise LedgerError("Ledger has no active pointer")
                current_digest, current_epoch = str(ptr[0]), int(ptr[1])
                if current_epoch != expected_epoch:
                    raise EpochMismatchError(
                        f"Stale rollback epoch: expected {expected_epoch}, active is {current_epoch}"
                    )

                target_exists = conn.execute(
                    "SELECT 1 FROM blobs WHERE digest = ?;", (target_manifest_digest,)
                ).fetchone()
                if target_exists is None:
                    raise LedgerError(f"Rollback target manifest not found: {target_manifest_digest}")

                next_epoch = current_epoch + 1
                conn.execute(
                    "UPDATE active_pointer SET manifest_digest = ?, epoch = ? WHERE id = 1;",
                    (target_manifest_digest, next_epoch),
                )
                conn.execute(
                    """
                    INSERT INTO release_events(
                        request_id, event_type, epoch, parent_digest,
                        manifest_digest, verdict_digest, intent_digest, created_at
                    ) VALUES (?, 'ROLLBACK', ?, ?, ?, NULL, ?, ?);
                    """,
                    (
                        request_id,
                        next_epoch,
                        current_digest,
                        target_manifest_digest,
                        intent_digest,
                        created_at,
                    ),
                )
                conn.execute("COMMIT;")
                return PromotionReceipt(
                    request_id=request_id,
                    event_type="ROLLBACK",
                    epoch=next_epoch,
                    manifest_digest=target_manifest_digest,
                    intent_digest=intent_digest,
                    replayed_idempotent=False,
                )
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def list_release_events(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT seq, request_id, event_type, epoch, parent_digest,
                       manifest_digest, verdict_digest, intent_digest, created_at
                FROM release_events
                ORDER BY seq ASC;
                """
            ).fetchall()
        return [
            {
                "seq": int(r[0]),
                "request_id": str(r[1]),
                "event_type": str(r[2]),
                "epoch": int(r[3]),
                "parent_digest": r[4],
                "manifest_digest": str(r[5]),
                "verdict_digest": r[6],
                "intent_digest": str(r[7]),
                "created_at": str(r[8]),
            }
            for r in rows
        ]

    # --- Shared Budget Reservation & Settlement (ADR-008) ---

    def reserve_call(
        self,
        reservation_id: str,
        role: str,
        worst_case_microusd: int,
        pricing_digest: str,
        created_at: str,
    ) -> BudgetReservation:
        """Atomically reserve worst-case cost before any outbound model call."""
        if not pricing_digest or not pricing_digest.strip():
            raise PricingMissingError("pricing_digest is required before reserving budget")
        if worst_case_microusd < 0:
            raise LedgerError("worst_case_microusd must be non-negative")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    """
                    SELECT role, pricing_digest, reserved_microusd, settled_microusd, status
                    FROM budget_reservations
                    WHERE reservation_id = ?;
                    """,
                    (reservation_id,),
                ).fetchone()
                if existing is not None:
                    if (
                        str(existing[0]) != role
                        or str(existing[1]) != pricing_digest
                        or int(existing[2]) != worst_case_microusd
                    ):
                        raise IdempotencyConflictError(
                            f"reservation_id '{reservation_id}' reused with mismatched parameters"
                        )
                    conn.execute("COMMIT;")
                    return BudgetReservation(
                        reservation_id=reservation_id,
                        role=str(existing[0]),
                        pricing_digest=str(existing[1]),
                        reserved_microusd=int(existing[2]),
                        settled_microusd=int(existing[3]),
                        status=ReservationStatus(str(existing[4])),
                    )

                cap = int(
                    conn.execute("SELECT cap_microusd FROM budget_config WHERE id = 1;").fetchone()[0]
                )
                committed = int(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(
                            CASE
                                WHEN status = 'settled' THEN settled_microusd
                                WHEN status IN ('pending', 'unknown_hold') THEN reserved_microusd
                                ELSE 0
                            END
                        ), 0)
                        FROM budget_reservations;
                        """
                    ).fetchone()[0]
                )
                if committed + worst_case_microusd > cap:
                    raise BudgetExceededError(
                        f"Budget cap exceeded: committed={committed}, requested={worst_case_microusd}, cap={cap}"
                    )

                conn.execute(
                    """
                    INSERT INTO budget_reservations(
                        reservation_id, role, pricing_digest, reserved_microusd,
                        settled_microusd, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 'pending', ?, ?);
                    """,
                    (reservation_id, role, pricing_digest, worst_case_microusd, created_at, created_at),
                )
                conn.execute("COMMIT;")
                return BudgetReservation(
                    reservation_id=reservation_id,
                    role=role,
                    pricing_digest=pricing_digest,
                    reserved_microusd=worst_case_microusd,
                    settled_microusd=0,
                    status=ReservationStatus.PENDING,
                )
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def settle_call(
        self,
        reservation_id: str,
        actual_microusd: int,
        status: ReservationStatus,
        updated_at: str,
    ) -> BudgetReservation:
        """Idempotently settle, release, or place a budget reservation in UNKNOWN_HOLD."""
        if actual_microusd < 0:
            raise LedgerError("actual_microusd must be non-negative")
        if status == ReservationStatus.PENDING:
            raise LedgerError("Cannot settle reservation back to PENDING")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    """
                    SELECT role, pricing_digest, reserved_microusd, settled_microusd, status
                    FROM budget_reservations
                    WHERE reservation_id = ?;
                    """,
                    (reservation_id,),
                ).fetchone()
                if row is None:
                    raise LedgerError(f"Reservation not found: {reservation_id}")

                role, pricing_digest, reserved, settled, current_status_raw = (
                    str(row[0]),
                    str(row[1]),
                    int(row[2]),
                    int(row[3]),
                    str(row[4]),
                )
                current_status = ReservationStatus(current_status_raw)

                if current_status == status and settled == actual_microusd:
                    conn.execute("COMMIT;")
                    return BudgetReservation(
                        reservation_id=reservation_id,
                        role=role,
                        pricing_digest=pricing_digest,
                        reserved_microusd=reserved,
                        settled_microusd=settled,
                        status=current_status,
                    )

                if current_status in (ReservationStatus.SETTLED, ReservationStatus.RELEASED):
                    raise IdempotencyConflictError(
                        f"Reservation '{reservation_id}' already finalized as {current_status.value}"
                    )

                final_settled = actual_microusd if status == ReservationStatus.SETTLED else 0
                conn.execute(
                    """
                    UPDATE budget_reservations
                    SET settled_microusd = ?, status = ?, updated_at = ?
                    WHERE reservation_id = ?;
                    """,
                    (final_settled, status.value, updated_at, reservation_id),
                )
                conn.execute("COMMIT;")
                return BudgetReservation(
                    reservation_id=reservation_id,
                    role=role,
                    pricing_digest=pricing_digest,
                    reserved_microusd=reserved,
                    settled_microusd=final_settled,
                    status=status,
                )
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def budget_summary(self) -> dict[str, int]:
        with closing(self._connect()) as conn:
            cap = int(
                conn.execute("SELECT cap_microusd FROM budget_config WHERE id = 1;").fetchone()[0]
            )
            rows = conn.execute(
                "SELECT status, reserved_microusd, settled_microusd FROM budget_reservations;"
            ).fetchall()
        settled = sum(int(r[2]) for r in rows if r[0] == ReservationStatus.SETTLED.value)
        pending = sum(
            int(r[1])
            for r in rows
            if r[0] in (ReservationStatus.PENDING.value, ReservationStatus.UNKNOWN_HOLD.value)
        )
        return {
            "cap_microusd": cap,
            "settled_microusd": settled,
            "held_microusd": pending,
            "remaining_microusd": max(0, cap - settled - pending),
        }
