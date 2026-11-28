"""Fair share, deployed-service versioning, volume bundles, accounts, attribution, result
cache, doctor, and the Modal adapter's field fixes (docs/12)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from hwsched.config import HwschedConfig
from hwsched.cost.attribution import job_billed
from hwsched.doctor import run_checks
from hwsched.providers.accounts import AccountPool
from hwsched.providers.service import ServiceRegistry, app_name_for, content_version
from hwsched.providers.volume_sync import (
    bundle,
    content_name,
    extract_bundle,
    plan_upload,
    should_bundle,
)
from hwsched.scheduler.share import ShareBoard, fair_level
from hwsched.store.result_cache import ResultCache, dedupe, run_cached, task_key


# ----------------------------------------------------------------- fair share
def test_fair_level_water_filling():
    assert fair_level([100], 100) == 100
    assert fair_level([100] * 5, 100) == 20
    assert fair_level([10, 100], 100) == 90  # the small job leaves the rest to the big one
    assert fair_level([10, 20], 100) == 100  # every demand fits


def test_share_board_leases(tmp_path, monkeypatch):
    monkeypatch.delenv("HWSCHED_SHARE", raising=False)
    b = ShareBoard("ws", root=tmp_path, cap=100)
    assert b.share() == 100
    with b.lease("big"), b.lease("small", want=10):
        assert b.share() == 90  # a third job: water-fill over [10, 100, 100] -> 45 each
        assert b.share(extra=1) == 45
        assert b.share(want=7) == 7
        assert len(b.active()) == 2
    assert b.active() == []
    # orphan lease of a dead process is reaped
    (tmp_path / "ws").mkdir(exist_ok=True)
    (tmp_path / "ws" / "dead.json").write_text(json.dumps({"pid": 2**22 + 12345, "t": time.time()}))
    assert b.active() == [] and not (tmp_path / "ws" / "dead.json").exists()
    monkeypatch.setenv("HWSCHED_SHARE", "17")
    assert b.share() == 17


def test_chunk_for(tmp_path, monkeypatch):
    monkeypatch.delenv("HWSCHED_SHARE", raising=False)
    b = ShareBoard("ws2", root=tmp_path, cap=20)
    assert b.chunk_for(1000, lo=8) == 50
    assert b.chunk_for(40, lo=8) == 8
    assert b.chunk_for(1000, lo=8, hi=30) == 30


# ----------------------------------------------------------------- service
def test_content_version_and_side_app(tmp_path):
    f = tmp_path / "svc.py"
    f.write_text("print(1)")
    v1 = content_version([f], extra="cpu=2")
    assert v1 == content_version([f], extra="cpu=2")
    assert v1 != content_version([f], extra="cpu=4")
    f.write_text("print(2)")
    assert content_version([f], extra="cpu=2") != v1
    assert app_name_for("svc", v1, primary_version=v1) == "svc"
    assert app_name_for("svc", "ab" * 32, primary_version=v1) == "svc-" + "ab" * 6


def test_registry_deploys_once_under_concurrency(tmp_path):
    reg = ServiceRegistry(tmp_path)
    deploys = []
    lock = threading.Lock()

    def deploy(name, tag):
        time.sleep(0.05)
        with lock:
            deploys.append((name, tag))

    ts = [threading.Thread(target=reg.ensure, args=("svc", "v" * 64, deploy)) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(deploys) == 1 and reg.deployed_version("svc") == "v" * 64
    assert reg.ensure("svc", "v" * 64, deploy) is False
    with pytest.raises(RuntimeError):
        reg.ensure("svc", "w" * 64, deploy, allow_deploy=False)


# ----------------------------------------------------------------- volume
def test_bundle_roundtrip_and_traversal_refused(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    files = {}
    for i in range(5):
        p = src / f"in{i}.txt"
        p.write_text(f"data{i}")
        files[str(p)] = content_name(p)
    assert len(set(files.values())) == 5
    missing = plan_upload(files, remote_names=[next(iter(files.values()))])
    assert len(missing) == 4
    blob = bundle(files)
    assert extract_bundle(blob, tmp_path / "dst") == 5
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("../evil", ".hidden", "ok"):
            ti = tarfile.TarInfo(name)
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"x"))
    assert extract_bundle(buf.getvalue(), tmp_path / "dst2") == 1
    assert not (tmp_path / "evil").exists()
    assert should_bundle(100) and not should_bundle(99)


# ----------------------------------------------------------------- accounts
def test_account_pool_failover(tmp_path):
    alerts = []
    credit = {"a": 10.0, "b": 0.2, "c": 50.0}
    pool = AccountPool(["a", "b", "c"], state_path=tmp_path / "s.json", min_healthy=2,
                       credit_left=credit.get, alert=alerts.append)
    assert pool.choose("a") == "a"
    assert pool.healthy() == ["a", "c"]  # b below min credit
    nxt = pool.on_error("a", RuntimeError("Workspace has exceeded its spend limit"))
    assert nxt == "c"
    assert alerts and "only 1 healthy" in alerts[-1]
    pool.choose("c")
    assert len(alerts) == 1  # rate-limited
    assert pool.on_error("c", ValueError("user bug")) == "c"  # task errors do not switch
    assert not pool.is_healthy("zzz")  # never an account outside the list
    pool.revive("a")
    assert pool.is_healthy("a")


# ----------------------------------------------------------------- attribution
def test_job_billed_attribution():
    infos = [
        {"cid": "c1", "t_entry_uptime": 3.0, "t_exit_uptime": 10.0},   # this job booted c1
        {"cid": "c1", "t_entry_uptime": 11.0, "t_exit_uptime": 20.0},  # 1 s dispatch gap
        {"cid": "c2", "t_entry_uptime": 500.0, "t_exit_uptime": 510.0},  # warm container, no boot
        {"cid": "c2", "t_entry_uptime": 600.0, "t_exit_uptime": 610.0},  # 90 s gap = other jobs
    ]
    b = job_billed(infos, scaledown_s=2.0)
    assert b.busy_s == pytest.approx(36.0)
    assert b.boot_s == pytest.approx(3.0) and b.gap_s == pytest.approx(1.0)
    assert b.billed_s == pytest.approx(36 + 3 + 1 + 4)
    assert b.containers == 2 and 0 < b.utilisation < 1


# ----------------------------------------------------------------- result cache
def test_result_cache_dedupes_and_hits(tmp_path):
    cache = ResultCache(tmp_path / "rc.sqlite")
    computed = []

    def compute(args):
        computed.extend(args)
        return [a["x"] * 2 for a in args]

    args = [{"x": 1}, {"x": 2}, {"x": 1}, {"x": 3}]
    out, st = run_cached(cache, "v1", args, compute)
    assert out == [2, 4, 2, 6] and st == {"hits": 0, "computed": 3, "deduped": 1}
    out2, st2 = run_cached(cache, "v1", args, compute)
    assert out2 == out and st2["computed"] == 0 and st2["hits"] == 4
    _, st3 = run_cached(cache, "v2", args[:1], compute)  # new code version -> recompute
    assert st3["computed"] == 1
    assert task_key("v", {"a": 1, "b": 2}) == task_key("v", {"b": 2, "a": 1})
    assert dedupe(["k", "j", "k"]) == {"k": [0, 2], "j": [1]}
    assert len(cache) == 4


# ----------------------------------------------------------------- doctor + adapter
def test_doctor_flags_unpinned_cpu():
    cfg = HwschedConfig.defaults()
    names = {c.name: c for c in run_checks(cfg)}
    assert names["cpu pinning"].status == "OK"
    cfg.modal.pin_cpu = False
    assert {c.name: c for c in run_checks(cfg)}["cpu pinning"].status == "WARN"


def test_cli_share_and_doctor_run(tmp_path):
    env = {**os.environ, "HWSCHED_LEASE_DIR": str(tmp_path)}
    for cmd in (["share"], ["doctor"]):
        p = subprocess.run([sys.executable, "-m", "hwsched", *cmd], capture_output=True, text=True,
                           env=env, timeout=60)
        assert p.returncode == 0, p.stderr
        assert p.stdout.strip()


def test_modal_kwargs_turn_pinned_cpu_into_tuple():
    from hwsched.providers.modal import ModalProvider

    class FakeModal:
        class Image:
            @staticmethod
            def from_registry(x):
                return x

    prov = ModalProvider()
    kw = prov._to_function_kwargs(FakeModal, {"cpu": [2.0, 2.0], "memory": 1024, "image": None})
    assert kw["cpu"] == (2.0, 2.0)


def _fake_modal(calls):
    class FC:
        @staticmethod
        def from_id(cid):
            return calls[cid]

    class Functions:
        FunctionCall = FC

    class M:
        functions = Functions

    return M


class _Call:
    def __init__(self, mode):
        self.mode, self.cancelled = mode, False

    def get(self, timeout=None):
        if self.mode == "done":
            return [1]
        if self.mode == "drop":
            raise ConnectionResetError("connection reset by peer")
        if self.mode == "bug":
            raise ValueError("user bug")
        raise TimeoutError

    def cancel(self):
        self.cancelled = True


def test_modal_status_drop_is_not_failure_and_stall_is_timeout(monkeypatch):
    from hwsched.failure import classify_failure
    from hwsched.providers.modal import ModalProvider
    from hwsched.spec import Handle
    from hwsched.spec.enums import ErrorClass, JobState

    calls = {"a": _Call("done"), "b": _Call("drop"), "c": _Call("run"), "d": _Call("bug")}
    prov = ModalProvider()
    monkeypatch.setattr(ModalProvider, "_require_modal", staticmethod(lambda: _fake_modal(calls)))

    def handle(submitted_at):
        ref = {"calls": list(calls), "submitted_at": submitted_at, "stall_after_s": 100.0}
        return Handle(id="j", provider="modal", native_ref=json.dumps(ref))

    st = prov.status(handle(time.time()))
    assert st.completed_tasks == 1 and st.failed_tasks == 1  # drop + running are NOT failures
    assert st.state is JobState.running and not calls["c"].cancelled

    st2 = prov.status(handle(time.time() - 1000))  # far past its stall deadline
    assert calls["c"].cancelled and st2.failed_tasks == 2
    assert "stalled" in (st2.message or "")
    assert classify_failure("timed out: call c not back after 100s (stalled; cancelled)") is ErrorClass.timeout
