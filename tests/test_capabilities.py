"""Contract tests for Capabilities + the Modal constants."""

from __future__ import annotations

from hwsched.constants import (
    MODAL_MAX_CONTAINER_CONCURRENCY,
    MODAL_MAX_GPU_CONCURRENCY,
    modal_capabilities,
)
from hwsched.spec import Capabilities


def test_modal_capabilities_shape():
    caps = modal_capabilities()
    assert isinstance(caps, Capabilities)
    assert caps.max_gpu_concurrency == MODAL_MAX_GPU_CONCURRENCY == 10
    assert caps.max_container_concurrency == MODAL_MAX_CONTAINER_CONCURRENCY == 100
    assert caps.map_max_concurrent == 1000
    assert caps.max_total_inputs == 25_000
    # cheapest GPU is the T4
    assert caps.gpu_ladder()[0].name == "T4"


def test_gpu_lookup_is_case_insensitive():
    caps = modal_capabilities()
    assert caps.gpu_by_name("t4").mem_gb == 16
    assert caps.gpu_by_name("A100-80GB").usd_per_s == 0.000694


def test_smallest_gpu_fitting_picks_cheapest_that_fits():
    caps = modal_capabilities()
    # need 20 GB -> T4 (16) too small, L4 (24) is the cheapest that fits
    assert caps.smallest_gpu_fitting(20).name == "L4"
    # need 8 GB -> T4 fits
    assert caps.smallest_gpu_fitting(8).name == "T4"
    # absurdly large -> None
    assert caps.smallest_gpu_fitting(10_000) is None


def test_cheaper_gpu_than_walks_down_the_ladder():
    caps = modal_capabilities()
    cheaper = caps.cheaper_gpu_than("A100-80GB", mem_gb_needed=16)
    assert cheaper is not None
    assert cheaper.usd_per_s < caps.gpu_by_name("A100-80GB").usd_per_s


def test_cost_multiplier_defaults_to_base_rate():
    caps = modal_capabilities()
    # default execution: preemptible, no region pin -> 1.0
    assert caps.cost_multiplier(preemptible=True, region=None) == 1.0
    # non-preemptible -> 3x
    assert caps.cost_multiplier(preemptible=False, region=None) == 3.0
    # region pin (unlisted) -> default 1.75x, and it stacks
    assert caps.cost_multiplier(preemptible=True, region="us-west") == 1.75
    assert caps.cost_multiplier(preemptible=False, region="us-west") == 3.0 * 1.75
