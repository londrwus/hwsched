"""Human duration parsing: ``"90s"``, ``"30m"``, ``"2h"``, ``"1d"`` -> seconds.

Accepts plain numbers (treated as seconds) and multi-segment strings like
``"1h30m"``. Used for ``deadline`` and ``timeout`` fields on the JobSpec.
"""

from __future__ import annotations

import re

_SEGMENT = re.compile(r"(\d+(?:\.\d+)?)\s*([smhd])", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(value: str | int | float | None) -> int | None:
    """Return whole seconds, or ``None`` if *value* is ``None``/empty.

    Raises ``ValueError`` on an unparseable non-empty string so bad specs fail fast.
    """
    if value is None:
        return None
    if isinstance(value, bool):  # guard: bool is an int subclass
        raise ValueError(f"invalid duration: {value!r}")
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError(f"duration cannot be negative: {value!r}")
        return int(round(value))

    s = str(value).strip().lower()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return int(round(float(s)))

    total = 0.0
    matched = False
    pos = 0
    for m in _SEGMENT.finditer(s):
        if m.start() != pos:  # non-contiguous junk between segments
            matched = False
            break
        total += float(m.group(1)) * _UNIT_SECONDS[m.group(2).lower()]
        matched = True
        pos = m.end()
    if not matched or pos != len(s):
        raise ValueError(f"invalid duration: {value!r} (use e.g. '90s', '30m', '2h', '1d')")
    return int(round(total))


def format_duration(seconds: int | float | None) -> str:
    """Compact human form of a duration in seconds (for rationale/output)."""
    if seconds is None:
        return "-"
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        m, s = divmod(seconds, 60)
        return f"{m}m{s}s" if s else f"{m}m"
    if seconds < 86400:
        h, rem = divmod(seconds, 3600)
        m = rem // 60
        return f"{h}h{m}m" if m else f"{h}h"
    d, rem = divmod(seconds, 86400)
    h = rem // 3600
    return f"{d}d{h}h" if h else f"{d}d"
