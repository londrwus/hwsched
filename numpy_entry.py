"""Live-verification entrypoint that USES a pip dep (numpy) not in the base image.

Proves the two research-enabling additions compose on real Modal: ``spec.pip`` installs
numpy into the container, the fan-out runs one Monte-Carlo pi estimate per task, and
``collect_results=True`` pulls every task's return value back in-process. Kept tiny so a
live run costs a few cents. Top-level module (not inside ``hwsched``) so the adapter mounts
just this file.
"""
from __future__ import annotations


def mc_pi(seed: int = 0, n: int = 200_000) -> dict:
    """Monte-Carlo estimate of pi from ``n`` uniform draws (numpy), keyed by ``seed``."""
    import numpy as np

    rng = np.random.default_rng(int(seed))
    xy = rng.random((int(n), 2))
    inside = int((xy[:, 0] ** 2 + xy[:, 1] ** 2 <= 1.0).sum())
    return {"seed": int(seed), "n": int(n), "pi_est": 4.0 * inside / int(n)}
