"""Read-only FastAPI backend for the hwsched monitoring dashboard.

This package is a thin *presentation* layer over the existing ``hwsched`` package:
it opens one or more hwsched run stores (one per "account"/workspace), reads the
ledger, queue, runs and schedules, and flattens them into stable JSON shapes the
frontend can mirror as TypeScript types. It never writes to a store and never
imports a provider SDK.

Importing this package makes the repository root importable so ``import hwsched``
works regardless of the current working directory (see the sys.path bootstrap below).
"""

from __future__ import annotations

import sys
from pathlib import Path

# Repo root = two parents up from this file (``<repo>/dashboard/backend/__init__.py``).
# Adding it to sys.path lets ``import hwsched`` (and ``import dashboard.backend.*``)
# resolve even when the process was started from a different working directory.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

__all__ = ["__version__"]
__version__ = "0.1.0"
