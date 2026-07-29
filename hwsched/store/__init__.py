"""Run store: persist RunRecords + ledger + per-signature stats."""

from __future__ import annotations

from hwsched.config import HwschedConfig
from hwsched.store.base import (
    HistoryStore,
    LedgerState,
    LedgerStore,
    NativeCronStore,
    QueueStore,
    RunStore,
    ScheduleStore,
    current_billing_window,
)

__all__ = [
    "HistoryStore",
    "LedgerStore",
    "QueueStore",
    "ScheduleStore",
    "NativeCronStore",
    "RunStore",
    "LedgerState",
    "current_billing_window",
    "open_store",
]


def open_store(config: HwschedConfig | None = None) -> RunStore:
    """Open the configured run store (default SQLite). Imported lazily."""
    cfg = config or HwschedConfig.defaults()
    backend = cfg.store.backend.lower()
    if backend in {"sqlite", "jsonl"}:
        from hwsched.store.sqlite import SqliteStore

        return SqliteStore(cfg.store.path, monthly_budget_usd=cfg.budget.monthly_usd,
                           reserve_usd=cfg.budget.reserve_usd)
    raise ValueError(f"unsupported store backend: {cfg.store.backend!r}")
