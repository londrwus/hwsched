"""Run the dashboard API: ``python -m dashboard.backend`` (from the repo root).

Starts uvicorn on port 8787. Override host/port with ``HWSCHED_DASH_HOST`` /
``HWSCHED_DASH_PORT``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Ensure the repo root is importable even if launched oddly.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def main() -> None:
    import uvicorn

    host = os.environ.get("HWSCHED_DASH_HOST", "127.0.0.1")
    port = int(os.environ.get("HWSCHED_DASH_PORT", "8787"))
    uvicorn.run("dashboard.backend.app:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
