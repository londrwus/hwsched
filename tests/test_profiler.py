"""Profiler tests -- Stage 0 (docs/03). Imports only the frozen contract + the
profiler module so it runs standalone while sibling leaf modules are half-built."""

from __future__ import annotations

from pathlib import Path

import pytest

from hwsched.config import HwschedConfig
from hwsched.profiler.profiler import build_signals, parse_imports
from hwsched.spec import DataHints, HistorySignals, JobSpec, ResourceOverrides, Signals
from hwsched.spec.enums import Device, Objective, Precision, WorkloadType


# --------------------------------------------------------------------------- #
# helpers / fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture
def config() -> HwschedConfig:
    return HwschedConfig.defaults()


def _spec(**overrides) -> JobSpec:
    """A minimal valid JobSpec with sane defaults, overridable per test."""
    base = {
        "name": "job",
        "entrypoint": "pkg.mod:run",
        "workload": WorkloadType.param_sweep,
    }
    base.update(overrides)
    return JobSpec(**base)


class StubHistory:
    """A tiny HistoryStore: records the signature and returns fixed stats."""

    def __init__(self, signals: HistorySignals) -> None:
        self._signals = signals
        self.seen: list[str] = []

    def lookup_history(self, signature: str) -> HistorySignals:
        self.seen.append(signature)
        return self._signals


# --------------------------------------------------------------------------- #
# parse_imports
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import torch", {"torch"}),
        ("import a.b.c", {"a"}),
        ("import numpy as np\nimport pandas as pd", {"numpy", "pandas"}),
        ("from c.d import e", {"c"}),
        ("from vectorbt import Portfolio", {"vectorbt"}),
        ("from . import sibling", set()),  # relative -> no top-level name
        ("from .foo import bar", set()),
        ("from ..pkg import y", set()),
        ("import os, sys\nfrom xgboost import XGBRegressor", {"os", "sys", "xgboost"}),
        ("def broken(:\n  pass", set()),  # syntax error -> empty, never raises
        ("", set()),
        ("x = 1  # no imports", set()),
    ],
)
def test_parse_imports(source: str, expected: set[str]) -> None:
    assert parse_imports(source) == expected


def test_parse_imports_finds_nested_imports() -> None:
    source = "def f():\n    import cupy\n    return cupy\n"
    assert parse_imports(source) == {"cupy"}


