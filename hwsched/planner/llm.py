"""Stage 3: LLM-assisted plan proposal, fully guardrailed (docs/03 Stage 3; docs/08 G1-G4).

Runs only on low-confidence plans (or on request). The model receives the signals, the
rule-engine plan, the provider caps and the remaining budget, and returns a *structured*
proposal. Everything the model says is then **clamped**:

  * never exceed provider caps or the budget (the budget guard is still the final word);
  * any upgrade (costs more than the rule plan) needs a stated reason AND is capped by a
    cost delta;
  * memory may not drop below the rule floor (that risks the OOM the rule sizing avoided);
  * on ANY parse/network/timeout failure, fall back to the rule plan silently.

The clamp is a pure function (unit-tested against fixed/malformed proposals). The network
call is behind an injectable ``LLMClient`` so tests never hit the wire. ``refine_plan``
takes an ``estimate_fn`` so this module needs no dependency on the cost estimator.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from hwsched.config import HwschedConfig
from hwsched.spec import Capabilities, ResourcePlan, Signals
from hwsched.spec.enums import Device

# Hard upper rails independent of any provider number (defence in depth).
_MAX_CPU_CORES = 64.0
_MAX_MEMORY_MIB = 512 * 1024

_SYSTEM_PROMPT = (
    "You are a compute-sizing assistant for a serverless cloud. Given a workload's signals, "
    "a safe rule-based plan, the provider capabilities, and the remaining budget, propose a "
    "refined resource plan ONLY within the safe envelope. You may pick device, GPU type/count, "
    "CPU cores, and memory. Never exceed provider caps or the budget; prefer the cheapest option "
    "that meets the need; only upgrade beyond the rule plan when clearly justified. Respond with "
    "ONLY a JSON object: {\"device\":\"cpu\"|\"gpu\", \"gpu_type\":string|null, \"gpu_count\":int, "
    "\"cpu_cores\":number, \"memory_mib\":int, \"reason\":short string}."
)


class LLMError(RuntimeError):
    """Any failure talking to the LLM (network, auth, malformed response)."""


class LLMClient(Protocol):
    """Minimal chat interface. Real impl hits DeepSeek; tests inject a stub."""

    def complete(self, system: str, user: str) -> str: ...


class LLMProposal(BaseModel):
    """Strict schema for the model's reply; unknown keys ignored, all fields optional
    (a missing field means 'keep the rule plan's value')."""

    model_config = ConfigDict(extra="ignore")

    device: str | None = None
    gpu_type: str | None = None
    gpu_count: int | None = None
    cpu_cores: float | None = None
    memory_mib: int | None = None
    reason: str = ""


@dataclass
class RefineResult:
    plan: ResourcePlan
    used: bool
    prompt: str
    response: str | None
    note: str


# --------------------------------------------------------------------------- #
# real client (stdlib HTTP -> DeepSeek's OpenAI-compatible endpoint; no SDK dep)
# --------------------------------------------------------------------------- #
class DeepSeekClient:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = "deepseek-chat",
        base_url: str = "https://api.deepseek.com",
        timeout_s: float = 30.0,
        max_tokens: int = 400,
    ) -> None:
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY")
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.max_tokens = max_tokens

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def complete(self, system: str, user: str) -> str:
        if not self.api_key:
            raise LLMError("no DEEPSEEK_API_KEY set")
        body = json.dumps(
            {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
                "max_tokens": self.max_tokens,
                "stream": False,
            }
        ).encode()
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                payload = json.loads(resp.read().decode())
            return str(payload["choices"][0]["message"]["content"])
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError, OSError) as exc:
            raise LLMError(f"DeepSeek request failed: {exc}") from exc


# --------------------------------------------------------------------------- #
# refinement (I/O) + clamp (pure)
# --------------------------------------------------------------------------- #
def refine_plan(
    signals: Signals,
    base_plan: ResourcePlan,
    caps: Capabilities,
    config: HwschedConfig,
    *,
    budget_remaining: float | None,
    job_budget: float | None,
    client: LLMClient,
    estimate_fn: Any,
) -> RefineResult:
    """Ask the LLM to refine *base_plan*, then clamp. Falls back to *base_plan* on any
    failure (advisory only, docs/08 G2)."""
    user = _build_user_prompt(signals, base_plan, caps, budget_remaining, job_budget)
    try:
        raw = client.complete(_SYSTEM_PROMPT, user)
        proposal = LLMProposal.model_validate_json(_extract_json(raw))
    except Exception as exc:  # noqa: BLE001 - any failure -> silent fallback to the rule plan
        base_plan.add_reason(
            f"LLM stage skipped ({type(exc).__name__}: {exc}); using rule plan."
        )
        return RefineResult(base_plan, used=False, prompt=user, response=None,
                            note=f"fallback: {exc}")

    plan, used, notes = clamp_proposal(
        proposal, base_plan, caps,
        budget_remaining=budget_remaining, job_budget=job_budget,
        cost_delta_max=config.planner.llm_cost_delta_max_usd,
        estimate_fn=estimate_fn, model=config.planner.llm_model,
    )
    for note in notes:
        plan.add_reason("LLM: " + note)
    return RefineResult(plan, used=used, prompt=user, response=raw,
                        note=notes[0] if notes else "")


