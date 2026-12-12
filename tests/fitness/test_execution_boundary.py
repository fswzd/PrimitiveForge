"""Architecture Fitness Test 4: Execution boundary, Strong I-PTC metering, & PF-06 start check."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3

import pytest

from primitiveforge.cli import evaluate_candidate_pair
from primitiveforge.domain.contracts import (
    CandidatePlan,
    ExecutionGrant,
    PlanStep,
    SandboxBackend,
    ToolActionKind,
)
from primitiveforge.loop.run import compile_task_card
from primitiveforge.sandbox.interpreter import (
    SandboxPolicyError,
    run_candidate_isolated,
)
from primitiveforge.seeds.transfer_world import (
    ALL_ALLOWED_TABLES,
    L0_ACTION_NAMES,
    PROTOCOL_VERSION,
    TRANSFER_ALLOWED_TABLES,
    TRANSFER_TASK_FAMILY,
    build_l0_manifest,
    build_strong_iptc_l0_transfer_plan,
    default_stage0_task_params,
)
from primitiveforge.world.snapshots import (
    clone_snapshot,
    create_transfer_world_snapshot,
    observe_normalized_state,
)


def test_strong_iptc_l0_runs_isolated_with_stripped_env_and_primitive_metering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-canary-must-not-leak")
    monkeypatch.setenv("PF_HOST_SECRET_TOKEN", "top-secret-token")

    seed_db = tmp_path / "frozen_seed.sqlite3"
    seed_before_digest = create_transfer_world_snapshot(seed_db)
    cand_db = clone_snapshot(seed_db, tmp_path / "cand_copy" / "work.sqlite3")
    ref_db = clone_snapshot(seed_db, tmp_path / "ref_copy" / "work.sqlite3")
    _, ref_before_digest = observe_normalized_state(ref_db)

    manifest = build_l0_manifest()
    plan = build_strong_iptc_l0_transfer_plan(default_stage0_task_params())
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )

    result = run_candidate_isolated(
        plan=plan,
        manifest=manifest,
        grant=grant,
        candidate_db_path=cand_db,
        work_dir=tmp_path / "cand_copy",
    )

    assert result["ok"] is True
    assert result["child_pid"] != os.getpid()
    assert result["primitive_calls_used"] == 3  # check_transfer_intent + settle_pending_refunds + post_transfer
    assert "OPENAI_API_KEY" not in result["visible_env_keys"]
    assert "PF_HOST_SECRET_TOKEN" not in result["visible_env_keys"]

    _, seed_after_digest = observe_normalized_state(seed_db)
    _, ref_after_digest = observe_normalized_state(ref_db)
    assert seed_after_digest == seed_before_digest
    assert ref_after_digest == ref_before_digest


def test_pf06_rejects_initial_snapshot_tampering_before_execution(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed.sqlite3"
    snap_digest = create_transfer_world_snapshot(seed_db)
    task = compile_task_card(
        task_id="pf06-tampered-start",
        family=TRANSFER_TASK_FAMILY,
        params=default_stage0_task_params(),
        initial_snapshot_digest=snap_digest,
        protocol_version=PROTOCOL_VERSION,
        seed=1,
    )
    # Contaminate seed_db AFTER task was compiled with frozen snap_digest!
    conn = sqlite3.connect(seed_db)
    conn.execute("UPDATE accounts SET balance_cents = 999999 WHERE account_id = 'alice';")
    conn.commit()
    conn.close()

    manifest = build_l0_manifest()
    plan = build_strong_iptc_l0_transfer_plan(default_stage0_task_params())
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=ALL_ALLOWED_TABLES,
    )
    actual, expected, verdict = evaluate_candidate_pair(
        manifest=manifest,
        task=task,
        candidate=plan,
        grant=grant,
        seed_db_path=seed_db,
        work_root=tmp_path / "pf06_work",
    )
    assert actual.error_type == "InitialSnapshotMismatchError"
    assert expected.error_type == "InitialSnapshotMismatchError"
    assert actual.before_state_digest != snap_digest
    assert verdict.passed is False
    assert any("infra_error" in r or "initial_snapshot_mismatch" in r for r in verdict.reasons)

    # P1-04: Missing before_state_digest & dual OperationalError MUST BOTH fail closed!
    from primitiveforge.domain.contracts import Observation
    from primitiveforge.gate.verify import verify_candidate

    missing_start_obs = Observation(
        ok=True,
        return_value={"status": "settled"},
        error_type=None,
        error_message=None,
        normalized_state={},
        state_digest="same",
        mutated_tables=(),
        before_state={},
        before_state_digest="",
    )
    v_missing = verify_candidate(
        candidate=plan,
        parent_manifest=manifest,
        task=task,
        grant=grant,
        actual=missing_start_obs,
        expected=missing_start_obs,
        idempotency_replay=missing_start_obs,
    )
    assert v_missing.passed is False
    assert "actual_initial_snapshot_mismatch" in v_missing.reasons

    op_err_obs = Observation(
        ok=False,
        return_value=None,
        error_type="OperationalError",
        error_message="database is locked",
        normalized_state={},
        state_digest=snap_digest,
        mutated_tables=(),
        before_state={"accounts": []},
        before_state_digest=snap_digest,
    )
    v_op_err = verify_candidate(
        candidate=plan,
        parent_manifest=manifest,
        task=task,
        grant=grant,
        actual=op_err_obs,
        expected=op_err_obs,
        idempotency_replay=op_err_obs,
    )
    assert v_op_err.passed is False
    assert any("infra_error" in r for r in v_op_err.reasons)


def test_p106_blocks_action_missing_from_manifest_unbound_var_and_deep_if_nesting(
    tmp_path: Path,
) -> None:
    seed_db = tmp_path / "seed.sqlite3"
    create_transfer_world_snapshot(seed_db)
    l0 = build_l0_manifest()
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )

    # 1. Action in grant.allowed_actions but REMOVED from manifest.tools -> SandboxPolicyError!
    stripped_manifest = type(l0)(
        generation=0,
        parent_digest=None,
        router_slots=8,
        protocol_version=PROTOCOL_VERSION,
        tools=tuple(t for t in l0.tools if t.tool_id != "post_transfer"),
    )
    plan_using_removed = CandidatePlan(
        candidate_id="cand-removed-tool",
        action_kind=ToolActionKind.L0_SEED,
        steps=(PlanStep(op="call", action="post_transfer", args=default_stage0_task_params()),),
    )
    with pytest.raises(SandboxPolicyError):
        run_candidate_isolated(plan_using_removed, stripped_manifest, grant, seed_db, tmp_path / "m1")

    # 1b. P1-06: Even fake_settled_noop MUST be rejected when absent from manifest.tools (zero exemptions)!
    grant_with_noop = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=(*L0_ACTION_NAMES, "fake_settled_noop"),
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )
    noop_plan = CandidatePlan(
        candidate_id="cand-unregistered-noop",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=(PlanStep(op="call", action="fake_settled_noop", args={"transfer_id": "t1"}),),
    )
    with pytest.raises(SandboxPolicyError, match="not present in frozen target ToolManifest"):
        run_candidate_isolated(noop_plan, l0, grant_with_noop, seed_db, tmp_path / "m1b")

    # 2. Unbound $placeholder (including $currency — zero silent defaults!) -> SandboxPolicyError!
    from primitiveforge.domain.contracts import ToolSpec

    bad_var_tool = ToolSpec(
        tool_id="broken_var_compose",
        version="1.0.0",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        description="Broken unbound variable test",
        applicable_when="test",
        exclude_when="never",
        schema={"type": "object"},
        allowed_tables=("accounts",),
        composed_steps=(
            PlanStep(op="call", action="get_fx_rate", args={"currency": "$currency"}),
        ),
    )
    manifest_bad_var = type(l0)(
        generation=1,
        parent_digest=l0.digest,
        router_slots=8,
        protocol_version=PROTOCOL_VERSION,
        tools=(*l0.tools, bad_var_tool),
    )
    bad_var_plan = CandidatePlan(
        candidate_id="cand-bad-var",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=(PlanStep(op="call", action="broken_var_compose", args={}),),
    )
    with pytest.raises(SandboxPolicyError, match="Unbound template parameter"):
        run_candidate_isolated(bad_var_plan, manifest_bad_var, grant, seed_db, tmp_path / "m2")

    # 3. Nested if exceeding MAX_STRUCT_DEPTH=4 -> SandboxPolicyError!
    leaf = PlanStep(op="call", action="get_account_balance", args={"account_id": "alice"})
    nested = leaf
    for _ in range(6):
        nested = PlanStep(
            op="if",
            action="",
            condition={"left": 1, "op": "==", "right": 1},
            then_steps=(nested,),
        )
    deep_plan = CandidatePlan(
        candidate_id="cand-deep-if",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=(nested,),
    )
    with pytest.raises(SandboxPolicyError):
        run_candidate_isolated(deep_plan, l0, grant, seed_db, tmp_path / "m3")

    # 4. P1-06: Oversized serialized return value exceeding MAX_OUTPUT_BYTES fails closed cleanly!
    noop_tool = ToolSpec(
        tool_id="fake_settled_noop",
        version="0.1.0",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        description="Oversized output test",
        applicable_when="test",
        exclude_when="never",
        schema={"type": "object"},
        allowed_tables=TRANSFER_ALLOWED_TABLES,
    )
    manifest_noop = type(l0)(
        generation=1,
        parent_digest=l0.digest,
        router_slots=8,
        protocol_version=PROTOCOL_VERSION,
        tools=(*l0.tools, noop_tool),
    )
    huge_plan = CandidatePlan(
        candidate_id="cand-huge-stdout",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=(
            PlanStep(
                op="call",
                action="fake_settled_noop",
                args={"transfer_id": "X" * 70_000, "amount_cents": 1},
            ),
        ),
    )
    huge_res = run_candidate_isolated(huge_plan, manifest_noop, grant_with_noop, seed_db, tmp_path / "m4")
    assert huge_res["ok"] is False
    assert huge_res["error_type"] == "SandboxOutputLimitError"

    # 5. P1-03 + P1-06: Exception path reports REAL pre-rollback write_count AND bounds huge error strings!
    from primitiveforge.adapters.replay import build_evolved_manifest
    from primitiveforge.seeds.transfer_world import build_valid_compose_tool

    gen1 = build_evolved_manifest(l0, build_valid_compose_tool("eco-v1"))
    # Carol has a PENDING refund; transferring 999999 settles refund (writes!) then fails with InsufficientFundsError!
    fail_after_write_plan = CandidatePlan(
        candidate_id="cand-fail-after-write",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=(
            PlanStep(
                op="call",
                action="reconcile_and_transfer",
                args={
                    "from_account": "carol",
                    "to_account": "bob",
                    "amount_cents": 999999,
                    "currency": "USD",
                    "transfer_id": "tx-fail-write-count",
                },
            ),
        ),
    )
    fail_res = run_candidate_isolated(fail_after_write_plan, gen1, grant, seed_db, tmp_path / "m5")
    assert fail_res["ok"] is False
    assert fail_res["error_type"] == "InsufficientFundsError"
    assert fail_res["write_count"] > 0  # Pre-rollback writes are NOT masked as 0!

    # Huge exception message (>70 KB invalid account_id / transfer_id) is cleanly truncated <= 64 KB!
    huge_err_plan = CandidatePlan(
        candidate_id="cand-huge-err",
        action_kind=ToolActionKind.L0_SEED,
        steps=(
            PlanStep(
                op="call",
                action="post_transfer",
                args={
                    "from_account": "alice",
                    "to_account": "bob",
                    "amount_cents": 1,
                    "currency": "USD",
                    "transfer_id": "E" * 70_000,
                },
            ),
        ),
    )
    # First insert transfer_id, then conflict with huge ID -> ConflictError with huge message gets bounded!
    huge_db = clone_snapshot(seed_db, tmp_path / "m6" / "db.sqlite3")
    r_ok = run_candidate_isolated(huge_err_plan, l0, grant, huge_db, tmp_path / "m6_a")
    assert r_ok["error_type"] == "SandboxOutputLimitError"  # return_value echoed huge transfer_id!
    # Trigger huge error message via ConflictError directly on an inserted huge entry_id:
    conn = sqlite3.connect(huge_db)
    huge_id = "C" * 70_000
    conn.execute(
        "INSERT INTO ledger_entries(entry_id, from_account, to_account, amount_cents, kind, currency) VALUES (?, 'alice', 'bob', 1, 'TRANSFER', 'USD');",
        (huge_id,),
    )
    conn.commit()
    conn.close()
    conflict_huge_plan = CandidatePlan(
        candidate_id="cand-huge-conflict",
        action_kind=ToolActionKind.L0_SEED,
        steps=(
            PlanStep(
                op="call",
                action="post_transfer",
                args={
                    "from_account": "alice",
                    "to_account": "carol",
                    "amount_cents": 99,
                    "currency": "USD",
                    "transfer_id": huge_id,
                },
            ),
        ),
    )
    r_err = run_candidate_isolated(conflict_huge_plan, l0, grant, huge_db, tmp_path / "m6_b")
    assert r_err["ok"] is False
    assert r_err["error_type"] == "ConflictError"
    assert len(str(r_err["error_message"])) <= 1040

    # P1-06 exact boundary: _emit_bounded_json at exact max_bytes MUST NOT add trailing newline overflow!
    import io
    from contextlib import redirect_stdout
    from primitiveforge.sandbox.interpreter import _emit_bounded_json

    buf = io.StringIO()
    exact_payload = {"ok": True, "v": "A" * 100}
    import json

    exact_len = len(json.dumps(exact_payload, sort_keys=True).encode("utf-8"))
    with redirect_stdout(buf):
        _emit_bounded_json(exact_payload, max_bytes=exact_len)
    emitted = buf.getvalue().encode("utf-8")
    assert len(emitted) == exact_len
    assert json.loads(emitted.decode("utf-8")) == exact_payload


def test_sandbox_fails_closed_on_forbidden_actions_network_or_unverified_docker(
    tmp_path: Path,
) -> None:
    manifest = build_l0_manifest()
    seed_db = tmp_path / "seed.sqlite3"
    create_transfer_world_snapshot(seed_db)

    bad_action_plan = CandidatePlan(
        candidate_id="cand-raw-sql",
        action_kind=ToolActionKind.INVENT,
        steps=(PlanStep(op="call", action="exec_raw_sql", args={"sql": "DROP TABLE accounts;"}),),
    )
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )
    with pytest.raises(SandboxPolicyError):
        run_candidate_isolated(bad_action_plan, manifest, grant, seed_db, tmp_path / "w1")

    too_long_plan = CandidatePlan(
        candidate_id="cand-too-many-steps",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=tuple(
            PlanStep(op="call", action="get_account_balance", args={"account_id": "alice"})
            for _ in range(5)
        ),
    )
    tight_grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
        max_steps=3,
    )
    with pytest.raises(SandboxPolicyError):
        run_candidate_isolated(too_long_plan, manifest, tight_grant, seed_db, tmp_path / "w2")

    valid_plan = build_strong_iptc_l0_transfer_plan(default_stage0_task_params())
    net_grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
        network_enabled=True,
    )
    with pytest.raises(SandboxPolicyError):
        run_candidate_isolated(valid_plan, manifest, net_grant, seed_db, tmp_path / "w3")

    docker_grant = ExecutionGrant(
        backend=SandboxBackend.WSL2_ROOTLESS_DOCKER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )
    with pytest.raises(SandboxPolicyError):
        run_candidate_isolated(valid_plan, manifest, docker_grant, seed_db, tmp_path / "w4")