# --------------------------------------------------------------------------- #
# declared signals
# --------------------------------------------------------------------------- #
def test_declared_copies_spec_fields(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(
        workload=WorkloadType.vectorized_backtest,
        framework="pandas",
        precision=Precision.fp16,
        data=DataHints(size_gb=4.0, rows=1_000_000, source="volume://x/y"),
        resources=ResourceOverrides(memory_gb=8.0),
        objective=Objective.min_cost,
        deadline="1h",
        timeout="30m",
        budget={"max_usd": 2.5},
        preemptible=True,
        region="us-east",
        retries=1,
    )
    sig = build_signals(spec, config, project_root=tmp_path)
    d = sig.declared
    assert d.workload is WorkloadType.vectorized_backtest
    assert d.framework == "pandas"
    assert d.precision is Precision.fp16
    assert d.data_size_gb == 4.0
    assert d.data_rows == 1_000_000
    assert d.objective is Objective.min_cost
    assert d.deadline_s == 3600
    assert d.timeout_s == 1800
    assert d.budget_max_usd == 2.5
    assert d.preemptible is True
    assert d.region == "us-east"
    assert d.retries == 1
    assert d.overrides.memory_gb == 8.0


def test_objective_falls_back_to_config_default(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(objective=None)
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.declared.objective is config.general.objective  # balanced


# --------------------------------------------------------------------------- #
# static: framework classification & device hint
# --------------------------------------------------------------------------- #
def test_declared_gpu_framework_sets_device_hint(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(workload=WorkloadType.ml_train_dnn, framework="pytorch")
    sig = build_signals(spec, config, project_root=tmp_path)
    assert "pytorch" in sig.static.gpu_frameworks
    assert sig.static.device_hint is Device.gpu


def test_import_torch_from_entrypoint(config: HwschedConfig, tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("import torch\nimport numpy as np\n", encoding="utf-8")
    spec = _spec(entrypoint="mod:func", workload=WorkloadType.ml_train_dnn)
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.entrypoint_resolved is True
    assert "torch" in sig.static.gpu_frameworks
    assert "numpy" in sig.static.cpu_frameworks
    assert sig.static.device_hint is Device.gpu


def test_entrypoint_dotted_module_resolves_to_file(config: HwschedConfig, tmp_path: Path) -> None:
    pkg = tmp_path / "strategies"
    pkg.mkdir()
    (pkg / "sma.py").write_text("import jax\n", encoding="utf-8")
    spec = _spec(entrypoint="strategies.sma:run", workload=WorkloadType.ml_train_dnn)
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.entrypoint_resolved is True
    assert "jax" in sig.static.gpu_frameworks


def test_entrypoint_package_init_resolves(config: HwschedConfig, tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("import cupy\n", encoding="utf-8")
    spec = _spec(entrypoint="pkg:func")
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.entrypoint_resolved is True
    assert "cupy" in sig.static.gpu_frameworks


def test_entrypoint_py_path(config: HwschedConfig, tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "run.py").write_text("from lightgbm import LGBMRegressor\n", encoding="utf-8")
    spec = _spec(entrypoint="scripts/run.py:main", workload=WorkloadType.ml_train_trees)
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.entrypoint_resolved is True
    assert "lightgbm" in sig.static.tree_frameworks
    # tree libraries are CPU-first: no GPU device hint from imports alone
    assert sig.static.device_hint is None


def test_missing_entrypoint_not_resolved_with_note(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(entrypoint="does.not.exist:fn")
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.entrypoint_resolved is False
    assert any("entrypoint source not found" in n for n in sig.static.notes)


def test_syntax_error_in_entrypoint_still_resolves(config: HwschedConfig, tmp_path: Path) -> None:
    # File exists and is read (resolved), but unparsable -> no imports, no crash.
    (tmp_path / "bad.py").write_text("def broken(:\n", encoding="utf-8")
    spec = _spec(entrypoint="bad:fn")
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.entrypoint_resolved is True
    assert sig.static.gpu_frameworks == []


# --------------------------------------------------------------------------- #
# static: fan-out shape
# --------------------------------------------------------------------------- #
def test_param_sweep_is_cpu_map_with_grid_product(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(
        entrypoint="strategies.sma:run",
        workload=WorkloadType.param_sweep,
        framework="vectorbt",
        params={"fast": [5, 10, 20], "slow": [50, 100, 200], "symbol": ["BTC", "ETH"]},
    )
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.device_hint is None  # no GPU framework
    assert "vectorbt" in sig.static.cpu_frameworks
    assert sig.static.n_tasks_from_grid == 18  # 3 * 3 * 2
    assert sig.static.parallel_shape == "map"
    assert sig.declared.n_tasks == 18
    assert sig.declared.has_grid is True


def test_n_tasks_only_is_map(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(params={}, n_tasks=5)
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.n_tasks_from_grid == 5
    assert sig.static.parallel_shape == "map"


def test_single_task_is_single_shape(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(workload=WorkloadType.ml_train_dnn, params={})
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.n_tasks_from_grid is None
    assert sig.static.parallel_shape == "single"
    assert sig.declared.has_grid is False


# --------------------------------------------------------------------------- #
# static: measured data size (docs/08 D6)
# --------------------------------------------------------------------------- #
def test_measured_size_from_local_file(config: HwschedConfig, tmp_path: Path) -> None:
    (tmp_path / "data.bin").write_bytes(b"x" * 2000)
    spec = _spec(data=DataHints(source="data.bin"))  # plain relative path
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.measured_size_gb == pytest.approx(2000 / 1e9)
    assert not any("data path not found" in n for n in sig.static.notes)


def test_measured_size_sums_directory(config: HwschedConfig, tmp_path: Path) -> None:
    d = tmp_path / "dataset"
    d.mkdir()
    (d / "a.parquet").write_bytes(b"a" * 1000)
    (d / "b.parquet").write_bytes(b"b" * 2000)
    spec = _spec(data=DataHints(source="local://dataset"))
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.measured_size_gb == pytest.approx(3000 / 1e9)
    # measured size wins over the declared hint
    assert sig.effective_size_gb == pytest.approx(3000 / 1e9)


def test_missing_data_path_records_note_no_raise(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(data=DataHints(source="local://does/not/exist.parquet"))
    sig = build_signals(spec, config, project_root=tmp_path)  # must not raise
    assert sig.static.measured_size_gb is None
    assert any("data path not found" in n for n in sig.static.notes)


def test_remote_source_is_not_sized_and_no_note(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(data=DataHints(source="volume://market-data/ohlcv", size_gb=2.0))
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.static.measured_size_gb is None
    assert not any("data path not found" in n for n in sig.static.notes)
    assert sig.effective_size_gb == 2.0  # falls back to the declared hint


# --------------------------------------------------------------------------- #
# history
# --------------------------------------------------------------------------- #
def test_history_lands_in_signals_and_raises_confidence(
    config: HwschedConfig, tmp_path: Path
) -> None:
    spec = _spec()
    hist = HistorySignals(n_runs=3, p95_peak_mem_mib=2048.0, mean_gpu_util=0.1)
    store = StubHistory(hist)

    without = build_signals(spec, config, project_root=tmp_path)
    with_history = build_signals(spec, config, history=store, project_root=tmp_path)

    assert with_history.history.n_runs == 3
    assert with_history.history.has_data is True
    assert store.seen == [spec.signature()]  # looked up by signature
    # data-driven history term: 3 runs (run_factor 0.5), unknown variance (stability 1.0)
    # -> +0.30 * 0.5 * 1.0 = +0.15
    assert with_history.base_confidence == pytest.approx(without.base_confidence + 0.15)


def test_history_disabled_by_config(tmp_path: Path) -> None:
    cfg = HwschedConfig.model_validate({"planner": {"use_history": False}})
    store = StubHistory(HistorySignals(n_runs=9))
    sig = build_signals(_spec(), cfg, history=store, project_root=tmp_path)
    assert sig.history.n_runs == 0  # store ignored
    assert store.seen == []


# --------------------------------------------------------------------------- #
# base confidence formula
# --------------------------------------------------------------------------- #
def test_confidence_generic_low(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(entrypoint="missing:fn", workload=WorkloadType.generic, framework=None)
    sig = build_signals(spec, config, project_root=tmp_path)
    # 0.5 base, -0.15 generic, nothing else
    assert sig.base_confidence == pytest.approx(0.35)


def test_confidence_known_framework_bonus(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(entrypoint="missing:fn", framework="pandas")
    sig = build_signals(spec, config, project_root=tmp_path)
    # 0.5 base + 0.10 known framework (entrypoint unresolved, no history)
    assert sig.base_confidence == pytest.approx(0.60)


def test_confidence_clamped_to_one(config: HwschedConfig, tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("import torch\n", encoding="utf-8")
    spec = _spec(entrypoint="mod:fn", workload=WorkloadType.ml_train_dnn, framework="torch")
    store = StubHistory(HistorySignals(n_runs=50, duration_cv=0.0))
    sig = build_signals(spec, config, history=store, project_root=tmp_path)
    # 0.5 + 0.2 (resolved) + 0.1 (known) + ~0.28 (many stable runs) -> high, clamped <= 1.0
    assert sig.base_confidence >= 0.95
    assert sig.base_confidence <= 1.0


def test_unknown_framework_no_bonus(config: HwschedConfig, tmp_path: Path) -> None:
    spec = _spec(entrypoint="missing:fn", framework="some_bespoke_lib")
    sig = build_signals(spec, config, project_root=tmp_path)
    assert sig.base_confidence == pytest.approx(0.50)


# --------------------------------------------------------------------------- #
# integration shape
# --------------------------------------------------------------------------- #
def test_returns_signals_object(config: HwschedConfig, tmp_path: Path) -> None:
    sig = build_signals(_spec(), config, project_root=tmp_path)
    assert isinstance(sig, Signals)
    assert 0.0 <= sig.base_confidence <= 1.0
