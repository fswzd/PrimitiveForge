"""Pure immutable domain contracts and canonical digests.

Architectural invariant (enforced by tests/fitness/test_dependency_dag.py):
- Zero imports from sibling project modules.
- Zero filesystem, database, network, subprocess, clock, or RNG I/O.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
import hashlib
import json
from typing import Any


class ToolActionKind(str, Enum):
    """Supported executable tool evolution operators (ADR-002)."""

    L0_SEED = "l0_seed"
    UPGRADE = "upgrade"
    COMPOSE_WRAP = "compose_wrap"
    INVENT = "invent"


class SandboxBackend(str, Enum):
    """Orthogonal Axis 1: physical execution isolation backend (ADR-003)."""

    CONSTRAINED_INTERPRETER = "constrained_interpreter"
    WSL2_ROOTLESS_DOCKER = "wsl2_rootless_docker"


class AdapterMode(str, Enum):
    """Model transport mode (ADR-008: Stage 0 strictly forbids live transport)."""

    OFFLINE_REPLAY = "offline_replay"
    OFFLINE_FAKE = "offline_fake"
    LIVE_API = "live_api"


class ReservationStatus(str, Enum):
    """Budget reservation lifecycle (ADR-008)."""

    PENDING = "pending"
    SETTLED = "settled"
    RELEASED = "released"
    UNKNOWN_HOLD = "unknown_hold"


def canonical_json(payload: Any) -> str:
    """Serialize plain data deterministically for hashing and replay."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_digest(payload: Any) -> str:
    """Compute SHA-256 hex digest over canonical JSON representation."""
    encoded = canonical_json(payload).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class PlanStep:
    """One registered action step inside a constrained composition plan."""

    action: str
    args: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, "args": dict(self.args)}


@dataclass(frozen=True)
class ToolSpec:
    """Immutable specification of a registered L0 or evolved tool."""

    tool_id: str
    version: str
    action_kind: ToolActionKind
    description: str
    applicable_when: str
    exclude_when: str
    schema: dict[str, Any]
    allowed_tables: tuple[str, ...]
    idempotent: bool = False
    composed_steps: tuple[PlanStep, ...] = ()
    parent_tool_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "version": self.version,
            "action_kind": self.action_kind.value,
            "description": self.description,
            "applicable_when": self.applicable_when,
            "exclude_when": self.exclude_when,
            "schema": self.schema,
            "allowed_tables": list(self.allowed_tables),
            "idempotent": self.idempotent,
            "composed_steps": [step.to_dict() for step in self.composed_steps],
            "parent_tool_id": self.parent_tool_id,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ToolSpec:
        return cls(
            tool_id=str(raw["tool_id"]),
            version=str(raw["version"]),
            action_kind=ToolActionKind(raw["action_kind"]),
            description=str(raw["description"]),
            applicable_when=str(raw["applicable_when"]),
            exclude_when=str(raw["exclude_when"]),
            schema=dict(raw["schema"]),
            allowed_tables=tuple(str(t) for t in raw["allowed_tables"]),
            idempotent=bool(raw.get("idempotent", False)),
            composed_steps=tuple(
                PlanStep(action=str(s["action"]), args=dict(s.get("args", {})))
                for s in raw.get("composed_steps", [])
            ),
            parent_tool_id=raw.get("parent_tool_id"),
        )


@dataclass(frozen=True)
class ToolManifest:
    """Frozen snapshot of a tool graph generation stored atomically in the ledger."""

    generation: int
    parent_digest: str | None
    router_slots: int
    protocol_version: str
    tools: tuple[ToolSpec, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "parent_digest": self.parent_digest,
            "router_slots": self.router_slots,
            "protocol_version": self.protocol_version,
            "tools": [t.to_dict() for t in self.tools],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ToolManifest:
        return cls(
            generation=int(raw["generation"]),
            parent_digest=raw.get("parent_digest"),
            router_slots=int(raw["router_slots"]),
            protocol_version=str(raw["protocol_version"]),
            tools=tuple(ToolSpec.from_dict(t) for t in raw["tools"]),
        )

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict())


