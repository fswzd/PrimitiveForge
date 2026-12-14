"""Exercise the actual subprocess boundary, including both copies and zero-write replay."""

from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from primitiveforge.adapters.replay import build_evolved_manifest
from primitiveforge.cli import evaluate_candidate_pair, evaluate_target_manifest_four_tier
from primitiveforge.domain import business as b
from primitiveforge.domain.contracts import (
    CandidatePlan,
    ExecutionGrant,
    PlanStep,
    SandboxBackend,
    ToolActionKind,
    deep_thaw,
)
from primitiveforge.gate.verify import (
    check_independent_business_properties,
    validate_blind_disclosure_v2,
)
from primitiveforge.loop.graph import analyze_eco_drift, build_graph_view
from primitiveforge.loop.run import compile_task_card, TaskCompilationError
from primitiveforge.router.select import select_tools
from primitiveforge.sandbox.interpreter import REGISTERED_ACTIONS, run_candidate_isolated
from primitiveforge.seeds import benchmark_suite as suite, transfer_world as seeds
from primitiveforge.world import snapshots as world


@pytest.fixture
def fixture(tmp_path):
    path = tmp_path / "seed.db"
    return path, world.create_transfer_world_snapshot(path)


def grant(manifest):
    return ExecutionGrant(
        SandboxBackend.CONSTRAINED_INTERPRETER,
        tuple(t.tool_id for t in manifest.tools),
        seeds.ALL_ALLOWED_TABLES,
        eco_version=manifest.eco_version,
    )


def strong(task):
    return suite.build_strong_iptc_l0_plan_for_family(task.family, task.params)


def pair(db, task, plan, manifest, root):
    return evaluate_candidate_pair(
        manifest=manifest,
        task=task,
        candidate=plan,
        grant=grant(manifest),
        seed_db_path=db,
        work_root=root,
    )


def public(tool, task):
    return CandidatePlan("entry", tool.action_kind, (PlanStep(tool.tool_id, task.params),), tool)


@pytest.mark.parametrize("family", list(b.FIELDS))
def test_strong_and_compose(fixture, family):
    db, digest = fixture
    base = seeds.build_l0_manifest()
    main, reg, *_ = [t for t in suite.build_dev_benchmark_tasks(digest) if t.family == family]
    actual, oracle, verdict = pair(db, main, strong(main), base, db.parent)
    assert actual.ok and oracle.ok and verdict.passed and verdict.idempotency_checked, (
        verdict.reasons
    )
    dirty = suite.build_dirty_candidate_for_family(family, main.params)
    dirty_obs, _, dirty_verdict = pair(db, main, dirty, base, db.parent)
    assert dirty_obs.ok and not dirty_verdict.passed
    tool = suite.build_valid_compose_tool_for_family(family)
    target = build_evolved_manifest(base, tool)
    holdouts = [
        (t.task_id, t, public(tool, t))
        for t in suite.build_holdout_benchmark_tasks(digest)
        if t.family == family
    ]
    _, _, v = evaluate_target_manifest_four_tier(
        parent_manifest=base,
        expected_epoch=1,
        target_manifest=target,
        candidate=public(tool, main),
        public_entry_tool_id=tool.tool_id,
        primary_task=main,
        holdout_tasks=holdouts,
        regression_tasks=[(reg.task_id, reg, public(tool, reg), strong(reg))],
        grant=grant(target),
        seed_db_path=db,
        work_root=db.parent / "g",
    )
    assert v.passed and v.tier_results == dict(L1=True, L2=True, L3=True, L4=True), v.reasons


@pytest.mark.parametrize(
    "family,change,table,field,code",
    [
        (b.INVENTORY, dict(qty=1), "inventory_items", "available_qty", "INSUFFICIENT_INVENTORY"),
        (b.COUPON, dict(gross_cents=1701), "coupons", "uses_count", "COUPON_NOT_REDEEMED"),
        (b.SHIPMENT, dict(carrier_id="carrier2"), "shipments", "comp_status", "INVALID_INPUT"),
        (b.SUBSCRIPTION, dict(reason_code="PRICE"), "subscriptions", "status", "INVALID_INPUT"),
    ],
)
def test_trap_and_conflict(fixture, family, change, table, field, code):
    db, digest = fixture
    base = seeds.build_l0_manifest()
    task = next(t for t in suite.build_dev_benchmark_tasks(digest) if t.family == family)
    naive = suite.build_naive_l0_plan_for_family(family, task.params)
    bad, _, v = pair(db, task, naive, base, db.parent)
    assert not v.passed and not bad.ok and not bad.mutated_tables and bad.diagnostic.code == code
    plan = strong(task)
    actual, oracle, v = pair(db, task, plan, base, db.parent)
    assert v.passed, v.reasons
    for obs in (actual, oracle):
        state = deep_thaw(obs.normalized_state)
        state[table][-1][field] = "corrupted"
        assert check_independent_business_properties(task, replace(obs, normalized_state=state))
        assert check_independent_business_properties(
            task, replace(obs, normalized_state=obs.before_state)
        )
    settled = db.parent / f"cand_{plan.candidate_id}_{task.task_id}" / "candidate_copy.sqlite3"
    conflict = replace(
        task, params=dict(task.params, **change), initial_snapshot_digest=actual.state_digest
    )
    a, r, v = pair(settled, conflict, strong(conflict), base, db.parent / "again")
    assert v.passed, v.reasons
    for obs in (a, r):
        assert obs.error_type == "ConflictError" and obs.write_count == 0 and not obs.mutated_tables
    assert a.diagnostic.code == "INTENT_CONFLICT"