def clamp_proposal(
    proposal: LLMProposal,
    base: ResourcePlan,
    caps: Capabilities,
    *,
    budget_remaining: float | None,
    job_budget: float | None,
    cost_delta_max: float,
    estimate_fn: Any,
    model: str = "llm",
) -> tuple[ResourcePlan, bool, list[str]]:
    """Clamp a proposal into the safe envelope. Returns (plan, used, notes).

    ``used`` is False (and *base* returned unchanged) when the proposal is rejected -- over
    budget, an unjustified upgrade, or beyond the cost-delta cap.
    """
    plan = base.model_copy(deep=True)

    want_device = Device(proposal.device) if proposal.device in ("cpu", "gpu") else base.device
    if want_device is Device.gpu:
        gspec = caps.gpu_by_name(proposal.gpu_type or "") if proposal.gpu_type else None
        if gspec is None and base.device is Device.gpu and base.gpu_type_primary:
            gspec = caps.gpu_by_name(base.gpu_type_primary)
        if gspec is None:
            ladder = caps.gpu_ladder()
            gspec = ladder[0] if ladder else None
        if gspec is None:
            plan.device = Device.cpu  # provider has no GPUs; ignore the GPU proposal
        else:
            plan.device = Device.gpu
            plan.gpu_type = gspec.name
            want_count = proposal.gpu_count or base.gpu_count or 1
            plan.gpu_count = int(_clamp(want_count, 1, min(gspec.max_per_container,
                                                           caps.max_gpu_concurrency)))
    else:
        plan.device = Device.cpu
        plan.gpu_type = None
        plan.gpu_count = 0

    if proposal.cpu_cores is not None:
        plan.cpu_cores = _clamp(proposal.cpu_cores, caps.min_cpu_cores, _MAX_CPU_CORES)
    if proposal.memory_mib is not None:
        # floor at the rule plan's memory (never under-provision below the safe sizing).
        plan.memory_mib = int(_clamp(proposal.memory_mib, base.memory_mib, _MAX_MEMORY_MIB))

    # Cost gate: reject anything that breaks budget or is an unjustified/too-large upgrade.
    budget_cap = _min_present(budget_remaining, job_budget)
    new_cost = float(estimate_fn(plan).expected)
    base_cost = float(estimate_fn(base).expected)
    if budget_cap is not None and new_cost > budget_cap:
        return base, False, [f"proposal ${new_cost:.2f} > budget ${budget_cap:.2f}; kept rule plan"]
    if new_cost > base_cost + 1e-9:  # an upgrade
        if not proposal.reason.strip():
            return base, False, ["upgrade lacked justification; kept rule plan"]
        if new_cost - base_cost > cost_delta_max:
            return base, False, [
                f"upgrade cost delta ${new_cost - base_cost:.2f} > cap ${cost_delta_max:.2f}; "
                "kept rule plan"
            ]

    plan.confidence = min(0.98, base.confidence + 0.10)  # a vetted proposal raises confidence
    return plan, True, [f"{model}: {proposal.reason.strip()[:200] or 'refined within safe bounds'}"]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def _min_present(*values: float | None) -> float | None:
    present = [v for v in values if v is not None]
    return min(present) if present else None


def _extract_json(text: str) -> str:
    """Pull the first JSON object out of the reply (tolerates code fences / prose)."""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise LLMError("no JSON object in LLM response")
    return text[start : end + 1]


def _build_user_prompt(
    signals: Signals,
    plan: ResourcePlan,
    caps: Capabilities,
    budget_remaining: float | None,
    job_budget: float | None,
) -> str:
    payload = {
        "signals": {
            "workload": signals.declared.workload.value,
            "framework": signals.declared.framework,
            "precision": signals.declared.precision.value,
            "data_size_gb": signals.effective_size_gb,
            "n_tasks": signals.declared.n_tasks,
            "gpu_frameworks": sorted(signals.static.gpu_frameworks),
            "history_runs": signals.history.n_runs,
        },
        "rule_plan": {
            "device": plan.device.value,
            "gpu_type": plan.gpu_type_primary,
            "gpu_count": plan.gpu_count,
            "cpu_cores": plan.cpu_cores,
            "memory_mib": plan.memory_mib,
            "confidence": plan.confidence,
        },
        "capabilities": {
            "gpus": [{"name": g.name, "mem_gb": g.mem_gb, "usd_per_s": g.usd_per_s}
                     for g in caps.gpu_ladder()],
            "max_gpu_concurrency": caps.max_gpu_concurrency,
            "min_cpu_cores": caps.min_cpu_cores,
        },
        "budget_remaining_usd": budget_remaining,
        "job_budget_usd": job_budget,
    }
    return (
        "Refine this plan within the safe envelope. Return JSON only.\n"
        + json.dumps(payload, default=str)
    )
