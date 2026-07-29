"""B9: the import-linter provider-isolation contract is live and meaningful.

The runtime AST guard (tests/test_provider_isolation.py) enforces the invariant portably;
this test guards the *static* import-linter contract so it can't silently regress to the
dead state the backlog describes (missing ``include_external_packages`` -> no-op). It
checks the config shape and, when import-linter is installed, runs the contract in-process
(a subprocess would trip a Windows console-encoding quirk in the rich output, unrelated to
the contract result).
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _importlinter_config() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["importlinter"]


def test_contract_config_is_live_and_meaningful():
    cfg = _importlinter_config()
    # Without this the whole contract silently no-ops (the backlog's dead-contract bug).
    assert cfg.get("include_external_packages") is True

    forbidden = [
        c for c in cfg["contracts"]
        if c["type"] == "forbidden" and "modal" in c["forbidden_modules"]
    ]
    assert forbidden, "expected a forbidden-modal contract"
    contract = forbidden[0]
    # Direct-only: tolerate the deliberate lazy get_provider -> providers.modal -> modal
    # chain while still catching any direct `import modal` in the core.
    assert contract.get("allow_indirect_imports") == "true"
    for module in ("hwsched.api", "hwsched.scheduler", "hwsched.cli", "hwsched.cost",
                   "hwsched.budget", "hwsched.store"):
        assert module in contract["source_modules"]


def test_import_linter_contract_is_kept():
    pytest.importorskip("importlinter")
    from importlinter.api import use_cases

    ok = use_cases.lint_imports(cache_dir=None, verbose=False)
    assert ok is True, "provider-isolation contract is broken (see lint-imports output)"
