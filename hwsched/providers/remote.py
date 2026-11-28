"""Remote-call guards: every hang we hit in the field became one of these (docs/12 L4).

Field record (a month of ~100-container CPU fan-outs, millions of calls): each of the
hangs below stalled a run for 26-35 minutes before it was guarded.

* ``FunctionCall.get`` long-polled with no overall deadline -> 3 hung calls in one day.
  Fix: :func:`guarded_call` -- poll in short slices; a dropped connection RE-ATTACHES to
  the same call (it keeps running and is billed; never spawn it twice for that); a call
  still not back after ``stall_s`` is cancelled and re-spawned with the SAME arguments,
  at most ``respawns`` times. Only safe for deterministic / idempotent calls.
* A ``.map``/``starmap`` result stream stopped delivering WITHOUT raising (384 of 6,257
  results stuck). Fix: :func:`guard_stream` -- read the stream in a helper thread and
  raise :class:`StreamStalled` after ``stall_s`` of silence, so the caller can retry the
  pending inputs. Watch for silence, not only for errors.
* A retry re-used a dead connection and looped on "SSL connection is closed" (10,499 log
  lines, 35 min). Fix: :func:`run_isolated` -- retries that touch the network run in a
  fresh subprocess (fresh client, fresh connection) with a hard timeout.
* A consumer that stopped early left calls running (and billing). Fix:
  :func:`bounded_spawn` cancels every call still in flight when the consumer exits.

Everything here is duck-typed (``spawn(args) -> call``; ``call.get(timeout=)``,
``call.cancel()``, ``call.object_id``) so it is unit-testable without the Modal SDK. The
Modal-specific glue (``FunctionCall.from_id``) is passed in as ``reattach``.

General rule: every remote call gets (1) a deadline well above its normal duration,
(2) a bounded retry / re-spawn with the same deterministic arguments, (3) a fallback
path, and (4) a process-level progress watchdog for the paths you have not guarded yet.
"""

from __future__ import annotations

import concurrent.futures as cf
import contextlib
import queue as _queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

# Account-level failures: retrying (or falling back to another path on the SAME account)
# fails the same way. Surface them at once; switch accounts or stop (providers/accounts.py).
ACCOUNT_DEAD_MARKERS = (
    "spend limit",
    "workspace disabled",
    "is disabled",
    "exceeded its",
    "billing",
    "payment required",
)

# Connection-level failures where the remote call itself is still alive.
_DROP_MARKERS = (
    "connection reset",
    "connection aborted",
    "connection closed",
    "connection refused",
    "ssl",
    "eof occurred",
    "broken pipe",
    "stream removed",
    "stream terminated",
    "unavailable",
    "deadline exceeded",
    "goaway",
    "remote end closed",
    "temporarily",
    "503",
    "502",
    "504",
)
_DROP_TYPES = ("ConnectionError", "StreamTerminatedError", "ClientClosed")


class CallStalled(TimeoutError):
    """A remote call was not back within its stall deadline."""


class StreamStalled(RuntimeError):
    """A result stream delivered nothing for ``stall_s`` seconds (or died silently)."""


class RunAborted(RuntimeError):
    """The surrounding run was stopped while a call was being waited on."""


def is_account_dead(exc: BaseException | str) -> bool:
    """True for spend-limit / disabled-workspace style errors (never retry these)."""
    text = str(exc).lower()
    return any(m in text for m in ACCOUNT_DEAD_MARKERS)


def is_connection_drop(exc: BaseException) -> bool:
    """True when ``exc`` looks like a dropped client connection, not a task failure."""
    if is_account_dead(exc):
        return False
    if isinstance(exc, TimeoutError):  # builtin TimeoutError = "not finished yet"
        return False
    if isinstance(exc, ConnectionError):
        return True
    names = {t.__name__ for t in type(exc).__mro__}
    if names & set(_DROP_TYPES):
        return True
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(m in text for m in _DROP_MARKERS)


