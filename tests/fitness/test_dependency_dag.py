"""Architecture Fitness Test 1: AST-enforced star Allowlist Dependency DAG & spec presence."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "primitiveforge"

ALLOWED_DEPS: dict[str, set[str]] = {
    "domain": set(),
    "ledger": {"domain"},
    "world": {"domain"},
    "sandbox": {"domain"},
    "router": {"domain"},
    "gate": {"domain"},
    "loop": {"domain"},
    "adapters": {"domain"},
    "seeds": {"domain"},
    "cli": {
        "domain",
        "ledger",
        "world",
        "sandbox",
        "router",
        "gate",
        "loop",
        "adapters",
        "seeds",
    },
}

FORBIDDEN_DOMAIN_STDLIB = {
    "os",
    "pathlib",
    "sqlite3",
    "subprocess",
    "socket",
    "urllib",
    "http",
    "time",
    "datetime",
    "random",
    "io",
    "sys",
    "tempfile",
    "shutil",
}

FORBIDDEN_DYNAMIC_CALLS = {"__import__", "eval", "exec", "compile"}


def _module_bucket(py_file: Path) -> str:
    rel = py_file.relative_to(SRC_ROOT)
    if len(rel.parts) == 1:
        return rel.stem  # e.g., cli or __init__
    return rel.parts[0]


def _extract_imported_roots(tree: ast.AST, py_file: Path) -> tuple[set[str], set[str]]:
    """Return (internal_primitiveforge_buckets, top_level_external_or_stdlib_names)."""
    internal: set[str] = set()
    external: set[str] = set()
    current_bucket = _module_bucket(py_file)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "primitiveforge":
                    if len(parts) > 1:
                        internal.add(parts[1])
                else:
                    external.add(parts[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                # Relative import inside primitiveforge
                if node.module:
                    top = node.module.split(".")[0]
                    if node.level == 1 and current_bucket in ALLOWED_DEPS:
                        internal.add(current_bucket)
                    else:
                        internal.add(top)
                else:
                    internal.add(current_bucket)
            elif node.module:
                parts = node.module.split(".")
                if parts[0] == "primitiveforge":
                    if len(parts) > 1:
                        internal.add(parts[1])
                else:
                    external.add(parts[0])
    return internal, external


def test_allowlist_dependency_dag_and_zero_dynamic_bypass() -> None:
    violations: list[str] = []
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        bucket = _module_bucket(py_file)
        if bucket == "__init__":
            continue
        assert bucket in ALLOWED_DEPS, f"Unregistered module bucket in src/: {bucket}"

        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        internal, external = _extract_imported_roots(tree, py_file)
        allowed = ALLOWED_DEPS[bucket] | {bucket}

        for dep in sorted(internal - allowed):
            violations.append(f"{py_file.relative_to(REPO_ROOT)} illegally imports '{dep}'")

        if "importlib" in external:
            violations.append(f"{py_file.relative_to(REPO_ROOT)} imports forbidden 'importlib'")

        if bucket == "domain":
            bad_io = sorted(external & FORBIDDEN_DOMAIN_STDLIB)
            if bad_io:
                violations.append(
                    f"domain module {py_file.relative_to(REPO_ROOT)} imports forbidden I/O: {bad_io}"
                )

        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in FORBIDDEN_DYNAMIC_CALLS:
                    violations.append(
                        f"{py_file.relative_to(REPO_ROOT)} uses forbidden dynamic call '{node.func.id}'"
                    )

    assert not violations, "Dependency DAG violations:\n" + "\n".join(violations)


def test_spec_as_architecture_documents_and_adrs_exist() -> None:
    required = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "docs" / "architecture" / "00-overview.md",
        REPO_ROOT / "docs" / "collaboration" / "golden-path.md",
        REPO_ROOT / "docs" / "signals.md",
    ]
    for path in required:
        assert path.exists(), f"Missing required spec document: {path}"

    adr_dir = REPO_ROOT / "docs" / "adr"
    adrs = sorted(p.name for p in adr_dir.glob("ADR-*.md"))
    for idx in range(1, 9):
        prefix = f"ADR-{idx:03d}-"
        assert any(name.startswith(prefix) for name in adrs), f"Missing {prefix}*.md in docs/adr/"
