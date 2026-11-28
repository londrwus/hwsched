"""Ordered account pool with exhaustion detection and failover (docs/12 L7).

Field record: prepaid-credit accounts run dry mid-run. Without a pool, the run stops
(or worse: a shared ``~/.modal.toml`` with other projects' profiles silently fell back to
the FIRST profile in the file -- someone else's account). With one:

* an explicit, ordered list of OUR accounts; nothing outside it is ever used;
* an account is exhausted when the provider says so (spend limit / disabled /
  "exceeded its") OR its known credit left is below ``min_credit``;
* the next healthy account is chosen in list order; exhaustion is persisted with a time;
* fewer than ``min_healthy`` healthy accounts -> one alert per ``alert_every_s`` asking a
  human for the next account (never adds one itself);
* long-running processes that pinned an account keep it: they must be restarted.

``probe(account) -> str | None`` (an error text, or None when healthy) and
``credit_left(account) -> float | None`` are injected, so this is testable and
provider-agnostic. :func:`modal_activate` is the live switch for Modal profiles.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from hwsched.providers.remote import is_account_dead


@dataclass
class AccountPool:
    accounts: list[str]
    state_path: str | Path = ".hwsched_runs/accounts.json"
    min_credit: float = 0.5
    min_healthy: int = 2
    alert_every_s: float = 6 * 3600
    probe: Callable[[str], str | None] | None = None
    credit_left: Callable[[str], float | None] | None = None
    alert: Callable[[str], None] = field(default=lambda m: None)
    clock: Callable[[], float] = time.time

    # ---------------------------------------------------------------- state
    def _state(self) -> dict:
        try:
            data = json.loads(Path(self.state_path).read_text())
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("exhausted", {})
        data.setdefault("alerts", {})
        return data

    def _save(self, data: dict) -> None:
        p = Path(self.state_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(p)

    def mark_exhausted(self, account: str, why: str) -> None:
        data = self._state()
        data["exhausted"][account] = {"at": self.clock(), "why": why[:200]}
        self._save(data)

    def revive(self, account: str) -> None:
        """A human topped the account up."""
        data = self._state()
        data["exhausted"].pop(account, None)
        self._save(data)

    # ---------------------------------------------------------------- health
    def is_healthy(self, account: str, *, probe: bool = False) -> bool:
        if account not in self.accounts:
            return False
        if account in self._state()["exhausted"]:
            return False
        if self.credit_left is not None:
            left = self.credit_left(account)
            if left is not None and left < self.min_credit:
                self.mark_exhausted(account, f"credit left ${left:.2f} < ${self.min_credit:.2f}")
                return False
        if probe and self.probe is not None:
            err = self.probe(account)
            if err and is_account_dead(err):
                self.mark_exhausted(account, err)
                return False
        return True

    def healthy(self, *, probe: bool = False) -> list[str]:
        return [a for a in self.accounts if self.is_healthy(a, probe=probe)]

    def choose(self, current: str | None = None, *, probe: bool = True) -> str | None:
        """Keep ``current`` while healthy, else the first healthy account in list order.
        Alerts (rate-limited) when fewer than ``min_healthy`` remain; None = none left."""
        if current is not None and self.is_healthy(current, probe=probe):
            pick: str | None = current
        else:
            pick = next((a for a in self.accounts if self.is_healthy(a, probe=probe)), None)
        n = len(self.healthy())
        if n < self.min_healthy:
            self._alert_once(
                "runway",
                f"only {n} healthy account(s) left ({', '.join(self.healthy()) or 'none'}); "
                "add the next account",
            )
        return pick

    def on_error(self, account: str, error: BaseException | str) -> str | None:
        """Call on a failed remote call: an account-level error exhausts ``account`` and
        returns the next healthy one; any other error returns ``account`` unchanged."""
        if is_account_dead(error):
            self.mark_exhausted(account, str(error))
            return self.choose(None, probe=False)
        return account

    def _alert_once(self, kind: str, text: str) -> None:
        data = self._state()
        last = float(data["alerts"].get(kind, 0))
        if self.clock() - last < self.alert_every_s:
            return
        data["alerts"][kind] = self.clock()
        self._save(data)
        self.alert(text)


def modal_activate(profile: str) -> None:  # pragma: no cover - live path
    """Make ``profile`` the active Modal profile for NEW processes."""
    import shutil  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    exe = shutil.which("modal")
    if exe is None:
        raise RuntimeError("modal CLI not found on PATH")
    subprocess.run([exe, "profile", "activate", profile], check=True, capture_output=True, timeout=60)