def backoff_s(attempt: int, base: float = 2.0, cap: float = 60.0) -> float:
    """Exponential backoff without jitter (deterministic, test-friendly)."""
    return min(cap, base * (2 ** max(0, attempt)))


@dataclass
class CallStats:
    """Counters a run can report (``reattached``, ``stall_respawns``, ``cancelled``)."""

    counts: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def bump(self, key: str, n: int = 1) -> None:
        with self._lock:
            self.counts[key] = self.counts.get(key, 0) + n

    def __getitem__(self, key: str) -> int:
        return self.counts.get(key, 0)


def wait_call(
    call: Any,
    *,
    deadline: float | None = None,
    poll_s: float = 30.0,
    reattach: Callable[[str], Any] | None = None,
    max_reattach: int = 5,
    stop: threading.Event | None = None,
    stats: CallStats | None = None,
    sleep: Callable[[float], None] | None = None,
) -> Any:
    """``call.get()`` in ``poll_s`` slices until it returns.

    * builtin ``TimeoutError`` from a slice = not finished yet: keep polling until
      ``deadline`` (epoch seconds) -> :class:`CallStalled`.
    * a dropped connection: back off, then re-attach to the SAME call
      (``reattach(call.object_id)``); at most ``max_reattach`` times.
    * anything else (the task's own error, an account-level error): raised as is.
    """
    stats = stats or CallStats()
    fails = 0
    while True:
        if stop is not None and stop.is_set():
            raise RunAborted("stopped while waiting on a remote call")
        try:
            return call.get(timeout=poll_s)
        except TimeoutError:
            if deadline is not None and time.time() > deadline:
                raise CallStalled(
                    f"call {getattr(call, 'object_id', '?')} not back by its deadline"
                ) from None
            continue
        except Exception as exc:
            if fails >= max_reattach or not is_connection_drop(exc):
                raise
            wait = backoff_s(fails)
            fails += 1
            stats.bump("reattached")
            if stop is not None:
                if stop.wait(wait):
                    raise RunAborted("stopped during a re-attach backoff") from exc
            else:
                (sleep or time.sleep)(wait)
            if reattach is not None and getattr(call, "object_id", None):
                try:
                    call = reattach(call.object_id)
                except Exception as exc2:  # keep the old handle; the next get counts again
                    if not is_connection_drop(exc2):
                        raise


def guarded_call(
    spawn: Callable[[], Any],
    *,
    stall_s: float,
    respawns: int = 2,
    poll_s: float = 30.0,
    reattach: Callable[[str], Any] | None = None,
    stop: threading.Event | None = None,
    stats: CallStats | None = None,
    on_spawn: Callable[[Any], None] | None = None,
) -> Any:
    """Spawn a DETERMINISTIC call and wait for it with a stall deadline.

    A call not back ``stall_s`` after its spawn is cancelled and spawned again (same
    arguments -- ``spawn`` is a closure over them), at most ``respawns`` times; the last
    attempt waits without a deadline (its own function timeout still applies remotely).
    Results are therefore unchanged by a stall -- only wall time is. Set ``stall_s`` well
    above the normal call duration (field value: 900 s for calls that take ~1-3 min).
    """
    stats = stats or CallStats()
    for attempt in range(respawns + 1):
        t0 = time.time()
        call = spawn()
        if on_spawn is not None:
            on_spawn(call)
        last = attempt >= respawns or stall_s <= 0
        try:
            return wait_call(
                call,
                deadline=None if last else t0 + stall_s,
                poll_s=poll_s,
                reattach=reattach,
                stop=stop,
                stats=stats,
            )
        except CallStalled:
            stats.bump("stall_respawns")
            with contextlib.suppress(Exception):  # best effort; an unread call is still billed
                call.cancel()
    raise AssertionError("unreachable")  # pragma: no cover


