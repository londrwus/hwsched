"""Config loading + env overrides."""

from __future__ import annotations

from hwsched.config import HwschedConfig, load_config
from hwsched.spec import Objective


def test_defaults():
    cfg = HwschedConfig.defaults()
    assert cfg.budget.monthly_usd == 30.0
    assert cfg.budget.reserve_usd == 3.0
    assert cfg.general.objective is Objective.balanced
    assert cfg.planner.target_container_seconds == 60.0


def test_load_from_repo_toml(monkeypatch, tmp_path):
    # loading with no file present anywhere -> defaults
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.budget.monthly_usd == 30.0


def test_env_overrides(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HWSCHED_MONTHLY_USD", "10")
    monkeypatch.setenv("HWSCHED_OBJECTIVE", "min_cost")
    monkeypatch.setenv("HWSCHED_ALLOW_OVERAGE", "true")
    cfg = load_config()
    assert cfg.budget.monthly_usd == 10.0
    assert cfg.general.objective is Objective.min_cost
    assert cfg.budget.allow_overage is True
