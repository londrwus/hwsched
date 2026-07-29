"""Enable ``python -m hwsched ...``."""

from __future__ import annotations

from hwsched.cli.main import main

if __name__ == "__main__":
    raise SystemExit(main())
