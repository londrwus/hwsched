"""B7: provider cleanup fires once a run is TERMINAL, never while it is in flight.

The runner calls ``provider.cleanup(handle)`` from ``_finalize`` -- the single point both
the synchronous ``run`` and the detached ``reap`` paths reach only after a terminal
status. That lets the Modal adapter stop a one-shot run's deployed app without ever
orphaning in-flight work (docs/08 E4). The Modal implementation itself is live-only; here
we assert the wiring with a recording fake and check the Modal cleanup never raises.
"""

from __future__ import annotations

from hwsched.config import HwschedConfig
from hwsched.providers.fake import FakeProvider
from hwsched.providers.modal import ModalProvider
from hwsched.scheduler import OnDemandRunner
from hwsched.spec import Handle, JobSpec, JobStatus
from hwsched.spec.enums import JobState
from hwsched.store.sqlite import SqliteStore


class _CleanupRecordingProvider(FakeProvider):
    def __init__(self, *args, hold: bool = False, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.hold = hold
        self.cleaned: list[str] = []

    def status(self, handle) -> JobStatus:
        if self.hold:
            return JobStatus(state=JobState.running, total_tasks=1, completed_tasks=0)
        return super().status(handle)

    def cleanup(self, handle) -> None:
        self.cleaned.append(handle.id)


def _spec() -> JobSpec:
    return JobSpec.model_validate({"name": "j", "entrypoint": "m:f", "workload": "param_sweep"})


def _runner(tmp_path, provider):
    store = SqliteStore(str(tmp_path / "c.db"), monthly_budget_usd=30.0, reserve_usd=0.0)
    return OnDemandRunner(HwschedConfig.defaults(), provider, store=store)


def test_sync_run_cleans_up_on_completion(tmp_path):
    provider = _CleanupRecordingProvider(hold=False)
    result = _runner(tmp_path, provider).run(_spec())
    assert result.status is JobState.succeeded
    assert provider.cleaned == [result.handle.id]  # deployed app stopped after completion


def test_in_flight_run_is_not_cleaned_up(tmp_path):
    # Detached submit (max_wait_s=0) of a job that is still running -> no finalize, no cleanup
    # (the app must survive so `reap` can reconnect, E4).
    provider = _CleanupRecordingProvider(hold=True)
    runner = _runner(tmp_path, provider)
    result = runner.run(_spec(), max_wait_s=0.0, poll_interval_s=0.0)
    assert result.status is JobState.running
    assert provider.cleaned == []

    # Once it settles, reap finalizes it AND cleans up -- exactly once.
    provider.hold = False
    record = runner.reap(result.run_id, result.handle, _spec(), result.plan)
    assert record is not None
    assert provider.cleaned == [result.handle.id]


def test_cleanup_failure_does_not_break_the_run(tmp_path):
    class _BoomProvider(_CleanupRecordingProvider):
        def cleanup(self, handle) -> None:
            raise RuntimeError("stop failed")

    result = _runner(tmp_path, _BoomProvider()).run(_spec())
    assert result.status is JobState.succeeded  # cleanup error is swallowed


# --------------------------------------------------------------------------- #
# Modal cleanup is best-effort and never raises, even with nothing to stop.
# --------------------------------------------------------------------------- #
def test_modal_cleanup_noop_without_identifier():
    provider = ModalProvider()
    provider.cleanup(Handle(id="x", provider="modal", native_ref=None))
    provider.cleanup(Handle(id="x", provider="modal", native_ref="{}"))  # no app/app_id
    # No exception == pass.
