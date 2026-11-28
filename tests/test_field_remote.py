"""Remote-call guards (hwsched/providers/remote.py, docs/12 L4) with mock stalls."""

from __future__ import annotations

import threading
import time

import pytest

from hwsched.failure import classify_failure
from hwsched.providers.remote import (
    CallStalled,
    CallStats,
    StreamStalled,
    bounded_spawn,
    guard_stream,
    guarded_call,
    is_account_dead,
    is_connection_drop,
    run_isolated,
    wait_call,
)
from hwsched.spec.enums import ErrorClass


class FakeCall:
    """``get`` raises TimeoutError until ``ready_after`` polls, then returns ``value``.
    ``hang=True`` never finishes. ``drops`` = connection errors raised first."""

    _n = 0

    def __init__(self, value=None, *, ready_after=0, hang=False, drops=0, error=None):
        FakeCall._n += 1
        self.object_id = f"fc-{FakeCall._n}"
        self.value, self.ready_after, self.hang = value, ready_after, hang
        self.drops, self.error = drops, error
        self.polls = 0
        self.cancelled = False

    def get(self, timeout=None):
        self.polls += 1
        if self.drops > 0:
            self.drops -= 1
            raise ConnectionResetError("connection reset by peer")
        if self.error is not None:
            raise self.error
        if self.hang or self.polls <= self.ready_after:
            time.sleep(min(timeout or 0, 0.001))
            raise TimeoutError
        return self.value

    def cancel(self):
        self.cancelled = True


def test_account_and_drop_classification():
    assert is_account_dead("Workspace has exceeded its spend limit")
    assert not is_account_dead("ValueError: bad input")
    assert is_connection_drop(ConnectionResetError("x"))
    assert is_connection_drop(RuntimeError("SSL connection is closed"))
    assert not is_connection_drop(TimeoutError())
    assert not is_connection_drop(ValueError("division by zero"))
    assert not is_connection_drop(RuntimeError("billing: spend limit reached"))
    # account-level errors are never retried by the ladder
    assert classify_failure("Error: workspace has exceeded its spend limit") is ErrorClass.budget
    assert classify_failure("HTTP 402 Payment Required") is ErrorClass.budget


def test_wait_call_reattaches_on_drop_without_respawn():
    first = FakeCall("ok", drops=2)
    stats = CallStats()
    seen = []

    def reattach(cid):
        seen.append(cid)
        return first  # same call object: still running remotely

    assert wait_call(first, poll_s=0.001, reattach=reattach, stats=stats, sleep=lambda s: None) == "ok"
    assert stats["reattached"] == 2
    assert seen == [first.object_id, first.object_id]


def test_wait_call_raises_task_errors_unchanged():
    with pytest.raises(ValueError):
        wait_call(FakeCall(error=ValueError("bug")), poll_s=0.001)


def test_wait_call_deadline():
    with pytest.raises(CallStalled):
        wait_call(FakeCall(hang=True), poll_s=0.001, deadline=time.time() + 0.02)


def test_guarded_call_respawns_a_stalled_call_with_same_args():
    calls = []

    def spawn():
        c = FakeCall("result", hang=len(calls) == 0)  # first spawn hangs, second returns
        calls.append(c)
        return c

    stats = CallStats()
    assert guarded_call(spawn, stall_s=0.03, respawns=2, poll_s=0.001, stats=stats) == "result"
    assert len(calls) == 2 and calls[0].cancelled
    assert stats["stall_respawns"] == 1


def test_guarded_call_last_attempt_has_no_deadline():
    calls = []

    def spawn():
        c = FakeCall("late", ready_after=0 if len(calls) == 2 else 10**9)
        calls.append(c)
        return c

    assert guarded_call(spawn, stall_s=0.02, respawns=2, poll_s=0.001) == "late"
    assert len(calls) == 3


def test_bounded_spawn_width_order_and_cancel_on_early_exit():
    in_flight = 0
    peak = 0
    lock = threading.Lock()

    class Tracked(FakeCall):
        def get(self, timeout=None):
            nonlocal in_flight
            time.sleep(0.005)
            with lock:
                in_flight -= 1
            return self.value

    def spawn_one(x):
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        return Tracked(x * 10)

    out = dict(bounded_spawn(spawn_one, list(range(12)), width=3, poll_s=0.001))
    assert out == {i: i * 10 for i in range(12)}
    assert peak <= 3

    hung: list[FakeCall] = []

    def spawn_hang(x):
        c = FakeCall(x, hang=x > 0)
        hung.append(c)
        return c

    gen = bounded_spawn(spawn_hang, [0, 1, 2], width=3, poll_s=0.001)
    assert next(gen) == (0, 0)
    gen.close()  # consumer stops early -> in-flight calls cancelled
    time.sleep(0.05)
    assert all(c.cancelled for c in hung if c.value > 0)


def test_guard_stream_silence_and_errors():
    def silent():
        yield 1
        time.sleep(5)
        yield 2  # pragma: no cover

    g = guard_stream(silent(), stall_s=0.05)
    assert next(g) == 1
    with pytest.raises(StreamStalled):
        next(g)

    def broken():
        yield 1
        raise RuntimeError("stream reset")

    assert list_until_error(guard_stream(broken(), stall_s=1)) == ([1], StreamStalled)

    def dead():
        yield 1
        raise RuntimeError("workspace has exceeded its spend limit")

    assert list_until_error(guard_stream(dead(), stall_s=1)) == ([1], RuntimeError)
    assert list(guard_stream(iter([1, 2, 3]), stall_s=1)) == [1, 2, 3]


def list_until_error(gen):
    got = []
    try:
        for x in gen:
            got.append(x)
    except Exception as exc:  # noqa: BLE001
        return got, type(exc)
    return got, None


def test_run_isolated_timeout_and_success():
    ok = run_isolated("import sys; print(sys.argv[1])", ["hi"], timeout_s=30)
    assert ok is not None and ok.stdout.strip() == "hi"
    assert run_isolated("import time; time.sleep(5)", timeout_s=0.3) is None