def test_rollback(fixture):
    db, digest = fixture
    task = next(t for t in suite.build_dev_benchmark_tasks(digest) if t.family == b.COUPON)
    task = replace(task, params=dict(task.params, gross_cents=99999))
    a, r, _ = pair(db, task, strong(task), seeds.build_l0_manifest(), db.parent)
    assert a.error_type == r.error_type == "InsufficientFundsError"
    assert a.write_count > 0 and a.state_digest == r.state_digest == digest


def test_catalog_and_router():
    m = seeds.build_l0_manifest()
    ids = {t.tool_id for t in m.tools}
    assert len(ids) == 16 and ids == set(seeds.L0_ACTION_NAMES) == REGISTERED_ACTIONS - {
        "fake_settled_noop"
    }
    assert set(world.ALL_WORLD_TABLES) == set(seeds.ALL_ALLOWED_TABLES) | {"fx_rates"}
    for goal in b.GOALS.values():
        _, decision = select_tools(m, goal, slot_limit=8)
        assert len(decision.selected_tool_ids) == 8 and set(decision.candidate_tool_ids) == ids
        for order in (m.tools[::-1], m.tools[3:] + m.tools[:3]):
            changed = replace(
                m, tools=tuple(replace(t, action_kind=ToolActionKind.COMPOSE_WRAP) for t in order)
            )
            _, other = select_tools(changed, goal, slot_limit=8)
            assert decision.selected_tool_ids == other.selected_tool_ids


def test_drift(fixture):
    db, digest = fixture
    versions = [
        fn(digest)
        for fn in (
            world.build_eco_v1_snapshot,
            world.build_eco_v2_snapshot,
            world.build_eco_v3_snapshot,
        )
    ]
    traces = suite.build_six_family_dev_traces()
    assert all(t.split == "dev" for t in traces)
    assert {tpl["family"] for tpl in suite.build_six_family_gap_templates()} == set(b.FIELDS)
    for old, new, ops, families in [
        (versions[0], versions[1], {"post_transfer"}, (b.TRANSFER,)),
        (
            versions[1],
            versions[2],
            {
                "check_fulfillment_intent",
                "reserve_and_fulfill_stock",
                "cancel_subscription_with_refund",
            },
            (b.INVENTORY, b.SUBSCRIPTION),
        ),
    ]:
        m = seeds.build_l0_manifest(old.eco_version, old.digest)
        assert (
            set(old.operation_fingerprints)
            == set(new.operation_fingerprints)
            == set(seeds.L0_ACTION_NAMES)
        )
        for family in b.FIELDS:
            m = build_evolved_manifest(
                m, suite.build_valid_compose_tool_for_family(family, old.eco_version)
            )
        graph = build_graph_view(traces, m, cutoff="2026-12-12T00:00:00Z")
        impact = analyze_eco_drift(old, new, m, graph)
        assert set(impact.changed_ops) == ops
        assert set(impact.blocked_tools) == ops | {
            suite.build_valid_compose_tool_for_family(f).tool_id for f in families
        }
        for family in families:
            task = next(
                t
                for t in suite.build_dev_benchmark_tasks(digest, new.eco_version)
                if t.family == family
            )
            tool = suite.build_valid_compose_tool_for_family(family, new.eco_version)
            repaired = build_evolved_manifest(
                seeds.build_l0_manifest(new.eco_version, new.digest), tool
            )
            a, _, v = pair(db, task, public(tool, task), repaired, db.parent)
            assert a.ok and v.passed, v.reasons
            with pytest.raises(TaskCompilationError):
                compile_task_card(
                    task_id="invalid",
                    family=family,
                    params=task.params,
                    initial_snapshot_digest=digest,
                    protocol_version=m.protocol_version,
                    seed=1,
                    eco_version=old.eco_version,
                )


