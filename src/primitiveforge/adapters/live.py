"""Single-dispatch model transport and the public synthesis boundary."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import re
from threading import Lock
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from primitiveforge.adapters.replay import Stage0LiveTransportBlockedError
from primitiveforge.domain.contracts import (
    BudgetReservation,
    CandidatePlan,
    PlanStep,
    PublicToolCard,
    ReservationStatus,
    ToolActionKind,
    ToolSpec,
    canonical_digest,
    canonical_json,
    parse_strict_json,
)


class DispatchNotGrantedError(Exception):
    pass


class LiveTransportError(Exception):
    pass


class ProposalParseError(Exception):
    pass


def _count(n: int) -> int:
    if type(n) is not int or n < 0:
        raise ValueError("Expected non-negative integer")
    return n


@dataclass(frozen=True)
class ModelPricing:
    model: str
    input_microusd_per_1k: int
    output_microusd_per_1k: int
    max_output_tokens: int
    base_url: str = "https://api.openai.com/v1/chat/completions"
    timeout_sec: float = 30.0

    def __post_init__(self):
        if (
            not isinstance(self.model, str)
            or not self.model.strip()
            or not _count(self.max_output_tokens)
        ):
            raise ValueError("Model and positive output limit required")
        _count(self.input_microusd_per_1k)
        _count(self.output_microusd_per_1k)
        url = urlsplit(self.base_url)
        if url.scheme != "https" or not url.hostname or url.username is not None:
            raise ValueError("HTTPS model endpoint required")
        if (
            type(self.timeout_sec) not in (float, int)
            or not math.isfinite(self.timeout_sec)
            or self.timeout_sec <= 0
        ):
            raise ValueError("Invalid timeout")

    @property
    def pricing_digest(self) -> str:
        return canonical_digest(asdict(self), type_tag="ModelPricing")

    def compute_actual_microusd(self, prompt_tokens: int, completion_tokens: int) -> int:
        return (
            _count(prompt_tokens) * self.input_microusd_per_1k
            + _count(completion_tokens) * self.output_microusd_per_1k
            + 999
        ) // 1000

    def estimate_worst_case_microusd(self, prompt_chars: int) -> int:
        # Allow four UTF-8 bytes per character plus chat framing.
        return self.compute_actual_microusd(4 * _count(prompt_chars) + 64, self.max_output_tokens)


@runtime_checkable
class BudgetGateProtocol(Protocol):
    def reserve_call(
        self,
        reservation_id: str,
        role: str,
        worst_case_microusd: int,
        pricing_digest: str,
        created_at: str,
        *,
        request_digest: str,
    ) -> BudgetReservation: ...
    def acquire_dispatch(self, reservation_id: str, updated_at: str) -> bool: ...
    def settle_call(
        self,
        reservation_id: str,
        actual_microusd: int,
        status: ReservationStatus,
        updated_at: str,
        *,
        zero_charge_proof_id: str | None = None,
    ) -> BudgetReservation: ...


HttpSend = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _send(url, headers, body, timeout):
    # urlopen's default redirect handler can issue another request.
    with build_opener(_NoRedirect()).open(Request(url, body, headers), timeout=timeout) as response:
        return response.status, response.read(8_388_609)


class OpenAICompatibleTransport:
    def __init__(
        self,
        *,
        stage0_lock: bool = True,
        pricing: ModelPricing | None = None,
        budget_gate: BudgetGateProtocol | None = None,
        api_key: str | None = None,
        http_send_fn: HttpSend | None = None,
    ):
        if stage0_lock is not False:
            raise Stage0LiveTransportBlockedError("Stage-0 forbids live calls")
        if (
            not isinstance(pricing, ModelPricing)
            or not pricing.pricing_digest.strip()
            or not isinstance(budget_gate, BudgetGateProtocol)
        ):
            raise ValueError("Explicit model pricing and budget gate required")
        if (
            not isinstance(api_key, str)
            or not api_key.strip()
            or not api_key.isascii()
            or not api_key.isprintable()
        ):
            raise ValueError("Explicit API key required")
        self._pricing = pricing
        self._gate = budget_gate
        self._key = api_key.strip()
        self._send = http_send_fn if http_send_fn is not None else _send
        self.outbound_calls = 0
        self._lock = Lock()

    def complete_json(
        self, *, reservation_id: str, role: str, system_prompt: str, user_prompt: str, now_iso: str
    ) -> dict[str, Any]:
        p = self._pricing
        request = dict(
            model=p.model,
            max_tokens=p.max_output_tokens,
            response_format={"type": "json_object"},
            messages=[
                dict(role="system", content=system_prompt),
                dict(role="user", content=user_prompt),
            ],
        )
        digest = canonical_digest(request, type_tag="ChatCompletion")
        worst = p.estimate_worst_case_microusd(len(system_prompt) + len(user_prompt))
        reservation = self._gate.reserve_call(
            reservation_id, role, worst, p.pricing_digest, now_iso, request_digest=digest
        )
        try:
            if not all(
                isinstance(x, str) and x.strip()
                for x in (reservation_id, role, system_prompt, user_prompt, now_iso)
            ):
                raise ValueError("Non-empty request fields required")
            body = canonical_json(request).encode()
            headers = {"Authorization": "Bearer " + self._key, "Content-Type": "application/json"}
            granted = self._gate.acquire_dispatch(reservation_id, now_iso)
        except Exception:
            if reservation.status == ReservationStatus.RESERVED:
                self._gate.settle_call(reservation_id, 0, ReservationStatus.RELEASED, now_iso)
            raise
        if granted is not True:
            raise DispatchNotGrantedError(reservation_id)
        try:
            with self._lock:
                self.outbound_calls += 1
            status, raw = self._send(p.base_url, headers, body, p.timeout_sec)
            if status != 200 or len(raw) > 8_388_608:
                raise ValueError("Invalid HTTP response")
            data = parse_strict_json(raw.decode("utf-8"))
            usage = data["usage"]
            cost = p.compute_actual_microusd(usage["prompt_tokens"], usage["completion_tokens"])
            result = parse_strict_json(data["choices"][0]["message"]["content"])
            if not isinstance(result, dict):
                raise ValueError("Expected JSON object")
        except Exception as exc:
            self._gate.settle_call(reservation_id, 0, ReservationStatus.UNKNOWN_HOLD, now_iso)
            raise LiveTransportError("Ambiguous response, reservation held") from exc
        proof = (
            {}
            if cost
            else {"zero_charge_proof_id": canonical_digest(data, type_tag="ProviderUsage")}
        )
        self._gate.settle_call(reservation_id, cost, ReservationStatus.SETTLED, now_iso, **proof)
        return result


def build_live_transport(
    *,
    stage0_lock: bool = True,
    pricing: ModelPricing | None = None,
    budget_gate: BudgetGateProtocol | None = None,
    api_key: str | None = None,
    http_send_fn: HttpSend | None = None,
) -> OpenAICompatibleTransport:
    return OpenAICompatibleTransport(
        stage0_lock=stage0_lock,
        pricing=pricing,
        budget_gate=budget_gate,
        api_key=api_key,
        http_send_fn=http_send_fn,
    )


@dataclass(frozen=True)
class ToolSynthesisProposal:
    tool_spec: ToolSpec
    candidate_plan: CandidatePlan
    rationale: str


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,79}", value)


def _check_steps(steps, depth=0, owner=None):
    if depth > 8 or not isinstance(steps, list) or len(steps) > 64:
        raise ValueError
    for raw in steps:
        step = PlanStep.from_dict(raw)
        if set(raw) - set(PlanStep.__dataclass_fields__) or not isinstance(
            raw.get("args", {}), dict
        ):
            raise ValueError
        if step.op != "if" and not _identifier(raw.get("action")):
            raise ValueError
        if step.action == owner or step.action.lower() in {
            "python",
            "shell",
            "sql",
            "raw_sql",
            "exec",
            "eval",
            "__import__",
        }:
            raise ValueError
        if step.op == "if" and (not step.condition or not step.then_steps):
            raise ValueError
        if step.op == "bind" and not _identifier(raw.get("bind_as")):
            raise ValueError
        if step.op == "batch" and not step.batch_items:
            raise ValueError
        for key in ("then_steps", "else_steps"):
            if key in raw:
                _check_steps(raw[key], depth + 1, owner)


def parse_tool_synthesis_payload(
    payload: Mapping[str, Any], *, expected_eco_version: str
) -> ToolSynthesisProposal:
    try:
        obj = parse_strict_json(canonical_json(dict(payload)))
        if set(obj) - {"tool_spec", "candidate_plan", "rationale"} or not isinstance(
            obj.get("rationale", ""), str
        ):
            raise ValueError
        raw = obj["tool_spec"]
        if (
            not _identifier(raw["tool_id"])
            or raw["eco_version"] != expected_eco_version
            or not raw["composed_steps"]
        ):
            raise ValueError
        if (
            not all(
                isinstance(raw[k], str)
                for k in ("version", "description", "applicable_when", "exclude_when")
            )
            or not raw["version"].strip()
            or not isinstance(raw["schema"], dict)
            or (raw.get("parent_tool_id") is not None and not _identifier(raw["parent_tool_id"]))
            or type(raw.get("idempotent", False)) is not bool
        ):
            raise ValueError
        for key in ("allowed_tables", "dependencies", "protected_contracts", "diagnostic_codes"):
            if not isinstance(raw.get(key, []), list) or not all(
                isinstance(x, str) for x in raw.get(key, [])
            ):
                raise ValueError
        _check_steps(raw["composed_steps"], owner=raw["tool_id"])
        tool = ToolSpec.from_dict(raw)
        if (
            tool.action_kind
            not in (ToolActionKind.UPGRADE, ToolActionKind.COMPOSE_WRAP, ToolActionKind.INVENT)
            or raw.get("implementation_digest", tool.implementation_digest)
            != tool.implementation_digest
        ):
            raise ValueError
        plan = obj["candidate_plan"]
        if (
            set(plan) - {"steps", "candidate_id", "action_kind", "proposed_tool"}
            or plan.get("action_kind", tool.action_kind.value) != tool.action_kind.value
            or plan.get("proposed_tool") not in (None, raw)
        ):
            raise ValueError
        _check_steps(plan["steps"])
        (entry,) = map(PlanStep.from_dict, plan["steps"])
        cid = plan.get("candidate_id", "proposal")
        if (
            not _identifier(cid)
            or entry.action != tool.tool_id
            or entry.op != "call"
            or set(plan["steps"][0]) - {"action", "op", "args"}
        ):
            raise ValueError
        return ToolSynthesisProposal(
            tool, CandidatePlan(cid, tool.action_kind, (entry,), tool), obj.get("rationale", "")
        )
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        raise ProposalParseError("Invalid synthesis proposal") from exc


def build_sanitized_synthesis_prompt(
    *,
    public_goal: str,
    eco_version: str,
    gap_path: tuple[str, ...],
    public_menu_tools: Sequence[ToolSpec | PublicToolCard],
    recent_diagnostics: Sequence[Mapping[str, Any]],
    prior_rejection_reasons: Sequence[str],
) -> tuple[str, str]:
    cards = [
        t.to_dict()
        if isinstance(t, PublicToolCard)
        else PublicToolCard(
            public_id=t.tool_id,
            description=t.description,
            applicable_when=t.applicable_when,
            exclude_when=t.exclude_when,
            schema=t.schema,
            allowed_tables=t.allowed_tables,
        ).to_dict()
        for t in public_menu_tools
    ]
    diagnostics = [
        dict(code=d["code"], retryable=d.get("retryable") is True)
        for d in recent_diagnostics
        if d.get("code")
        in (
            "INSUFFICIENT_INVENTORY",
            "COUPON_INVALID",
            "SUBSCRIPTION_STATE",
            "INVALID_INPUT",
            "COUPON_NOT_REDEEMED",
            "ECO_SCHEMA_MISMATCH",
            "INTENT_CONFLICT",
            "INSUFFICIENT_FUNDS",
            "CONFLICT",
            "ACCOUNT_NOT_FOUND",
        )
    ]
    # Strip case IDs, observed values and free-form error messages.
    codes = (
        "return_value_mismatch",
        "unauthorized_table_writes",
        "state_digest_mismatch",
        "ok_mismatch",
        "error_type_mismatch",
        "idempotency",
        "regression",
        "invalid_proposal",
        "execution_timed_out",
    )
    reasons = sorted(
        {
            next((code for code in codes if code in r), "contract_violation")
            for r in prior_rejection_reasons
        }
    )
    system = (
        "Return JSON {tool_spec,candidate_plan,rationale}. tool_spec requires tool_id (new identifier), version, "
        "action_kind (compose_wrap, upgrade or invent), description, applicable_when, exclude_when, schema, "
        "allowed_tables, eco_version and nonempty composed_steps. Use registered actions only. Each step "
        "has op (call, bind, batch or if), action and args with $field placeholders. "
        "candidate_plan.steps must be one call to tool_id with empty args. Inputs are bound by the evaluator."
    )
    return system, canonical_json(
        dict(
            public_goal=public_goal,
            eco_version=eco_version,
            gap_path=gap_path,
            public_menu_tools=cards,
            recent_diagnostics=diagnostics,
            prior_rejection_reasons=reasons,
        )
    )


class ScriptedProposalBackend(Protocol):
    def propose(self, *, system_prompt: str, user_prompt: str) -> dict[str, Any]: ...


class AutonomousToolProposer:
    def __init__(self, backend: OpenAICompatibleTransport | ScriptedProposalBackend):
        self.backend = backend

    def propose(
        self, *, reservation_id: str, now_iso: str, eco_version: str, **public
    ) -> ToolSynthesisProposal:
        system, user = build_sanitized_synthesis_prompt(eco_version=eco_version, **public)
        if isinstance(self.backend, OpenAICompatibleTransport):
            payload = self.backend.complete_json(
                reservation_id=reservation_id,
                role="synthesis",
                system_prompt=system,
                user_prompt=user,
                now_iso=now_iso,
            )
        else:
            payload = self.backend.propose(system_prompt=system, user_prompt=user)
        return parse_tool_synthesis_payload(payload, expected_eco_version=eco_version)
