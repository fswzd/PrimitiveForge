"""Architecture Fitness Test 3: Single-dispatch CAS, overrun freeze (PF-03), & Stage-0 lock."""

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
    BudgetFrozenError,
    BudgetTransitionError,
    IdempotencyConflictError,
    PricingMissingError,
    SqliteLedger,
)


def test_pf03_single_dispatch_cas_unknown_hold_and_overrun_freeze_across_restart(
    tmp_path: Path,
) -> None:
    db = tmp_path / "budget.sqlite3"
    ledger = SqliteLedger(db, budget_cap_microusd=1_000_000)

    # Missing pricing digest fails closed.
    with pytest.raises(PricingMissingError):
        ledger.reserve_call("res-no-price", "solver", 100_000, "", "2026-12-12T00:00:00Z")

    # 8 concurrent threads race to reserve $0.60 against $1.00 cap -> strictly 1 succeeds.
    def try_reserve(idx: int) -> bool:
        try:
            ledger.reserve_call(
                reservation_id=f"res-race-{idx}",
                role="solver",
                worst_case_microusd=600_000,
                pricing_digest="pricing-v2",
                created_at="2026-12-12T00:00:01Z",
                request_digest=f"req-{idx}",
            )
            return True
        except BudgetExceededError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(try_reserve, range(8)))
    assert sum(outcomes) == 1
    winner_id = f"res-race-{outcomes.index(True)}"

    # PF-03 critical check: 8 concurrent callers try to acquire dispatch token for SAME reservation!
    # Strictly ONE caller wins RESERVED -> DISPATCHED; zero duplicate outbound sends possible!
    with ThreadPoolExecutor(max_workers=8) as pool:
        dispatch_wins = list(
            pool.map(lambda _: ledger.acquire_dispatch(winner_id, "2026-12-12T00:00:02Z"), range(8))
        )
    assert sum(dispatch_wins) == 1

    # Timeout unknown state holds full worst-case reservation.
    held = ledger.settle_call(winner_id, 0, ReservationStatus.UNKNOWN_HOLD, "2026-12-12T00:00:03Z")
    assert held.status == ReservationStatus.UNKNOWN_HOLD
    assert ledger.budget_summary()["held_microusd"] == 600_000
    assert ledger.budget_summary()["remaining_microusd"] == 400_000

    # Reserve a second call ($0.30) while unfrozen, leaving it RESERVED (not yet dispatched).
    ledger.reserve_call(
        "res-queued",
        "solver",
        300_000,
        "pricing-v2",
        "2026-12-12T00:00:04Z",
        request_digest="req-q",
    )

    # PF-03 overrun test: actual vendor bill ($1.20) exceeds BOTH reserved ($0.60) and cap ($1.00)!
    # Ledger MUST record full actual charge faithfully AND immediately freeze experiment budget!
    over = ledger.settle_call(winner_id, 1_200_000, ReservationStatus.SETTLED, "2026-12-12T00:00:05Z")
    assert over.settled_microusd == 1_200_000
    assert over.overrun_microusd == 600_000

    summary = ledger.budget_summary()
    assert summary["frozen"] is True
    assert summary["settled_microusd"] == 1_200_000
    assert summary["overrun_microusd"] == 600_000
    assert summary["remaining_microusd"] < 0  # Overrun NOT hidden by max(0, ...)!

    # Conflicting re-settlement rejected.
    with pytest.raises(IdempotencyConflictError):
        ledger.settle_call(winner_id, 500_000, ReservationStatus.SETTLED, "2026-12-12T00:00:06Z")

    # Freeze MUST persist across SQLite reopen and block BOTH new reservations and queued dispatch!
    reopened = SqliteLedger(db, budget_cap_microusd=1_000_000)
    assert reopened.budget_summary()["frozen"] is True
    with pytest.raises(BudgetFrozenError):
        reopened.reserve_call("res-after-freeze", "solver", 1, "pricing-v2", "2026-12-12T00:00:07Z")
    with pytest.raises(BudgetFrozenError):
        reopened.acquire_dispatch("res-queued", "2026-12-12T00:00:08Z")


