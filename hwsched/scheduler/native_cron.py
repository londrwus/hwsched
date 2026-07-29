"""Native-cron cap policy (docs/06 section 3; docs/08 C4).

Modal's Starter plan allows only **5 deployed cron jobs**; a 6th fails at deploy time.
hwsched tracks how many native crons it has deployed (in the store) and applies this
*pure* admission policy before deploying another: refuse a new cron once the cap is
reached, warn as it is approached, and always steer the user to the hwsched-managed
scheduler (``schedule add``) which has no such limit.

Pure and provider-agnostic: it takes the set of already-deployed cron keys, the key of
the cron about to deploy, and the cap. Redeploying an already-tracked key is an update,
not a new slot, so it never trips the cap.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class NativeCronDecision:
    allowed: bool
    is_new: bool
    count_after: int  # deployed native crons after this action
    cap: int
    warning: str | None
    message: str


def evaluate_native_cron(
    existing_keys: Iterable[str], new_key: str, cap: int
) -> NativeCronDecision:
    """Decide whether deploying the cron *new_key* is allowed under *cap* deployed crons."""
    existing = set(existing_keys)
    is_new = new_key not in existing
    n = len(existing)

    if is_new and n >= cap:
        return NativeCronDecision(
            allowed=False, is_new=True, count_after=n, cap=cap, warning=None,
            message=(
                f"native Modal cron limit reached ({n}/{cap} deployed on the Starter plan); "
                f"refusing to deploy another. Use `hwsched schedule add` (hwsched-managed, "
                f"no native-cron slot, budget-checked each tick) for schedule #{n + 1}."
            ),
        )

    count_after = n if not is_new else n + 1
    warning = None
    # Warn once usage reaches the last slot (cap - 1) or the cap itself.
    if count_after >= max(1, cap - 1):
        verb = "redeploying" if not is_new else "deploying"
        warning = (
            f"native Modal cron usage {count_after}/{cap} after {verb} {new_key!r} -- "
            f"approaching the Starter cap; prefer `hwsched schedule add` beyond {cap}."
        )
    return NativeCronDecision(
        allowed=True, is_new=is_new, count_after=count_after, cap=cap, warning=warning,
        message=f"native cron {new_key!r} deployed ({count_after}/{cap})",
    )
