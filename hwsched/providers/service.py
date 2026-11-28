"""Deploy a worker ONCE, version it by content (docs/12 L6).

Field record: every batch created an ephemeral app whose image mounted the data tree
(43 MB) plus a binary -> ~60-70 s of app creation, upload and cold image per batch; a
400-task batch took 74 s for 53 container-seconds of work, and parallel clients hit the
provider's app-create rate limit. After: one deployment whose image holds nothing local;
inputs live on a Volume under content-addressed names (volume_sync.py); the client
uploads only what is missing.

Rules this module encodes:
* **Version = sha256 of everything the container runs** (source files + SDK version +
  resource shape). A mismatch redeploys, under a file lock so N clients starting at once
  deploy once.
* **A different checkout deploys a side app** (``<name>-<hash>``) instead of flipping the
  shared deployment back and forth under the other checkout's running jobs.
* **Never edit the service source under running jobs**: a source change redeploys the
  shared service for every client. Put fixes in the client where you can.
* Idle must cost nothing: ``min_containers=0`` and a short ``scaledown_window``.

Pure except the lock/state files; the actual ``deploy`` is a callable you pass in
(usually ``lambda name, tag: app.deploy(name=name, tag=tag)``), so it is testable.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

#: Recommended @app.function kwargs for a deployed, shared worker.
IDLE_FREE_KWARGS = {"min_containers": 0, "scaledown_window": 2}


def content_version(paths: Iterable[str | Path], *, extra: str = "") -> str:
    """sha256 over the bytes of ``paths`` (sorted, path-independent) and ``extra`` (e.g.
    ``f"modal={modal.__version__};cpu=2;mem=2048"``)."""
    h = hashlib.sha256()
    for p in sorted(Path(x) for x in paths):
        h.update(p.name.encode())
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    h.update(extra.encode())
    return h.hexdigest()


def app_name_for(base: str, version: str, *, primary_version: str | None) -> str:
    """The shared name when this checkout runs the primary version (or none is pinned),
    else a side app ``<base>-<hash12>`` so two checkouts never fight over one deployment."""
    if primary_version is None or primary_version == version:
        return base
    return f"{base}-{version[:12]}"


class ServiceRegistry:
    """Local record of what is deployed at which version (one JSON file + a lock)."""

    def __init__(self, state_dir: str | Path = ".hwsched_runs/services") -> None:
        self.dir = Path(state_dir)

    def _meta_path(self) -> Path:
        return self.dir / "deployed.json"

    def meta(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads(self._meta_path().read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict[str, dict[str, str]]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self._meta_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(self._meta_path())

    @contextlib.contextmanager
    def _lock(self, name: str) -> Iterator[None]:
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / f"{name}.lock").open("w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def deployed_version(self, name: str) -> str | None:
        return (self.meta().get(name) or {}).get("version")

    def ensure(
        self,
        name: str,
        version: str,
        deploy: Callable[[str, str], None],
        *,
        allow_deploy: bool = True,
    ) -> bool:
        """Make sure ``name`` is deployed at ``version``. Returns True if it deployed now.

        Double-checked under an exclusive lock: concurrent callers deploy once. With
        ``allow_deploy=False`` a mismatch raises instead (production clients that must never
        redeploy a shared service)."""
        if self.deployed_version(name) == version:
            return False
        if not allow_deploy:
            raise RuntimeError(f"service {name!r} not deployed at {version[:12]} and deploys are disabled")
        with self._lock(name):
            if self.deployed_version(name) == version:
                return False  # another client deployed while we waited
            t0 = time.time()
            deploy(name, version[:12])
            data = self.meta()
            data[name] = {
                "version": version,
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "deploy_s": f"{time.time() - t0:.1f}",
            }
            self._write(data)
            return True
