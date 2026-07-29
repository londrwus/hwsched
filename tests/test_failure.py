"""Failure classification + retry-policy unit tests (docs/08 A1, D2; invariant #3)."""

from __future__ import annotations

import pytest

from hwsched.failure import RetryDecision, classify_failure, decide_retry
from hwsched.spec.enums import ErrorClass

LADDER = [1.5, 2.5]


# --------------------------------------------------------------------------- #
# classify_failure
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("CUDA out of memory. Tried to allocate 2GB", ErrorClass.oom),
        ("Process killed (OOMKilled)", ErrorClass.oom),
        ("Function exceeded the timeout of 300s", ErrorClass.timeout),
        ("spot instance was reclaimed", ErrorClass.preemption),
        ("ResourceExhausted: no capacity for H100", ErrorClass.capacity),
        ("Connection reset by peer", ErrorClass.transient),
        ("HTTP 503 Service Unavailable", ErrorClass.capacity),
        ("ValueError: bad shape in user code", ErrorClass.deterministic),
        ("", ErrorClass.deterministic),
        (None, ErrorClass.deterministic),
    ],
)
def test_classify_from_message(message, expected):
    assert classify_failure(message) is expected


def test_provider_hint_wins_over_text():
    # A concrete hint from the provider overrides text inference.
    assert classify_failure("random text", hint=ErrorClass.preemption) is ErrorClass.preemption


def test_exit_code_137_is_oom():
    assert classify_failure("nonspecific", exit_code=137) is ErrorClass.oom


# --------------------------------------------------------------------------- #
# decide_retry
# --------------------------------------------------------------------------- #
def test_deterministic_never_retries():
    d = decide_retry(error_class=ErrorClass.deterministic, attempts=1, max_retries=3,
                     oom_retries=0, base_mib=1024, memory_ladder=LADDER)
    assert d.retry is False
    assert "not retrying" in d.reason


def test_budget_failure_not_retried_here():
    d = decide_retry(error_class=ErrorClass.budget, attempts=1, max_retries=3,
                     oom_retries=0, base_mib=1024, memory_ladder=LADDER)
    assert d.retry is False


@pytest.mark.parametrize("klass", [ErrorClass.transient, ErrorClass.timeout,
                                   ErrorClass.capacity, ErrorClass.preemption])
def test_transient_retries_within_budget(klass):
    assert decide_retry(error_class=klass, attempts=1, max_retries=2,
                        oom_retries=0, base_mib=None, memory_ladder=LADDER).retry is True
    assert decide_retry(error_class=klass, attempts=2, max_retries=2,
                        oom_retries=0, base_mib=None, memory_ladder=LADDER).retry is True


def test_transient_stops_when_budget_exhausted():
    d = decide_retry(error_class=ErrorClass.transient, attempts=3, max_retries=2,
                     oom_retries=0, base_mib=None, memory_ladder=LADDER)
    assert d.retry is False
    assert "exhausted" in d.reason


def test_oom_escalates_along_the_ladder():
    first: RetryDecision = decide_retry(error_class=ErrorClass.oom, attempts=1, max_retries=2,
                                        oom_retries=0, base_mib=1000, memory_ladder=LADDER)
    assert first.retry is True
    assert first.escalate_memory_mib == 1500  # 1000 * 1.5
    assert first.oom_base_mib == 1000

    second = decide_retry(error_class=ErrorClass.oom, attempts=2, max_retries=2,
                          oom_retries=1, base_mib=1000, memory_ladder=LADDER)
    assert second.retry is True
    assert second.escalate_memory_mib == 2500  # 1000 * 2.5 (of the ORIGINAL, not compounding)


def test_oom_fails_when_ladder_exhausted():
    d = decide_retry(error_class=ErrorClass.oom, attempts=3, max_retries=2,
                     oom_retries=2, base_mib=1000, memory_ladder=LADDER)
    assert d.retry is False
    assert "exhausted" in d.reason
