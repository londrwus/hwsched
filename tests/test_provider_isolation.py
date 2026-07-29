"""Enforce the #1 design principle: nothing outside hwsched/providers/ may import the
Modal SDK (or any other provider SDK). Works without import-linter installed by AST-
scanning the source. Mirrors the import-linter contract in pyproject.toml."""

from __future__ import annotations

import ast
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parent.parent / "hwsched"
PROVIDER_SDKS = {"modal"}


def _module_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_no_provider_sdk_imported_outside_providers():
    offenders: list[str] = []
    for path in PKG_ROOT.rglob("*.py"):
        rel = path.relative_to(PKG_ROOT)
        if rel.parts and rel.parts[0] == "providers":
            continue  # provider adapters are the ONE place allowed to import SDKs
        bad = _module_imports(path) & PROVIDER_SDKS
        if bad:
            offenders.append(f"{rel}: imports {sorted(bad)}")
    assert not offenders, "provider SDK imported outside providers/:\n" + "\n".join(offenders)
