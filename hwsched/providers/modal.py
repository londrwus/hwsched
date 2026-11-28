"""ModalProvider -- the first real provider adapter (docs/04-provider-adapter.md).

Maps an abstract ``ResourcePlan`` to Modal ``@app.function`` kwargs plus a fan-out
strategy that RESPECTS Modal's caps (docs/08 C1/C6, D1). The pure surface --
``capabilities``, ``validate``, ``estimate_cost`` and ``translate`` -- never touches
the Modal SDK, so dry-runs and cost estimates work with no ``modal`` installed and no
credentials. ``import modal`` is LAZY: it happens only inside the methods that actually
talk to Modal (``submit``/``status``/``logs``/``cancel``/``collect_telemetry``), via
``_require_modal()``. This module lives under ``hwsched/providers/`` -- the ONE place
allowed to import a provider SDK (see tests/test_provider_isolation.py).

Modal numbers come exclusively from ``hwsched/constants.py`` (docs/reference/modal-facts.md);
never quote them from memory.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from hwsched.config import HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.cost import estimate_cost
from hwsched.failure import classify_failure
from hwsched.providers.base import ProviderJob
from hwsched.providers.checks import validate_plan
from hwsched.providers.remote import is_connection_drop
from hwsched.spec import (
    Capabilities,
    CostEstimate,
    Handle,
    JobSpec,
    JobStatus,
    ResourcePlan,
    RunRecord,
    Violation,
)
from hwsched.spec.enums import Device, ErrorClass, JobState, Outcome

# native_config key carrying dispatch metadata (the user entrypoint) rather than a real
# ``@app.function`` kwarg. ``translate`` stashes it so a persisted ProviderJob is
# self-contained (docs/08 E4); ``submit`` pops it before building the Modal function.
_ENTRYPOINT_KEY = "entrypoint"


def _chunk_tasks(items: list[Any], size: int) -> list[list[Any]]:
    """Split *items* into consecutive groups of at most *size* (>= 1)."""
    step = max(1, size)
    return [items[i : i + step] for i in range(0, len(items), step)]


_VOLUME_PREFIX = "volume://"


def parse_volume_uri(uri: str) -> tuple[str, str] | None:
    """``volume://<name>/<subpath>`` -> ``(name, subpath)``; None if not a volume URI.

    Pure -- so DAG artifact wiring (B4) is testable without the Modal SDK."""
    if not isinstance(uri, str) or not uri.startswith(_VOLUME_PREFIX):
        return None
    rest = uri[len(_VOLUME_PREFIX):]
    name, _, sub = rest.partition("/")
    return (name, sub) if name else None


def volume_mounts(spec: JobSpec) -> dict[str, str]:
    """Map each Modal Volume referenced by the spec's ``inputs``/``outputs`` to a mount
    point ``/vol/<name>`` (convention). Bytes flow between DAG stages through the shared
    volume: an upstream writes ``volume://pipeline/features``; a downstream reads it at
    ``/vol/pipeline/features`` (B4). Plain ``{mount_point: volume_name}`` (no SDK objects)."""
    names: set[str] = set()
    for uri in (*spec.inputs.values(), *spec.outputs.values()):
        parsed = parse_volume_uri(uri)
        if parsed is not None:
            names.add(parsed[0])
    return {f"/vol/{name}": name for name in sorted(names)}


class ModalProvider:
    """Modal adapter. Implements the ``Provider`` Protocol (hwsched/providers/base.py)."""

    name = "modal"

    def __init__(self, config: HwschedConfig | None = None) -> None:
        self._config = config or HwschedConfig.defaults()
        self._caps = modal_capabilities()

    # ------------------------------------------------------------------ #
    # Pure surface: no modal import, no credentials, always dry-runnable.
    # ------------------------------------------------------------------ #
    def capabilities(self) -> Capabilities:
        return self._caps

    def validate(self, plan: ResourcePlan) -> list[Violation]:
        """Delegate to the shared capability checks so behaviour can't drift."""
        return validate_plan(plan, self._caps)

    def estimate_cost(self, plan: ResourcePlan) -> CostEstimate:
        return estimate_cost(
            plan,
            self._caps,
            safety_multiplier=self._config.budget.safety_multiplier,
        )

    def translate(self, plan: ResourcePlan, spec: JobSpec) -> ProviderJob:
        """Abstract plan -> Modal native config + fan-out strategy (PURE, no SDK).

        Chunks the task list to ``plan.chunk_size`` and picks a fan-out API that never
        emits something that would trip ``ResourceExhausted`` (docs/08 C1/C6):
        ``single`` for a one-shot job, ``map`` (waved to respect concurrency) for normal
        sweeps, and ``spawn`` (async, up to 1M pending) once the chunk count would exceed
        the ``.map`` concurrency cap.
        """
        caps = self._caps
        task_inputs = list(spec.enumerate_tasks())
        chunks = _chunk_tasks(task_inputs, plan.chunk_size)
        num_chunks = len(chunks)

        notes: list[str] = [
            "Modal default execution is preemptible (base rate); non-preemptible is "
            "opt-in at 3x (modal-facts 1.3)."
        ]

        fanout_api, waves = self._decide_fanout(plan, caps, num_chunks, notes)

        if plan.n_tasks > caps.max_total_inputs:
            notes.append(
                f"{plan.n_tasks} tasks exceeds the per-function total input ceiling "
                f"{caps.max_total_inputs}; sweep spans multiple function invocations (C6)."
            )

        native_config = self._native_config(plan, spec)

        return ProviderJob(
            provider=self.name,
            spec_name=spec.name,
            plan=plan,
            native_config=native_config,
            task_inputs=task_inputs,
            chunks=chunks,
            waves=waves,
            fanout_api=fanout_api,
            notes=notes,
        )

    # ------------------------------------------------------------------ #
    # translate() helpers (pure)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _decide_fanout(
        plan: ResourcePlan,
        caps: Capabilities,
        num_chunks: int,
        notes: list[str],
    ) -> tuple[str, int]:
        """Pick (fanout_api, waves) that stays within Modal's per-function caps."""
        if plan.n_tasks <= 1:
            return "single", 1

        if num_chunks > caps.map_max_concurrent:
            # Too many concurrent inputs for .map -> async .spawn (1M pending headroom).
            if num_chunks > caps.max_pending_spawn:
                waves = math.ceil(num_chunks / caps.max_pending_spawn)
                notes.append(
                    f"{num_chunks} chunks exceeds the spawn pending cap "
                    f"{caps.max_pending_spawn}; split across {waves} function "
                    "invocations (C1)."
                )
                return "spawn", max(1, waves)
            notes.append(
                f"{num_chunks} chunks exceeds the .map concurrency cap "
                f"{caps.map_max_concurrent}; dispatching via .spawn (async, up to "
                f"{caps.max_pending_spawn} pending) (C1)."
            )
            return "spawn", 1

        # Normal case: .map, waved so no single wave exceeds the concurrency cap.
        concurrency = min(max(1, plan.n_workers), caps.map_max_concurrent)
        waves = max(1, math.ceil(num_chunks / concurrency))
        if waves > 1:
            notes.append(
                f"{num_chunks} chunks across {concurrency} concurrent workers -> "
                f"{waves} sequential .map waves (C1)."
            )
        return "map", waves

    @staticmethod
    def _gpu_arg(plan: ResourcePlan) -> str | list[str] | None:
        """Build Modal's ``gpu=`` argument: None (CPU), a fallback list, or ``T4[:n]``."""
        if plan.device is not Device.gpu:
            return None
        if isinstance(plan.gpu_type, list):
            # A fallback list must carry the GPU count on EVERY entry, else Modal would
            # provision 1 GPU when a fallback is used (docs/04 rule 3: no silent drop).
            if plan.gpu_count > 1:
                return [f"{g}:{plan.gpu_count}" for g in plan.gpu_type]
            return list(plan.gpu_type)
        primary = plan.gpu_type_primary
        if primary is None:
            return None
        if plan.gpu_count > 1:
            return f"{primary}:{plan.gpu_count}"
        return primary

    def _native_config(self, plan: ResourcePlan, spec: JobSpec) -> dict[str, Any]:
        """Plain, JSON-serializable ``@app.function`` kwargs (no modal objects).

        ``schedule`` is kept raw (``{"cron": ...}`` / ``{"period": ...}``); ``submit``
        turns it into ``modal.Cron`` / ``modal.Period``. ``preemptible`` is carried as a
        plain bool (Modal's default is preemptible base rate -- see modal-facts 1.3).
        """
        cfg: dict[str, Any] = {
            "gpu": self._gpu_arg(plan),
            # Pinned request == limit (cpu=(n, n)) by default. A bare float is only a
            # REQUEST: containers may burst to many more cores and Modal bills the burst,
            # so real spend ran ~3-4x the estimate in the field (docs/12 L1).
            "cpu": (
                [plan.cpu_cores, plan.cpu_cores]
                if self._config.modal.pin_cpu
                else plan.cpu_cores
            ),
            "memory": plan.memory_mib,
            "timeout": plan.timeout_s,
            "retries": plan.retries,
            "max_containers": plan.max_containers or plan.n_workers,
            "preemptible": plan.preemptible,
            "image": spec.image,
            "pip": list(spec.pip),  # extra deps layered on the base image in submit()
            "secrets": list(spec.secrets),
            "env": dict(spec.env),
        }
        if plan.ephemeral_disk_mib:
            cfg["ephemeral_disk"] = plan.ephemeral_disk_mib
        if plan.region is not None:
            cfg["region"] = plan.region
        mounts = volume_mounts(spec)
        if mounts:
            # Plain {mount_point: volume_name}; submit() turns it into modal.Volume objects.
            cfg["volumes"] = mounts
        if spec.schedule:
            raw = spec.schedule.strip()
            # A cron expression has whitespace-separated fields ("0 8 * * *"); a bare
            # token ("6h") is a period.
            cfg["schedule"] = {"cron": spec.schedule} if " " in raw else {"period": spec.schedule}
        # Dispatch metadata (not a modal kwarg); popped in submit().
        cfg[_ENTRYPOINT_KEY] = spec.entrypoint
        return cfg

    # ------------------------------------------------------------------ #
    # Live integration surface: lazy modal import, best-effort, needs creds.
    # These are the ONLY methods that touch the Modal SDK. Not unit-tested here.
    # ------------------------------------------------------------------ #
    @staticmethod
    def _require_modal() -> Any:
        """Import the Modal SDK lazily, with a clear install hint if it is missing."""
        try:
            import modal  # noqa: PLC0415 - intentional lazy import (provider isolation)
        except ImportError as exc:  # pragma: no cover - exercised only without modal
            raise RuntimeError(
                "the 'modal' SDK is required to submit or inspect Modal jobs. Install it "
                "with `pip install modal` (or `pip install hwsched[modal]`) and run "
                "`modal token new` to authenticate."
            ) from exc
        return modal

    def _to_function_kwargs(self, modal: Any, native: dict[str, Any]) -> dict[str, Any]:
        """Turn the plain ``native_config`` into real ``@app.function`` kwargs.

        Converts the raw ``image``/``secrets``/``env``/``schedule`` metadata into Modal
        objects. ``preemptible`` has no confirmed decorator kwarg (modal-facts marks it
        ``verify``); it is intentionally dropped from the function config and instead
        drives the cost estimate, so we never *silently* mis-map it (docs/04 rule 3).
        """
        kwargs = dict(native)
        kwargs.pop(_ENTRYPOINT_KEY, None)
        kwargs.pop("preemptible", None)
        kwargs.pop("pip", None)  # not an @app.function kwarg; applied to the image in submit()
        cpu = kwargs.get("cpu")
        if isinstance(cpu, list | tuple):  # JSON round-trips the pinned tuple as a list
            kwargs["cpu"] = (float(cpu[0]), float(cpu[1]))

        image = kwargs.get("image")
        kwargs["image"] = modal.Image.from_registry(image) if isinstance(image, str) else None

        secret_names = kwargs.pop("secrets", []) or []
        secrets = [modal.Secret.from_name(name) for name in secret_names]
        env = kwargs.pop("env", {}) or {}
        if env:
            secrets.append(modal.Secret.from_dict(env))
        if secrets:
            kwargs["secrets"] = secrets

        schedule = kwargs.pop("schedule", None)
        if isinstance(schedule, dict):
            if "cron" in schedule:
                kwargs["schedule"] = modal.Cron(schedule["cron"])
            elif "period" in schedule:
                kwargs["schedule"] = modal.Period(**_parse_period(schedule["period"]))

        # Materialize shared Volumes so cross-stage artifacts actually flow (B4). Create on
        # first use so an upstream stage can write what a downstream stage later reads.
        mounts = kwargs.pop("volumes", None)
        if isinstance(mounts, dict) and mounts:
            kwargs["volumes"] = {
                mount: modal.Volume.from_name(name, create_if_missing=True)
                for mount, name in mounts.items()
            }

        return {k: v for k, v in kwargs.items() if v is not None}

    def submit(self, pjob: ProviderJob) -> Handle:
        """Live integration point: deploy a thin runner and dispatch the fan-out.

        Builds a durable Modal app whose runner imports the user's entrypoint and calls
        it once per task input (a chunk is one container's worth of work). Every fan-out
        shape is dispatched with ``.spawn`` so the returned FunctionCall handles survive
        this process (modal-facts uses ``.spawn().get()`` precisely so handles don't
        expire -- docs/08 E4); the ``.map`` concurrency cap is instead honoured by the
        ``max_containers`` bound in ``native_config`` and the wave count in ``translate``.
        Requires live credentials.
        """
        modal = self._require_modal()
        native = dict(pjob.native_config)
        entrypoint = native.get(_ENTRYPOINT_KEY)
        if not entrypoint:
            raise RuntimeError(
                "ProviderJob.native_config is missing the entrypoint; re-run translate()."
            )
        module_path, _, func_name = str(entrypoint).partition(":")
        if not module_path or not func_name:
            raise RuntimeError(f"invalid entrypoint {entrypoint!r}; expected 'module:function'.")

        app = modal.App(_app_name(pjob.spec_name))
        fn_kwargs = self._to_function_kwargs(modal, native)

        # Make the user's entrypoint importable INSIDE the container: add its top-level
        # local Python package to the image (the remote _runner does import_module). Without
        # this, a default image has no user source and the remote import fails (docs/04).
        base_image = fn_kwargs.get("image") or modal.Image.debian_slim()
        # Layer any extra pip deps onto the base BEFORE mounting local source, so a job can
        # bring its research stack (pandas/yfinance/...) without a pre-baked registry image.
        pip = [str(p) for p in (native.get("pip") or []) if str(p).strip()]
        if pip:
            base_image = base_image.pip_install(*pip)
        top_pkg = module_path.split(".", 1)[0]
        try:
            fn_kwargs["image"] = base_image.add_local_python_source(top_pkg)
        except Exception as exc:  # noqa: BLE001 - surface a clear, actionable error
            raise RuntimeError(
                f"could not add local source for entrypoint package {top_pkg!r}: {exc}. "
                "Ensure the entrypoint module is importable from the current directory."
            ) from exc

        def _runner(chunk: list[Any]) -> list[Any]:
            # Runs inside the container: import the user's function and apply it per item.
            import importlib  # noqa: PLC0415 - runs remotely, not on the client

            module = importlib.import_module(module_path)
            fn = getattr(module, func_name)
            out: list[Any] = []
            for item in chunk:
                out.append(fn(**item) if isinstance(item, dict) else fn(item))
            return out

        # ``serialized=True`` because ``_runner`` is defined here (a closure, not a global);
        # Modal serializes it by value instead of importing it by module path.
        chunks = pjob.chunks or [pjob.task_inputs]
        lease_file = None
        if self._config.modal.fair_share:
            # Size the fan-out to this job's max-min fair share of the workspace cap
            # (docs/12 L3); the lease is released in cleanup() once the run is terminal.
            from hwsched.scheduler.share import ShareBoard  # noqa: PLC0415 - lazy, avoids a cycle

            board = ShareBoard(
                workspace=os.environ.get("MODAL_PROFILE", "default"),
                root=Path(self._config.store.path).parent / "leases",
                cap=self._caps.max_container_concurrency,
            )
            lease_file = board.acquire(pjob.spec_name, want=len(chunks))
            width = board.share(want=len(chunks))
            fn_kwargs["max_containers"] = min(int(fn_kwargs.get("max_containers") or width), width)
        runner = app.function(serialized=True, **fn_kwargs)(_runner)

        # Deploy so the FunctionCall handles outlive this process (docs/08 E4), then
        # spawn one durable call per chunk regardless of fanout_api. The app id is kept so
        # ``cleanup`` can stop the app once the run is terminal (backlog B7) without leaving
        # a lingering ``deployed`` app -- but only AFTER the calls finish, never mid-flight.
        app.deploy()
        calls = [runner.spawn(chunk) for chunk in chunks]

        native_ref = json.dumps({
            "app": app.name,
            "app_id": getattr(app, "app_id", None),
            "function": "_runner",
            "calls": [c.object_id for c in calls],
            # Per-chunk task counts, so results() can pad a failed chunk with the right
            # number of None placeholders and keep the returned list index-aligned (D5).
            "chunk_lens": [len(chunk) for chunk in chunks],
            # Stall guard (docs/12 L4): a call still not back this long after submit is
            # cancelled and reported as a timeout, so the retry ladder re-runs it instead
            # of the run hanging on a call Modal never finishes.
            "submitted_at": time.time(),
            "lease": str(lease_file) if lease_file else None,
            "stall_after_s": float(pjob.plan.timeout_s) * max(1, pjob.waves)
            + float(self._config.modal.stall_grace_s),
        })
        return Handle(
            id=pjob.spec_name,
            provider=self.name,
            native_ref=native_ref,
            n_workers=max(1, pjob.plan.n_workers),
            gpu_count=pjob.plan.gpu_count,
        )

    def status(self, handle: Handle) -> JobStatus:
        """Best-effort status by polling each spawned FunctionCall (live integration)."""
        modal = self._require_modal()
        ref = _decode_ref(handle.native_ref)
        call_ids = ref.get("calls", [])
        total = max(1, len(call_ids))
        completed = 0
        failed = 0
        errors: list[str] = []
        stall_after = float(ref.get("stall_after_s") or 0.0)
        submitted_at = ref.get("submitted_at")
        stalled = (
            stall_after > 0
            and submitted_at is not None
            and time.time() - float(submitted_at) > stall_after
        )
        for call_id in call_ids:
            try:
                fc = modal.functions.FunctionCall.from_id(call_id)
                fc.get(timeout=0)  # non-blocking poll
                completed += 1
            except TimeoutError:
                if stalled:  # running far past its own timeout: cancel, report as timeout
                    with contextlib.suppress(Exception):  # best effort
                        fc.cancel()
                    failed += 1
                    errors.append(
                        f"timed out: call {call_id} not back after {stall_after:.0f}s "
                        "(stalled; cancelled)"
                    )
                continue  # still running
            except Exception as exc:  # noqa: BLE001
                if is_connection_drop(exc):
                    # A dropped client connection is NOT a task failure: the call keeps
                    # running on Modal; re-attach on the next poll (docs/12 L4).
                    continue
                failed += 1
                errors.append(str(exc))  # kept so collect_telemetry can classify the failure
        settled = completed + failed
        if settled >= total:
            state = JobState.succeeded if failed == 0 else JobState.failed
        elif settled > 0:
            state = JobState.running
        else:
            state = JobState.submitted
        return JobStatus(
            state=state,
            completed_tasks=completed,
            failed_tasks=failed,
            total_tasks=total,
            message="; ".join(errors[:3]) or None,
            running_workers=max(0, total - settled),
        )

    def logs(self, handle: Handle) -> Iterable[str]:
        """Best-effort logs (live integration). The Modal SDK exposes container logs
        chiefly via the dashboard/CLI, so we surface a pointer rather than fabricate."""
        self._require_modal()
        ref = _decode_ref(handle.native_ref)
        app = ref.get("app", handle.id)
        yield f"logs for app {app!r} are available via `modal app logs {app}`"

    def cancel(self, handle: Handle) -> None:
        """Cancel every in-flight FunctionCall for this handle (live integration)."""
        modal = self._require_modal()
        ref = _decode_ref(handle.native_ref)
        for call_id in ref.get("calls", []):
            try:
                modal.functions.FunctionCall.from_id(call_id).cancel()
            except Exception:  # noqa: BLE001 - cancellation is best-effort per call
                continue

    def cleanup(self, handle: Handle) -> None:
        """Stop the deployed app for a TERMINAL run so a one-shot ``run`` leaves no lingering
        ``deployed`` app (backlog B7, docs/08 E4 follow-up).

        Called by the runner only after the run settled, so the spawned calls are already
        done -- stopping the app cannot orphan in-flight work. Best-effort and live-only:
        it uses the documented ``modal app stop`` CLI (stable across SDK versions; mirrors
        the manual cleanup from the 2026-07-24 live smoke) and never raises. The detached
        (queue) path deploys for durability and is cleaned up the same way once ``reap``
        finalizes it, so restart-reconnection (E4) is preserved."""
        import shutil  # noqa: PLC0415 - only needed on the live path
        import subprocess  # noqa: PLC0415

        ref = _decode_ref(handle.native_ref)
        if ref.get("lease"):  # release the fair-share lease first (never leak a share)
            Path(str(ref["lease"])).unlink(missing_ok=True)
        identifier = ref.get("app_id") or ref.get("app")
        exe = shutil.which("modal")
        if not identifier or exe is None:
            return
        try:
            subprocess.run(
                [exe, "app", "stop", str(identifier), "-y"],
                capture_output=True, timeout=60, check=False,
            )
        except Exception:  # noqa: BLE001 - cleanup is strictly best-effort (never fatal)
            return

    def results(self, handle: Handle) -> list[Any]:
        """Fetch the fan-out's per-task return values, in task order (live integration).

        Each spawned ``FunctionCall`` ran ``_runner`` over one chunk and returned that
        chunk's list of ``fn(...)`` results; ``fc.get()`` retrieves it (non-blocking here
        because ``run`` only calls this once the job is terminal). Chunks were spawned in
        order, so concatenating them in call order reproduces the original task order. A
        chunk whose call raises (a failed container) is padded with ``None`` x its task
        count (from ``chunk_lens``) so the returned list stays index-aligned with the
        inputs rather than silently short (docs/04 ``Provider.results`` contract, D5)."""
        modal = self._require_modal()
        ref = _decode_ref(handle.native_ref)
        call_ids = ref.get("calls", [])
        chunk_lens = ref.get("chunk_lens", [])
        out: list[Any] = []
        for i, call_id in enumerate(call_ids):
            clen = chunk_lens[i] if i < len(chunk_lens) else 1
            try:
                chunk_out = modal.functions.FunctionCall.from_id(call_id).get(
                    timeout=float(self._config.modal.results_timeout_s)
                )
            except Exception:  # noqa: BLE001 - a failed chunk: pad, never raise (best-effort)
                out.extend([None] * max(1, clen))
                continue
            if isinstance(chunk_out, list):
                out.extend(chunk_out)
            else:  # a runner that returned a bare value (shouldn't happen, but stay total)
                out.append(chunk_out)
        return out

    def collect_telemetry(self, handle: Handle) -> RunRecord:
        """Return a RunRecord with whatever actuals Modal exposes (live integration).

        Modal's SDK does not surface per-call CPU/GPU utilization or a settled dollar
        figure synchronously, so those fields are ``None`` (the scheduler reconciles the
        billed cost against the ledger later, docs/08 B2). Outcome is derived from the
        current terminal state of the spawned calls.
        """
        st = self.status(handle)
        if st.failed_tasks and st.completed_tasks:
            outcome = Outcome.partial
        elif st.failed_tasks:
            outcome = Outcome.failed
        else:
            outcome = Outcome.succeeded
        error_message = st.message if st.failed_tasks else None
        error_class = (
            classify_failure(error_message) if outcome is Outcome.failed else ErrorClass.none
        )
        return RunRecord(
            id=handle.id,
            name=handle.id,
            signature=handle.id,
            provider=self.name,
            handle_id=handle.id,
            n_tasks=st.total_tasks,
            n_failed_tasks=st.failed_tasks,
            outcome=outcome,
            error_class=error_class,
            error_message=error_message,
            cpu_util=None,  # not exposed synchronously by the Modal SDK
            gpu_util=None,  # not exposed synchronously by the Modal SDK
            actual_cost_usd=None,  # reconciled from billed usage later (docs/08 B2)
        )


    # ------------------------------------------------------------------ #
    # Live bill (docs/12 L2): the provider's own number, never the ledger alone.
    # ------------------------------------------------------------------ #
    def billed_usd(self, start_day: str, end_day: str | None = None) -> float:
        """Modal's own bill (USD) from ``start_day`` (YYYY-MM-DD, inclusive) to
        ``end_day`` (exclusive; default now) via ``modal billing report --json``.

        Raises on ANY failure: callers (``hwsched.budget.billing.BillReader``) must turn
        an unreadable bill into a loud fallback, never into a silent $0."""
        import shutil  # noqa: PLC0415 - live path only
        import subprocess  # noqa: PLC0415

        exe = shutil.which("modal")
        if exe is None:
            raise RuntimeError("modal CLI not found on PATH (pip install modal)")
        args = [exe, "billing", "report", "--start", start_day]
        if end_day:
            args += ["--end", end_day]
        proc = subprocess.run(
            [*args, "--json"], capture_output=True, text=True, timeout=60, check=False
        )
        if proc.returncode != 0:
            raise RuntimeError(f"modal billing report failed: {proc.stderr.strip()[:300]}")
        rows = json.loads(proc.stdout or "[]")
        return float(sum(float(r.get("cost", 0) or 0) for r in rows))


# ---------------------------------------------------------------------- #
# Small pure helpers (submit/status support; safe to unit-test if wanted).
# ---------------------------------------------------------------------- #
def _app_name(spec_name: str) -> str:
    """Sanitize a spec name into a Modal-safe app name."""
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in spec_name).strip("-")
    return f"hwsched-{safe or 'job'}"


def _decode_ref(native_ref: str | None) -> dict[str, Any]:
    """Decode the JSON blob stored in ``Handle.native_ref`` (empty on garbage)."""
    if not native_ref:
        return {}
    try:
        data = json.loads(native_ref)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _parse_period(period: str) -> dict[str, int]:
    """Parse a compact period token ("6h", "30m", "2d") into modal.Period kwargs."""
    raw = period.strip().lower()
    unit = raw[-1:] if raw else ""
    mapping = {"d": "days", "h": "hours", "m": "minutes", "s": "seconds"}
    if unit in mapping and raw[:-1].isdigit():
        return {mapping[unit]: int(raw[:-1])}
    # Fallback: treat a bare integer as hours.
    if raw.isdigit():
        return {"hours": int(raw)}
    return {"hours": 1}
