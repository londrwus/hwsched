"""Minimal cron + period schedule evaluation (docs/06 section 3). No third-party deps.

Supports standard 5-field cron (``m h dom mon dow`` with ``*``, lists ``a,b``, ranges
``a-b``, and steps ``*/n``) and compact period tokens (``30s``/``15m``/``6h``/``1d``/``1w``).
``next_fire`` returns the next firing strictly after a given aware datetime; the recurring
scheduler uses it (and ``fires_between``) for due detection + catch-up. Cron day-of-month
and day-of-week follow the standard rule: if both are restricted, a match on *either*
fires; otherwise both must match. Day-of-week is 0-6 with Sunday=0 (7 also accepted).
"""

from __future__ import annotations

from datetime import datetime, timedelta

# ~4 years of minutes bounds the cron search so a never-matching expr can't loop forever
# (still long enough to resolve "0 0 29 2 *" -> next Feb 29).
_MAX_LOOKAHEAD_MIN = 4 * 366 * 24 * 60
_PERIOD_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


class CronError(ValueError):
    """Raised on a malformed cron/period expression."""


def is_cron(expr: str) -> bool:
    """True if *expr* looks like a 5-field cron (else it is treated as a period token)."""
    return len(expr.split()) == 5


def parse_period(token: str) -> timedelta:
    """Parse ``30s``/``15m``/``6h``/``1d``/``1w`` into a positive timedelta."""
    raw = token.strip().lower()
    unit = raw[-1:]
    if unit not in _PERIOD_UNITS or not raw[:-1].isdigit():
        raise CronError(f"invalid period {token!r}; use e.g. 30s / 15m / 6h / 1d / 1w")
    n = int(raw[:-1])
    if n <= 0:
        raise CronError(f"period must be positive: {token!r}")
    return timedelta(**{_PERIOD_UNITS[unit]: n})


def _parse_field(field: str, lo: int, hi: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        rng, step = part, 1
        if "/" in part:
            rng, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) < 1:
                raise CronError(f"bad step in cron field {part!r}")
            step = int(step_s)
        if rng == "*":
            start, end = lo, hi
        elif "-" in rng:
            a, b = rng.split("-", 1)
            start, end = _as_int(a), _as_int(b)
        else:
            start = end = _as_int(rng)
        if start < lo or end > hi or start > end:
            raise CronError(f"cron field {part!r} out of range (allowed {lo}-{hi})")
        values.update(range(start, end + 1, step))
    return values


def _as_int(token: str) -> int:
    if not token.lstrip("-").isdigit():
        raise CronError(f"non-numeric cron value {token!r}")
    return int(token)


_Parsed = tuple[set[int], set[int], set[int], set[int], set[int], bool, bool]


def _parse_cron(expr: str) -> _Parsed:
    fields = expr.split()
    if len(fields) != 5:
        raise CronError(f"cron needs 5 fields, got {len(fields)}: {expr!r}")
    minute, hour, dom, month, dow = fields
    dow_norm = dow.replace("7", "0")  # Sunday is 0 or 7
    return (
        _parse_field(minute, 0, 59),
        _parse_field(hour, 0, 23),
        _parse_field(dom, 1, 31),
        _parse_field(month, 1, 12),
        _parse_field(dow_norm, 0, 6),
        dom.strip() != "*",
        dow.strip() != "*",
    )


def _matches(dt: datetime, parsed: _Parsed) -> bool:
    minutes, hours, doms, months, dows, dom_restricted, dow_restricted = parsed
    if dt.minute not in minutes or dt.hour not in hours or dt.month not in months:
        return False
    dom_match = dt.day in doms
    dow_match = (dt.isoweekday() % 7) in dows  # isoweekday: Mon=1..Sun=7 -> Sun=0..Sat=6
    if dom_restricted and dow_restricted:
        return dom_match or dow_match
    return dom_match and dow_match


def next_fire(expr: str, after: datetime) -> datetime:
    """Next firing strictly after *after* (an aware datetime).

    For a period token, ``after + delta``. For cron, the next matching whole minute.
    """
    expr = expr.strip()
    if not is_cron(expr):
        return after + parse_period(expr)
    parsed = _parse_cron(expr)
    candidate = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(_MAX_LOOKAHEAD_MIN):
        if _matches(candidate, parsed):
            return candidate
        candidate += timedelta(minutes=1)
    raise CronError(f"no cron match within lookahead for {expr!r}")


def fires_between(
    expr: str, after_exclusive: datetime, until_inclusive: datetime, *, cap: int = 10_000
) -> list[datetime]:
    """All fire times ``t`` with ``after < t <= until`` (bounded by *cap*)."""
    fires: list[datetime] = []
    current = next_fire(expr, after_exclusive)
    while current <= until_inclusive and len(fires) < cap:
        fires.append(current)
        current = next_fire(expr, current)
    return fires
