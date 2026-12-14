"""Pure deeply immutable v2 domain contracts and versioned canonical digests.

Architectural invariant (enforced by tests/fitness/test_dependency_dag.py):
- Zero imports from sibling project modules.
- Zero filesystem, database, network, subprocess, clock, or RNG I/O.
- Deeply immutable values: mutating input dicts/lists or exported dicts NEVER mutates contracts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import math
from types import MappingProxyType
from typing import Any, Mapping

CONTRACT_FORMAT_VERSION = "pf-contract-v2"


class DomainValidationError(ValueError):
    """Raised when a domain contract receives invalid, non-finite, or unsupported data."""


ALLOWED_BUSINESS_ERROR_TYPES: frozenset[str] = frozenset(
    {
        "InsufficientFundsError",
        "InsufficientInventoryError",
        "CouponInvalidError",
        "SubscriptionStateError",
        "ConflictError",
        "InvalidInputError",
        "EcoSchemaMismatchError",
        "AccountNotFoundError",
        "NotFoundError",
    }
)


def is_approved_business_error(error_type: str | None) -> bool:
    """Return True iff error_type is None or a strictly allowlisted domain business error."""
    return error_type is None or error_type in ALLOWED_BUSINESS_ERROR_TYPES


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
    """Budget reservation and single-send lifecycle (ADR-008)."""

    RESERVED = "reserved"
    DISPATCHED = "dispatched"
    SETTLED = "settled"
    RELEASED = "released"
    UNKNOWN_HOLD = "unknown_hold"


class EdgeKind(str, Enum):
    """Deterministic dependency edge types mined from traces (ADR-009 / ToolSpace)."""

    DATA = "data"
    STATE = "state"
    RETRY = "retry"
    CONTAINS = "contains"


class DriftSeverity(str, Enum):
    """Ecosystem change severity (ADR-011)."""

    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"


def deep_freeze(value: Any) -> Any:
    """Recursively freeze plain JSON-compatible structures with strict validation."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DomainValidationError(f"Non-finite float rejected: {value!r}")
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (list, tuple)):
        return tuple(deep_freeze(item) for item in value)
    if isinstance(value, Mapping):
        frozen_dict: dict[str, Any] = {}
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            if not isinstance(k, str):
                raise DomainValidationError(f"Mapping keys must be str, got {type(k).__name__}")
            if k in frozen_dict:
                raise DomainValidationError(f"Duplicate mapping key: {k}")
            frozen_dict[k] = deep_freeze(v)
        return MappingProxyType(frozen_dict)
    raise DomainValidationError(f"Unsupported value type in domain contract: {type(value).__name__}")


