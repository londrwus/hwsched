"""Profiler -- Stage 0 of the planner: JobSpec -> normalized Signals (docs/03).

Merges three signal sources without ever executing user code:

* **Declared** -- copied straight from the JobSpec (workload, framework, data
  hints, fan-out, objective, budget, resource overrides / hard pins).
* **Static** -- cheap, best-effort introspection: parse the entrypoint module's
  imports to spot GPU / CPU / tree frameworks (docs/07 detection-signals column)
  and ``stat()`` local data to measure its real size. This layer NEVER runs user
  code and NEVER raises -- any failure is recorded as a note and degrades
  gracefully (docs/08 D6 data reachability, G4 novel / low-confidence).
* **History** -- measured stats for this job signature, read through the narrow
  ``HistoryStore`` protocol (never the concrete store).

The rule engine (docs/03 Stage 1) consumes the result; later planner stages only
refine within these signals + the budget bound, never overriding the hard pins.
"""

from __future__ import annotations

import ast
from pathlib import Path

from hwsched.config import HwschedConfig
from hwsched.spec import (
    DeclaredSignals,
    HistorySignals,
    JobSpec,
    Signals,
    StaticSignals,
)
from hwsched.spec.enums import (
    CPU_FRAMEWORKS,
    GPU_FRAMEWORKS,
    TREE_FRAMEWORKS,
    Device,
    WorkloadType,
)
from hwsched.store.base import HistoryStore

# Any framework the system recognizes -- declaring one nudges confidence up.
KNOWN_FRAMEWORKS: frozenset[str] = GPU_FRAMEWORKS | CPU_FRAMEWORKS | TREE_FRAMEWORKS

# Decimal gigabyte, matching the declared ``data.size_gb`` hint (not GiB).
_BYTES_PER_GB = 1_000_000_000


