"""Failure classification + retry/escalation policy (docs/08 A1, D2; invariant #3).

Pure and provider-agnostic (imports only enums). Providers surface an error message
(and optionally a concrete class hint); ``classify_failure`` maps that to an
``ErrorClass``; ``decide_retry`` turns the class into a *bounded* retry decision the
dispatcher acts on. Two hard rules from docs/08:

  * Never infinite-retry a **deterministic** failure -- it will just fail again and burn
    budget (cross-cutting invariant #3).
  * Never infinite-retry **OOM** -- give it a bounded memory-escalation ladder
    (e.g. x1.5, x2.5 of the original), then fail with a clear message so history sizes
    memory higher next time (A1).

Transient classes (capacity/preemption/timeout/network) retry up to the JobSpec's
``retries`` budget -- capacity may free, a spot node may not be reclaimed next time.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from hwsched.spec.enums import ErrorClass

# Substring markers, checked most-specific first. Lower-cased before matching.
_OOM_MARKERS = (
    "out of memory", "outofmemory", "oomkilled", "cuda out of memory",
    "cuda_error_out_of_memory", "std::bad_alloc", "bad_alloc", "memoryerror",
    "cannot allocate memory", "killed", "exit code 137", "signal 9",
)
_TIMEOUT_MARKERS = ("timeout", "timed out", "timed-out", "deadline exceeded", "exceeded the timeout")
_PREEMPTION_MARKERS = ("preempt", "spot interrupt", "was reclaimed", "interrupted", "evicted")
_CAPACITY_MARKERS = (
    "capacity", "unavailable", "resourceexhausted", "no capacity", "out of capacity",
    "insufficient", "try again later", "quota", "rate limit", "429",
)
_TRANSIENT_MARKERS = (
    "connection reset", "connection aborted", "connection error", "network", "temporarily",
    "503", "502", "504", "broken pipe", "eof occurred", "read timed out",
)

# Account-level failures (checked FIRST): the workspace itself refuses work. Retrying on
# the same account fails identically and some providers disable the workspace after
# repeated over-limit launches (field: two accounts disabled). -> ErrorClass.budget,
# never retried; switch accounts (providers/accounts.py) or stop.
_ACCOUNT_MARKERS = (
    "spend limit", "workspace disabled", "workspace is disabled", "exceeded its",
    "payment required", "billing limit", "insufficient credit", "402",
)

# Classes that retry up to the JobSpec.retries budget (OOM has its own ladder).
RETRYABLE_TRANSIENT = frozenset(
    {ErrorClass.transient, ErrorClass.timeout, ErrorClass.capacity, ErrorClass.preemption}
)


def classify_failure(
    message: str | None,
    *,
    hint: ErrorClass = ErrorClass.none,
    exit_code: int | None = None,
) -> ErrorClass:
    """Map a failure to an ``ErrorClass``. A concrete provider ``hint`` wins; otherwise
    infer from ``exit_code`` and text markers. A failure with no transient signal is
    treated as ``deterministic`` (do not blindly retry -- invariant #3)."""
    if hint is not ErrorClass.none:
        return hint
    if exit_code == 137:  # 128 + SIGKILL: typically an OOM kill
        return ErrorClass.oom
    text = (message or "").lower()
    if not text:
        return ErrorClass.deterministic
    if any(m in text for m in _ACCOUNT_MARKERS):
        return ErrorClass.budget
    if any(m in text for m in _OOM_MARKERS):
        return ErrorClass.oom
    if any(m in text for m in _TIMEOUT_MARKERS):
        return ErrorClass.timeout
    if any(m in text for m in _PREEMPTION_MARKERS):
        return ErrorClass.preemption
    if any(m in text for m in _CAPACITY_MARKERS):
        return ErrorClass.capacity
    if any(m in text for m in _TRANSIENT_MARKERS):
        return ErrorClass.transient
    return ErrorClass.deterministic


@dataclass
class RetryDecision:
    """Whether to retry, why, and (for OOM) the escalated memory to pin next run."""

    retry: bool
    error_class: ErrorClass
    reason: str
    escalate_memory_mib: int | None = None
    oom_base_mib: int | None = None


def decide_retry(
    *,
    error_class: ErrorClass,
    attempts: int,
    max_retries: int,
    oom_retries: int,
    base_mib: int | None,
    memory_ladder: list[float],
) -> RetryDecision:
    """Decide retry vs terminal fail for one failed run.

    ``attempts`` is how many times this job has already run (>=1 at first failure).
    ``oom_retries`` is how many memory escalations have already happened; ``base_mib`` is
    the *original* plan memory the ladder multiplies (so x1.5/x2.5 are of the original,
    not compounding)."""
    if error_class is ErrorClass.deterministic:
        return RetryDecision(False, error_class,
                             "deterministic failure -- not retrying (would burn budget)")
    if error_class is ErrorClass.budget:
        return RetryDecision(False, error_class,
                             "budget failure -- handled by the guard, not retried here")
    if error_class is ErrorClass.oom:
        if base_mib is not None and oom_retries < len(memory_ladder):
            factor = memory_ladder[oom_retries]
            new_mib = int(math.ceil(base_mib * factor))
            return RetryDecision(
                True, error_class,
                f"OOM -> escalate memory x{factor:g} to {new_mib} MiB "
                f"(escalation {oom_retries + 1}/{len(memory_ladder)})",
                escalate_memory_mib=new_mib, oom_base_mib=base_mib,
            )
        return RetryDecision(
            False, error_class,
            "OOM repeated after the memory-escalation ladder was exhausted -- failing "
            "(history will size memory higher next time)",
        )
    if error_class in RETRYABLE_TRANSIENT:
        if attempts <= max_retries:
            return RetryDecision(True, error_class,
                                 f"{error_class.value} failure -> retry {attempts}/{max_retries}")
        return RetryDecision(False, error_class,
                             f"{error_class.value} failure -- retries ({max_retries}) exhausted")
    return RetryDecision(False, error_class, f"{error_class.value} failure -- not retrying")
