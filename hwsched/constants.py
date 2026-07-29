"""Modal platform numbers -- the ONE place they live (docs/reference/modal-facts.md).

When Modal changes pricing/limits, update modal-facts.md AND this file together.
Both ``ModalProvider`` and the (realistic) ``FakeProvider`` build their Capabilities
from here so a price change is a one-line edit. Do not quote Modal numbers from memory.

As-of: 2026-07-12 (base rates = default preemptible + no region pin).
"""

from __future__ import annotations

from hwsched.spec.capabilities import Capabilities, GpuSpec

# --- GPU rate card (base $/second), memory, and max GPUs per container. ---
# name, mem_gb, usd_per_s, max_per_container
_MODAL_GPU_ROWS: tuple[tuple[str, float, float, int], ...] = (
    ("T4", 16, 0.000164, 8),
    ("L4", 24, 0.000222, 8),
    ("A10", 24, 0.000306, 4),
    ("L40S", 48, 0.000542, 8),
    ("A100-40GB", 40, 0.000583, 8),
    ("A100-80GB", 80, 0.000694, 8),
    ("RTX PRO 6000", 96, 0.000842, 8),
    ("H100", 80, 0.001097, 8),
    ("H200", 141, 0.001261, 8),
    ("B200", 180, 0.001736, 8),
    ("B300", 288, 0.001972, 8),
)

MODAL_GPUS: list[GpuSpec] = [
    GpuSpec(name=n, mem_gb=m, usd_per_s=p, max_per_container=c)
    for (n, m, p, c) in _MODAL_GPU_ROWS
]

# --- CPU / memory rates ---
MODAL_CPU_USD_PER_CORE_S = 0.0000131
MODAL_MEM_USD_PER_GIB_S = 0.00000222
MODAL_MIN_CPU_CORES = 0.125

# --- Starter plan concurrency caps (workspace-wide) ---
MODAL_MAX_CONTAINER_CONCURRENCY = 100
MODAL_MAX_GPU_CONCURRENCY = 10
MODAL_CRON_LIMIT = 5

# --- Per-function limits (all plans) ---
MODAL_MAP_MAX_CONCURRENT = 1000
MODAL_MAX_PENDING_INPUTS = 2000
MODAL_MAX_PENDING_SPAWN = 1_000_000
MODAL_MAX_TOTAL_INPUTS = 25_000
MODAL_MAX_TIMEOUT_S = 86_400  # 24h

# --- Cost multipliers (conditional; default execution = base rate) ---
MODAL_PREEMPTIBLE_MULTIPLIER = 1.0
MODAL_NON_PREEMPTIBLE_MULTIPLIER = 3.0
MODAL_DEFAULT_REGION_MULTIPLIER = 1.75  # region guide example (us-west); groups can be cheaper
MODAL_REGION_MULTIPLIER: dict[str, float] = {}

# --- Cold start (approx; verify exact numbers) ---
MODAL_CPU_COLD_START_S = 3.0
MODAL_GPU_COLD_START_S = 25.0

MODAL_REGIONS: list[str] = ["us-east", "us-west", "eu", "ap"]


def modal_capabilities() -> Capabilities:
    """Construct the Modal Capabilities object from the constants above."""
    return Capabilities(
        provider="modal",
        gpus=list(MODAL_GPUS),
        cpu_usd_per_core_s=MODAL_CPU_USD_PER_CORE_S,
        mem_usd_per_gib_s=MODAL_MEM_USD_PER_GIB_S,
        min_cpu_cores=MODAL_MIN_CPU_CORES,
        memory_granularity_mib=1,
        max_container_concurrency=MODAL_MAX_CONTAINER_CONCURRENCY,
        max_gpu_concurrency=MODAL_MAX_GPU_CONCURRENCY,
        map_max_concurrent=MODAL_MAP_MAX_CONCURRENT,
        max_pending_inputs=MODAL_MAX_PENDING_INPUTS,
        max_pending_spawn=MODAL_MAX_PENDING_SPAWN,
        max_total_inputs=MODAL_MAX_TOTAL_INPUTS,
        max_timeout_s=MODAL_MAX_TIMEOUT_S,
        cron_limit=MODAL_CRON_LIMIT,
        regions=list(MODAL_REGIONS),
        preemptible_multiplier=MODAL_PREEMPTIBLE_MULTIPLIER,
        non_preemptible_multiplier=MODAL_NON_PREEMPTIBLE_MULTIPLIER,
        region_multiplier=dict(MODAL_REGION_MULTIPLIER),
        default_region_multiplier=MODAL_DEFAULT_REGION_MULTIPLIER,
        supports_cron=True,
        supports_spawn=True,
        supports_batched=True,
        supports_preemptible=True,
        supports_region_pin=True,
        cpu_cold_start_s=MODAL_CPU_COLD_START_S,
        gpu_cold_start_s=MODAL_GPU_COLD_START_S,
    )