def deep_thaw(value: Any) -> Any:
    """Return a brand-new mutable deep copy for JSON serialization or caller export."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, tuple):
        return [deep_thaw(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): deep_thaw(v) for k, v in value.items()}
    raise DomainValidationError(f"Cannot thaw unsupported type: {type(value).__name__}")


def parse_strict_json(raw_text: str) -> Any:
    """Parse JSON rejecting duplicate keys and non-finite constants (NaN/Infinity)."""

    def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise DomainValidationError(f"Duplicate JSON key rejected: {k}")
            obj[k] = v
        return obj

    def _reject_constant(token: str) -> Any:
        raise DomainValidationError(f"Non-finite JSON constant rejected: {token}")

    return json.loads(
        raw_text,
        object_pairs_hook=_no_duplicates,
        parse_constant=_reject_constant,
    )


def canonical_json(payload: Any) -> str:
    """Serialize frozen or plain data deterministically for hashing and replay."""
    thawed = deep_thaw(deep_freeze(payload))
    return json.dumps(
        thawed,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_digest(payload: Any, *, type_tag: str = "generic") -> str:
    """Compute format-versioned, type-tagged SHA-256 hex digest over canonical JSON."""
    envelope = {
        "format": CONTRACT_FORMAT_VERSION,
        "type": type_tag,
        "payload": deep_thaw(deep_freeze(payload)),
    }
    encoded = json.dumps(
        envelope,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class Diagnostic:
    """Structured actionable error diagnostic (ADR-010 / AT-AT)."""

    code: str
    field: str | None
    retryable: bool
    allowed_next: tuple[str, ...] = ()
    effect_status: str = "none"
    message: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_next", tuple(str(x) for x in self.allowed_next))

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "field": self.field,
            "retryable": self.retryable,
            "allowed_next": list(self.allowed_next),
            "effect_status": self.effect_status,
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Diagnostic:
        return cls(
            code=str(raw["code"]),
            field=None if raw.get("field") is None else str(raw["field"]),
            retryable=bool(raw["retryable"]),
            allowed_next=tuple(str(x) for x in raw.get("allowed_next", ())),
            effect_status=str(raw.get("effect_status", "none")),
            message=str(raw.get("message", "")),
        )


@dataclass(frozen=True)
class PlanStep:
    """One bounded stateful session instruction (call, bind, batch, if)."""

    action: str
    args: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    op: str = "call"  # "call" | "bind" | "batch" | "if"
    bind_as: str | None = None
    condition: Mapping[str, Any] | None = None
    then_steps: tuple[PlanStep, ...] = ()
    else_steps: tuple[PlanStep, ...] = ()
    batch_items: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if self.op not in ("call", "bind", "batch", "if"):
            raise DomainValidationError(f"Unsupported PlanStep op: {self.op}")
        object.__setattr__(self, "args", deep_freeze(dict(self.args)))
        if self.condition is not None:
            object.__setattr__(self, "condition", deep_freeze(dict(self.condition)))
        object.__setattr__(self, "then_steps", tuple(self.then_steps))
        object.__setattr__(self, "else_steps", tuple(self.else_steps))
        object.__setattr__(
            self,
            "batch_items",
            tuple(deep_freeze(dict(item)) for item in self.batch_items),
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "op": self.op,
            "action": self.action,
            "args": deep_thaw(self.args),
        }
        if self.bind_as is not None:
            data["bind_as"] = self.bind_as
        if self.condition is not None:
            data["condition"] = deep_thaw(self.condition)
        if self.then_steps:
            data["then_steps"] = [s.to_dict() for s in self.then_steps]
        if self.else_steps:
            data["else_steps"] = [s.to_dict() for s in self.else_steps]
        if self.batch_items:
            data["batch_items"] = [deep_thaw(item) for item in self.batch_items]
        return data

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PlanStep:
        return cls(
            action=str(raw.get("action", "")),
            args=dict(raw.get("args", {})),
            op=str(raw.get("op", "call")),
            bind_as=None if raw.get("bind_as") is None else str(raw["bind_as"]),
            condition=None if raw.get("condition") is None else dict(raw["condition"]),
            then_steps=tuple(cls.from_dict(s) for s in raw.get("then_steps", ())),
            else_steps=tuple(cls.from_dict(s) for s in raw.get("else_steps", ())),
            batch_items=tuple(dict(item) for item in raw.get("batch_items", ())),
        )


@dataclass(frozen=True)
class EcoSnapshot:
    """Versioned fingerprint of underlying tool ecosystem (ADR-011 / Δτ-Bench)."""

    eco_version: str
    service_versions: Mapping[str, str]
    operation_fingerprints: Mapping[str, str]
    fixture_digest: str
    probe_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "service_versions", deep_freeze(dict(self.service_versions)))
        object.__setattr__(
            self, "operation_fingerprints", deep_freeze(dict(self.operation_fingerprints))
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "eco_version": self.eco_version,
            "service_versions": deep_thaw(self.service_versions),
            "operation_fingerprints": deep_thaw(self.operation_fingerprints),
            "fixture_digest": self.fixture_digest,
            "probe_digest": self.probe_digest,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EcoSnapshot:
        return cls(
            eco_version=str(raw["eco_version"]),
            service_versions=dict(raw["service_versions"]),
            operation_fingerprints=dict(raw["operation_fingerprints"]),
            fixture_digest=str(raw["fixture_digest"]),
            probe_digest=str(raw["probe_digest"]),
        )

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict(), type_tag="EcoSnapshot")


@dataclass(frozen=True)
class ToolSpec:
    """Deeply immutable specification of a registered L0 or evolved tool."""

    tool_id: str
    version: str
    action_kind: ToolActionKind
    description: str
    applicable_when: str
    exclude_when: str
    schema: Mapping[str, Any]
    allowed_tables: tuple[str, ...]
    idempotent: bool = False
    composed_steps: tuple[PlanStep, ...] = ()
    parent_tool_id: str | None = None
    dependencies: tuple[str, ...] = ()
    protected_contracts: tuple[str, ...] = ()
    diagnostic_codes: tuple[str, ...] = ()
    eco_version: str = "eco-v1"

    def __post_init__(self) -> None:
        object.__setattr__(self, "schema", deep_freeze(dict(self.schema)))
        object.__setattr__(self, "allowed_tables", tuple(sorted(str(t) for t in self.allowed_tables)))
        object.__setattr__(self, "composed_steps", tuple(self.composed_steps))
        object.__setattr__(self, "dependencies", tuple(sorted(str(d) for d in self.dependencies)))
        object.__setattr__(
            self, "protected_contracts", tuple(sorted(str(c) for c in self.protected_contracts))
        )
        object.__setattr__(
            self, "diagnostic_codes", tuple(sorted(str(c) for c in self.diagnostic_codes))
        )

    @property
    def implementation_digest(self) -> str:
        return canonical_digest(
            {
                "tool_id": self.tool_id,
                "version": self.version,
                "schema": deep_thaw(self.schema),
                "composed_steps": [s.to_dict() for s in self.composed_steps],
                "dependencies": list(self.dependencies),
                "eco_version": self.eco_version,
            },
            type_tag="ToolImplementation",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "version": self.version,
            "action_kind": self.action_kind.value,
            "description": self.description,
            "applicable_when": self.applicable_when,
            "exclude_when": self.exclude_when,
            "schema": deep_thaw(self.schema),
            "allowed_tables": list(self.allowed_tables),
            "idempotent": self.idempotent,
            "composed_steps": [step.to_dict() for step in self.composed_steps],
            "parent_tool_id": self.parent_tool_id,
            "dependencies": list(self.dependencies),
            "protected_contracts": list(self.protected_contracts),
            "diagnostic_codes": list(self.diagnostic_codes),
            "eco_version": self.eco_version,
            "implementation_digest": self.implementation_digest,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ToolSpec:
        allowed_keys = {
            "tool_id",
            "version",
            "action_kind",
            "description",
            "applicable_when",
            "exclude_when",
            "schema",
            "allowed_tables",
            "idempotent",
            "composed_steps",
            "parent_tool_id",
            "dependencies",
            "protected_contracts",
            "diagnostic_codes",
            "eco_version",
            "implementation_digest",
        }
        unknown = sorted(set(raw.keys()) - allowed_keys)
        if unknown:
            raise DomainValidationError(f"Unknown ToolSpec fields rejected: {unknown}")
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
            composed_steps=tuple(PlanStep.from_dict(s) for s in raw.get("composed_steps", ())),
            parent_tool_id=None if raw.get("parent_tool_id") is None else str(raw["parent_tool_id"]),
            dependencies=tuple(str(d) for d in raw.get("dependencies", ())),
            protected_contracts=tuple(str(c) for c in raw.get("protected_contracts", ())),
            diagnostic_codes=tuple(str(c) for c in raw.get("diagnostic_codes", ())),
            eco_version=str(raw.get("eco_version", "eco-v1")),
        )


@dataclass(frozen=True)
class ToolManifest:
    """Frozen snapshot of a tool graph generation bound to an ecosystem version."""

    generation: int
    parent_digest: str | None
    router_slots: int
    protocol_version: str
    tools: tuple[ToolSpec, ...]
    eco_version: str = "eco-v1"
    eco_digest: str = "eco-v1-default"
    router_policy: str = "public-state-path-v2"

    def __post_init__(self) -> None:
        if self.generation < 0:
            raise DomainValidationError("generation must be >= 0")
        if self.router_slots <= 0:
            raise DomainValidationError("router_slots must be > 0")
        sorted_tools = tuple(sorted(self.tools, key=lambda t: t.tool_id))
        seen = set()
        for t in sorted_tools:
            if t.tool_id in seen:
                raise DomainValidationError(f"Duplicate tool_id in ToolManifest: {t.tool_id}")
            seen.add(t.tool_id)
        object.__setattr__(self, "tools", sorted_tools)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "parent_digest": self.parent_digest,
            "router_slots": self.router_slots,
            "protocol_version": self.protocol_version,
            "eco_version": self.eco_version,
            "eco_digest": self.eco_digest,
            "router_policy": self.router_policy,
            "tools": [t.to_dict() for t in self.tools],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ToolManifest:
        allowed_keys = {
            "generation",
            "parent_digest",
            "router_slots",
            "protocol_version",
            "eco_version",
            "eco_digest",
            "router_policy",
            "tools",
        }
        unknown = sorted(set(raw.keys()) - allowed_keys)
        if unknown:
            raise DomainValidationError(f"Unknown ToolManifest fields rejected: {unknown}")
        return cls(
            generation=int(raw["generation"]),
            parent_digest=None if raw.get("parent_digest") is None else str(raw["parent_digest"]),
            router_slots=int(raw["router_slots"]),
            protocol_version=str(raw["protocol_version"]),
            tools=tuple(ToolSpec.from_dict(t) for t in raw["tools"]),
            eco_version=str(raw.get("eco_version", "eco-v1")),
            eco_digest=str(raw.get("eco_digest", "eco-v1-default")),
            router_policy=str(raw.get("router_policy", "public-state-path-v2")),
        )

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict(), type_tag="ToolManifest")


@dataclass(frozen=True)
class TaskCard:
    """Compiled task specification separating private family from public goal."""

    task_id: str
    family: str
    params: Mapping[str, Any]
    initial_snapshot_digest: str
    allowed_write_tables: tuple[str, ...]
    protocol_version: str
    seed: int
    public_goal: str = ""
    eco_version: str = "eco-v1"
    contract_digest: str = "default-contract"
    require_idempotency: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", deep_freeze(dict(self.params)))
        object.__setattr__(
            self, "allowed_write_tables", tuple(sorted(str(t) for t in self.allowed_write_tables))
        )
        if not self.public_goal:
            object.__setattr__(self, "public_goal", f"Execute transactional task {self.task_id}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "family": self.family,
            "params": deep_thaw(self.params),
            "initial_snapshot_digest": self.initial_snapshot_digest,
            "allowed_write_tables": list(self.allowed_write_tables),
            "protocol_version": self.protocol_version,
            "seed": self.seed,
            "public_goal": self.public_goal,
            "eco_version": self.eco_version,
            "contract_digest": self.contract_digest,
            "require_idempotency": self.require_idempotency,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict(), type_tag="TaskCard")


@dataclass(frozen=True)
class PublicToolCard:
    """Strict public-only tool metadata visible to the unbiased router (ADR-005)."""

    public_id: str
    description: str
    applicable_when: str
    exclude_when: str
    schema: Mapping[str, Any]
    allowed_tables: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "schema", deep_freeze(dict(self.schema)))
        object.__setattr__(self, "allowed_tables", tuple(sorted(str(t) for t in self.allowed_tables)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "public_id": self.public_id,
            "description": self.description,
            "applicable_when": self.applicable_when,
            "exclude_when": self.exclude_when,
            "schema": deep_thaw(self.schema),
            "allowed_tables": list(self.allowed_tables),
        }


@dataclass(frozen=True)
class MenuView:
    """Public-only router input (forbids action_kind, generation, group, or task_family)."""

    public_goal: str
    visible_state: Mapping[str, Any]
    public_history: tuple[str, ...]
    public_tools: tuple[PublicToolCard, ...]
    slot_limit: int = 8
    token_cap: int = 4096
    frozen_salt: str = "pf-menu-salt-v2"

    def __post_init__(self) -> None:
        if self.slot_limit <= 0:
            raise DomainValidationError("slot_limit must be > 0")
        object.__setattr__(self, "visible_state", deep_freeze(dict(self.visible_state)))
        object.__setattr__(self, "public_history", tuple(str(x) for x in self.public_history))
        object.__setattr__(self, "public_tools", tuple(self.public_tools))


@dataclass(frozen=True)
class CandidatePlan:
    """Executable candidate plan submitted for isolated sandbox execution."""

    candidate_id: str
    action_kind: ToolActionKind
    steps: tuple[PlanStep, ...]
    proposed_tool: ToolSpec | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "steps", tuple(self.steps))

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "action_kind": self.action_kind.value,
            "steps": [s.to_dict() for s in self.steps],
            "proposed_tool": self.proposed_tool.to_dict() if self.proposed_tool else None,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict(), type_tag="CandidatePlan")


@dataclass(frozen=True)
class ExecutionGrant:
    """Explicit least-privilege grant passed to the sandbox runner."""

    backend: SandboxBackend
    allowed_actions: tuple[str, ...]
    allowed_write_tables: tuple[str, ...]
    max_steps: int = 16
    max_batch_width: int = 16
    max_var_bytes: int = 65536
    timeout_sec: float = 5.0
    network_enabled: bool = False
    eco_version: str = "eco-v1"

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_actions", tuple(sorted(str(a) for a in self.allowed_actions)))
        object.__setattr__(
            self, "allowed_write_tables", tuple(sorted(str(t) for t in self.allowed_write_tables))
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend.value,
            "allowed_actions": list(self.allowed_actions),
            "allowed_write_tables": list(self.allowed_write_tables),
            "max_steps": self.max_steps,
            "max_batch_width": self.max_batch_width,
            "max_var_bytes": self.max_var_bytes,
            "timeout_sec": self.timeout_sec,
            "network_enabled": self.network_enabled,
            "eco_version": self.eco_version,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict(), type_tag="ExecutionGrant")


@dataclass(frozen=True)
class Observation:
    """Structured execution outcome collected by a trusted observer or reference oracle."""

    ok: bool
    return_value: Any
    error_type: str | None
    error_message: str | None
    normalized_state: Mapping[str, Any]
    state_digest: str
    mutated_tables: tuple[str, ...]
    timed_out: bool = False
    before_state: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    before_state_digest: str = ""
    schema_digest: str = ""
    primitive_calls_used: int = 0
    write_count: int = 0
    diagnostic: Diagnostic | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "return_value", deep_freeze(self.return_value))
        object.__setattr__(self, "normalized_state", deep_freeze(dict(self.normalized_state)))
        object.__setattr__(self, "before_state", deep_freeze(dict(self.before_state)))
        object.__setattr__(self, "mutated_tables", tuple(sorted(str(t) for t in self.mutated_tables)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "return_value": deep_thaw(self.return_value),
            "error_type": self.error_type,
            "error_message": self.error_message,
            "normalized_state": deep_thaw(self.normalized_state),
            "state_digest": self.state_digest,
            "mutated_tables": list(self.mutated_tables),
            "timed_out": self.timed_out,
            "before_state": deep_thaw(self.before_state),
            "before_state_digest": self.before_state_digest,
            "schema_digest": self.schema_digest,
            "primitive_calls_used": self.primitive_calls_used,
            "write_count": self.write_count,
            "diagnostic": self.diagnostic.to_dict() if self.diagnostic else None,
        }


@dataclass(frozen=True)
class EvaluationIntent:
    """Frozen pre-release evaluation intent bound to exact target manifest & required cases."""

    parent_manifest_digest: str
    expected_epoch: int
    target_manifest_digest: str
    public_entry_tool_id: str
    eco_version: str
    protocol_version: str
    execution_grant_digest: str
    required_regression_ids: tuple[str, ...]
    required_holdout_ids: tuple[str, ...]
    require_idempotency: bool = True
    allowed_removals: tuple[str, ...] = ()
    migration_baseline_manifest_digest: str = ""
    idempotency_required_case_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "required_regression_ids", tuple(sorted(str(x) for x in self.required_regression_ids))
        )
        object.__setattr__(
            self, "required_holdout_ids", tuple(sorted(str(x) for x in self.required_holdout_ids))
        )
        object.__setattr__(
            self, "allowed_removals", tuple(sorted(str(x) for x in self.allowed_removals))
        )
        object.__setattr__(
            self,
            "idempotency_required_case_ids",
            tuple(sorted(str(x) for x in self.idempotency_required_case_ids)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent_manifest_digest": self.parent_manifest_digest,
            "expected_epoch": self.expected_epoch,
            "target_manifest_digest": self.target_manifest_digest,
            "public_entry_tool_id": self.public_entry_tool_id,
            "eco_version": self.eco_version,
            "protocol_version": self.protocol_version,
            "execution_grant_digest": self.execution_grant_digest,
            "required_regression_ids": list(self.required_regression_ids),
            "required_holdout_ids": list(self.required_holdout_ids),
            "require_idempotency": self.require_idempotency,
            "allowed_removals": list(self.allowed_removals),
            "migration_baseline_manifest_digest": self.migration_baseline_manifest_digest,
            "idempotency_required_case_ids": list(self.idempotency_required_case_ids),
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict(), type_tag="EvaluationIntent")


@dataclass(frozen=True)
class CaseEvidence:
    """Verified evidence for one evaluated case with measured initial snapshots A and B."""

    case_id: str
    task_digest: str
    actual_start_a: str
    actual_start_b: str
    expected_start: str
    actual_obs: Observation
    expected_obs: Observation
    idempotency_obs: Observation | None = None
    public_entry_called: bool = True
    parent_passed: bool | None = None
    candidate_passed: bool | None = None
    require_idempotency: bool = False
    parent_manifest_digest: str = ""
    parent_obs_digest: str = ""
    parent_obs: Observation | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "task_digest": self.task_digest,
            "actual_start_a": self.actual_start_a,
            "actual_start_b": self.actual_start_b,
            "expected_start": self.expected_start,
            "actual_obs": self.actual_obs.to_dict(),
            "expected_obs": self.expected_obs.to_dict(),
            "idempotency_obs": self.idempotency_obs.to_dict() if self.idempotency_obs else None,
            "public_entry_called": self.public_entry_called,
            "parent_passed": self.parent_passed,
            "candidate_passed": self.candidate_passed,
            "require_idempotency": self.require_idempotency,
            "parent_manifest_digest": self.parent_manifest_digest,
            "parent_obs_digest": self.parent_obs_digest,
            "parent_obs": self.parent_obs.to_dict() if self.parent_obs else None,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict(), type_tag="CaseEvidence")


@dataclass(frozen=True)
class EvidenceBundle:
    """Complete pre-release evidence bundle across primary, holdout, and regression sets."""

    intent: EvaluationIntent
    primary_case: CaseEvidence
    holdout_cases: tuple[CaseEvidence, ...]
    regression_cases: tuple[CaseEvidence, ...]
    property_checks_passed: bool = True
    property_failures: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "holdout_cases", tuple(self.holdout_cases))
        object.__setattr__(self, "regression_cases", tuple(self.regression_cases))
        object.__setattr__(self, "property_failures", tuple(str(x) for x in self.property_failures))

    @property
    def regression_digest(self) -> str:
        return canonical_digest(
            [c.digest for c in self.regression_cases], type_tag="RegressionSet"
        )

    @property
    def holdout_digest(self) -> str:
        return canonical_digest([c.digest for c in self.holdout_cases], type_tag="HoldoutSet")

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_digest": self.intent.digest,
            "primary_case": self.primary_case.to_dict(),
            "holdout_cases": [c.to_dict() for c in self.holdout_cases],
            "regression_cases": [c.to_dict() for c in self.regression_cases],
            "regression_digest": self.regression_digest,
            "holdout_digest": self.holdout_digest,
            "property_checks_passed": self.property_checks_passed,
            "property_failures": list(self.property_failures),
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict(), type_tag="EvidenceBundle")


@dataclass(frozen=True)
class ContractVerdict:
    """Four-tier deterministic gate verdict strongly bound to target manifest & evidence."""

    passed: bool
    reasons: tuple[str, ...]
    candidate_digest: str
    parent_manifest_digest: str
    snapshot_digest: str
    protocol_version: str
    execution_grant_digest: str
    pass_to_fail_flips: tuple[str, ...] = ()
    idempotency_checked: bool = False
    target_manifest_digest: str = ""
    intent_digest: str = ""
    evidence_digest: str = ""
    regression_digest: str = ""
    holdout_digest: str = ""
    eco_version: str = "eco-v1"
    tier_results: Mapping[str, bool] = field(default_factory=lambda: MappingProxyType({}))
    first_failed_tier: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reasons", tuple(str(r) for r in self.reasons))
        object.__setattr__(self, "pass_to_fail_flips", tuple(str(f) for f in self.pass_to_fail_flips))
        object.__setattr__(self, "tier_results", deep_freeze(dict(self.tier_results)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "reasons": list(self.reasons),
            "candidate_digest": self.candidate_digest,
            "parent_manifest_digest": self.parent_manifest_digest,
            "snapshot_digest": self.snapshot_digest,
            "protocol_version": self.protocol_version,
            "execution_grant_digest": self.execution_grant_digest,
            "pass_to_fail_flips": list(self.pass_to_fail_flips),
            "idempotency_checked": self.idempotency_checked,
            "target_manifest_digest": self.target_manifest_digest,
            "intent_digest": self.intent_digest,
            "evidence_digest": self.evidence_digest,
            "regression_digest": self.regression_digest,
            "holdout_digest": self.holdout_digest,
            "eco_version": self.eco_version,
            "tier_results": deep_thaw(self.tier_results),
            "first_failed_tier": self.first_failed_tier,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_dict(), type_tag="ContractVerdict")


@dataclass(frozen=True)
class PromotionRequest:
    """Idempotent, epoch-fenced version promotion request with full proof binding."""

    request_id: str
    expected_epoch: int
    parent_manifest_digest: str
    new_manifest: ToolManifest
    verdict: ContractVerdict
    created_at: str
    intent: EvaluationIntent | None = None
    evidence_bundle: EvidenceBundle | None = None

    @property
    def intent_digest(self) -> str:
        return canonical_digest(
            {
                "event": "PROMOTE",
                "expected_epoch": self.expected_epoch,
                "parent_manifest_digest": self.parent_manifest_digest,
                "new_manifest_digest": self.new_manifest.digest,
                "verdict_digest": self.verdict.digest,
                "eval_intent_digest": self.intent.digest if self.intent else "",
                "evidence_digest": self.evidence_bundle.digest if self.evidence_bundle else "",
            },
            type_tag="PromotionIntent",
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
    request_digest: str
    reserved_microusd: int
    settled_microusd: int
    status: ReservationStatus
    overrun_microusd: int = 0


@dataclass(frozen=True)
class RoutingDecision:
    """Auditable fixed-slot routing decision (ADR-005)."""

    slot_limit: int
    candidate_tool_ids: tuple[str, ...]
    selected_tool_ids: tuple[str, ...]
    strategy_version: str
    skipped_reasons: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidate_tool_ids", tuple(str(x) for x in self.candidate_tool_ids))
        object.__setattr__(self, "selected_tool_ids", tuple(str(x) for x in self.selected_tool_ids))
        object.__setattr__(self, "skipped_reasons", deep_freeze(dict(self.skipped_reasons)))


@dataclass(frozen=True)
class TraceStep:
    """Sanitized development trace step used to project the Tool Dependency Graph (ADR-009)."""

    run_id: str
    seq: int
    split: str
    eco_version: str
    tool_id: str
    tool_version: str
    input_refs: tuple[str, ...]
    output_refs: tuple[str, ...]
    read_keys: tuple[str, ...]
    write_keys: tuple[str, ...]
    ok: bool
    retry_of_seq: int | None = None
    intent_hash: str = ""
    error_code: str | None = None
    primitive_cost: int = 1
    parent_passed: bool | None = None
    timestamp: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "input_refs", tuple(str(x) for x in self.input_refs))
        object.__setattr__(self, "output_refs", tuple(str(x) for x in self.output_refs))
        object.__setattr__(self, "read_keys", tuple(str(x) for x in self.read_keys))
        object.__setattr__(self, "write_keys", tuple(str(x) for x in self.write_keys))

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "seq": self.seq,
            "split": self.split,
            "eco_version": self.eco_version,
            "tool_id": self.tool_id,
            "tool_version": self.tool_version,
            "input_refs": list(self.input_refs),
            "output_refs": list(self.output_refs),
            "read_keys": list(self.read_keys),
            "write_keys": list(self.write_keys),
            "ok": self.ok,
            "retry_of_seq": self.retry_of_seq,
            "intent_hash": self.intent_hash,
            "error_code": self.error_code,
            "primitive_cost": self.primitive_cost,
            "parent_passed": self.parent_passed,
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True)
class GraphEdge:
    """Deterministic typed dependency edge between two versioned tools."""

    src_tool: str
    dst_tool: str
    edge_kind: EdgeKind
    exposures: int
    failures: int
    silent_harms: int = 0
    witness_runs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "witness_runs", tuple(sorted(set(str(r) for r in self.witness_runs))))

    @property
    def smoothed_failure_rate(self) -> float:
        return (self.failures + 1) / (self.exposures + 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "src_tool": self.src_tool,
            "dst_tool": self.dst_tool,
            "edge_kind": self.edge_kind.value,
            "exposures": self.exposures,
            "failures": self.failures,
            "silent_harms": self.silent_harms,
            "smoothed_failure_rate": round(self.smoothed_failure_rate, 4),
            "witness_runs": list(self.witness_runs),
        }


@dataclass(frozen=True)
class GraphView:
    """Reproducible hierarchical projection of sanitized development traces (ADR-009)."""

    cutoff: str
    traces_digest: str
    rules_version: str
    eco_version: str
    nodes: tuple[str, ...]
    edges: tuple[GraphEdge, ...]
    node_exposures: Mapping[str, int]
    node_failures: Mapping[str, int]

    def __post_init__(self) -> None:
        object.__setattr__(self, "nodes", tuple(sorted(set(str(n) for n in self.nodes))))
        object.__setattr__(
            self,
            "edges",
            tuple(sorted(self.edges, key=lambda e: (e.src_tool, e.dst_tool, e.edge_kind.value))),
        )
        object.__setattr__(self, "node_exposures", deep_freeze(dict(self.node_exposures)))
        object.__setattr__(self, "node_failures", deep_freeze(dict(self.node_failures)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "cutoff": self.cutoff,
            "traces_digest": self.traces_digest,
            "rules_version": self.rules_version,
            "eco_version": self.eco_version,
            "nodes": list(self.nodes),
            "edges": [e.to_dict() for e in self.edges],
            "node_exposures": deep_thaw(self.node_exposures),
            "node_failures": deep_thaw(self.node_failures),
        }


@dataclass(frozen=True)
class GapProposal:
    """Uniform output of all research & product task-selection strategies."""

    policy: str
    seed: int
    path: tuple[str, ...]
    observed_count: int
    risk: float
    uncertainty: float
    family: str
    params: Mapping[str, Any]
    witness_refs: tuple[str, ...] = ()
    is_hypothesis: bool = False
    identifiable: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", tuple(str(p) for p in self.path))
        object.__setattr__(self, "params", deep_freeze(dict(self.params)))
        object.__setattr__(self, "witness_refs", tuple(str(w) for w in self.witness_refs))
        if not math.isfinite(self.risk) or not math.isfinite(self.uncertainty):
            raise DomainValidationError("risk and uncertainty must be finite numbers")

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "seed": self.seed,
            "path": list(self.path),
            "observed_count": self.observed_count,
            "risk": round(self.risk, 4),
            "uncertainty": round(self.uncertainty, 4),
            "family": self.family,
            "params": deep_thaw(self.params),
            "witness_refs": list(self.witness_refs),
            "is_hypothesis": self.is_hypothesis,
            "identifiable": self.identifiable,
        }


@dataclass(frozen=True)
class DriftImpact:
    """Impact analysis across an ecosystem transition V1 -> V2 (ADR-011)."""

    source_eco: str
    target_eco: str
    changed_ops: Mapping[str, str]  # op_id -> severity ("yellow" | "red")
    affected_tools: tuple[str, ...]
    blocked_tools: tuple[str, ...]
    invalid_manifest_digests: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "changed_ops", deep_freeze(dict(self.changed_ops)))
        object.__setattr__(self, "affected_tools", tuple(sorted(set(str(t) for t in self.affected_tools))))
        object.__setattr__(self, "blocked_tools", tuple(sorted(set(str(t) for t in self.blocked_tools))))
        object.__setattr__(
            self,
            "invalid_manifest_digests",
            tuple(sorted(set(str(d) for d in self.invalid_manifest_digests))),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_eco": self.source_eco,
            "target_eco": self.target_eco,
            "changed_ops": deep_thaw(self.changed_ops),
            "affected_tools": list(self.affected_tools),
            "blocked_tools": list(self.blocked_tools),
            "invalid_manifest_digests": list(self.invalid_manifest_digests),
        }


@dataclass(frozen=True)
class TraceEvent:
    """Append-only structured trace event."""

    event_id: str
    stage: str
    manifest_digest: str
    payload: Mapping[str, Any]
    created_at: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", deep_freeze(dict(self.payload)))
