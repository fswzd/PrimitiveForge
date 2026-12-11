"""Architecture Fitness Test 6: Dual-agent handoff authority & stale-SHA review rejection (ADR-006)."""

from __future__ import annotations

from typing import Any

HIGH_SENSITIVITY_PREFIXES = (
    "AGENTS.md",
    "docs/adr/",
    "tests/fitness/",
    "src/primitiveforge/sandbox/",
    "src/primitiveforge/world/",
    "src/primitiveforge/gate/",
    "src/primitiveforge/ledger/",
    "src/primitiveforge/router/",
    "src/primitiveforge/adapters/",
)


def validate_change_handoff(handoff: dict[str, Any], modified_paths: list[str]) -> list[str]:
    """Enforce Golden Path change authority: single owner, bounded paths, SHA-bound cross-review."""
    errors: list[str] = []
    allowed = tuple(handoff.get("allowed_paths", []))
    for path in modified_paths:
        if not any(path == prefix or path.startswith(prefix) for prefix in allowed):
            errors.append(f"Modified path outside allowed_paths: {path}")

    touches_sensitive = any(
        path == pref or path.startswith(pref)
        for path in modified_paths
        for pref in HIGH_SENSITIVITY_PREFIXES
    )
    if not touches_sensitive:
        return errors

    owner = handoff.get("owner")
    reviewer = handoff.get("reviewer")
    if not reviewer or reviewer == owner:
        errors.append("Sensitive change requires independent cross-model reviewer (no self-review)")

    head_sha = handoff.get("evidence", {}).get("head_sha")
    review = handoff.get("review", {})
    if review.get("reviewed_sha") != head_sha:
        errors.append("Stale review: reviewed_sha does not match evidence.head_sha")

    spec_digest = handoff.get("spec", {}).get("digest")
    if review.get("spec_digest") != spec_digest:
        errors.append("Spec drift: review.spec_digest does not match frozen spec.digest")

    if review.get("blocking_findings"):
        errors.append("Unresolved blocking findings remain in review")

    if handoff.get("human_decision") != "approved":
        errors.append("Human owner approval is required before merge")

    return errors


def _valid_handoff() -> dict[str, Any]:
    return {
        "task": "PF-001",
        "base_sha": "abc1111",
        "spec": {"digest": "spec-digest-v1", "refs": ["AGENTS.md#release", "ADR-001"]},
        "owner": "Antigravity",
        "reviewer": "GPT-6.2-Sol-high",
        "allowed_paths": ["src/primitiveforge/ledger/", "tests/fitness/"],
        "evidence": {"head_sha": "def2222", "ci_run": "pytest -q -> passed"},
        "review": {
            "reviewed_sha": "def2222",
            "spec_digest": "spec-digest-v1",
            "blocking_findings": [],
        },
        "human_decision": "approved",
    }


def test_change_authority_accepts_valid_handoff_and_blocks_violations() -> None:
    modified = ["src/primitiveforge/ledger/sqlite.py", "tests/fitness/test_release_atomicity.py"]
    assert validate_change_handoff(_valid_handoff(), modified) == []

    # 1. Stale SHA review rejected.
    stale_sha = _valid_handoff()
    stale_sha["review"]["reviewed_sha"] = "old0000"
    assert any("Stale review" in e for e in validate_change_handoff(stale_sha, modified))

    # 2. Author self-review rejected.
    self_review = _valid_handoff()
    self_review["reviewer"] = "Antigravity"
    assert any("no self-review" in e for e in validate_change_handoff(self_review, modified))

    # 3. Spec drift rejected.
    drift = _valid_handoff()
    drift["review"]["spec_digest"] = "older-spec"
    assert any("Spec drift" in e for e in validate_change_handoff(drift, modified))

    # 4. Out-of-bounds path modification rejected.
    out_of_bounds = modified + ["src/primitiveforge/world/reference.py"]
    assert any("outside allowed_paths" in e for e in validate_change_handoff(_valid_handoff(), out_of_bounds))
