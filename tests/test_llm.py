"""Stage 3 LLM planner tests: guardrail clamping + silent fallback (docs/03, docs/08 G1-G4).

The network call is behind an injected stub, so nothing here hits the wire. A simple
deterministic cost model (cpu cheap, each GPU +$1) drives the budget/cost-delta gates.
"""

from __future__ import annotations

from types import SimpleNamespace

from hwsched.config import HwschedConfig
from hwsched.constants import modal_capabilities
from hwsched.planner.llm import LLMProposal, clamp_proposal, refine_plan
from hwsched.providers.fake import FakeProvider
from hwsched.scheduler import OnDemandRunner
from hwsched.spec import ResourcePlan, Signals
from hwsched.spec.enums import Device, WorkloadType
from hwsched.spec.signals import DeclaredSignals

CAPS = modal_capabilities()


class _FakeLLM:
    """Stub LLM client. ``response`` is returned verbatim, or raised if it's an Exception."""

    def __init__(self, response: str | Exception) -> None:
        self.response = response
        self.calls = 0

    def complete(self, system: str, user: str) -> str:
        self.calls += 1
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _base_plan(**over) -> ResourcePlan:
    fields = dict(device=Device.cpu, cpu_cores=1.0, memory_mib=1024,
                  est_task_time_s=30.0, confidence=0.4)
    fields.update(over)
    return ResourcePlan(**fields)


def _fake_est(plan: ResourcePlan):
    cost = plan.cpu_cores * 0.01
    if plan.device is Device.gpu:
        cost += plan.gpu_count * 1.0
    return SimpleNamespace(expected=cost)


def _clamp(proposal, base=None, *, budget=30.0, delta_max=1.0):
    return clamp_proposal(
        proposal, base or _base_plan(), CAPS,
        budget_remaining=budget, job_budget=None,
        cost_delta_max=delta_max, estimate_fn=_fake_est,
    )


# --------------------------------------------------------------------------- #
# clamp guardrails (pure)
# --------------------------------------------------------------------------- #
def test_applies_valid_gpu_upgrade_with_reason():
    plan, used, _ = _clamp(LLMProposal(device="gpu", gpu_type="L4", gpu_count=1, reason="needs a GPU"))
    assert used is True
    assert plan.device is Device.gpu and plan.gpu_type == "L4" and plan.gpu_count == 1


def test_rejects_upgrade_without_justification():
    plan, used, notes = _clamp(LLMProposal(device="gpu", gpu_type="L4", gpu_count=1, reason=""))
    assert used is False
    assert plan.device is Device.cpu  # kept the rule plan
    assert "justification" in notes[0]


def test_rejects_upgrade_beyond_cost_delta():
    plan, used, notes = _clamp(
        LLMProposal(device="gpu", gpu_type="L4", gpu_count=1, reason="x"), delta_max=0.5
    )
    assert used is False and plan.device is Device.cpu
    assert "cost delta" in notes[0]


def test_rejects_proposal_over_budget():
    plan, used, notes = _clamp(
        LLMProposal(device="gpu", gpu_type="L4", gpu_count=1, reason="x"), budget=0.5
    )
    assert used is False and plan.device is Device.cpu
    assert "budget" in notes[0]


def test_clamps_gpu_count_to_provider_cap():
    plan, used, _ = _clamp(
        LLMProposal(device="gpu", gpu_type="L4", gpu_count=999, reason="scale out"),
        delta_max=1e9,
    )
    assert used is True
    assert plan.gpu_count == 8  # L4 max_per_container (<= max_gpu_concurrency 10)


def test_memory_floored_at_rule_plan():
    # A proposal below the rule's memory must not under-provision (OOM risk).
    plan, used, _ = _clamp(LLMProposal(device="cpu", memory_mib=256, reason="trim"))
    assert used is True and plan.memory_mib == 1024


def test_cpu_clamped_to_provider_minimum():
    plan, used, _ = _clamp(LLMProposal(device="cpu", cpu_cores=0.0001, reason="tiny"))
    assert used is True and plan.cpu_cores == CAPS.min_cpu_cores


def test_unknown_gpu_type_falls_back_to_cheapest():
    plan, used, _ = _clamp(
        LLMProposal(device="gpu", gpu_type="NONEXISTENT", gpu_count=1, reason="gpu please"),
        delta_max=1e9,
    )
    assert used is True and plan.device is Device.gpu
    assert plan.gpu_type == CAPS.gpu_ladder()[0].name  # cheapest GPU


# --------------------------------------------------------------------------- #
# refine_plan: silent fallback + apply
# --------------------------------------------------------------------------- #
def _signals() -> Signals:
    return Signals(declared=DeclaredSignals(workload=WorkloadType.generic))


def _refine(client):
    return refine_plan(
        _signals(), _base_plan(), CAPS, HwschedConfig.defaults(),
        budget_remaining=30.0, job_budget=None, client=client, estimate_fn=_fake_est,
    )


def test_refine_falls_back_on_client_error():
    result = _refine(_FakeLLM(RuntimeError("network down")))
    assert result.used is False
    assert result.response is None
    assert result.plan.device is Device.cpu  # unchanged rule plan


def test_refine_falls_back_on_malformed_json():
    result = _refine(_FakeLLM("this is not json at all"))
    assert result.used is False


def test_refine_applies_valid_response():
    result = _refine(_FakeLLM('{"device":"cpu","cpu_cores":2,"reason":"more cores help"}'))
    assert result.used is True
    assert result.plan.cpu_cores == 2.0
    assert any("LLM" in r for r in result.plan.rationale)


# --------------------------------------------------------------------------- #
# runner gate: when is the LLM invoked?
# --------------------------------------------------------------------------- #
def _runner(client, *, use_llm: bool):
    cfg = HwschedConfig.model_validate({"planner": {"use_llm": use_llm}})
    return OnDemandRunner(cfg, FakeProvider(), llm_client=client)


def test_gate_skips_when_llm_disabled():
    fake = _FakeLLM('{"reason":"noop"}')
    result = _runner(fake, use_llm=False)._maybe_llm_refine(
        _signals(), _base_plan(confidence=0.1), _spec(), None, False
    )
    assert fake.calls == 0 and result.used is False


def test_gate_runs_when_forced_even_if_confident():
    fake = _FakeLLM('{"reason":"noop"}')
    _runner(fake, use_llm=False)._maybe_llm_refine(
        _signals(), _base_plan(confidence=0.95), _spec(), None, True
    )
    assert fake.calls == 1


def test_gate_runs_only_below_confidence_threshold():
    low = _FakeLLM('{"reason":"noop"}')
    _runner(low, use_llm=True)._maybe_llm_refine(_signals(), _base_plan(confidence=0.2), _spec(), None, False)
    assert low.calls == 1

    high = _FakeLLM('{"reason":"noop"}')
    _runner(high, use_llm=True)._maybe_llm_refine(_signals(), _base_plan(confidence=0.9), _spec(), None, False)
    assert high.calls == 0


def _spec():
    from hwsched.spec import JobSpec

    return JobSpec.model_validate({"name": "j", "entrypoint": "m:f", "workload": "generic"})
