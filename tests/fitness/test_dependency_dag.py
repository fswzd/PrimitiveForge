"""Architecture Fitness Test 1: AST star Allowlist DAG, ADR presence, & deep immutability."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from primitiveforge.domain.contracts import (
    DomainValidationError,
    TaskCard,
    ToolActionKind,
    ToolManifest,
    ToolSpec,
    deep_freeze,
    parse_strict_json,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "primitiveforge"

ALLOWED_DEPS: dict[str, set[str]] = {
    "__root__": set(),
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

ALLOWED_DOMAIN_STDLIB = {
    "__future__",
    "dataclasses",
    "enum",
    "hashlib",
    "json",
    "math",
    "types",
    "typing",
}

FORBIDDEN_DYNAMIC_CALLS = {"__import__", "eval", "exec", "compile"}


def _module_parts(py_file: Path, src_root: Path) -> tuple[str, ...]:
    """Return dotted module parts anchored at 'primitiveforge'."""
    rel = py_file.relative_to(src_root)
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        return ("primitiveforge", *parts[:-1])
    parts[-1] = rel.stem
    return ("primitiveforge", *parts)


def _package_parts(py_file: Path, src_root: Path) -> tuple[str, ...]:
    """Return package parts for resolving relative imports."""
    rel = py_file.relative_to(src_root)
    if rel.name == "__init__.py":
        return ("primitiveforge", *rel.parts[:-1])
    return ("primitiveforge", *rel.parts[:-1])


def _module_bucket(py_file: Path, src_root: Path) -> str:
    rel = py_file.relative_to(src_root)
    if len(rel.parts) == 1:
        if rel.name == "__init__.py":
            return "__root__"
        return rel.stem
    return rel.parts[0]


def _extract_imported_roots(
    tree: ast.AST, py_file: Path, src_root: Path
) -> tuple[set[str], set[str], list[str]]:
    internal: set[str] = set()
    external: set[str] = set()
    errors: list[str] = []
    pkg = _package_parts(py_file, src_root)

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
                if node.level - 1 > len(pkg) - 1:
                    errors.append(
                        f"{py_file} has relative import escaping top-level package (level={node.level})"
                    )
                    continue
                base = pkg[: len(pkg) - (node.level - 1)]
                target = base + (tuple(node.module.split(".")) if node.module else ())
                if len(target) >= 2 and target[0] == "primitiveforge":
                    internal.add(target[1])
                elif target == ("primitiveforge",):
                    for alias in node.names:
                        if alias.name == "*":
                            errors.append(f"{py_file} uses wildcard import from root package")
                        else:
                            internal.add(alias.name)
            elif node.module:
                parts = node.module.split(".")
                if parts[0] == "primitiveforge":
                    if len(parts) > 1:
                        internal.add(parts[1])
                    else:
                        for alias in node.names:
                            if alias.name == "*":
                                errors.append(f"{py_file} uses wildcard import from primitiveforge")
                            else:
                                internal.add(alias.name)
                else:
                    external.add(parts[0])
    return internal, external, errors


FORBIDDEN_DYNAMIC_CALLS = {"__import__", "eval", "exec", "compile"}
FORBIDDEN_DYNAMIC_ATTRS = {"__import__", "eval", "exec"}


def _is_forbidden_dynamic_attr(node: ast.Attribute) -> bool:
    if node.attr in FORBIDDEN_DYNAMIC_ATTRS:
        return True
    if node.attr == "compile":
        # Allow stdlib re.compile(...), block builtins.compile / __builtins__.compile
        if isinstance(node.value, ast.Name) and node.value.id == "re":
            return False
        return True
    return False


def _detect_dynamic_bypasses(tree: ast.AST, label: str) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in FORBIDDEN_DYNAMIC_CALLS or alias.name == "builtins":
                    violations.append(
                        f"{label} imports forbidden dynamic symbol '{alias.name}' (NEW-02)"
                    )
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in FORBIDDEN_DYNAMIC_CALLS:
            violations.append(f"{label} references forbidden dynamic builtin '{node.id}'")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and _is_forbidden_dynamic_attr(node.func):
                violations.append(f"{label} uses forbidden dynamic attribute call '.{node.func.attr}'")
            elif isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2:
                attr_arg = node.args[1]
                if isinstance(attr_arg, ast.Constant) and attr_arg.value in FORBIDDEN_DYNAMIC_CALLS:
                    violations.append(
                        f"{label} uses getattr dynamic bypass for '{attr_arg.value}'"
                    )
        elif isinstance(node, ast.Attribute) and _is_forbidden_dynamic_attr(node):
            violations.append(f"{label} accesses forbidden dynamic attribute '.{node.attr}'")
    return violations


def audit_dependency_tree(src_root: Path) -> list[str]:
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        bucket = _module_bucket(py_file, src_root)
        label = str(py_file.relative_to(src_root.parent))
        if bucket not in ALLOWED_DEPS:
            violations.append(f"Unregistered module bucket in src/: {bucket} ({label})")
            continue

        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        internal, external, rel_errors = _extract_imported_roots(tree, py_file, src_root)
        violations.extend(rel_errors)

        allowed = ALLOWED_DEPS[bucket] | ({bucket} if bucket != "__root__" else set())
        for dep in sorted(internal - allowed):
            violations.append(f"{label} illegally imports '{dep}'")

        if "importlib" in external:
            violations.append(f"{label} imports forbidden 'importlib'")
        if "builtins" in external:
            violations.append(f"{label} imports forbidden 'builtins' (NEW-02)")

        if bucket == "domain":
            disallowed_ext = sorted(external - ALLOWED_DOMAIN_STDLIB)
            if disallowed_ext:
                violations.append(
                    f"domain module {label} imports non-allowlisted stdlib: {disallowed_ext}"
                )

        violations.extend(_detect_dynamic_bypasses(tree, label))
    return violations


def test_allowlist_dependency_dag_and_strict_domain_purity() -> None:
    violations = audit_dependency_tree(SRC_ROOT)
    assert not violations, "Dependency DAG violations:\n" + "\n".join(violations)


def test_dependency_dag_checker_catches_illegal_relative_root_and_dynamic_bypasses(
    tmp_path: Path,
) -> None:
    fake_src = tmp_path / "src" / "primitiveforge"
    (fake_src / "domain").mkdir(parents=True)
    (fake_src / "gate" / "sub").mkdir(parents=True)
    (fake_src / "router").mkdir(parents=True)
    (fake_src / "world").mkdir(parents=True)

    # 1. Root __init__.py importing cli illegally
    (fake_src / "__init__.py").write_text("from . import cli\n", encoding="utf-8")
    # 2. domain importing ledger via `from primitiveforge import ledger`
    (fake_src / "domain" / "bad.py").write_text("from primitiveforge import ledger\n", encoding="utf-8")
    # 3. nested gate/sub importing ..ledger via relative import
    (fake_src / "gate" / "sub" / "bad.py").write_text("from ...ledger import sqlite\n", encoding="utf-8")
    # 4. router importing importlib
    (fake_src / "router" / "bad.py").write_text("import importlib\n", encoding="utf-8")
    # 5. world using getattr(__builtins__, "__import__") bypass
    (fake_src / "world" / "bad.py").write_text(
        'fn = getattr(__builtins__, "__import__")\n', encoding="utf-8"
    )
    # 6. P1-10: aliased dynamic builtin `f = __import__; f(...)`
    (fake_src / "world" / "bad_alias.py").write_text(
        'f = __import__\nf("primitiveforge.ledger")\n', encoding="utf-8"
    )
    # 7. NEW-02: import-aliased dynamic builtin `from builtins import __import__ as f`
    (fake_src / "world" / "bad_from_builtins.py").write_text(
        'from builtins import __import__ as f\nf("primitiveforge.ledger")\n', encoding="utf-8"
    )

    violations = audit_dependency_tree(fake_src)
    joined = "\n".join(violations)
    assert "illegally imports 'cli'" in joined
    assert "illegally imports 'ledger'" in joined
    assert "imports forbidden 'importlib'" in joined
    assert "imports forbidden 'builtins'" in joined
    assert "imports forbidden dynamic symbol '__import__'" in joined
    assert "getattr dynamic bypass for '__import__'" in joined
    assert "references forbidden dynamic builtin '__import__'" in joined
    assert len(violations) >= 8

    # NEW-02 isolated check: standalone `import builtins` (without from-import) MUST be caught on its own!
    iso_src = tmp_path / "iso_builtins" / "primitiveforge"
    (iso_src / "world").mkdir(parents=True)
    (iso_src / "world" / "only_builtins.py").write_text("import builtins\n", encoding="utf-8")
    iso_violations = audit_dependency_tree(iso_src)
    assert any("imports forbidden 'builtins'" in v for v in iso_violations)


def test_spec_as_architecture_documents_and_all_eleven_adrs_exist() -> None:
    required = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "docs" / "architecture" / "00-overview.md",
        REPO_ROOT / "docs" / "architecture" / "01-frontier-fusion-design.md",
        REPO_ROOT / "docs" / "architecture" / "02-build-manual.md",
        REPO_ROOT / "docs" / "collaboration" / "golden-path.md",
        REPO_ROOT / "docs" / "signals.md",
    ]
    for path in required:
        assert path.exists(), f"Missing required spec document: {path}"

    adr_dir = REPO_ROOT / "docs" / "adr"
    adrs = sorted(p.name for p in adr_dir.glob("ADR-*.md"))
    for idx in range(1, 12):
        prefix = f"ADR-{idx:03d}-"
        assert any(name.startswith(prefix) for name in adrs), f"Missing {prefix}*.md in docs/adr/"


def test_domain_deep_immutability_and_strict_json_validation() -> None:
    raw_schema: dict[str, object] = {"type": "object", "nested": {"flags": ["a", "b"]}}
    tool = ToolSpec(
        tool_id="demo_tool",
        version="1.0.0",
        action_kind=ToolActionKind.L0_SEED,
        description="desc",
        applicable_when="always",
        exclude_when="never",
        schema=raw_schema,
        allowed_tables=("accounts",),
    )
    manifest = ToolManifest(
        generation=0,
        parent_digest=None,
        router_slots=8,
        protocol_version="pf-v2",
        tools=(tool,),
    )
    orig_digest = manifest.digest

    # Mutating source dict or exported dict MUST NOT affect frozen manifest digest!
    raw_schema["nested"] = {"flags": ["TAMPERED"]}
    exported = manifest.to_dict()
    exported["tools"][0]["schema"]["nested"]["flags"].append("MUTATED")
    assert manifest.digest == orig_digest

    with pytest.raises(TypeError):
        tool.schema["type"] = "tampered"  # type: ignore[index]

    raw_params = {"money": {"minor": 100, "currency": "USD"}}
    card = TaskCard(
        task_id="t1",
        family="transfer_with_refund_reconcile",
        params=raw_params,
        initial_snapshot_digest="snap",
        allowed_write_tables=("accounts",),
        protocol_version="pf-v2",
        seed=1,
    )
    card_digest = card.digest
    raw_params["money"]["minor"] = 999999
    assert card.digest == card_digest

    # Non-finite floats, duplicate JSON keys, and unknown ToolManifest/ToolSpec fields MUST fail closed.
    with pytest.raises(DomainValidationError):
        deep_freeze({"bad": float("nan")})
    with pytest.raises(DomainValidationError):
        deep_freeze({"bad": float("inf")})
    with pytest.raises(DomainValidationError):
        parse_strict_json('{"a": 1, "a": 2}')
    with pytest.raises(DomainValidationError):
        parse_strict_json('{"a": NaN}')
    bad_manifest_dict = manifest.to_dict()
    bad_manifest_dict["extra_smuggled_field"] = True
    with pytest.raises(DomainValidationError):
        ToolManifest.from_dict(bad_manifest_dict)
    bad_tool_dict = tool.to_dict()
    bad_tool_dict["extra_tool_field"] = "injected"
    with pytest.raises(DomainValidationError):
        ToolSpec.from_dict(bad_tool_dict)