def test_p003_blocks_unproven_or_nonzero_release_from_dispatched_or_unknown_hold(
    tmp_path: Path,
) -> None:
    ledger = SqliteLedger(tmp_path / "p003.sqlite3", budget_cap_microusd=1_000_000)
    ledger.reserve_call("res-1", "solver", 500_000, "pricing-v2", "2026-12-12T00:00:00Z")
    assert ledger.acquire_dispatch("res-1", "2026-12-12T00:00:01Z") is True

    # DISPATCHED -> RELEASED without zero_charge_proof_id MUST fail closed!
    with pytest.raises(BudgetTransitionError):
        ledger.settle_call("res-1", 0, ReservationStatus.RELEASED, "2026-12-12T00:00:02Z")

    # Transition to UNKNOWN_HOLD holds full worst-case budget.
    ledger.settle_call("res-1", 0, ReservationStatus.UNKNOWN_HOLD, "2026-12-12T00:00:03Z")

    # UNKNOWN_HOLD -> RELEASED with non-zero actual_microusd MUST fail closed!
    with pytest.raises(BudgetTransitionError):
        ledger.settle_call(
            "res-1",
            100_000,
            ReservationStatus.RELEASED,
            "2026-12-12T00:00:04Z",
            zero_charge_proof_id="proof-001",
        )

    # UNKNOWN_HOLD -> RELEASED without zero_charge_proof_id MUST fail closed!
    with pytest.raises(BudgetTransitionError):
        ledger.settle_call("res-1", 0, ReservationStatus.RELEASED, "2026-12-12T00:00:04Z")

    # UNKNOWN_HOLD -> RELEASED WITH zero_charge_proof_id and actual=0 succeeds and releases funds.
    released = ledger.settle_call(
        "res-1",
        0,
        ReservationStatus.RELEASED,
        "2026-12-12T00:00:05Z",
        zero_charge_proof_id="provider-zero-charge-receipt-001",
    )
    assert released.status == ReservationStatus.RELEASED
    assert ledger.budget_summary()["held_microusd"] == 0
    assert ledger.budget_summary()["remaining_microusd"] == 1_000_000


def test_p005_blocks_unknown_hold_nonzero_and_unproven_zero_settled_bypass(tmp_path: Path) -> None:
    ledger = SqliteLedger(tmp_path / "p005.sqlite3", budget_cap_microusd=100)
    ledger.reserve_call("r-bypass", "solver", 100, "pricing-v2", "2026-12-12T00:00:00Z")

    # 1. RESERVED -> SETTLED without acquire_dispatch MUST fail!
    with pytest.raises(BudgetTransitionError):
        ledger.settle_call("r-bypass", 50, ReservationStatus.SETTLED, "2026-12-12T00:00:01Z")

    assert ledger.acquire_dispatch("r-bypass", "2026-12-12T00:00:02Z") is True

    # 2. DISPATCHED -> UNKNOWN_HOLD with non-zero actual=150 MUST fail!
    with pytest.raises(BudgetTransitionError):
        ledger.settle_call("r-bypass", 150, ReservationStatus.UNKNOWN_HOLD, "2026-12-12T00:00:03Z")

    # Valid transition to UNKNOWN_HOLD(0)
    ledger.settle_call("r-bypass", 0, ReservationStatus.UNKNOWN_HOLD, "2026-12-12T00:00:04Z")

    # 3. UNKNOWN_HOLD -> SETTLED(actual=0) WITHOUT zero_charge_proof_id MUST fail!
    with pytest.raises(BudgetTransitionError):
        ledger.settle_call("r-bypass", 0, ReservationStatus.SETTLED, "2026-12-12T00:00:05Z")

    # 4. UNKNOWN_HOLD -> SETTLED(actual=0) WITH auditable proof succeeds cleanly.
    settled0 = ledger.settle_call(
        "r-bypass",
        0,
        ReservationStatus.SETTLED,
        "2026-12-12T00:00:06Z",
        zero_charge_proof_id="provider-zero-bill-proof-99",
    )
    assert settled0.status == ReservationStatus.SETTLED and settled0.settled_microusd == 0


def test_stage0_blocks_live_transport_even_when_api_keys_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-should-never-be-used")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-be-used")
    with pytest.raises(Stage0LiveTransportBlockedError):
        build_adapter(mode=AdapterMode.LIVE_API, script=None, stage0_lock=True)
