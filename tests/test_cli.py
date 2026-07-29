"""CLI tests: exit codes + output contract. Runs the argparse entrypoint in-process."""

from __future__ import annotations

import json

from hwsched.cli.main import main

SWEEP = "examples/job-sweep.yaml"
PIPELINE = "examples/pipeline-dag.yaml"


def test_validate_ok(capsys):
    assert main(["validate", SWEEP]) == 0
    out = capsys.readouterr().out
    assert "valid" in out.lower()


def test_validate_bad_file_exits_3(capsys):
    assert main(["validate", "examples/does-not-exist.yaml"]) == 3
    assert "validation error" in capsys.readouterr().err.lower()


def test_plan_json_contract(capsys):
    rc = main(["plan", SWEEP, "--provider", "fake", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    for key in ("spec", "plan", "cost", "budget", "rationale", "confidence"):
        assert key in payload
    assert payload["plan"]["device"] == "cpu"
    assert set(payload["cost"]) >= {"low", "expected", "high", "breakdown"}
    assert payload["budget"]["decision"] in {"approve", "downgrade", "refuse"}


def test_plan_human_output(capsys):
    rc = main(["plan", SWEEP, "--provider", "fake"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "plan:" in out and "cost:" in out and "why:" in out


def test_plan_pipeline_shows_dag(capsys):
    rc = main(["plan", PIPELINE, "--provider", "fake"])
    assert rc == 0  # within the pipeline's $3 budget
    out = capsys.readouterr().out
    assert "daily-strategy-research" in out
    # every stage is planned, each with its own line
    for stage in ("fetch_data", "build_features", "backtest_sweep", "aggregate_report"):
        assert stage in out


def test_run_dry_run(capsys):
    rc = main(["run", SWEEP, "--provider", "fake", "--dry-run"])
    assert rc == 0
    assert "decision:" in capsys.readouterr().out


def test_run_and_budget_roundtrip(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("HWSCHED_STORE_PATH", str(tmp_path / "runs.db"))
    rc = main(["run", SWEEP, "--provider", "fake"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "status:   succeeded" in out

    assert main(["budget"]) == 0
    budget_out = capsys.readouterr().out
    assert "spent:" in budget_out and "remaining:" in budget_out

    assert main(["runs", "--last", "5"]) == 0
    runs_out = capsys.readouterr().out
    assert "sma-crossover-sweep"[:20] in runs_out


def test_later_phase_command_is_clearly_unavailable(capsys):
    rc = main(["reproduce"])
    assert rc == 3
    assert "later phase" in capsys.readouterr().err.lower()


def test_submit_queue_dispatch_roundtrip(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("HWSCHED_STORE_PATH", str(tmp_path / "runs.db"))

    # Empty queue first.
    assert main(["queue"]) == 0
    assert "empty" in capsys.readouterr().out.lower()

    # Enqueue a job.
    assert main(["submit", SWEEP, "--provider", "fake", "--priority", "5"]) == 0
    assert "queued:" in capsys.readouterr().out

    # It shows as queued.
    assert main(["queue"]) == 0
    queued_out = capsys.readouterr().out
    assert "queued" in queued_out

    # Dispatch admits + completes it under caps + budget.
    assert main(["dispatch", "--provider", "fake"]) == 0
    disp_out = capsys.readouterr().out
    assert "admitted:  1" in disp_out
    assert "completed: 1" in disp_out

    # The run landed in the ledger.
    assert main(["budget"]) == 0
    assert "spent:" in capsys.readouterr().out


def test_cancel_unknown_entry_exits_3(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("HWSCHED_STORE_PATH", str(tmp_path / "runs.db"))
    rc = main(["cancel", "nope", "--provider", "fake"])
    assert rc == 3
    assert "could not cancel" in capsys.readouterr().err.lower()
