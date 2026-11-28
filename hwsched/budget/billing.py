"""Live-bill reconciliation: money truth comes from the provider's bill (docs/12 L2).

Field record:
* A status card computed "credit left" from a stale cache and said ~$86 when $6.64 was
  left. Rule since: the only credit number anyone may quote is the one read from the bill
  NOW, with its timestamp and its source.
* Unpinned containers made the ledger UNDER-report real spend ~3x; two accounts hit the
  provider's spend limit. Padded estimates made it OVER-report ~4.4x elsewhere. Neither the
  ledger nor the estimate is the truth: ``used = max(ledger, bill)`` (fail closed), plus the
  not-yet-billed part of open commitments scaled by the measured bill/estimate ratio.
* A failed billing read used to return 0.0 silently, so every number downstream became the
  padded ledger quoted as if it were the bill. :class:`BillReader` records the failure and
  every report says "LEDGER FALLBACK" loudly.

Provider-agnostic: the reader takes a ``fetch(start_day, end_day) -> usd`` callable
(``ModalProvider.billed_usd``). Cached on disk with a short TTL (the bill API is slow and
rate-limited; past days change rarely -> longer TTL).
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from hwsched.store.base import LedgerState

Fetch = Callable[[str, str | None], float]

TODAY_TTL_S = 120.0
PAST_TTL_S = 3600.0


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


@dataclass
class BillReading:
    usd: float | None  # None = unreadable
    start_day: str
    at: float  # epoch seconds of the read (or of the cached read)
    source: str  # "bill" | "bill (cached Ns)" | "unreadable: <why>"

    @property
    def ok(self) -> bool:
        return self.usd is not None

    def stamp(self) -> str:
        return datetime.fromtimestamp(self.at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class BillReader:
    """Reads (and caches) the provider bill from ``start_day`` to now."""

    def __init__(
        self,
        fetch: Fetch,
        *,
        cache_path: str | Path | None = ".hwsched_runs/bill_cache.json",
        account: str = "default",
        clock: Callable[[], float] = time.time,
        warn: Callable[[str], None] | None = None,
    ) -> None:
        self._fetch = fetch
        self._cache = Path(cache_path) if cache_path else None
        self._account = account
        self._clock = clock
        self._warn = warn or (lambda m: print(m, file=sys.stderr))
        self.errors: dict[str, str] = {}

    # ---------------------------------------------------------------- cache
    def _load(self) -> dict[str, dict[str, float]]:
        if self._cache is None:
            return {}
        try:
            data = json.loads(self._cache.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _get(self, key: str, ttl: float) -> tuple[float, float] | None:
        e = self._load().get(key)
        if isinstance(e, dict) and self._clock() - float(e.get("ts", 0)) < ttl:
            return float(e["usd"]), float(e["ts"])
        return None

    def _put(self, key: str, usd: float) -> None:
        if self._cache is None:
            return
        try:
            now = self._clock()
            data = {
                k: v
                for k, v in self._load().items()
                if isinstance(v, dict) and now - float(v.get("ts", 0)) < 86400
            }
            data[key] = {"usd": usd, "ts": now}
            self._cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(self._cache)
        except OSError:
            pass

    # ---------------------------------------------------------------- reads
    def _unreadable(self, why: str, start_day: str) -> BillReading:
        first = self._account not in self.errors
        self.errors[self._account] = why
        if first:
            self._warn(
                f"hwsched WARNING: LIVE BILL UNREADABLE for {self._account} ({why}); numbers "
                "below are the LEDGER FALLBACK, not the bill -- do not quote them as the bill"
            )
        return BillReading(None, start_day, self._clock(), f"unreadable: {why}")

    def _read(self, key: str, ttl: float, start: str, end: str | None) -> tuple[float, float, bool]:
        hit = self._get(key, ttl)
        if hit is not None:
            return hit[0], hit[1], True
        usd = float(self._fetch(start, end))
        self._put(key, usd)
        return usd, self._clock(), False

    def since(self, start_day: str) -> BillReading:
        """Bill from ``start_day`` (inclusive) to now: full past days (TTL 1 h) + today
        (TTL 120 s). Never raises; an unreadable bill is a loud ``BillReading(None)``."""
        today = _today()
        acct = self._account
        try:
            usd_t, ts_t, cached_t = self._read(f"today:{acct}:{today}", TODAY_TTL_S, today, None)
            usd, ts, cached = usd_t, ts_t, cached_t
            if start_day < today:
                usd_p, ts_p, cached_p = self._read(
                    f"since:{acct}:{start_day}:{today}", PAST_TTL_S, start_day, today
                )
                usd, ts, cached = usd_p + usd_t, min(ts_p, ts_t), cached_p or cached_t
        except Exception as exc:  # noqa: BLE001 - any failure -> loud fallback, never a silent $0
            return self._unreadable(f"{type(exc).__name__}: {str(exc)[:200]}", start_day)
        age = self._clock() - ts
        return BillReading(usd, start_day, ts, f"bill (cached {age:.0f}s)" if cached else "bill")


@dataclass
class Reconciled:
    """What the guard should use, and where each number came from."""

    ledger: LedgerState  # with spent_this_month = the reconciled "used"
    billed: float | None
    ledger_spent: float
    used: float
    source: str
    at: str

    def lines(self) -> list[str]:
        b = f"${self.billed:.4f}" if self.billed is not None else "UNREADABLE"
        return [
            f"bill:       {b}  ({self.source}, read {self.at})",
            f"ledger:     ${self.ledger_spent:.4f}  (settled runs)",
            f"used:       ${self.used:.4f}  (= max(ledger, bill); fail closed)",
        ]


def reconcile(
    ledger: LedgerState,
    reading: BillReading,
    *,
    estimate_ratio: float | None = None,
) -> Reconciled:
    """Fold a bill reading into a ``LedgerState``.

    ``used = max(ledger spent, bill)``. In-flight ``committed`` estimates stay counted
    (not billed yet); pass ``estimate_ratio`` = measured bill / estimate (e.g. from
    :func:`hwsched.budget.policy.bill_to_estimate_ratio`) to count them at their realistic
    size instead of their padded size -- clamped to [0.1, 1.0] so it never trusts an
    estimate to be less than a tenth of the bill.
    """
    spent = float(ledger.spent_this_month)
    if reading.ok:
        used = max(spent, float(reading.usd or 0.0))
        source = reading.source
    else:
        used = spent
        source = f"LEDGER FALLBACK ({reading.source})"
    committed = float(ledger.committed)
    if estimate_ratio is not None and reading.ok:
        committed *= min(1.0, max(0.1, float(estimate_ratio)))
    new = ledger.model_copy(update={"spent_this_month": used, "committed": committed})
    return Reconciled(new, reading.usd, spent, used, source, reading.stamp())