def parse_imports(source: str) -> set[str]:
    """Top-level module names imported by *source*, found via a static AST walk.

    ``import a.b`` -> ``"a"``; ``from c.d import e`` -> ``"c"``. Relative imports
    (``from . import x``) contribute nothing -- they name no top-level package.
    Pure and total: user code is parsed, never executed, and a ``SyntaxError``
    yields an empty set rather than propagating.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top:
                    modules.add(top)
        # level > 0 is a relative import (``from .`` / ``from ..pkg``) -> no
        # absolute top-level package name to classify.
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            top = node.module.split(".", 1)[0]
            if top:
                modules.add(top)
    return modules


def _root_path(project_root: str | Path | None) -> Path:
    return Path(project_root) if project_root is not None else Path.cwd()


def _resolve_entrypoint_path(module: str, root: Path) -> Path | None:
    """Best-effort map the ``module`` part of an entrypoint to its source file.

    A ``.py`` module is treated as a filesystem path; a dotted module ``a.b`` is
    looked up as ``a/b.py`` then ``a/b/__init__.py`` under *root*. Returns the
    first existing file, else None. Never imports or executes anything.
    """
    if module.endswith(".py"):
        p = Path(module)
        candidate = p if p.is_absolute() else root / p
        return candidate if candidate.is_file() else None
    rel = module.replace(".", "/")
    for candidate in (root / f"{rel}.py", root / rel / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _local_data_path(source: str, root: Path) -> Path | None:
    """Return a filesystem path if *source* is a local reference, else None.

    ``local://`` / ``file://`` are stripped to a path; a scheme-less string is a
    plain path; any other scheme (``s3://``, ``gs://``, ``volume://``,
    ``http(s)://``) is remote and yields None. Relative paths resolve under *root*.
    """
    s = source.strip()
    low = s.lower()
    if low.startswith("local://"):
        rel = s[len("local://") :]
    elif low.startswith("file://"):
        rel = s[len("file://") :]
    elif "://" in s:
        return None
    else:
        rel = s
    p = Path(rel)
    return p if p.is_absolute() else root / p


def _path_size_bytes(path: Path) -> int:
    """Size of a file, or the recursive sum of the files under a directory."""
    if path.is_dir():
        return sum(c.stat().st_size for c in path.rglob("*") if c.is_file())
    return path.stat().st_size


def _static_signals(spec: JobSpec, root: Path) -> StaticSignals:
    """Cheap, side-effect-free introspection of code + local data (docs/03)."""
    notes: list[str] = []

    # --- entrypoint imports (best-effort, never fatal) ---
    imports: set[str] = set()
    entrypoint_resolved = False
    try:
        src_path = _resolve_entrypoint_path(spec.module, root)
        if src_path is None:
            notes.append(f"entrypoint source not found for module {spec.module!r}")
        else:
            imports = parse_imports(src_path.read_text(encoding="utf-8"))
            entrypoint_resolved = True
    except Exception as exc:  # introspection must never break planning
        notes.append(f"entrypoint introspection failed: {exc!r}")
        entrypoint_resolved = False

    # Classify the imports plus any declared framework against the known sets.
    detected = set(imports)
    if spec.framework:
        detected.add(spec.framework)
    gpu_frameworks = sorted(detected & GPU_FRAMEWORKS)
    cpu_frameworks = sorted(detected & CPU_FRAMEWORKS)
    tree_frameworks = sorted(detected & TREE_FRAMEWORKS)

    # --- measured data size, only for local data (docs/08 D6) ---
    measured_size_gb: float | None = None
    source = spec.data.source
    if source:
        local = _local_data_path(source, root)
        if local is not None:
            if local.exists():
                try:
                    measured_size_gb = _path_size_bytes(local) / _BYTES_PER_GB
                except OSError as exc:  # unreadable path -> note, never raise
                    notes.append(f"could not size data path {source!r}: {exc!r}")
            else:
                notes.append(f"data path not found: {source}")

    # --- fan-out shape ---
    has_fanout = bool(spec.params or spec.tasks or spec.n_tasks)
    n_tasks_from_grid = spec.resolved_n_tasks if has_fanout else None
    parallel_shape = "map" if (n_tasks_from_grid or 0) > 1 else "single"

    return StaticSignals(
        entrypoint_resolved=entrypoint_resolved,
        gpu_frameworks=gpu_frameworks,
        cpu_frameworks=cpu_frameworks,
        tree_frameworks=tree_frameworks,
        # device_hint is GPU-only; the CPU decision belongs to the planner.
        device_hint=Device.gpu if gpu_frameworks else None,
        measured_size_gb=measured_size_gb,
        n_tasks_from_grid=n_tasks_from_grid,
        parallel_shape=parallel_shape,
        notes=notes,
    )


def _base_confidence(
    spec: JobSpec, *, entrypoint_resolved: bool, history: HistorySignals
) -> float:
    """Confidence heuristic in ``[0, 1]`` (docs/03 Stage 0).

    Start at ``0.5`` and adjust with fixed terms for the binary *facts* we can observe,
    plus a DATA-DRIVEN history term (docs/09 "learn from history"):
      ``+0.20`` entrypoint source resolved (its imports are trustworthy),
      ``+0.10`` a known framework is declared,
      ``-0.15`` a ``generic`` workload (no sizing signal -> recommend a dry-run),
      ``+ up to 0.30`` for history, scaled by how MANY runs (saturating ``n/(n+3)``) and
        how CONSISTENT they were (``history.stability``) -- one noisy run barely moves it,
        many tight runs move it a lot. This replaces the old flat ``+0.20`` so confidence
        (which sets the cost range the budget guard gates on) tracks real evidence.
    Clamped to ``[0, 1]``.
    """
    confidence = 0.5
    if entrypoint_resolved:
        confidence += 0.20
    if spec.framework and spec.framework in KNOWN_FRAMEWORKS:
        confidence += 0.10
    if spec.workload is WorkloadType.generic:
        confidence -= 0.15
    if history.has_data:
        run_factor = history.n_runs / (history.n_runs + 3)  # saturating: 0.25@1, 0.5@3, 0.77@10
        confidence += 0.30 * run_factor * (0.5 + 0.5 * history.stability)
    return max(0.0, min(1.0, confidence))


def build_signals(
    spec: JobSpec,
    config: HwschedConfig,
    *,
    history: HistoryStore | None = None,
    project_root: str | Path | None = None,
) -> Signals:
    """Assemble the normalized :class:`Signals` for *spec* (docs/03 Stage 0).

    Combines declared JobSpec fields, cheap static introspection (imports + local
    data size, without executing user code) and -- when enabled -- measured history
    for this job signature. Read-only filesystem access aside it never raises on a
    malformed entrypoint or a missing data path.
    """
    root = _root_path(project_root)

    declared = DeclaredSignals(
        workload=spec.workload,
        framework=spec.framework,
        precision=spec.precision,
        data_size_gb=spec.data.size_gb,
        data_rows=spec.data.rows,
        data_locality=spec.data.locality,
        n_tasks=spec.resolved_n_tasks,
        has_grid=bool(spec.params),
        overrides=spec.resources,
        objective=spec.objective or config.general.objective,
        deadline_s=spec.deadline,
        timeout_s=spec.timeout,
        budget_max_usd=spec.budget.max_usd,
        preemptible=spec.preemptible,
        region=spec.region,
        retries=spec.retries,
    )

    static = _static_signals(spec, root)

    if history is not None and config.planner.use_history:
        history_signals = history.lookup_history(spec.signature())
    else:
        history_signals = HistorySignals()

    base_confidence = _base_confidence(
        spec,
        entrypoint_resolved=static.entrypoint_resolved,
        history=history_signals,
    )

    return Signals(
        declared=declared,
        static=static,
        history=history_signals,
        base_confidence=base_confidence,
    )
