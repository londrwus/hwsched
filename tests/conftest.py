"""Shared fixtures. The Modal-derived capabilities are the reference caps used across
tests so the whole flow can run without touching Modal."""

from __future__ import annotations

from pathlib import Path

import pytest

from hwsched.config import HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.spec import Capabilities, JobSpec, load_spec_file

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = REPO_ROOT / "examples"


@pytest.fixture
def caps() -> Capabilities:
    return modal_capabilities()


@pytest.fixture
def config() -> HwschedConfig:
    return HwschedConfig.defaults()


@pytest.fixture
def sweep_spec() -> JobSpec:
    spec = load_spec_file(EXAMPLES / "job-sweep.yaml")
    assert isinstance(spec, JobSpec)
    return spec


@pytest.fixture
def montecarlo_spec() -> JobSpec:
    spec = load_spec_file(EXAMPLES / "job-montecarlo.yaml")
    assert isinstance(spec, JobSpec)
    return spec


@pytest.fixture
def train_spec() -> JobSpec:
    spec = load_spec_file(EXAMPLES / "job-train.yaml")
    assert isinstance(spec, JobSpec)
    return spec


@pytest.fixture
def example_files() -> list[Path]:
    return sorted(EXAMPLES.glob("*.yaml"))
