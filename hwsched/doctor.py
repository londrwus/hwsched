"""``hwsched doctor``: check the pipe and the guards before you fill them (docs/12 L8).

Field record: all provider traffic went through an account-specific egress line; one line
delivered 263-369 KB/s against 24.6 MB/s direct. Containers sat ~96% idle waiting for
inputs, gRPC streams dropped and whole chunks retried from zero -- and nothing reported
it, the runs were just slow. Rule since: after binding any new account/line, measure a
multi-MB download through it; under ~1 MB/s, size jobs to the line (fewer concurrent jobs,
smaller payloads) and tell a human. If a job shows no progress after ~10 minutes,
diagnose at once instead of waiting.

No Modal import here (provider isolation): the SDK is only *located*.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import time
import urllib.request
from dataclasses import dataclass

from hwsched.config import HwschedConfig

SLOW_LINE_BPS = 1_000_000  # below ~1 MB/s the line, not the code, is the bottleneck
_PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy")


@dataclass
class Check:
    name: str
    status: str  # OK | WARN | FAIL | INFO
    detail: str

    def line(self) -> str:
        return f"{self.status:<4}  {self.name:<18} {self.detail}"


@dataclass
class Throughput:
    bytes_read: int
    seconds: float
    first_byte_s: float

    @property
    def bps(self) -> float:
        return self.bytes_read / self.seconds if self.seconds > 0 else 0.0


def measure_throughput(url: str, *, max_bytes: int = 5_000_000, timeout_s: float = 30.0) -> Throughput:
    """Download up to ``max_bytes`` of ``url`` (honours the *_PROXY env like the SDK does)."""
    t0 = time.monotonic()
    n, first = 0, 0.0
    with urllib.request.urlopen(url, timeout=timeout_s) as resp:  # noqa: S310 - user-chosen URL
        while n < max_bytes and time.monotonic() - t0 < timeout_s:
            chunk = resp.read(min(65536, max_bytes - n))
            if not chunk:
                break
            if n == 0:
                first = time.monotonic() - t0
            n += len(chunk)
    return Throughput(n, time.monotonic() - t0, first)


def run_checks(cfg: HwschedConfig, *, url: str | None = None) -> list[Check]:
    out: list[Check] = []
    has_sdk = importlib.util.find_spec("modal") is not None
    out.append(Check("modal SDK", "OK" if has_sdk else "WARN",
                     "importable" if has_sdk else "not installed (pip install hwsched[modal])"))
    exe = shutil.which("modal")
    out.append(Check("modal CLI", "OK" if exe else "WARN",
                     exe or "not on PATH: live bill reads (budget --live) need it"))
    prof = os.environ.get("MODAL_PROFILE")
    out.append(Check("profile", "INFO",
                     f"MODAL_PROFILE={prof}" if prof else "active profile from ~/.modal.toml "
                     "(pin MODAL_PROFILE in long-running daemons: a shared toml can switch under you)"))
    out.append(Check("cpu pinning", "OK" if cfg.modal.pin_cpu else "WARN",
                     "cpu=(n, n): request == limit" if cfg.modal.pin_cpu
                     else "OFF: containers may burst and bill the burst (field: ~3-4x the estimate)"))
    out.append(Check("stall guard", "OK" if cfg.modal.stall_grace_s > 0 else "WARN",
                     f"calls cancelled + retried {cfg.modal.stall_grace_s:.0f}s past their timeout"))
    proxy = next((v for v in _PROXY_VARS if os.environ.get(v)), None)
    out.append(Check("egress", "INFO", f"via {proxy}" if proxy else "direct (no *_PROXY set)"))
    if url:
        try:
            tp = measure_throughput(url)
            st = "OK" if tp.bps >= SLOW_LINE_BPS else "FAIL"
            hint = "" if st == "OK" else " -> SLOW LINE: fewer concurrent jobs, smaller payloads, tell a human"
            out.append(Check("throughput", st,
                             f"{tp.bps / 1e6:.2f} MB/s ({tp.bytes_read / 1e6:.1f} MB in {tp.seconds:.1f}s, "
                             f"first byte {tp.first_byte_s * 1000:.0f} ms){hint}"))
        except Exception as exc:  # noqa: BLE001 - report, never crash the doctor
            out.append(Check("throughput", "FAIL", f"{type(exc).__name__}: {str(exc)[:160]}"))
    return out
