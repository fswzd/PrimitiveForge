"""Architecture Fitness Test 4: Separate-process execution boundary, env stripping, and isolation."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from primitiveforge.domain.contracts import (
    CandidatePlan,
    ExecutionGrant,
    PlanStep,
    SandboxBackend,
    ToolActionKind,
)
from primitiveforge.sandbox.interpreter import (
    SandboxPolicyError,
    run_candidate_isolated,
)
from primitiveforge.seeds.transfer_world import (
    L0_ACTION_NAMES,
    TRANSFER_ALLOWED_TABLES,
    build_l0_manifest,
    build_stage0_candidates,
    default_stage0_task_params,
)
from primitiveforge.world.snapshots import (
    clone_snapshot,
    create_transfer_world_snapshot,
    observe_normalized_state,
)


def test_candidate_runs_in_isolated_process_without_host_secrets_or_seed_mutation(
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
    _, valid_cand = build_stage0_candidates(default_stage0_task_params())
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )

    result = run_candidate_isolated(
        plan=valid_cand,
        manifest=manifest,
        grant=grant,
        candidate_db_path=cand_db,
        work_dir=tmp_path / "cand_copy",
    )

    assert result["ok"] is True
    assert result["child_pid"] != os.getpid()
    assert "OPENAI_API_KEY" not in result["visible_env_keys"]
    assert "PF_HOST_SECRET_TOKEN" not in result["visible_env_keys"]

    # Frozen seed and separate reference copy MUST remain completely untouched.
    _, seed_after_digest = observe_normalized_state(seed_db)
    _, ref_after_digest = observe_normalized_state(ref_db)
    assert seed_after_digest == seed_before_digest
    assert ref_after_digest == ref_before_digest


def test_sandbox_fails_closed_on_forbidden_actions_network_or_unverified_docker(
    tmp_path: Path,
) -> None:
    manifest = build_l0_manifest()
    seed_db = tmp_path / "seed.sqlite3"
    create_transfer_world_snapshot(seed_db)

    # 1. Unregistered raw SQL / shell action is rejected.
    bad_action_plan = CandidatePlan(
        candidate_id="cand-raw-sql",
        action_kind=ToolActionKind.INVENT,
        steps=(PlanStep(action="exec_raw_sql", args={"sql": "DROP TABLE accounts;"}),),
    )
    grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )
    with pytest.raises(SandboxPolicyError):
        run_candidate_isolated(bad_action_plan, manifest, grant, seed_db, tmp_path / "w1")

    # 2. Exceeding max_steps is rejected.
    too_long_plan = CandidatePlan(
        candidate_id="cand-too-many-steps",
        action_kind=ToolActionKind.COMPOSE_WRAP,
        steps=tuple(
            PlanStep(action="get_account_balance", args={"account_id": "alice"}) for _ in range(5)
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

    # 3. Network enabled or unverified WSL2 rootless Docker fails closed.
    _, valid_cand = build_stage0_candidates(default_stage0_task_params())
    net_grant = ExecutionGrant(
        backend=SandboxBackend.CONSTRAINED_INTERPRETER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
        network_enabled=True,
    )
    with pytest.raises(SandboxPolicyError):
        run_candidate_isolated(valid_cand, manifest, net_grant, seed_db, tmp_path / "w3")

    docker_grant = ExecutionGrant(
        backend=SandboxBackend.WSL2_ROOTLESS_DOCKER,
        allowed_actions=L0_ACTION_NAMES,
        allowed_write_tables=TRANSFER_ALLOWED_TABLES,
    )
    with pytest.raises(SandboxPolicyError):
        run_candidate_isolated(valid_cand, manifest, docker_grant, seed_db, tmp_path / "w4")
