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

    # 2. Unbound $placeholder inside composed tool -> fails closed!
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
            PlanStep(op="call", action="get_account_balance", args={"account_id": "$nonexistent_param"}),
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
