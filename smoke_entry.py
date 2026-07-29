"""Dependency-free entrypoint for the live Modal smoke test.

A standalone top-level module (NOT inside the ``hwsched`` package) so the Modal adapter
can mount just this file into the container -- importing it pulls in no third-party deps,
so the default image runs it as-is. Kept tiny (CPU, no imports) => a live run costs a
fraction of a cent. See examples/job-smoke.yaml and docs/09 (Phase 1 live verification).
"""


def square(x: int = 1) -> dict:
    """The unit of work: return x and its square."""
    value = int(x)
    return {"x": value, "square": value * value}
