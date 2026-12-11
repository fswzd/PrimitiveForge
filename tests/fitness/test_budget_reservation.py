"""Architecture Fitness Test 3: Shared upfront budget reservation, concurrency, and Stage-0 lock."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from primitiveforge.adapters.replay import (
    Stage0LiveTransportBlockedError,
    build_adapter,
)
from primitiveforge.domain.contracts import AdapterMode, ReservationStatus
from primitiveforge.ledger.sqlite import (
    BudgetExceededError,
    IdempotencyConflictError,
    PricingMissingError,
    SqliteLedger,
)


def test_budget_reservation_concurrency_unknown_hold_and_idempotency(tmp_path: Path) -> None:
    db = tmp_path / "budget.sqlite3"
    # Cap = $1.00 = 1_000_000 micro-USD
    ledger = SqliteLedger(db, budget_cap_microusd=1_000_000)

    # Missing pricing digest fails closed.
    with pytest.raises(PricingMissingError):
        ledger.reserve_call("res-no-price", "solver", 100_000, "", "2026-12-11T00:00:00Z")

    # 8 concurrent threads each try to reserve $0.60 against a $1.00 cap -> strictly 1 succeeds!
    transport_calls = 0

    def try_call(idx: int) -> bool:
        nonlocal transport_calls
        try:
            ledger.reserve_call(
                reservation_id=f"res-race-{idx}",
                role="solver",
                worst_case_microusd=600_000,
                pricing_digest="pricing-v1",
                created_at="2026-12-11T00:00:01Z",
            )
            transport_calls += 1
            return True
        except BudgetExceededError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(try_call, range(8)))

    assert sum(outcomes) == 1
    assert transport_calls == 1
    winner_id = f"res-race-{outcomes.index(True)}"

    # Timeout unknown state holds the full worst-case reservation (cannot be re-spent!).
    held = ledger.settle_call(winner_id, 0, ReservationStatus.UNKNOWN_HOLD, "2026-12-11T00:00:02Z")
    assert held.status == ReservationStatus.UNKNOWN_HOLD
    summary = ledger.budget_summary()
    assert summary["held_microusd"] == 600_000
    assert summary["remaining_microusd"] == 400_000

    # Reconcile later to actual $0.25 -> releases unused $0.35.
    settled = ledger.settle_call(winner_id, 250_000, ReservationStatus.SETTLED, "2026-12-11T00:00:03Z")
    assert settled.settled_microusd == 250_000

    # Duplicate identical settlement is idempotent; conflicting settlement is rejected.
    settled_again = ledger.settle_call(
        winner_id, 250_000, ReservationStatus.SETTLED, "2026-12-11T00:00:04Z"
    )
    assert settled_again.settled_microusd == 250_000
    with pytest.raises(IdempotencyConflictError):
        ledger.settle_call(winner_id, 300_000, ReservationStatus.SETTLED, "2026-12-11T00:00:05Z")

    # Persists across process/ledger restart.
    reopened = SqliteLedger(db, budget_cap_microusd=1_000_000)
    assert reopened.budget_summary()["settled_microusd"] == 250_000
    assert reopened.budget_summary()["remaining_microusd"] == 750_000


def test_stage0_blocks_live_transport_even_when_api_keys_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-should-never-be-used")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-be-used")
    with pytest.raises(Stage0LiveTransportBlockedError):
        build_adapter(mode=AdapterMode.LIVE_API, script=None, stage0_lock=True)
