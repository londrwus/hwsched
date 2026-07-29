# 04 · Provider Adapter — staying provider-agnostic

The whole point of keeping Modal behind an interface: the planner reasons in **abstract** terms
(`device`, `gpu_type`, `n_workers`, `est_cost`), and each provider translates that to its own SDK. Adding
a cloud = one new class, zero core changes.

## The `Provider` interface

```python
class Provider(Protocol):
    name: str

    # --- discovery (feeds planner + cost + budget) ---
    def capabilities(self) -> Capabilities: ...
        # GPU catalog + prices, CPU/mem prices, concurrency caps, per-fn limits, regions, multipliers

    # --- planning support ---
    def validate(self, plan: ResourcePlan) -> list[Violation]: ...
        # e.g. requested GPU not offered, >caps, gpu_count too high → surfaced BEFORE submit
    def estimate_cost(self, plan: ResourcePlan) -> CostEstimate: ...
        # provider-specific pricing math (base × multipliers); used by cost/ + budget/

    # --- execution ---
    def translate(self, plan: ResourcePlan, spec: JobSpec) -> ProviderJob: ...
        # abstract plan → native config (Modal: @app.function kwargs + fan-out strategy)
    def submit(self, pjob: ProviderJob) -> Handle: ...
    def status(self, handle: Handle) -> JobStatus: ...        # queued/running/done/failed/+usage
    def logs(self, handle: Handle) -> Iterable[str]: ...
    def cancel(self, handle: Handle) -> None: ...
    def collect_telemetry(self, handle: Handle) -> RunRecord: ...  # actual usage + cost for the store
```

`Capabilities` is the contract the planner/cost/budget code depends on — **never** the Modal SDK directly:

```python
Capabilities(
    gpus=[GpuSpec(name="T4", mem_gb=16, usd_per_s=0.000164, max_per_container=8), ...],
    cpu_usd_per_core_s=0.0000131, mem_usd_per_gib_s=0.00000222, min_cpu_cores=0.125,
    max_container_concurrency=100, max_gpu_concurrency=10,
    map_max_concurrent=1000, max_pending_inputs=2000, max_pending_spawn=1_000_000,
    max_total_inputs=25000, max_timeout_s=86400,
    regions=[...], region_multiplier={...}, preemptible_multiplier=1.0,  # (verify Modal values)
    supports_cron=True, supports_spawn=True, supports_batched=True,
)
```

> Populate `ModalProvider.capabilities()` from [docs/reference/modal-facts.md](reference/modal-facts.md).
> Keep the numbers in one place (config/constants) so a Modal price change is a one-line update.

## `ModalProvider` — the first adapter

Mapping `ResourcePlan` → Modal (`@app.function` kwargs; see
[reference/modal-facts.md](reference/modal-facts.md) for exact params):

| ResourcePlan field   | Modal translation |
|----------------------|-------------------|
| `device=gpu`, `gpu_type`, `gpu_count` | `gpu="A100-80GB"` / `gpu="H100:2"` / `gpu=["L4","A10"]` (fallback list) |
| `device=cpu`         | omit `gpu`; set `cpu=` |
| `cpu_cores`          | `cpu=cores` or `cpu=(request, limit)` |
| `memory_mib`         | `memory=mib` (billed on max(request, usage)) |
| `ephemeral_disk_mib` | `ephemeral_disk=mib` |
| `max_containers` / `n_workers` | `max_containers=`; runtime throttle via `update_autoscaler()` |
| keep-warm (rare)     | `min_containers=` (only for latency-sensitive inference; costs while idle) |
| `timeout_s`          | `timeout=` |
| `retries`            | `retries=` |
| `region`             | `region=` |
| `schedule`           | `schedule=modal.Cron(...)` / `modal.Period(...)` |
| fan-out (`chunk_size`, `n_tasks`) | `Function.map(chunks)` / `.spawn()` for async; chunk to ≤1000 concurrent |
| `preemptible`        | provider preemptible flag (verify Modal's control + multiplier) |

**Fan-out strategy in `translate`:**
- Split the task list into chunks of `chunk_size`; submit via `.map()` (bounded to `map_max_concurrent`)
  or many `.spawn()` for large async sweeps (up to 1M pending).
- If `n_tasks / chunk` would exceed `map_max_concurrent`, **wave** the map in batches — never exceed caps.
- For a single big job (one DNN train), submit one invocation, no fan-out.

## Rules for adapter authors

1. **No provider SDK import outside `providers/<name>/`.** Enforce with an import-linter contract in CI.
2. **`capabilities()` is the only source of truth** the core uses — no hidden assumptions.
3. **Translate is total:** every `ResourcePlan` the planner can emit must map or be rejected by
   `validate()` first. No silent dropping of fields (e.g. if a provider ignores `preemptible`, say so).
4. **Telemetry is mandatory:** `collect_telemetry` must return actual usage + cost so the store/history
   and budget ledger work identically across providers.
5. **Fail fast, locally:** `validate()` catches capability violations before any network call.

## Adding a new provider (checklist)

- [ ] Implement `Provider` for the new cloud; fill `capabilities()` from a `reference/<provider>-facts.md`.
- [ ] Map every `ResourcePlan` field (table like the Modal one above); document unsupported fields.
- [ ] Implement `collect_telemetry` returning a `RunRecord` compatible with the store.
- [ ] Add a pricing entry so `cost/` and `budget/` work unchanged.
- [ ] Add contract tests: `validate` rejects out-of-caps plans; `translate` round-trips example specs;
      `estimate_cost` matches a hand-computed figure.
- [ ] Register in config (`provider = "<name>"`).

## Deferred: multi-provider optimization

Once ≥2 adapters exist, a **meta-planner** can ask each `estimate_cost` and pick the cheapest that meets
the deadline (SkyPilot-style). Designed for (the interface already returns comparable estimates); not
built in Phase 1. See [09-roadmap.md](09-roadmap.md).