@dataclass(frozen=True)
class TaskCard:
    """Compiled task specification with frozen initial snapshot and write scope."""

    task_id: str
    family: str
    params: dict[str, Any]
    initial_snapshot_digest: str
    allowed_write_tables: tuple[str, ...]
    protocol_version: str
    seed: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "family": self.family,
            "params": dict(self.params),
            "initial_snapshot_digest": self.initial_snapshot_digest,
            "allowed_write_tables": list(self.allowed_write_tables),
            "protocol_version": self.protocol_version,
            "seed": self.seed,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict())


@dataclass(frozen=True)
class CandidatePlan:
    """Executable candidate plan submitted for isolated sandbox execution."""

    candidate_id: str
    action_kind: ToolActionKind
    steps: tuple[PlanStep, ...]
    proposed_tool: ToolSpec | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "action_kind": self.action_kind.value,
            "steps": [s.to_dict() for s in self.steps],
            "proposed_tool": self.proposed_tool.to_dict() if self.proposed_tool else None,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict())


@dataclass(frozen=True)
class ExecutionGrant:
    """Explicit least-privilege grant passed to the sandbox runner."""

    backend: SandboxBackend
    allowed_actions: tuple[str, ...]
    allowed_write_tables: tuple[str, ...]
    max_steps: int = 12
    timeout_sec: float = 5.0
    network_enabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend.value,
            "allowed_actions": list(self.allowed_actions),
            "allowed_write_tables": list(self.allowed_write_tables),
            "max_steps": self.max_steps,
            "timeout_sec": self.timeout_sec,
            "network_enabled": self.network_enabled,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict())


@dataclass(frozen=True)
class Observation:
    """Structured execution outcome collected by a trusted observer or reference oracle."""

    ok: bool
    return_value: Any
    error_type: str | None
    error_message: str | None
    normalized_state: dict[str, Any]
    state_digest: str
    mutated_tables: tuple[str, ...]
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "return_value": self.return_value,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "normalized_state": self.normalized_state,
            "state_digest": self.state_digest,
            "mutated_tables": list(self.mutated_tables),
            "timed_out": self.timed_out,
        }


@dataclass(frozen=True)
class ContractVerdict:
    """Deterministic gate verdict bound to candidate, parent, snapshot, and protocol digests."""

    passed: bool
    reasons: tuple[str, ...]
    candidate_digest: str
    parent_manifest_digest: str
    snapshot_digest: str
    protocol_version: str
    execution_grant_digest: str
    pass_to_fail_flips: tuple[str, ...] = ()
    idempotency_checked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict())


@dataclass(frozen=True)
class PromotionRequest:
    """Idempotent, epoch-fenced version promotion request."""

    request_id: str
    expected_epoch: int
    parent_manifest_digest: str
    new_manifest: ToolManifest
    verdict: ContractVerdict
    created_at: str

    @property
    def intent_digest(self) -> str:
        return canonical_digest(
            {
                "expected_epoch": self.expected_epoch,
                "parent_manifest_digest": self.parent_manifest_digest,
                "new_manifest_digest": self.new_manifest.digest,
                "verdict_digest": self.verdict.digest,
            }
        )


@dataclass(frozen=True)
class PromotionReceipt:
    """Receipt returned after an atomic promotion or rollback."""

    request_id: str
    event_type: str
    epoch: int
    manifest_digest: str
    intent_digest: str
    replayed_idempotent: bool = False


@dataclass(frozen=True)
class BudgetReservation:
    """Immutable record of one upfront worst-case budget reservation."""

    reservation_id: str
    role: str
    pricing_digest: str
    reserved_microusd: int
    settled_microusd: int
    status: ReservationStatus


@dataclass(frozen=True)
class RoutingDecision:
    """Auditable fixed-slot routing decision (ADR-005)."""

    slot_limit: int
    candidate_tool_ids: tuple[str, ...]
    selected_tool_ids: tuple[str, ...]
    strategy_version: str


@dataclass(frozen=True)
class TraceEvent:
    """Append-only structured trace event."""

    event_id: str
    stage: str
    manifest_digest: str
    payload: dict[str, Any]
    created_at: str
