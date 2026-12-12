"""Unbiased public state-path tool menu router (ADR-005 / EMNLP 2026).

Architectural invariants:
- Imports ONLY primitiveforge.domain + stdlib.
- Consumes strictly public MenuView (NEVER action_kind, generation, group, or task_family!).
- Eliminates evolved_tiebreak: deterministic ties broken ONLY by SHA-256(frozen_salt + public_id).
- Permutation-, group-, and family-invariant byte-for-byte.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping

from primitiveforge.domain.contracts import (
    MenuView,
    PublicToolCard,
    RoutingDecision,
    ToolManifest,
    ToolSpec,
    canonical_json,
)

STRATEGY_VERSION = "public-state-path-v2"
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def _estimate_tokens(card: PublicToolCard) -> int:
    # Deterministic proxy: ~4 chars per token over canonical JSON of public card.
    return max(1, len(canonical_json(card.to_dict())) // 4)


def build_public_menu_view(
    manifest: ToolManifest,
    *,
    public_goal: str,
    visible_state: Mapping[str, Any] | None = None,
    public_history: tuple[str, ...] = (),
    slot_limit: int | None = None,
    token_cap: int = 4096,
    frozen_salt: str = "pf-menu-salt-v2",
) -> MenuView:
    """Project a ToolManifest into a strictly sanitized public MenuView (zero private metadata)."""
    cards = tuple(
        PublicToolCard(
            public_id=t.tool_id,
            description=t.description,
            applicable_when=t.applicable_when,
            exclude_when=t.exclude_when,
            schema=dict(t.schema),
            allowed_tables=t.allowed_tables,
        )
        for t in manifest.tools
    )
    return MenuView(
        public_goal=public_goal,
        visible_state=dict(visible_state or {}),
        public_history=public_history,
        public_tools=cards,
        slot_limit=manifest.router_slots if slot_limit is None else slot_limit,
        token_cap=token_cap,
        frozen_salt=frozen_salt,
    )


def select_menu(view: MenuView) -> tuple[tuple[PublicToolCard, ...], RoutingDecision]:
    """Deterministically rank and cap public tools strictly from MenuView."""
    goal_tokens = _tokenize(view.public_goal)
    state_tokens = _tokenize(
        " ".join(
            str(k)
            for k, v in view.visible_state.items()
            if v not in (False, None) and str(v).strip().lower() != "disabled"
        )
    )
    active_exclusions: set[str] = set()
    for k, v in view.visible_state.items():
        key_l = str(k).strip().lower()
        if not key_l:
            continue
        is_neg_flag = key_l.endswith("_disabled") or key_l.startswith("disable_")
        if is_neg_flag:
            if v is True or str(v).strip().lower() == "disabled":
                active_exclusions.add(key_l)
        else:
            if v is False or str(v).strip().lower() == "disabled":
                active_exclusions.add(key_l)
                active_exclusions.add(f"{key_l}_disabled")

    eligible: list[PublicToolCard] = []
    skipped: dict[str, str] = {}
    for card in view.public_tools:
        excl_flags = {
            tok for tok in re.split(r"[\s,;]+", card.exclude_when.strip().lower()) if tok
        }
        if active_exclusions and (active_exclusions & excl_flags):
            skipped[card.public_id] = "excluded_by_visible_state"
            continue
        eligible.append(card)

    def _score_key(card: PublicToolCard) -> tuple[int, int, str]:
        doc_tokens = _tokenize(f"{card.public_id} {card.description} {card.applicable_when}")
        table_tokens = _tokenize(" ".join(card.allowed_tables))
        goal_overlap = len(goal_tokens & (doc_tokens | table_tokens))
        state_overlap = len(state_tokens & (doc_tokens | table_tokens))
        # Deterministic unbiased salt tiebreak (strictly independent of group/action_kind/order).
        tie_hash = hashlib.sha256(f"{view.frozen_salt}:{card.public_id}".encode("utf-8")).hexdigest()
        return (-goal_overlap, -state_overlap, tie_hash)

    ordered = sorted(eligible, key=_score_key)
    selected: list[PublicToolCard] = []
    used_tokens = 0
    for card in ordered:
        if len(selected) >= view.slot_limit:
            skipped[card.public_id] = "slot_limit_reached"
            continue
        cost = _estimate_tokens(card)
        if used_tokens + cost > view.token_cap:
            skipped[card.public_id] = "token_cap_exceeded"
            continue
        selected.append(card)
        used_tokens += cost

    decision = RoutingDecision(
        slot_limit=view.slot_limit,
        candidate_tool_ids=tuple(c.public_id for c in ordered),
        selected_tool_ids=tuple(c.public_id for c in selected),
        strategy_version=STRATEGY_VERSION,
        skipped_reasons=skipped,
    )
    return tuple(selected), decision


def select_tools(
    manifest: ToolManifest,
    public_goal: str,
    slot_limit: int | None = None,
    *,
    visible_state: Mapping[str, Any] | None = None,
) -> tuple[tuple[ToolSpec, ...], RoutingDecision]:
    """Convenience adapter keeping ToolSpec return type while strictly enforcing public MenuView."""
    view = build_public_menu_view(
        manifest,
        public_goal=public_goal,
        visible_state=visible_state,
        slot_limit=slot_limit,
    )
    selected_cards, decision = select_menu(view)
    index = {t.tool_id: t for t in manifest.tools}
    return tuple(index[c.public_id] for c in selected_cards), decision