def bounded_spawn(
    spawn_one: Callable[[Any], Any],
    args: list[Any],
    *,
    width: int,
    stall_s: float = 0.0,
    respawns: int = 2,
    poll_s: float = 30.0,
    reattach: Callable[[str], Any] | None = None,
    stats: CallStats | None = None,
    max_threads: int = 256,
) -> Iterator[tuple[int, Any]]:
    """Run ``spawn_one(a)`` for each ``a`` with at most ``width`` calls in flight, started
    in list order; yield ``(index, result)`` as calls finish (``order_outputs=False``).

    ``width`` should be this job's container share (scheduler/share.py), one call per
    container. If the consumer stops early (break / exception), every call still running
    is cancelled -- an abandoned call keeps billing otherwise.
    """
    stats = stats or CallStats()
    stop = threading.Event()
    live: dict[int, Any] = {}
    lock = threading.Lock()

    def one(i: int) -> tuple[int, Any]:
        if stop.is_set():
            raise RunAborted("not spawned: run stopped")

        def remember(call: Any) -> None:
            with lock:
                live[i] = call

        try:
            res = guarded_call(
                lambda: spawn_one(args[i]),
                stall_s=stall_s,
                respawns=respawns,
                poll_s=poll_s,
                reattach=reattach,
                stop=stop,
                stats=stats,
                on_spawn=remember,
            )
        finally:
            with lock:
                live.pop(i, None)
        return i, res

    ex = cf.ThreadPoolExecutor(max_workers=max(1, min(width, len(args) or 1, max_threads)))
    futs = [ex.submit(one, i) for i in range(len(args))]
    try:
        for fu in cf.as_completed(futs):
            yield fu.result()
    finally:
        stop.set()
        for fu in futs:
            fu.cancel()
        with lock:
            pending = list(live.values())
        for call in pending:
            try:
                call.cancel()
                stats.bump("cancelled")
            except Exception:  # noqa: BLE001 - best effort
                pass
        ex.shutdown(wait=False)


_END = object()


def guard_stream(stream: Iterable[Any], *, stall_s: float) -> Iterator[Any]:
    """Yield from ``stream``; raise :class:`StreamStalled` after ``stall_s`` seconds with
    no item, or when the stream fails with a non-account error.

    Account-level errors (spend limit, disabled workspace) are re-raised unchanged: a
    retry or fallback on the same account would fail the same way. ``stall_s <= 0``
    disables the watchdog (errors are still wrapped).
    """
    if stall_s <= 0:
        try:
            yield from stream
        except GeneratorExit:
            raise
        except Exception as exc:
            if is_account_dead(exc):
                raise
            raise StreamStalled(f"{type(exc).__name__}: {str(exc)[:300]}") from exc
        return
    q: _queue.Queue[tuple[str, Any]] = _queue.Queue()

    def pump() -> None:
        try:
            for item in stream:
                q.put(("ok", item))
            q.put(("end", _END))
        except BaseException as exc:  # noqa: BLE001 - forwarded to the consumer
            q.put(("err", exc))

    threading.Thread(target=pump, daemon=True, name="hwsched-stream-pump").start()
    while True:
        try:
            kind, item = q.get(timeout=stall_s)
        except _queue.Empty:
            raise StreamStalled(f"stream stalled: no result for {stall_s:g}s") from None
        if kind == "end":
            return
        if kind == "err":
            if is_account_dead(item):
                raise item
            raise StreamStalled(f"{type(item).__name__}: {str(item)[:300]}") from item
        yield item


def run_isolated(
    code: str, argv: list[str] | None = None, *, timeout_s: float = 240.0
) -> subprocess.CompletedProcess[str] | None:
    """Run ``python -c code argv...`` in a FRESH process with a hard timeout.

    Use it for retries that touch the network after a connection died (re-uploads,
    re-deploys): the child builds a fresh client and a fresh connection, and a hang is
    bounded. Returns the completed process, or ``None`` on timeout (caller continues
    with its own retry/fallback)."""
    try:
        return subprocess.run(
            [sys.executable, "-c", code, *(argv or [])],
            timeout=timeout_s,
            capture_output=True,
            text=True,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