def test_splits_and_disclosure(fixture):
    db, digest = fixture
    base = seeds.build_l0_manifest()
    frozen = base
    tools = {f: suite.build_valid_compose_tool_for_family(f) for f in b.FIELDS}
    for tool in tools.values():
        frozen = build_evolved_manifest(frozen, tool)
    dev = suite.build_dev_benchmark_tasks(digest)
    hold = suite.build_holdout_benchmark_tasks(digest)
    blind, seal = suite.build_sealed_blind_60_tasks(digest)
    assert dev == suite.build_dev_benchmark_tasks(digest)
    assert hold == suite.build_holdout_benchmark_tasks(digest)
    assert (blind, seal) == suite.build_sealed_blind_60_tasks(digest)
    for tasks, n in ((dev, 6), (hold, 3), (blind, 10)):
        assert Counter(t.family for t in tasks) == {f: n for f in b.FIELDS}
    assert len({t.task_id for t in dev + hold + blind}) == 114
    assert len({t.params[b.FIELDS[t.family][0]] for t in dev + hold + blind}) == 114
    passed = Counter()
    with TemporaryDirectory(dir=db.parent) as root:
        for task in blind:
            for manifest, plan in (
                (base, strong(task)),
                (frozen, public(tools[task.family], task)),
            ):
                a, r, v = pair(db, task, plan, manifest, Path(root))
                if not (a.ok and r.ok and v.passed and v.idempotency_checked):
                    pytest.fail("sealed evaluation failed", pytrace=False)
            passed[task.family] += 1
    summary = dict(
        schema_version="pf-blind-v2",
        eval_split="blind",
        frozen_manifest_digest=frozen.digest,
        baseline_manifest_digest=base.digest,
        total_tasks=len(blind),
        both_pass=sum(passed.values()),
        both_fail=0,
        baseline_fail_candidate_pass=0,
        baseline_pass_candidate_fail=0,
        pass_to_fail_count=0,
        net_gain=0.0,
        exact_mcnemar_p=1.0,
        strata=[dict(name=f, n=n, both_pass=n, both_fail=0, b=0, c=0) for f, n in passed.items()],
    )
    assert validate_blind_disclosure_v2(summary) == []


def test_redemption_without_payment_binds_full_intent(fixture):
    db, _ = fixture
    base = seeds.build_l0_manifest()
    task = next(t for t in suite.build_dev_benchmark_tasks("dev") if t.family == b.COUPON)

    def redeem(**overrides):
        step = PlanStep("validate_and_redeem_coupon", dict(task.params, **overrides))
        return run_candidate_isolated(
            CandidatePlan("redeem", ToolActionKind.L0_SEED, (step,)),
            base,
            grant(base),
            db,
            db.parent,
        )

    first = redeem()
    assert first["ok"] and first["write_count"] == 2
    digest = world.observe_normalized_state(db)[1]
    again = redeem()
    assert again["write_count"] == 0 and first["return_value"] == again["return_value"]
    for change in (dict(merchant_id="shop2"), dict(gross_cents=1600), dict(coupon_code="RATE15")):
        result = redeem(**change)
        assert result["error_type"] == "ConflictError" and result["write_count"] == 0
    assert world.observe_normalized_state(db)[1] == digest
    task = replace(task, initial_snapshot_digest=digest)
    a, r, v = pair(db, task, strong(task), base, db.parent)
    assert a.ok and r.ok and v.passed and "coupons" not in a.mutated_tables


@pytest.mark.parametrize("family", [b.INVENTORY, b.SUBSCRIPTION])
def test_v3_rejects_flat_inputs(fixture, family):
    db, digest = fixture
    m = seeds.build_l0_manifest("eco-v3")
    task = next(t for t in suite.build_dev_benchmark_tasks(digest, "eco-v2") if t.family == family)
    result = run_candidate_isolated(strong(task), m, grant(m), db, db.parent)
    assert result["error_type"] == "ValueError"
    assert result["diagnostic"]["code"] == "ECO_SCHEMA_MISMATCH"
    assert result["write_count"] == 0 and world.observe_normalized_state(db)[1] == digest


@pytest.mark.parametrize("version", b.VERSIONS)
def test_compiler_and_catalog_agree(version):
    for task in suite.build_dev_benchmark_tasks("fixture", version):
        compiled = compile_task_card(
            task_id=task.task_id,
            family=task.family,
            params=task.params,
            initial_snapshot_digest="fixture",
            protocol_version=task.protocol_version,
            seed=task.seed,
            eco_version=version,
        )
        assert task == compiled and task.family not in compiled.public_goal
        with pytest.raises(TaskCompilationError):
            compile_task_card(
                task_id=task.task_id,
                family=task.family,
                params=dict(task.params, unexpected=True),
                initial_snapshot_digest="fixture",
                protocol_version=task.protocol_version,
                seed=task.seed,
                eco_version=version,
            )
