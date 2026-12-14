"""PF-03, bounded repair and a complete offline five-arm experiment."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier

import pytest

from primitiveforge import cli
from primitiveforge.adapters.live import (
    DispatchNotGrantedError,
    LiveTransportError,
    ModelPricing,
    ProposalParseError,
    build_live_transport,
    build_sanitized_synthesis_prompt,
    parse_tool_synthesis_payload,
)
from primitiveforge.adapters.replay import Stage0LiveTransportBlockedError, build_adapter
from primitiveforge.domain.contracts import AdapterMode, PlanStep
from primitiveforge.gate.verify import exact_mcnemar_p_value, validate_blind_disclosure_v2
from primitiveforge.ledger.sqlite import BudgetExceededError, BudgetFrozenError, SqliteLedger
from primitiveforge.loop.pilot import build_paired_blind_disclosure, evaluate_pilot_decision_signals
from primitiveforge.seeds.transfer_world import build_valid_compose_tool

PRICE = ModelPricing("mock", 1000, 2000, 32)
CALL = dict(
    reservation_id="same",
    role="synthesis",
    system_prompt="s",
    user_prompt="u",
    now_iso="2026-12-14T00:00:00Z",
)
CANARY = "SEALED_ONLY_73F2"


def response(tokens=7, content='{"ok":true}'):
    return 200, json.dumps(
        dict(
            usage=dict(prompt_tokens=tokens, completion_tokens=3),
            choices=[dict(message=dict(content=content))],
        )
    ).encode()


def live(tmp_path, send, cap=10000):
    ledger = SqliteLedger(tmp_path / "budget.db", cap)
    transport = build_live_transport(
        stage0_lock=False,
        pricing=PRICE,
        budget_gate=cli.LedgerBudgetGate(ledger),
        api_key="mock",
        http_send_fn=send,
    )
    return ledger, transport


def status(tmp_path):
    with sqlite3.connect(tmp_path / "budget.db") as db:
        return db.execute("select status from budget_reservations").fetchone()[0]


def test_stage_lock(tmp_path, monkeypatch):
    for key in ("PF_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, "present")
    with pytest.raises(Stage0LiveTransportBlockedError):
        build_adapter(mode=AdapterMode.LIVE_API, stage0_lock=True)
    with pytest.raises(Stage0LiveTransportBlockedError):
        build_live_transport()
    with pytest.raises(ValueError):
        build_live_transport(stage0_lock=False, pricing=PRICE, api_key="x")
    with pytest.raises(ValueError):
        cli.run_five_arm_pilot(
            tmp_path, mode=AdapterMode.LIVE_API, stage0_lock=False, pricing=PRICE, api_key="x"
        )
    assert not list(tmp_path.iterdir())


def test_exact_settlement_and_cas(tmp_path):
    sent = []

    def send(*args):
        sent.append(args)
        return response()

    ledger, transport = live(tmp_path, send)
    start = Barrier(8)

    def call(i):
        start.wait()
        try:
            return transport.complete_json(**CALL)
        except DispatchNotGrantedError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(call, range(8)))
    assert outcomes.count({"ok": True}) == 1 and outcomes.count(None) == 7
    assert transport.outbound_calls == len(sent) == 1
    assert json.loads(sent[0][2])["max_tokens"] == 32
    assert ledger.budget_summary()["settled_microusd"] == 13
    assert status(tmp_path) == "settled"
    assert ModelPricing("m", 1, 2, 1).compute_actual_microusd(1, 1) == 1


def test_overrun_freezes(tmp_path):
    ledger, transport = live(tmp_path, lambda *_: response(12000))
    transport.complete_json(**CALL)
    summary = ledger.budget_summary()
    assert summary["frozen"] and summary["settled_microusd"] == 12006
    assert summary["overrun_microusd"] == 12006 - PRICE.estimate_worst_case_microusd(2)
    with pytest.raises(BudgetFrozenError):
        transport.complete_json(**dict(CALL, reservation_id="new"))
    assert transport.outbound_calls == 1


@pytest.mark.parametrize(
    "failure",
    [(500, b""), TimeoutError(), (200, b"{}"), response(content='{"a":1,"a":2}'), response(True)],
)
def test_unknown_held(tmp_path, failure):
    def send(*args):
        if isinstance(failure, Exception):
            raise failure
        return failure

    ledger, transport = live(tmp_path, send)
    with pytest.raises(LiveTransportError):
        transport.complete_json(**CALL)
    with pytest.raises(DispatchNotGrantedError):
        transport.complete_json(**CALL)
    assert transport.outbound_calls == 1
    assert status(tmp_path) == "unknown_hold"
    assert ledger.budget_summary()["held_microusd"] == PRICE.estimate_worst_case_microusd(2)


def test_no_send_before_dispatch(tmp_path):
    ledger, transport = live(tmp_path, lambda *_: pytest.fail("unexpected send"))
    with pytest.raises(ValueError):
        transport.complete_json(**dict(CALL, user_prompt=""))
    assert status(tmp_path) == "released" and ledger.budget_summary()["held_microusd"] == 0
    with pytest.raises(BudgetExceededError):
        transport.complete_json(**dict(CALL, reservation_id="large", user_prompt="x" * 10000))
    assert transport.outbound_calls == 0


def test_prompt_and_parser():
    tool = build_valid_compose_tool()
    kwargs = dict(
        public_goal="transfer",
        eco_version="eco-v1",
        gap_path=("post_transfer",),
        public_menu_tools=[tool],
        recent_diagnostics=[
            dict(code="CONFLICT", message=CANARY, family=CANARY, reference_source=CANARY)
        ],
        prior_rejection_reasons=[CANARY + ":return_value_mismatch"],
    )
    _, user = build_sanitized_synthesis_prompt(**kwargs)
    assert CANARY not in user and "composed_steps" not in user and "family" not in user
    assert "return_value_mismatch" in user
    with pytest.raises(TypeError):
        build_sanitized_synthesis_prompt(**kwargs, family=CANARY)
    payload = dict(
        tool_spec=tool.to_dict(), candidate_plan=dict(steps=[PlanStep(tool.tool_id).to_dict()])
    )
    assert parse_tool_synthesis_payload(payload, expected_eco_version="eco-v1").tool_spec == tool
    for change in (
        dict(action_kind="l0_seed"),
        dict(composed_steps=[]),
        dict(eco_version="eco-v3"),
        dict(tool_id="../bad"),
        dict(tool_id="other"),
    ):
        raw = dict(tool.to_dict(), **change)
        raw.pop("implementation_digest")
        with pytest.raises(ProposalParseError):
            parse_tool_synthesis_payload(
                dict(payload, tool_spec=raw), expected_eco_version="eco-v1"
            )


def test_signals():
    def summary(n):
        return build_paired_blind_disclosure(
            eval_split="blind",
            baseline_manifest_digest="l",
            frozen_manifest_digest="f",
            records=[("ab"[i % 2], False, i < n) for i in range(60)],
            exact_mcnemar_fn=exact_mcnemar_p_value,
        )

    def decide(real, shuffled, rounds=None):
        return evaluate_pilot_decision_signals(
            real_graph_summary=summary(real),
            shuffled_graph_summary=summary(shuffled),
            unknown_combo_rounds=rounds,
        )["decision"]

    assert decide(6, 5) == "PROCEED_CONFIRMATION_PAPER"
    assert decide(6, 6, [(1, 1.1), (0.1, 0.11)]) == "EXPLORE_UNKNOWN_COMBO_PAPER"
    assert decide(5, 0, [(1, 1.1), (0, 1), (1, 1.1)]) == "STOP_GRAPH_CLAIM_SHIP_PRODUCT"


def test_five_arm_cli_repair_and_sealing(tmp_path, monkeypatch, capsys):
    # Exercise main with real evaluators and a canary injected only at suite construction.
    prompts = []
    original = cli._ScriptedRepair.propose

    def capture(self, **kwargs):
        prompts.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(cli._ScriptedRepair, "propose", capture)
    run = cli.run_five_arm_pilot
    monkeypatch.setattr(cli, "run_five_arm_pilot", lambda **kw: run(blind_canary=CANARY, **kw))
    output = tmp_path / "pilot_report.json"
    assert (
        cli.main(
            [
                "run-pilot",
                "--mode",
                "offline_replay",
                "--runtime-dir",
                str(tmp_path),
                "--output-json",
                str(output),
            ]
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf8"))
    assert report == json.loads(capsys.readouterr().out)
    assert report["api_cost_usd"] == report["outbound_calls"] == 0
    arms = report["arms"]
    assert set(arms) == {
        "strong_l0",
        "real_graph",
        "shuffled_graph",
        "teal_batched",
        "timeevo_cluster",
    }
    assert len({a["evolution"]["initial_manifest_digest"] for a in arms.values()}) == 1
    assert len({a["evolution"]["final_manifest_digest"] for a in arms.values()}) == 5
    assert arms["shuffled_graph"]["evolution"]["graph_identifiable"]
    for name, arm in arms.items():
        s = arm["blind_summary"]
        assert s["total_tasks"] == 60 and validate_blind_disclosure_v2(s) == []
        e = arm["evolution"]
        epoch, manifest = SqliteLedger(tmp_path / f"{name}.sqlite3").get_active_state()
        assert epoch == e["final_epoch"] == 1 + len(e["promoted_tools"])
        assert manifest.digest == s["frozen_manifest_digest"] == e["final_manifest_digest"]
        if name == "strong_l0":
            assert e["rounds_completed"] == 0 and epoch == 1
        else:
            assert e["repair_successes"] == e["rejected_attempts"] >= 1
    assert json.loads(prompts[1]["user_prompt"])["prior_rejection_reasons"]
    assert CANARY not in json.dumps(prompts)
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert CANARY.encode() not in f.read_bytes()


def test_cli_live_fails_closed(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(Path("src").resolve()), PF_API_KEY="mock")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "primitiveforge.cli",
            "run-pilot",
            "--mode",
            "live_api",
            "--runtime-dir",
            str(tmp_path),
        ],
        env=env,
        capture_output=True,
    )
    assert result.returncode != 0 and b"Stage0LiveTransportBlockedError" in result.stderr
    assert not list(tmp_path.iterdir())


def test_two_round_shared_budget_stops_next_arm_send(tmp_path, monkeypatch):
    sent = []

    def send(url, headers, body, timeout):
        sent.append(json.loads(body)["messages"])
        # A billed JSON object that fails the proposal contract.
        return response(tokens=1, content="{}")

    monkeypatch.setattr("primitiveforge.adapters.live._send", send)
    with pytest.raises(BudgetExceededError):
        cli.run_five_arm_pilot(
            tmp_path,
            mode=AdapterMode.LIVE_API,
            stage0_lock=False,
            budget_cap_microusd=9,
            rounds=2,
            proposals_per_round=1,
            max_repair_attempts=0,
            pricing=ModelPricing("mock", 0, 1000, 3),
            api_key="mock",
        )
    assert len(sent) == 3
    assert SqliteLedger(tmp_path / "budget.sqlite3").budget_summary()["settled_microusd"] == 9
    assert (tmp_path / "teal_batched.sqlite3").exists()
    assert not (tmp_path / "real_graph.sqlite3").exists()


def test_menu_miss_forces_same_strong_fallback(monkeypatch):
    task = cli.suite.build_dev_benchmark_tasks("fixture")[0]
    target = cli.build_evolved_manifest(cli.build_l0_manifest(), build_valid_compose_tool())
    assert cli._pilot_plan(target, task).proposed_tool is not None

    def empty_menu(manifest, public_goal, *, slot_limit):
        assert manifest == target and public_goal == task.public_goal and slot_limit == 8
        return (), None

    monkeypatch.setattr(cli, "select_tools", empty_menu)
    assert cli._pilot_plan(target, task) == cli.suite.build_strong_iptc_l0_plan_for_family(
        task.family, task.params
    )
