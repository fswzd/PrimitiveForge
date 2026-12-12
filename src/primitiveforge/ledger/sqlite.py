"""SQLite atomic ledger for tool manifests, BLOB artifacts, verified rollbacks, and budgets.

Implements ADR-001, ADR-008, ADR-010, and closes PF-01, PF-02, PF-03:
- PF-01: promote() independently recomputes & verifies full target manifest + EvaluationIntent
  + EvidenceBundle + 4-tier ContractVerdict digests inside BEGIN IMMEDIATE.
- PF-02: rollback() verifies target belongs to a real historical INIT_L0/PROMOTE event,
  has manifest media_type, passes strict JSON decode & canonical digest recomputation, and
  matches required eco_version inside BEGIN IMMEDIATE.
- PF-03: Shared budget separates reserve_call() (RESERVED) from single-winner acquire_dispatch()
  (CAS RESERVED -> DISPATCHED), records overruns faithfully, and freezes further calls atomically.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Any

from primitiveforge.domain.contracts import (
    BudgetReservation,
    DomainValidationError,
    PromotionReceipt,
    PromotionRequest,
    ReservationStatus,
    ToolActionKind,
    ToolManifest,
    canonical_digest,
    canonical_json,
    deep_thaw,
    is_approved_business_error,
    parse_strict_json,
)

MANIFEST_MEDIA_TYPE = "application/vnd.primitiveforge.manifest+json"
VERDICT_MEDIA_TYPE = "application/vnd.primitiveforge.verdict+json"
EVIDENCE_MEDIA_TYPE = "application/vnd.primitiveforge.evidence+json"
INFRA_ERROR_TYPES = frozenset(
    {
        "InitialSnapshotMismatchError",
        "TimeoutExpired",
        "SandboxProcessError",
        "ReferenceProcessError",
    }
)


class LedgerError(Exception):
    """Base error raised by the atomic release and budget ledger."""


class EpochMismatchError(LedgerError):
    """Raised when expected_epoch or parent_manifest_digest is stale."""


class IdempotencyConflictError(LedgerError):
    """Raised when a request_id or reservation_id is reused with a different payload."""


class VerdictBindingError(LedgerError):
    """Raised when promotion proof is missing, failed, or unbound to target manifest."""


class RollbackTargetError(LedgerError):
    """Raised when rollback target is not a verified compatible historical manifest (PF-02)."""


class BudgetExceededError(LedgerError):
    """Raised when upfront worst-case reservation would exceed the shared cap."""


class BudgetFrozenError(LedgerError):
    """Raised when the experiment budget is frozen due to an overrun or anomaly (PF-03)."""


class BudgetTransitionError(LedgerError):
    """Raised when a budget reservation transition violates the state matrix (P0-03)."""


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
                    evidence_digest TEXT,
                    intent_digest TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS budget_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    cap_microusd INTEGER NOT NULL CHECK (cap_microusd >= 0),
                    frozen INTEGER NOT NULL DEFAULT 0,
                    freeze_reason TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS budget_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    role TEXT NOT NULL,
                    pricing_digest TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    reserved_microusd INTEGER NOT NULL CHECK (reserved_microusd >= 0),
                    settled_microusd INTEGER NOT NULL CHECK (settled_microusd >= 0),
                    overrun_microusd INTEGER NOT NULL DEFAULT 0,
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
                    INSERT OR IGNORE INTO budget_config(id, cap_microusd, frozen, freeze_reason)
                    VALUES (1, ?, 0, '');
                    """,
                    (int(budget_cap_microusd),),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _put_blob_verified(
        conn: sqlite3.Connection, digest: str, media_type: str, raw: bytes
    ) -> None:
        """Insert BLOB or verify existing BLOB bytes & media_type match identically (P0-04)."""
        existing = conn.execute(
            "SELECT media_type, payload FROM blobs WHERE digest = ?;", (digest,)
        ).fetchone()
        if existing is not None:
            if str(existing[0]) != media_type or bytes(existing[1]) != raw:
                raise LedgerError(
                    f"Existing BLOB corruption or media_type mismatch for digest {digest} (P0-04)"
                )
            return
        conn.execute(
            "INSERT INTO blobs(digest, media_type, payload) VALUES (?, ?, ?);",
            (digest, media_type, sqlite3.Binary(raw)),
        )

    def put_blob(self, payload: dict[str, Any], media_type: str = "application/json") -> str:
        """Store small JSON artifact as content-addressed BLOB and return canonical SHA-256 digest."""
        raw = canonical_json(payload).encode("utf-8")
        digest = canonical_digest(payload)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._put_blob_verified(conn, digest, media_type, raw)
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
        return parse_strict_json(bytes(row[0]).decode("utf-8"))

    def initialize_l0(self, manifest: ToolManifest, created_at: str) -> PromotionReceipt:
        """Freeze and persist initial L0 manifest at epoch 1 (idempotent if identical)."""
        request_id = f"init-l0-{manifest.digest[:16]}"
        intent_digest = canonical_digest(
            {"event": "INIT_L0", "manifest": manifest.digest}, type_tag="InitIntent"
        )
        raw = canonical_json(manifest.to_dict()).encode("utf-8")
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT manifest_digest, epoch FROM active_pointer WHERE id = 1;"
                ).fetchone()
                if existing is not None:
                    if existing[0] == manifest.digest and existing[1] == 1:
                        self._put_blob_verified(conn, manifest.digest, MANIFEST_MEDIA_TYPE, raw)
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
                self._put_blob_verified(conn, manifest.digest, MANIFEST_MEDIA_TYPE, raw)
                conn.execute(
                    "INSERT INTO active_pointer(id, manifest_digest, epoch) VALUES (1, ?, 1);",
                    (manifest.digest,),
                )
                conn.execute(
                    """
                    INSERT INTO release_events(
                        request_id, event_type, epoch, parent_digest,
                        manifest_digest, verdict_digest, evidence_digest, intent_digest, created_at
                    ) VALUES (?, 'INIT_L0', 1, NULL, ?, NULL, NULL, ?, ?);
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
        """Read current epoch and active frozen ToolManifest with canonical digest verification (P0-04)."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT p.epoch, p.manifest_digest, b.media_type, b.payload
                FROM active_pointer p
                JOIN blobs b ON b.digest = p.manifest_digest
                WHERE p.id = 1;
                """
            ).fetchone()
        if row is None:
            raise LedgerError("Active manifest pointer is not initialized")
        epoch, ptr_digest, media_type, raw_payload = int(row[0]), str(row[1]), str(row[2]), bytes(row[3])
        if media_type != MANIFEST_MEDIA_TYPE:
            raise LedgerError(f"Active pointer references non-manifest blob: {media_type}")
        try:
            decoded = parse_strict_json(raw_payload.decode("utf-8"))
            manifest = ToolManifest.from_dict(decoded)
        except (ValueError, KeyError, TypeError, DomainValidationError) as exc:
            raise LedgerError(f"Active manifest BLOB failed strict decode: {exc}") from exc
        expected_raw = canonical_json(manifest.to_dict()).encode("utf-8")
        if raw_payload != expected_raw or manifest.digest != ptr_digest:
            raise LedgerError(
                f"Active manifest BLOB corruption detected: expected {ptr_digest}, got {manifest.digest} (P0-04)"
            )
        return epoch, manifest

    def promote(self, req: PromotionRequest) -> PromotionReceipt:
        """Atomically verify proof binding & commit manifest + evidence + verdict + epoch (PF-01)."""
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
                ptr = conn.execute(
                    "SELECT manifest_digest, epoch FROM active_pointer WHERE id = 1;"
                ).fetchone()
                if ptr is None:
                    raise LedgerError("Ledger has no active pointer")
                current_digest, current_epoch = str(ptr[0]), int(ptr[1])

                if prev is not None:
                    if str(prev[3]) != req.intent_digest:
                        raise IdempotencyConflictError(
                            f"request_id '{req.request_id}' reused with mismatched payload"
                        )
                    if int(prev[1]) != current_epoch:
                        raise EpochMismatchError(
                            f"Idempotent retry expired: receipt epoch {prev[1]} != active {current_epoch}"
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

                if req.verdict.passed is not True:
                    raise VerdictBindingError("Cannot promote candidate without strict verdict.passed is True (NEW-01)")
                if req.intent is None or req.evidence_bundle is None:
                    raise VerdictBindingError(
                        "Promotion requires full EvaluationIntent and EvidenceBundle proof (PF-01)"
                    )

                # Independently recompute canonical digests and check full binding chain.
                expected_target_digest = req.new_manifest.digest
                expected_intent_digest = req.intent.digest
                expected_evidence_digest = req.evidence_bundle.digest

                if req.verdict.target_manifest_digest != expected_target_digest:
                    raise VerdictBindingError(
                        "Verdict target_manifest_digest does not match new_manifest.digest (PF-01)"
                    )
                if req.intent.target_manifest_digest != expected_target_digest:
                    raise VerdictBindingError(
                        "EvaluationIntent target_manifest_digest does not match new_manifest.digest"
                    )
                if req.intent.parent_manifest_digest != req.parent_manifest_digest:
                    raise VerdictBindingError(
                        "EvaluationIntent parent_manifest_digest does not match parent_manifest_digest (NEW-01)"
                    )
                if req.verdict.intent_digest != expected_intent_digest:
                    raise VerdictBindingError("Verdict intent_digest does not match EvaluationIntent")
                if req.evidence_bundle.intent.digest != expected_intent_digest:
                    raise VerdictBindingError("EvidenceBundle intent does not match EvaluationIntent")
                if req.verdict.evidence_digest != expected_evidence_digest:
                    raise VerdictBindingError("Verdict evidence_digest does not match EvidenceBundle")
                if req.verdict.regression_digest != req.evidence_bundle.regression_digest:
                    raise VerdictBindingError("Verdict regression_digest does not match EvidenceBundle")
                if req.verdict.holdout_digest != req.evidence_bundle.holdout_digest:
                    raise VerdictBindingError("Verdict holdout_digest does not match EvidenceBundle")
                if req.verdict.parent_manifest_digest != req.parent_manifest_digest:
                    raise VerdictBindingError("Verdict parent_manifest_digest mismatch")
                if req.new_manifest.parent_digest != req.parent_manifest_digest:
                    raise VerdictBindingError("new_manifest.parent_digest mismatch")
                if req.intent.expected_epoch != req.expected_epoch:
                    raise VerdictBindingError(
                        "EvaluationIntent expected_epoch != PromotionRequest expected_epoch"
                    )
                if req.verdict.execution_grant_digest != req.intent.execution_grant_digest:
                    raise VerdictBindingError("Verdict execution_grant_digest != EvaluationIntent")
                if req.new_manifest.eco_version != req.verdict.eco_version:
                    raise VerdictBindingError("new_manifest.eco_version != verdict.eco_version")
                if req.intent.eco_version != req.new_manifest.eco_version:
                    raise VerdictBindingError("intent.eco_version != new_manifest.eco_version")
                if (
                    req.verdict.protocol_version != req.intent.protocol_version
                    or req.new_manifest.protocol_version != req.intent.protocol_version
                ):
                    raise VerdictBindingError("protocol_version mismatch across manifest/intent/verdict (NEW-01)")
                for tier in ("L1", "L2", "L3", "L4"):
                    if req.verdict.tier_results.get(tier) is not True:
                        raise VerdictBindingError(f"Verdict missing passing tier {tier}")

                # P0-01 + NEW-01 FIX: Independently verify actual evidence facts & intent-declared idempotency set.
                bundle = req.evidence_bundle
                if bundle.property_checks_passed is not True or bundle.property_failures:
                    raise VerdictBindingError("EvidenceBundle reports failed independent property checks")
                if not req.intent.required_holdout_ids or not req.intent.required_regression_ids:
                    raise VerdictBindingError("EvaluationIntent must declare non-empty holdout and regression suites")

                holdout_ids = [c.case_id for c in bundle.holdout_cases]
                if len(holdout_ids) != len(set(holdout_ids)) or tuple(sorted(holdout_ids)) != req.intent.required_holdout_ids:
                    raise VerdictBindingError("Holdout case evidence does not match required_holdout_ids")
                reg_ids = [c.case_id for c in bundle.regression_cases]
                if len(reg_ids) != len(set(reg_ids)) or tuple(sorted(reg_ids)) != req.intent.required_regression_ids:
                    raise VerdictBindingError("Regression case evidence does not match required_regression_ids")

                idem_required_set = set(req.intent.idempotency_required_case_ids)
                if req.intent.require_idempotency is True and bundle.primary_case.case_id not in idem_required_set:
                    raise VerdictBindingError(
                        "EvaluationIntent must list primary case in idempotency_required_case_ids (P0-01)"
                    )

                new_tool_ids = {t.tool_id for t in req.new_manifest.tools}
                if req.intent.public_entry_tool_id not in new_tool_ids:
                    raise VerdictBindingError("public_entry_tool_id is missing from new_manifest")
                if bundle.primary_case.public_entry_called is not True:
                    raise VerdictBindingError("Primary evidence did not invoke target public entrypoint")

                for case in (bundle.primary_case, *bundle.holdout_cases, *bundle.regression_cases):
                    if not case.expected_start:
                        raise VerdictBindingError(f"Case '{case.case_id}' missing expected_start")
                    if not case.actual_obs.before_state or not case.expected_obs.before_state:
                        raise VerdictBindingError(f"Case '{case.case_id}' missing before_state snapshot (NEW-01)")
                    if (
                        case.actual_start_a != case.expected_start
                        or case.actual_start_b != case.expected_start
                        or case.actual_obs.before_state_digest != case.expected_start
                        or case.expected_obs.before_state_digest != case.expected_start
                    ):
                        raise VerdictBindingError(f"Initial snapshot mismatch in case '{case.case_id}'")
                    if case.actual_obs.timed_out or case.expected_obs.timed_out:
                        raise VerdictBindingError(f"Timed out observation in case '{case.case_id}'")
                    if (
                        not is_approved_business_error(case.actual_obs.error_type)
                        or not is_approved_business_error(case.expected_obs.error_type)
                    ):
                        raise VerdictBindingError(
                            f"Unapproved/infrastructure error in case '{case.case_id}': "
                            f"actual={case.actual_obs.error_type}, expected={case.expected_obs.error_type}"
                        )
                    if type(case.actual_obs.ok) is not bool or case.actual_obs.ok != case.expected_obs.ok:
                        raise VerdictBindingError(f"ok mismatch in case '{case.case_id}'")
                    if case.actual_obs.error_type != case.expected_obs.error_type:
                        raise VerdictBindingError(f"error_type mismatch in case '{case.case_id}'")
                    if canonical_json(deep_thaw(case.actual_obs.return_value)) != canonical_json(
                        deep_thaw(case.expected_obs.return_value)
                    ):
                        raise VerdictBindingError(f"return_value mismatch in case '{case.case_id}' (NEW-01)")
                    if case.actual_obs.state_digest != case.expected_obs.state_digest:
                        raise VerdictBindingError(f"State digest mismatch in case '{case.case_id}'")
                    if case.candidate_passed is not True:
                        raise VerdictBindingError(f"Case '{case.case_id}' did not pass candidate verification")

                    # P0-01 FIX: Intent-declared idempotency set cannot be disabled via CaseEvidence tampering!
                    declared_idem = case.case_id in idem_required_set
                    must_have_idem = (
                        declared_idem
                        or case.require_idempotency is True
                        or (case is bundle.primary_case and req.intent.require_idempotency is True)
                    )
                    if declared_idem and case.require_idempotency is not True:
                        raise VerdictBindingError(
                            f"Case '{case.case_id}' tampered require_idempotency flag against intent (P0-01)"
                        )
                    if must_have_idem and case.idempotency_obs is None:
                        raise VerdictBindingError(
                            f"Case '{case.case_id}' missing mandatory idempotency replay evidence"
                        )
                    if case.idempotency_obs is not None:
                        idem = case.idempotency_obs
                        if (
                            idem.timed_out
                            or not is_approved_business_error(idem.error_type)
                            or idem.ok != case.actual_obs.ok
                            or idem.error_type != case.actual_obs.error_type
                            or canonical_json(deep_thaw(idem.return_value))
                            != canonical_json(deep_thaw(case.actual_obs.return_value))
                            or not idem.before_state
                            or idem.before_state_digest != case.actual_obs.state_digest
                            or idem.state_digest != case.actual_obs.state_digest
                            or idem.mutated_tables
                            or idem.write_count != 0
                        ):
                            raise VerdictBindingError(
                                f"Idempotency replay invariants failed on case '{case.case_id}'"
                            )

                for rc in bundle.regression_cases:
                    if rc.parent_passed is None:
                        raise VerdictBindingError(f"Regression case '{rc.case_id}' missing parent_passed evidence")
                    if rc.parent_passed is True and rc.candidate_passed is False:
                        raise VerdictBindingError(f"Protected pass->fail regression on '{rc.case_id}'")

                manifest_raw = canonical_json(req.new_manifest.to_dict()).encode("utf-8")
                verdict_raw = canonical_json(req.verdict.to_dict()).encode("utf-8")
                evidence_raw = canonical_json(req.evidence_bundle.to_dict()).encode("utf-8")

                if current_epoch != req.expected_epoch:
                    raise EpochMismatchError(
                        f"Stale epoch: expected {req.expected_epoch}, active is {current_epoch}"
                    )
                if current_digest != req.parent_manifest_digest:
                    raise EpochMismatchError(
                        f"Parent digest mismatch: expected {req.parent_manifest_digest}, active is {current_digest}"
                    )

                cur_blob = conn.execute(
                    "SELECT media_type, payload FROM blobs WHERE digest = ?;", (current_digest,)
                ).fetchone()
                if cur_blob is None or str(cur_blob[0]) != MANIFEST_MEDIA_TYPE:
                    raise LedgerError("Active parent manifest BLOB missing or invalid media_type (P0-04)")
                cur_raw = bytes(cur_blob[1])
                cur_manifest = ToolManifest.from_dict(parse_strict_json(cur_raw.decode("utf-8")))
                if (
                    cur_raw != canonical_json(cur_manifest.to_dict()).encode("utf-8")
                    or cur_manifest.digest != current_digest
                ):
                    raise LedgerError("Active parent manifest BLOB corruption detected (P0-04)")

                if req.new_manifest.generation != cur_manifest.generation + 1:
                    raise VerdictBindingError(
                        f"Expected generation {cur_manifest.generation + 1}, got {req.new_manifest.generation}"
                    )

                # P0-06 FIX: Strictly bind actual regression parent manifest digest (same-eco vs cross-eco migration).
                if cur_manifest.eco_version == req.new_manifest.eco_version:
                    if req.intent.migration_baseline_manifest_digest:
                        raise VerdictBindingError(
                            "Same-ecosystem promotion cannot set migration_baseline_manifest_digest (P0-06)"
                        )
                    expected_reg_parent = req.parent_manifest_digest
                else:
                    if (
                        not req.intent.migration_baseline_manifest_digest
                        or req.intent.migration_baseline_manifest_digest == expected_target_digest
                    ):
                        raise VerdictBindingError(
                            "Cross-ecosystem migration requires explicit migration_baseline_manifest_digest (P0-06)"
                        )
                    expected_reg_parent = req.intent.migration_baseline_manifest_digest

                for rc in bundle.regression_cases:
                    if rc.parent_manifest_digest != expected_reg_parent:
                        raise VerdictBindingError(
                            f"Regression case '{rc.case_id}' parent_manifest_digest mismatch (P0-06)"
                        )
                    if rc.parent_obs is None:
                        raise VerdictBindingError(
                            f"Regression case '{rc.case_id}' missing concrete parent_obs evidence (P0-06)"
                        )
                    expected_p_digest = canonical_digest(
                        rc.parent_obs.to_dict(), type_tag="ParentObservation"
                    )
                    if rc.parent_obs_digest != expected_p_digest:
                        raise VerdictBindingError(
                            f"Regression case '{rc.case_id}' parent_obs_digest does not match parent_obs (P0-06)"
                        )
                    if (
                        rc.parent_obs.timed_out
                        or not is_approved_business_error(rc.parent_obs.error_type)
                        or not rc.parent_obs.before_state
                        or rc.parent_obs.before_state_digest != rc.expected_start
                    ):
                        raise VerdictBindingError(
                            f"Regression case '{rc.case_id}' parent_obs failed initial/infra invariants (P0-06)"
                        )
                    if rc.parent_passed is True and (
                        rc.parent_obs.ok != rc.expected_obs.ok
                        or rc.parent_obs.error_type != rc.expected_obs.error_type
                        or canonical_json(deep_thaw(rc.parent_obs.return_value))
                        != canonical_json(deep_thaw(rc.expected_obs.return_value))
                        or rc.parent_obs.state_digest != rc.expected_obs.state_digest
                    ):
                        raise VerdictBindingError(
                            f"Regression case '{rc.case_id}' parent_obs contradicts parent_passed=True (P0-06)"
                        )

                # P0-01 FIX: Prevent silently dropping protected L0 / contracted tools!
                allowed_removals = set(req.intent.allowed_removals)
                for old_tool in cur_manifest.tools:
                    is_protected = (
                        old_tool.action_kind == ToolActionKind.L0_SEED
                        or bool(old_tool.protected_contracts)
                    )
                    if is_protected and old_tool.tool_id not in new_tool_ids and old_tool.tool_id not in allowed_removals:
                        raise VerdictBindingError(
                            f"Cannot drop protected tool '{old_tool.tool_id}' without explicit allowed_removals"
                        )

                next_epoch = current_epoch + 1
                self._put_blob_verified(conn, expected_target_digest, MANIFEST_MEDIA_TYPE, manifest_raw)
                self._put_blob_verified(conn, req.verdict.digest, VERDICT_MEDIA_TYPE, verdict_raw)
                self._put_blob_verified(conn, expected_evidence_digest, EVIDENCE_MEDIA_TYPE, evidence_raw)
                conn.execute(
                    "UPDATE active_pointer SET manifest_digest = ?, epoch = ? WHERE id = 1;",
                    (expected_target_digest, next_epoch),
                )
                conn.execute(
                    """
                    INSERT INTO release_events(
                        request_id, event_type, epoch, parent_digest,
                        manifest_digest, verdict_digest, evidence_digest, intent_digest, created_at
                    ) VALUES (?, 'PROMOTE', ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        req.request_id,
                        next_epoch,
                        req.parent_manifest_digest,
                        expected_target_digest,
                        req.verdict.digest,
                        expected_evidence_digest,
                        req.intent_digest,
                        req.created_at,
                    ),
                )
                conn.execute("COMMIT;")
                return PromotionReceipt(
                    request_id=req.request_id,
                    event_type="PROMOTE",
                    epoch=next_epoch,
                    manifest_digest=expected_target_digest,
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
        *,
        required_eco_version: str,
    ) -> PromotionReceipt:
        """Atomically roll back ONLY to a verified compatible historical ToolManifest (PF-02)."""
        if not required_eco_version or not required_eco_version.strip():
            raise RollbackTargetError(
                "required_eco_version is mandatory for rollback compatibility verification (P0-02)"
            )
        intent_digest = canonical_digest(
            {
                "event": "ROLLBACK",
                "expected_epoch": expected_epoch,
                "target_manifest_digest": target_manifest_digest,
                "required_eco_version": required_eco_version,
            },
            type_tag="RollbackIntent",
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
                ptr = conn.execute(
                    "SELECT manifest_digest, epoch FROM active_pointer WHERE id = 1;"
                ).fetchone()
                if ptr is None:
                    raise LedgerError("Ledger has no active pointer")
                current_digest, current_epoch = str(ptr[0]), int(ptr[1])

                if prev is not None:
                    if str(prev[3]) != intent_digest:
                        raise IdempotencyConflictError(
                            f"rollback request_id '{request_id}' reused with different target"
                        )
                    if int(prev[1]) != current_epoch:
                        raise EpochMismatchError(
                            f"Rollback retry expired: receipt epoch {prev[1]} != active {current_epoch}"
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

                if current_epoch != expected_epoch:
                    raise EpochMismatchError(
                        f"Stale rollback epoch: expected {expected_epoch}, active is {current_epoch}"
                    )

                # PF-02 FIX: Verify target was legitimately published via INIT_L0 or PROMOTE
                # AND verify historical proof BLOBs exist and strictly decode!
                hist = conn.execute(
                    """
                    SELECT event_type, verdict_digest, evidence_digest
                    FROM release_events
                    WHERE manifest_digest = ? AND event_type IN ('INIT_L0', 'PROMOTE')
                    ORDER BY seq ASC LIMIT 1;
                    """,
                    (target_manifest_digest,),
                ).fetchone()
                if hist is None:
                    raise RollbackTargetError(
                        f"Rollback target '{target_manifest_digest}' is not a verified historical release"
                    )
                if str(hist[0]) == "PROMOTE":
                    v_dig, e_dig = hist[1], hist[2]
                    if not v_dig or not e_dig:
                        raise RollbackTargetError(
                            "Historical PROMOTE target is missing bound verdict or evidence digest"
                        )
                    v_row = conn.execute(
                        "SELECT media_type, payload FROM blobs WHERE digest = ?;", (str(v_dig),)
                    ).fetchone()
                    e_row = conn.execute(
                        "SELECT media_type, payload FROM blobs WHERE digest = ?;", (str(e_dig),)
                    ).fetchone()
                    if v_row is None or str(v_row[0]) != VERDICT_MEDIA_TYPE:
                        raise RollbackTargetError("Historical verdict BLOB missing or wrong media_type")
                    if e_row is None or str(e_row[0]) != EVIDENCE_MEDIA_TYPE:
                        raise RollbackTargetError("Historical evidence BLOB missing or wrong media_type")
                    try:
                        v_bytes = bytes(v_row[1])
                        e_bytes = bytes(e_row[1])
                        v_decoded = parse_strict_json(v_bytes.decode("utf-8"))
                        e_decoded = parse_strict_json(e_bytes.decode("utf-8"))
                    except (ValueError, DomainValidationError) as exc:
                        raise RollbackTargetError(f"Historical proof BLOB corrupted: {exc}") from exc
                    if (
                        canonical_digest(v_decoded, type_tag="ContractVerdict") != str(v_dig)
                        or v_bytes != canonical_json(v_decoded).encode("utf-8")
                    ):
                        raise RollbackTargetError("Historical verdict BLOB digest or canonical bytes corrupted")
                    if (
                        canonical_digest(e_decoded, type_tag="EvidenceBundle") != str(e_dig)
                        or e_bytes != canonical_json(e_decoded).encode("utf-8")
                    ):
                        raise RollbackTargetError("Historical evidence BLOB digest or canonical bytes corrupted")
                    # P0-02 FIX: Strictly require non-empty str fields (blocks JSON null -> "None" bypass!).
                    v_intent = v_decoded.get("intent_digest")
                    e_intent = e_decoded.get("intent_digest")
                    v_target = v_decoded.get("target_manifest_digest")
                    v_ev = v_decoded.get("evidence_digest")
                    v_eco = v_decoded.get("eco_version")
                    if (
                        v_decoded.get("passed") is not True
                        or not isinstance(v_intent, str)
                        or not isinstance(e_intent, str)
                        or not v_intent.strip()
                        or v_intent != e_intent
                        or not isinstance(v_target, str)
                        or v_target != target_manifest_digest
                        or not isinstance(v_ev, str)
                        or v_ev != str(e_dig)
                    ):
                        raise RollbackTargetError(
                            "Historical verdict/evidence cross-binding or target ownership mismatch (P0-02)"
                        )
                    if not isinstance(v_eco, str) or v_eco != required_eco_version:
                        raise RollbackTargetError(
                            "Historical verdict eco_version mismatch with required_eco_version (P0-02)"
                        )

                blob_row = conn.execute(
                    "SELECT media_type, payload FROM blobs WHERE digest = ?;",
                    (target_manifest_digest,),
                ).fetchone()
                if blob_row is None:
                    raise RollbackTargetError(f"Rollback blob missing: {target_manifest_digest}")
                if str(blob_row[0]) != MANIFEST_MEDIA_TYPE:
                    raise RollbackTargetError(
                        f"Rollback target has invalid media_type '{blob_row[0]}' (expected manifest)"
                    )

                raw_bytes = bytes(blob_row[1])
                try:
                    decoded = parse_strict_json(raw_bytes.decode("utf-8"))
                    manifest = ToolManifest.from_dict(decoded)
                except (ValueError, KeyError, TypeError, DomainValidationError) as exc:
                    raise RollbackTargetError(f"Rollback target failed strict manifest decode: {exc}") from exc

                # P0-02 FIX: Verify raw canonical bytes match exact re-encoded bytes + digest!
                expected_canonical_bytes = canonical_json(manifest.to_dict()).encode("utf-8")
                if raw_bytes != expected_canonical_bytes or manifest.digest != target_manifest_digest:
                    raise RollbackTargetError(
                        "Rollback target raw bytes or canonical digest corruption detected"
                    )

                if manifest.eco_version != required_eco_version:
                    raise RollbackTargetError(
                        f"Rollback target eco '{manifest.eco_version}' incompatible with '{required_eco_version}'"
                    )

                next_epoch = current_epoch + 1
                conn.execute(
                    "UPDATE active_pointer SET manifest_digest = ?, epoch = ? WHERE id = 1;",
                    (target_manifest_digest, next_epoch),
                )
                conn.execute(
                    """
                    INSERT INTO release_events(
                        request_id, event_type, epoch, parent_digest,
                        manifest_digest, verdict_digest, evidence_digest, intent_digest, created_at
                    ) VALUES (?, 'ROLLBACK', ?, ?, ?, NULL, NULL, ?, ?);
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
                       manifest_digest, verdict_digest, evidence_digest, intent_digest, created_at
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
                "evidence_digest": r[7],
                "intent_digest": str(r[8]),
                "created_at": str(r[9]),
            }
            for r in rows
        ]

    # --- Shared Budget Reservation, Single-Send CAS, & Overrun Freeze (ADR-008 / PF-03) ---

    def reserve_call(
        self,
        reservation_id: str,
        role: str,
        worst_case_microusd: int,
        pricing_digest: str,
        created_at: str,
        *,
        request_digest: str = "req-default",
    ) -> BudgetReservation:
        """Atomically reserve worst-case cost (status=RESERVED; does NOT grant send authority)."""
        if not pricing_digest or not pricing_digest.strip():
            raise PricingMissingError("pricing_digest is required before reserving budget")
        if worst_case_microusd < 0:
            raise LedgerError("worst_case_microusd must be non-negative")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cfg = conn.execute(
                    "SELECT cap_microusd, frozen, freeze_reason FROM budget_config WHERE id = 1;"
                ).fetchone()
                cap, frozen, freeze_reason = int(cfg[0]), int(cfg[1]), str(cfg[2])
                if frozen:
                    raise BudgetFrozenError(f"Budget is frozen: {freeze_reason}")

                existing = conn.execute(
                    """
                    SELECT role, pricing_digest, request_digest, reserved_microusd,
                           settled_microusd, overrun_microusd, status
                    FROM budget_reservations
                    WHERE reservation_id = ?;
                    """,
                    (reservation_id,),
                ).fetchone()
                if existing is not None:
                    if (
                        str(existing[0]) != role
                        or str(existing[1]) != pricing_digest
                        or str(existing[2]) != request_digest
                        or int(existing[3]) != worst_case_microusd
                    ):
                        raise IdempotencyConflictError(
                            f"reservation_id '{reservation_id}' reused with mismatched parameters"
                        )
                    conn.execute("COMMIT;")
                    return BudgetReservation(
                        reservation_id=reservation_id,
                        role=str(existing[0]),
                        pricing_digest=str(existing[1]),
                        request_digest=str(existing[2]),
                        reserved_microusd=int(existing[3]),
                        settled_microusd=int(existing[4]),
                        overrun_microusd=int(existing[5]),
                        status=ReservationStatus(str(existing[6])),
                    )

                committed = int(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(
                            CASE
                                WHEN status = 'settled' THEN settled_microusd
                                WHEN status IN ('reserved', 'dispatched', 'unknown_hold') THEN reserved_microusd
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
                        reservation_id, role, pricing_digest, request_digest,
                        reserved_microusd, settled_microusd, overrun_microusd,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, 0, 'reserved', ?, ?);
                    """,
                    (
                        reservation_id,
                        role,
                        pricing_digest,
                        request_digest,
                        worst_case_microusd,
                        created_at,
                        created_at,
                    ),
                )
                conn.execute("COMMIT;")
                return BudgetReservation(
                    reservation_id=reservation_id,
                    role=role,
                    pricing_digest=pricing_digest,
                    request_digest=request_digest,
                    reserved_microusd=worst_case_microusd,
                    settled_microusd=0,
                    overrun_microusd=0,
                    status=ReservationStatus.RESERVED,
                )
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def acquire_dispatch(self, reservation_id: str, updated_at: str) -> bool:
        """Atomically grant single-use send token via CAS RESERVED -> DISPATCHED (PF-03)."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cfg = conn.execute(
                    "SELECT frozen, freeze_reason FROM budget_config WHERE id = 1;"
                ).fetchone()
                if int(cfg[0]):
                    raise BudgetFrozenError(f"Budget frozen; dispatch blocked: {cfg[1]}")
                cur = conn.execute(
                    """
                    UPDATE budget_reservations
                    SET status = 'dispatched', updated_at = ?
                    WHERE reservation_id = ? AND status = 'reserved';
                    """,
                    (updated_at, reservation_id),
                )
                won = cur.rowcount == 1
                conn.execute("COMMIT;")
                return won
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
        *,
        zero_charge_proof_id: str | None = None,
    ) -> BudgetReservation:
        """Idempotently settle reservation with strict state matrix & overrun freeze (P0-03)."""
        if actual_microusd < 0:
            raise LedgerError("actual_microusd must be non-negative")
        if status in (ReservationStatus.RESERVED, ReservationStatus.DISPATCHED):
            raise BudgetTransitionError(f"Cannot settle reservation to {status.value}")
        if status == ReservationStatus.RELEASED and actual_microusd != 0:
            raise BudgetTransitionError(
                f"RELEASED cannot carry non-zero actual_microusd={actual_microusd} (P0-03)"
            )
        if status == ReservationStatus.UNKNOWN_HOLD and actual_microusd != 0:
            raise BudgetTransitionError(
                f"UNKNOWN_HOLD cannot carry non-zero actual_microusd={actual_microusd} (P0-05)"
            )

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    """
                    SELECT role, pricing_digest, request_digest, reserved_microusd,
                           settled_microusd, overrun_microusd, status
                    FROM budget_reservations
                    WHERE reservation_id = ?;
                    """,
                    (reservation_id,),
                ).fetchone()
                if row is None:
                    raise LedgerError(f"Reservation not found: {reservation_id}")

                role, pricing_digest, request_digest, reserved, settled, overrun, current_raw = (
                    str(row[0]),
                    str(row[1]),
                    str(row[2]),
                    int(row[3]),
                    int(row[4]),
                    int(row[5]),
                    str(row[6]),
                )
                current_status = ReservationStatus(current_raw)

                if current_status == status and settled == actual_microusd:
                    conn.execute("COMMIT;")
                    return BudgetReservation(
                        reservation_id=reservation_id,
                        role=role,
                        pricing_digest=pricing_digest,
                        request_digest=request_digest,
                        reserved_microusd=reserved,
                        settled_microusd=settled,
                        overrun_microusd=overrun,
                        status=current_status,
                    )

                if current_status in (ReservationStatus.SETTLED, ReservationStatus.RELEASED):
                    raise IdempotencyConflictError(
                        f"Reservation '{reservation_id}' already finalized as {current_status.value}"
                    )

                # P0-05 FIX: Enforce strict budget state transition matrix!
                if current_status == ReservationStatus.RESERVED and status != ReservationStatus.RELEASED:
                    raise BudgetTransitionError(
                        f"Cannot transition RESERVED -> {status.value} without acquire_dispatch() (P0-05)"
                    )

                # P0-03 + P0-05 FIX: Dispatched / UnknownHold zero-cost finalization (RELEASED or SETTLED(0))
                # requires an auditable provider zero_charge_proof_id!
                is_zero_cost_finalization = (
                    status == ReservationStatus.RELEASED
                    or (status == ReservationStatus.SETTLED and actual_microusd == 0)
                )
                if is_zero_cost_finalization and current_status in (
                    ReservationStatus.DISPATCHED,
                    ReservationStatus.UNKNOWN_HOLD,
                ):
                    if not zero_charge_proof_id or not zero_charge_proof_id.strip():
                        raise BudgetTransitionError(
                            f"Cannot finalize {current_status.value} -> {status.value}(actual=0) "
                            f"without zero_charge_proof_id (P0-03/P0-05)"
                        )

                final_settled = actual_microusd if status == ReservationStatus.SETTLED else 0
                new_overrun = max(0, final_settled - reserved) if status == ReservationStatus.SETTLED else 0

                conn.execute(
                    """
                    UPDATE budget_reservations
                    SET settled_microusd = ?, overrun_microusd = ?, status = ?, updated_at = ?
                    WHERE reservation_id = ?;
                    """,
                    (final_settled, new_overrun, status.value, updated_at, reservation_id),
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
                                WHEN status IN ('reserved', 'dispatched', 'unknown_hold') THEN reserved_microusd
                                ELSE 0
                            END
                        ), 0)
                        FROM budget_reservations;
                        """
                    ).fetchone()[0]
                )
                if new_overrun > 0 or committed > cap:
                    reason = (
                        f"overrun on {reservation_id}: actual={final_settled}, "
                        f"reserved={reserved}, committed={committed}, cap={cap}"
                    )
                    conn.execute(
                        "UPDATE budget_config SET frozen = 1, freeze_reason = ? WHERE id = 1;",
                        (reason,),
                    )

                conn.execute("COMMIT;")
                return BudgetReservation(
                    reservation_id=reservation_id,
                    role=role,
                    pricing_digest=pricing_digest,
                    request_digest=request_digest,
                    reserved_microusd=reserved,
                    settled_microusd=final_settled,
                    overrun_microusd=new_overrun,
                    status=status,
                )
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def unfreeze_budget(self, human_approval_note: str) -> None:
        """Explicit human-authorized unfreeze after overrun reconciliation."""
        if not human_approval_note.strip():
            raise LedgerError("human_approval_note is required to unfreeze budget")
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute("UPDATE budget_config SET frozen = 0, freeze_reason = '' WHERE id = 1;")
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def budget_summary(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            cfg = conn.execute(
                "SELECT cap_microusd, frozen, freeze_reason FROM budget_config WHERE id = 1;"
            ).fetchone()
            cap, frozen, freeze_reason = int(cfg[0]), bool(cfg[1]), str(cfg[2])
            rows = conn.execute(
                "SELECT status, reserved_microusd, settled_microusd, overrun_microusd FROM budget_reservations;"
            ).fetchall()
        settled = sum(int(r[2]) for r in rows if r[0] == ReservationStatus.SETTLED.value)
        held = sum(
            int(r[1])
            for r in rows
            if r[0]
            in (
                ReservationStatus.RESERVED.value,
                ReservationStatus.DISPATCHED.value,
                ReservationStatus.UNKNOWN_HOLD.value,
            )
        )
        overrun = sum(int(r[3]) for r in rows)
        return {
            "cap_microusd": cap,
            "settled_microusd": settled,
            "held_microusd": held,
            "overrun_microusd": overrun,
            "remaining_microusd": cap - settled - held,
            "frozen": frozen,
            "freeze_reason": freeze_reason,
        }
