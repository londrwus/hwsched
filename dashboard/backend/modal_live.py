"""Live Modal integration for the dashboard.

Given an :class:`~dashboard.backend.accounts.Account` that carries Modal API
credentials (``token_id`` / ``token_secret``), this module fetches *real* data
from the Modal control plane:

* workspace identity          (``WorkspaceNameLookup``)
* month-to-date metered spend (``WorkspaceBillingSummary.metered_cost``)
* running / deployed apps      (``AppList``)
* per-app / per-day / per-resource cost breakdown (``WorkspaceBillingReport``)

Everything is best-effort and defensive: any failure for one account yields a
``ModalSnapshot(ok=False, error=...)`` rather than raising, so one bad token
never 500s the dashboard. Results are cached per account for a short TTL so the
frontend's frequent polling does not hammer Modal's API.

This is the *only* place in the dashboard that imports the Modal SDK. It stays
read-only: it never deploys, submits, or mutates anything on Modal.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from dashboard.backend.accounts import Account

# Cache: account_id -> (fetched_at_monotonic, snapshot). Guarded by a lock so
# concurrent requests (uvicorn runs sync endpoints in a threadpool) are safe.
_CACHE: dict[str, tuple[float, ModalSnapshot]] = {}
_CACHE_LOCK = threading.Lock()
_DEFAULT_TTL = 10.0  # seconds

# The billing report is rate-limited by Modal ("Rate limit exceeded for workspace
# billing report requests") and is far more expensive than AppList, so it gets its
# own long TTL: apps/spend refresh every few seconds, billing every few minutes.
# Without this the background refresher (every 12s x N accounts) trips the limit and
# every billing-derived view -- history, spend series, per-resource breakdown --
# silently blanks out.
# Modal meters in hourly buckets, so refreshing the breakdown faster than this buys
# nothing -- and the headline spend figure (metered_cost, from the much cheaper billing
# *summary*) is still refreshed every cycle, so the budget number stays current.
_BILLING_TTL = 1800.0
_BILLING_RETRY_TTL = 120.0  # after a failure, retry sooner than the happy-path TTL
_BILLING_RATE_LIMIT_TTL = 900.0  # ... but back off hard when it was a rate limit
# Modal rejects hourly reports spanning more than 7 days.
_HOURLY_SPAN_DAYS = 7


# --------------------------------------------------------------------------- #
# data shapes
# --------------------------------------------------------------------------- #
@dataclass
class ModalApp:
    """One Modal app as reported by ``AppList`` (a unit of running work)."""

    app_id: str
    name: str
    description: str
    state: str  # normalized token: running | deployed | stopped | ...
    raw_state: str  # APP_STATE_*
    created_at: float | None  # epoch seconds (UTC)
    stopped_at: float | None
    n_running_tasks: int


@dataclass
class ModalReportRow:
    """One row of the workspace billing report (an object over an interval)."""

    object_id: str
    description: str
    environment: str
    interval_start: datetime | None
    cost: float
    by_resource: dict[str, float] = field(default_factory=dict)


@dataclass
class ModalSnapshot:
    """Everything one Modal account contributes to the dashboard."""

    account_id: str
    ok: bool = True
    error: str | None = None
    workspace: str | None = None
    spent_usd: float = 0.0  # metered cost, month-to-date
    plan_cost: float = 0.0
    apps: list[ModalApp] = field(default_factory=list)
    report: list[ModalReportRow] = field(default_factory=list)
    fetched_at: str | None = None  # ISO-8601 UTC
    # Billing is fetched on its own slow cycle (see _BILLING_TTL) and can fail
    # independently of the rest of the snapshot -- typically a rate limit. When it
    # does, ``report`` holds the last good rows and these say so, rather than the
    # dashboard quietly reporting $0 of spend.
    billing_ok: bool = True
    billing_error: str | None = None

    @property
    def running_tasks(self) -> int:
        return sum(a.n_running_tasks for a in self.apps if a.n_running_tasks > 0)

    @property
    def active_apps(self) -> int:
        return sum(1 for a in self.apps if a.state == "running")

    @property
    def deployed_apps(self) -> int:
        return sum(1 for a in self.apps if a.state == "deployed")


# --------------------------------------------------------------------------- #
# parsing helpers
# --------------------------------------------------------------------------- #
def _to_float(value: str | float | None) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


_STATE_MAP = {
    "APP_STATE_EPHEMERAL": "running",
    "APP_STATE_DETACHED": "running",
    "APP_STATE_DERIVED": "running",
    "APP_STATE_INITIALIZING": "running",
    "APP_STATE_DEPLOYED": "deployed",
    "APP_STATE_STOPPING": "stopping",
    "APP_STATE_STOPPED": "stopped",
    "APP_STATE_DISABLED": "stopped",
    "APP_STATE_DETACHED_DISCONNECTED": "stopped",
    "APP_STATE_UNSPECIFIED": "unknown",
}


def _norm_state(raw_state_name: str, n_running_tasks: int) -> str:
    token = _STATE_MAP.get(raw_state_name, "unknown")
    # A deployed app with live tasks is effectively running right now.
    if token == "deployed" and n_running_tasks > 0:
        return "running"
    return token


def _ts(value) -> float | None:
    """Epoch seconds from a Modal timestamp field, or None when unset.

    Current Modal SDKs hand these back as plain floats (``created_at=1784918215.4``);
    older ones used protobuf ``Timestamp`` messages. Handle both -- reading only the
    protobuf shape silently returned None for every app, which left every job with no
    start time and a bogus "now" fallback.
    """
    if isinstance(value, (int, float)):
        return float(value) or None
    try:
        secs = value.seconds
        if not secs:
            return None
        return float(secs) + value.nanos / 1e9
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# persistent event loop + per-account clients
# --------------------------------------------------------------------------- #
# One long-lived asyncio loop runs in a daemon thread; all Modal client I/O happens on
# it, and clients are opened once per account and reused. Repeatedly opening/closing a
# client on throwaway loops (the old approach) leaked gRPC channels on Windows and made
# fetches degrade from ~2s to ~20s; persistent clients keep every refresh cheap.
_LOOP: asyncio.AbstractEventLoop | None = None
_LOOP_LOCK = threading.Lock()
_CLIENTS: dict[str, object] = {}  # account_id -> _Client (touched only on the loop thread)


def _get_loop() -> asyncio.AbstractEventLoop:
    global _LOOP
    if _LOOP is not None:
        return _LOOP
    with _LOOP_LOCK:
        if _LOOP is None:
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, name="modal-io-loop", daemon=True).start()
            _LOOP = loop
    return _LOOP


def _submit(coro, timeout: float = 30.0):
    """Run a coroutine on the shared loop from any thread; block for its result."""
    fut = asyncio.run_coroutine_threadsafe(coro, _get_loop())
    return fut.result(timeout=timeout)


async def _client_for(account: Account):
    """Return a cached open client for the account, opening it once if needed."""
    client = _CLIENTS.get(account.id)
    if client is not None:
        return client
    from modal.client import _Client  # noqa: PLC0415

    client = await _Client.from_credentials(account.token_id, account.token_secret)
    _CLIENTS[account.id] = client
    return client


async def _drop_client(account_id: str) -> None:
    client = _CLIENTS.pop(account_id, None)
    if client is not None:
        with contextlib.suppress(Exception):
            await client._close()


# --------------------------------------------------------------------------- #
# billing report (slow cycle, cached separately from the rest of the snapshot)
# --------------------------------------------------------------------------- #
@dataclass
class _BillingEntry:
    rows: list[ModalReportRow]  # daily + hourly, the full month-to-date view
    ok: bool
    error: str | None
    fetched_at: float  # time.monotonic()
    rate_limited: bool = False
    # The daily half covers days that have closed and can no longer change, so it is
    # kept and reused until the 7-day hourly window slides onto a new midnight. Steady
    # state is then one RPC per refresh instead of two.
    daily: list[ModalReportRow] = field(default_factory=list)
    daily_split: datetime | None = None


# account_id -> _BillingEntry. Touched only from the shared loop thread.
_BILLING: dict[str, _BillingEntry] = {}
# Billing reports go out one at a time rather than N-at-once on a refresh cycle:
# the burst is what trips Modal's limiter, and this data changes by the hour anyway.
_BILLING_GATE = asyncio.Semaphore(1)


def _is_rate_limit(exc: Exception) -> bool:
    return "rate limit" in str(exc).lower() or type(exc).__name__ == "ResourceExhaustedError"


async def _report_rows(stub, api_pb2, resolution: str, start, end) -> list[ModalReportRow]:
    """Stream one WorkspaceBillingReport window at the given resolution."""
    rreq = api_pb2.WorkspaceBillingReportRequest(resolution=resolution)
    rreq.start_timestamp.FromDatetime(start)
    rreq.end_timestamp.FromDatetime(end)
    rows: list[ModalReportRow] = []
    async for item in stub.WorkspaceBillingReport.unary_stream(rreq):
        rows.append(
            ModalReportRow(
                object_id=item.object_id,
                description=item.description or "",
                environment=item.environment_name or "",
                interval_start=(
                    item.interval.ToDatetime(tzinfo=UTC) if item.HasField("interval") else None
                ),
                cost=_to_float(item.cost),
                by_resource={k: _to_float(v) for k, v in item.cost_by_resource.items()},
            )
        )
    return rows


async def _fetch_billing_rows(
    stub, api_pb2, start: datetime, now: datetime, prev: _BillingEntry | None
) -> tuple[list[ModalReportRow], list[ModalReportRow], datetime]:
    """Month-to-date billing rows, including **today**.

    Daily resolution omits the current, still-open day, so anything run today billed $0
    and never showed up in history or the spend breakdown. Hourly covers today but Modal
    caps its span at 7 days -- so ask hourly for the recent window and daily for whatever
    precedes it. The two windows are split on a UTC midnight and each side is filtered to
    its own range, so no interval can be counted twice.

    Returns ``(all_rows, daily_rows, split)``; the daily half is reused from ``prev``
    while the split is unchanged, since closed days cannot change.
    """
    split = (now - timedelta(days=_HOURLY_SPAN_DAYS - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    split = max(split, start)

    if prev is not None and prev.daily_split == split:
        daily = prev.daily
    elif split > start:
        rows = await _report_rows(stub, api_pb2, "d", start, split)
        daily = [r for r in rows if r.interval_start is not None and r.interval_start < split]
    else:
        daily = []

    hourly = await _report_rows(stub, api_pb2, "h", split, now + timedelta(hours=1))
    hourly = [r for r in hourly if r.interval_start is None or r.interval_start >= split]
    return daily + hourly, daily, split


async def _billing_for(account: Account, stub, api_pb2, start, now) -> _BillingEntry:
    """Return billing rows for the account, refetching only when the slow TTL expires.

    On failure the previous rows are retained (a rate limit must not blank out the
    spend history) and the error is recorded so callers can label the data as stale.
    """
    def _ttl(entry: _BillingEntry) -> float:
        if entry.ok:
            return _BILLING_TTL
        return _BILLING_RATE_LIMIT_TTL if entry.rate_limited else _BILLING_RETRY_TTL

    prev = _BILLING.get(account.id)
    if prev is not None and (time.monotonic() - prev.fetched_at) < _ttl(prev):
        return prev

    if _BILLING_GATE.locked():
        # Another account is fetching. Don't queue behind it -- the snapshot has a hard
        # per-account timeout and would fail. Serve what we have; the refresh cycle comes
        # round every few seconds, so each account gets its turn shortly.
        return prev if prev is not None else _BillingEntry([], True, None, 0.0)

    async with _BILLING_GATE:
        # Another account's fetch may have taken a while; re-check before spending a call.
        prev = _BILLING.get(account.id)
        if prev is not None and (time.monotonic() - prev.fetched_at) < _ttl(prev):
            return prev
        try:
            rows, daily, split = await _fetch_billing_rows(stub, api_pb2, start, now, prev)
            entry = _BillingEntry(
                rows=rows,
                ok=True,
                error=None,
                fetched_at=time.monotonic(),
                daily=daily,
                daily_split=split,
            )
        except Exception as exc:  # noqa: BLE001 -- keep last-good rows, report the failure
            entry = _BillingEntry(
                rows=prev.rows if prev is not None else [],
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                fetched_at=time.monotonic(),
                rate_limited=_is_rate_limit(exc),
                daily=prev.daily if prev is not None else [],
                daily_split=prev.daily_split if prev is not None else None,
            )
        _BILLING[account.id] = entry
        return entry


# --------------------------------------------------------------------------- #
# the actual RPC calls
# --------------------------------------------------------------------------- #
async def _fetch_async(account: Account) -> ModalSnapshot:
    """Fetch a live snapshot for one account. Never raises.

    Reuses a **persistent** per-account Modal client (opened once, kept on the shared
    event loop) so repeated refreshes don't re-handshake or leak gRPC connections.
    """
    from google.protobuf.empty_pb2 import Empty  # noqa: PLC0415
    from modal_proto import api_pb2  # noqa: PLC0415

    snap = ModalSnapshot(account_id=account.id)
    try:
        client = await _client_for(account)
        stub = client.stub

        # 1) identity
        try:
            who = await stub.WorkspaceNameLookup(Empty())
            snap.workspace = who.username or None
        except Exception:  # noqa: BLE001
            pass

        # 2) month-to-date metered spend (best-effort; the request shape has changed
        #    across Modal SDK versions, so only set fields that actually exist).
        now = datetime.now(UTC)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        metered = 0.0
        try:
            sreq = api_pb2.WorkspaceBillingSummaryRequest()
            fields = sreq.DESCRIPTOR.fields_by_name
            if "start_timestamp" in fields:
                sreq.start_timestamp.FromDatetime(start)
            if "end_timestamp" in fields:
                sreq.end_timestamp.FromDatetime(now)
            summ = await stub.WorkspaceBillingSummary(sreq)
            metered = _to_float(summ.metered_cost)
            snap.plan_cost = _to_float(summ.plan_cost)
        except Exception:  # noqa: BLE001
            pass

        # 3) apps (units of running work)
        try:
            areq = api_pb2.AppListRequest()
            aresp = await stub.AppList(areq)
            apps: list[ModalApp] = []
            for a in aresp.apps:
                raw = api_pb2.AppState.Name(a.state)
                n_tasks = int(getattr(a, "n_running_tasks", 0) or 0)
                apps.append(
                    ModalApp(
                        app_id=a.app_id,
                        name=(a.name or a.description or a.app_id),
                        description=a.description or "",
                        state=_norm_state(raw, n_tasks),
                        raw_state=raw,
                        created_at=_ts(a.created_at),
                        stopped_at=_ts(a.stopped_at),
                        n_running_tasks=n_tasks,
                    )
                )
            snap.apps = apps
        except Exception:  # noqa: BLE001
            pass

        # 4) per-app / per-day / per-resource cost breakdown (slow cycle, see _BILLING_TTL)
        billing = await _billing_for(account, stub, api_pb2, start, now)
        snap.report = billing.rows
        snap.billing_ok = billing.ok
        snap.billing_error = billing.error

        # Authoritative month-to-date spend: the billing report now covers today (daily
        # + hourly split), and metered_cost is a live figure straight from the workspace
        # summary. Take whichever is larger so neither a lagging report nor a failed
        # summary call can under-report spend against a hard budget.
        report_total = sum(r.cost for r in snap.report)
        snap.spent_usd = max(report_total, metered)
        snap.ok = True
    except Exception as exc:  # noqa: BLE001 -- bad creds / network: degrade, don't crash
        snap.ok = False
        snap.error = f"{type(exc).__name__}: {exc}"
        # Drop a possibly-broken client so the next cycle reconnects cleanly.
        await _drop_client(account.id)

    snap.fetched_at = datetime.now(UTC).isoformat()
    return snap


async def _fetch_one_guarded(account: Account, per_account_timeout: float) -> ModalSnapshot:
    """Fetch one account with a hard timeout so a single hung account can't stall the batch."""
    try:
        return await asyncio.wait_for(_fetch_async(account), timeout=per_account_timeout)
    except Exception as exc:  # noqa: BLE001
        await _drop_client(account.id)
        return ModalSnapshot(account_id=account.id, ok=False, error=f"{type(exc).__name__}: {exc}")


async def _fetch_many_async(
    accounts: list[Account], per_account_timeout: float = 12.0
) -> dict[str, ModalSnapshot]:
    results = await asyncio.gather(
        *(_fetch_one_guarded(a, per_account_timeout) for a in accounts)
    )
    return {snap.account_id: snap for snap in results}


# Single-flight lock: serializes the *fetch* so concurrent requests never trigger
# a thundering herd of Modal client connections (5 endpoints x N accounts at once).
# The first caller fetches; the rest block briefly, then reuse the now-warm cache.
_FETCH_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# public entrypoint (cached, single-flight)
# --------------------------------------------------------------------------- #
def _partition(accounts: list[Account], ttl: float) -> tuple[dict[str, ModalSnapshot], list[Account]]:
    """Split accounts into (fresh-from-cache, stale-needing-fetch)."""
    now = time.monotonic()
    fresh: dict[str, ModalSnapshot] = {}
    stale: list[Account] = []
    with _CACHE_LOCK:
        for acct in accounts:
            hit = _CACHE.get(acct.id)
            if hit is not None and (now - hit[0]) < ttl:
                fresh[acct.id] = hit[1]
            else:
                stale.append(acct)
    return fresh, stale


def get_snapshots(accounts: list[Account], ttl: float = _DEFAULT_TTL) -> dict[str, ModalSnapshot]:
    """Return live Modal snapshots for ``accounts``, using a short TTL cache.

    Fresh accounts are served straight from the cache. Stale/missing ones are
    fetched concurrently in one event loop, but **single-flight**: only one caller
    fetches at a time (others wait on ``_FETCH_LOCK`` and then reuse the refreshed
    cache), so a burst of dashboard requests never fans out to dozens of Modal
    connections. Never raises.
    """
    fresh, stale = _partition(accounts, ttl)
    if not stale:
        return fresh

    with _FETCH_LOCK:
        # Re-check under the lock: another caller may have just refreshed these.
        fresh, stale = _partition(accounts, ttl)
        if stale:
            fetched = _submit(_fetch_many_async(stale), timeout=30.0)
            stamp = time.monotonic()
            with _CACHE_LOCK:
                for acct_id, snap in fetched.items():
                    # Keep the last good snapshot if this fetch failed and we had one.
                    prev = _CACHE.get(acct_id)
                    if not snap.ok and prev is not None and prev[1].ok:
                        snap = prev[1]
                    _CACHE[acct_id] = (stamp, snap)
                    fresh[acct_id] = snap

    return fresh


# --------------------------------------------------------------------------- #
# background cache warmer -- keeps the cache hot so requests never block on Modal
# --------------------------------------------------------------------------- #
_REFRESHER_STARTED = threading.Event()


def start_background_refresh(resolve_accounts_fn, interval: float = 12.0) -> None:
    """Start a daemon thread that keeps live-Modal snapshots warm.

    ``resolve_accounts_fn`` returns the current account list (re-read each cycle so
    edits to accounts.json are picked up). Idempotent: only one thread ever starts.
    """
    if _REFRESHER_STARTED.is_set():
        return
    _REFRESHER_STARTED.set()

    def _loop() -> None:
        while True:
            try:
                accounts = [a for a in resolve_accounts_fn() if a.has_modal_creds]
                if accounts:
                    # ttl=0 forces a refresh every cycle so the cache never goes stale.
                    get_snapshots(accounts, ttl=0.0)
            except Exception:  # noqa: BLE001 -- background loop must never die
                pass
            time.sleep(interval)

    threading.Thread(target=_loop, name="modal-cache-warmer", daemon=True).start()
