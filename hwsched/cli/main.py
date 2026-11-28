"""hwsched CLI (argparse -- no third-party CLI deps). See docs/10.

Exit codes: 0 ok; 2 refused by budget guard; 3 validation error; 4 provider/capacity error.
Global flags: --provider, --config, --json, --verbose.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from hwsched.config import load_config
from hwsched.spec import JobSpec, PipelineSpec, load_spec_file
from hwsched.spec.durations import format_duration

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_VALIDATION = 3
EXIT_PROVIDER = 4


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _load_job_spec(path: str) -> JobSpec:
    spec = load_spec_file(path)
    if isinstance(spec, PipelineSpec):
        raise ValueError(
            f"{path} is a pipeline (DAG) spec; multi-stage pipelines are Phase 4 "
            "(not yet runnable). Use a single-job spec for plan/run."
        )
    return spec


def _cost_line(low: float, exp: float, high: float) -> str:
    return f"${low:.2f} / ${exp:.2f} / ${high:.2f}  (low / expected / high)"


def _print_report(report: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(report.to_dict(), indent=2))
        return
    plan = report.plan
    cost = report.cost
    out = report.outcome
    print(f"job:        {report.spec.name}  [{report.spec.workload.value}]")
    print(f"plan:       {plan.one_line()}")
    print(f"cost:       {_cost_line(cost.low, cost.expected, cost.high)}")
    print(f"duration:   ~{format_duration(cost.duration_s)}")
    print(f"budget:     {out.decision.value.upper()} -- {out.message}")
    if out.conservative_mode:
        print("            [conservative mode: >=95% of budget used]")
    errors = [v for v in report.violations if v.is_error]
    warns = [v for v in report.violations if not v.is_error]
    for v in errors:
        print(f"  ERROR   {v.code}: {v.message}")
    for v in warns:
        print(f"  warn    {v.code}: {v.message}")
    print(f"confidence: {plan.confidence:.2f}")
    print("why:")
    for line in plan.rationale:
        print(f"  - {line}")


def _print_dag_plan(dag: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps({
            "pipeline": dag.pipeline_name,
            "nodes": [{"name": n.name, **n.report.to_dict()} for n in dag.nodes],
            "total_expected": dag.total_expected,
            "total_high": dag.total_high,
            "total_duration_s": dag.total_duration_s,
            "refused": dag.refused,
            "message": dag.message,
        }, indent=2, default=str))
        return
    print(f"pipeline:  {dag.pipeline_name}  ({len(dag.nodes)} stages, topological order)")
    for n in dag.nodes:
        print(f"  {n.name:<22} {n.report.plan.one_line()}")
    print(f"total:     est ${dag.total_expected:.2f}  (high ${dag.total_high:.2f})  "
          f"~{format_duration(dag.total_duration_s)}")
    print(f"budget:    {dag.message}")


def _print_dag_result(result: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps({
            "pipeline": result.pipeline_name,
            "status": result.status,
            "total_cost_usd": result.total_cost_usd,
            "message": result.message,
            "nodes": [{"name": n.name, "state": n.state, "message": n.message}
                      for n in result.nodes],
        }, indent=2, default=str))
        return
    print(f"pipeline:  {result.pipeline_name}")
    print(f"status:    {result.status}  ({result.message})")
    for n in result.nodes:
        print(f"  {n.name:<22} {n.state:<10} {n.message}")
    if result.total_cost_usd:
        print(f"cost:      ${result.total_cost_usd:.4f} actual")


def _print_result(result: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result.model_dump(mode="json"), indent=2, default=str))
        return
    print(f"job:      {result.spec_name}")
    print(f"plan:     {result.plan.one_line()}")
    print(f"decision: {result.budget_decision}")
    print(f"status:   {result.status.value}")
    if result.submitted and result.handle is not None:
        print(f"handle:   {result.handle.id} ({result.handle.provider})")
    if result.actual_cost_usd is not None:
        print(f"cost:     ${result.actual_cost_usd:.4f} actual")
    else:
        print(f"cost:     ~${result.cost.expected:.2f} expected (not run)")
    if result.message:
        print(f"note:     {result.message}")
    for warn in result.warnings:
        print(f"  warn: {warn}")
    for alert in result.alerts:
        print(f"  {alert}")


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_validate(args: argparse.Namespace) -> int:
    try:
        spec = load_spec_file(args.file)
    except Exception as exc:  # noqa: BLE001 - report any parse/validation failure
        _err(f"validation error: {exc}")
        return EXIT_VALIDATION
    data = spec.model_dump(mode="json")
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        kind = "pipeline" if isinstance(spec, PipelineSpec) else "job"
        print(f"OK: {kind} spec '{spec.name}' is valid.")
        print(json.dumps(data, indent=2, default=str))
    return EXIT_OK


def _plan_report_from_args(args: argparse.Namespace) -> Any:
    from hwsched.api import plan_report

    spec = _load_job_spec(args.file)
    cfg = load_config(args.config)
    return plan_report(
        spec,
        config=cfg,
        provider=args.provider,
        objective=args.objective,
        max_spend=args.max_spend,
        force_llm=getattr(args, "llm", False),
    )


def cmd_plan(args: argparse.Namespace) -> int:
    from hwsched.api import plan_pipeline

    try:
        spec = load_spec_file(args.file)
    except Exception as exc:  # noqa: BLE001 - report any parse/validation failure
        _err(f"validation error: {exc}")
        return EXIT_VALIDATION
    cfg = load_config(args.config)

    if isinstance(spec, PipelineSpec):
        dag = plan_pipeline(spec, config=cfg, provider=args.provider)
        _print_dag_plan(dag, args.json)
        return EXIT_REFUSED if dag.refused else EXIT_OK

    report = _plan_report_from_args(args)
    _print_report(report, args.json)
    if report.refused:
        _err("budget guard REFUSED this plan (see message above).")
        return EXIT_REFUSED
    if report.has_errors:
        return EXIT_PROVIDER
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    from hwsched.api import run as api_run
    from hwsched.api import run_pipeline

    try:
        spec = load_spec_file(args.file)
    except Exception as exc:  # noqa: BLE001 - report any parse/validation failure
        _err(f"validation error: {exc}")
        return EXIT_VALIDATION
    cfg = load_config(args.config)

    if isinstance(spec, PipelineSpec):
        dag_result = run_pipeline(spec, config=cfg, provider=args.provider, dry_run=args.dry_run)
        _print_dag_result(dag_result, args.json)
        if dag_result.status == "refused":
            return EXIT_REFUSED
        return EXIT_PROVIDER if dag_result.status == "failed" else EXIT_OK

    result = api_run(
        spec,
        config=cfg,
        provider=args.provider,
        objective=args.objective,
        dry_run=args.dry_run,
        max_spend=args.max_spend,
        force=args.force,
        allow_scope_cut=args.allow_scope_cut,
        force_llm=getattr(args, "llm", False),
    )
    _print_result(result, args.json)
    if result.budget_decision == "refuse":
        return EXIT_REFUSED
    if result.status.value == "failed":
        return EXIT_PROVIDER
    return EXIT_OK


def cmd_budget(args: argparse.Namespace) -> int:
    from hwsched.store import open_store

    cfg = load_config(args.config)
    store = open_store(cfg)
    ledger = store.ledger_state()
    rec = None
    if getattr(args, "live", False):
        # Money truth comes from the bill, read NOW (docs/12 L2): used = max(ledger, bill).
        from hwsched.budget.billing import BillReader, reconcile
        from hwsched.providers import get_provider

        provider = get_provider(args.provider or cfg.general.provider, cfg)
        fetch = getattr(provider, "billed_usd", None)
        if fetch is None:
            print(f"provider {provider.name!r} has no live bill; showing the ledger only")
        else:
            account = os.environ.get("MODAL_PROFILE", "default")
            reader = BillReader(fetch, account=account,
                                cache_path=Path(cfg.store.path).parent / "bill_cache.json")
            rec = reconcile(ledger, reader.since(f"{ledger.window}-01"))
            ledger = rec.ledger
    if args.json:
        data = ledger.model_dump(mode="json")
        if rec is not None:
            data["live"] = {"billed": rec.billed, "ledger_spent": rec.ledger_spent,
                            "used": rec.used, "source": rec.source, "read_at": rec.at}
        print(json.dumps(data, indent=2))
        return EXIT_OK
    print(f"window:     {ledger.window}")
    if rec is not None:
        for line in rec.lines():
            print(line)
    print(f"budget:     ${ledger.monthly_budget_usd:.2f}/month  (reserve ${ledger.reserve_usd:.2f})")
    print(f"spent:      ${ledger.spent_this_month:.4f}")
    print(f"committed:  ${ledger.committed:.4f}  (in-flight estimates)")
    print(f"remaining:  ${ledger.remaining:.4f}")
    pct = ledger.used_fraction
    print(f"used:       {pct:.1%}")
    from hwsched.budget import standing_alerts

    for alert in standing_alerts(
        ledger, cfg.budget.alert_thresholds,
        conservative_fraction=cfg.budget.conservative_fraction,
    ):
        print(f"  {alert.message}")
    return EXIT_OK


def cmd_share(args: argparse.Namespace) -> int:
    from hwsched.scheduler.share import ShareBoard

    cfg = load_config(args.config)
    board = ShareBoard(
        workspace=args.workspace or os.environ.get("MODAL_PROFILE", "default"),
        root=Path(cfg.store.path).parent / "leases",
        cap=args.cap,
    )
    for line in board.status_lines():
        print(line)
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    from hwsched.doctor import run_checks

    cfg = load_config(args.config)
    checks = run_checks(cfg, url=args.url)
    for c in checks:
        print(c.line())
    return EXIT_PROVIDER if any(c.status == "FAIL" for c in checks) else EXIT_OK


def cmd_runs(args: argparse.Namespace) -> int:
    from hwsched.store import open_store

    cfg = load_config(args.config)
    store = open_store(cfg)
    records = store.list_runs(limit=args.last)
    if args.json:
        print(json.dumps([r.model_dump(mode="json") for r in records], indent=2, default=str))
        return EXIT_OK
    if not records:
        print("no runs recorded yet.")
        return EXIT_OK
    print(f"{'name':<28} {'outcome':<10} {'cost':>10} {'dur':>8}  device")
    for r in records:
        cost = f"${r.actual_cost_usd:.4f}" if r.actual_cost_usd is not None else "-"
        dur = format_duration(r.duration_s) if r.duration_s is not None else "-"
        dev = r.plan.device.value if r.plan else "?"
        print(f"{r.name[:28]:<28} {r.outcome.value:<10} {cost:>10} {dur:>8}  {dev}")
    return EXIT_OK


def cmd_submit(args: argparse.Namespace) -> int:
    from hwsched.api import submit as api_submit

    try:
        spec = _load_job_spec(args.file)
    except ValueError as exc:
        _err(f"validation error: {exc}")
        return EXIT_VALIDATION
    if args.priority is not None:
        spec = spec.model_copy(update={"priority": args.priority})
    cfg = load_config(args.config)
    entry = api_submit(spec, config=cfg, provider=args.provider)
    if args.json:
        print(json.dumps(entry.model_dump(mode="json"), indent=2, default=str))
        return EXIT_OK
    print(f"queued:   {entry.id}")
    print(f"job:      {entry.spec.name}  [priority {entry.priority}]")
    print("run `hwsched dispatch` to admit queued jobs under caps + budget.")
    return EXIT_OK


def cmd_queue(args: argparse.Namespace) -> int:
    from hwsched.api import queue_entries

    cfg = load_config(args.config)
    entries = queue_entries(config=cfg)
    if args.json:
        print(json.dumps([e.model_dump(mode="json") for e in entries], indent=2, default=str))
        return EXIT_OK
    if not entries:
        print("queue is empty.")
        return EXIT_OK
    print(f"{'id':<12} {'name':<22} {'state':<10} {'prio':>4}  plan")
    for e in entries:
        plan = e.plan.one_line() if e.plan else "-"
        print(f"{e.id[:12]:<12} {e.spec.name[:22]:<22} {e.state.value:<10} {e.priority:>4}  {plan}")
    return EXIT_OK


def cmd_dispatch(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from hwsched.api import dispatch as api_dispatch

    cfg = load_config(args.config)
    report = api_dispatch(
        config=cfg, provider=args.provider, once=args.once, max_passes=args.max_passes
    )
    if args.json:
        print(json.dumps(asdict(report), indent=2))
        return EXIT_OK
    print(f"admitted:  {len(report.admitted)}")
    print(f"completed: {len(report.completed)}")
    print(f"failed:    {len(report.failed)}")
    if report.retried:
        print(f"retried:   {len(report.retried)}  (transient/OOM -> re-queued)")
    print(f"deferred:  {len(report.deferred)}  (held for caps/budget)")
    if report.reaped:
        print(f"reaped:    {len(report.reaped)}")
    print(f"passes:    {report.passes}")
    for w in report.warnings:
        print(f"  warn: {w}")
    for alert in report.alerts:
        print(f"  {alert}")
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    from hwsched.api import queue_entries
    from hwsched.store import open_store

    cfg = load_config(args.config)
    if args.args:  # a specific entry id
        entry = open_store(cfg).get_queue_entry(args.args[0])
        if entry is None:
            _err(f"no queue entry {args.args[0]!r}")
            return EXIT_VALIDATION
        if args.json:
            print(json.dumps(entry.model_dump(mode="json"), indent=2, default=str))
            return EXIT_OK
        print(f"id:       {entry.id}")
        print(f"job:      {entry.spec.name}")
        print(f"state:    {entry.state.value}")
        print(f"priority: {entry.priority}")
        if entry.plan:
            print(f"plan:     {entry.plan.one_line()}")
        if entry.message:
            print(f"note:     {entry.message}")
        return EXIT_OK
    entries = queue_entries(config=cfg)
    counts: dict[str, int] = {}
    for e in entries:
        counts[e.state.value] = counts.get(e.state.value, 0) + 1
    if args.json:
        print(json.dumps({"queue": counts}, indent=2))
        return EXIT_OK
    if not entries:
        print("queue is empty.")
        return EXIT_OK
    print("queue:")
    for state, n in sorted(counts.items()):
        print(f"  {state:<10} {n}")
    return EXIT_OK


def cmd_cancel(args: argparse.Namespace) -> int:
    from hwsched.api import cancel as api_cancel

    if not args.args:
        _err("usage: hwsched cancel <entry-id>")
        return EXIT_VALIDATION
    cfg = load_config(args.config)
    if api_cancel(args.args[0], config=cfg, provider=args.provider):
        print(f"canceled {args.args[0]}")
        return EXIT_OK
    _err(f"could not cancel {args.args[0]!r} (unknown or already finished)")
    return EXIT_VALIDATION


def cmd_schedule(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from hwsched.api import schedule_add, schedule_list, schedule_remove, schedule_tick

    cfg = load_config(args.config)
    action = args.args[0] if args.args else "list"

    if action == "add":
        if len(args.args) < 2:
            _err("usage: hwsched schedule add <file> [--catchup skip|run_once|backfill] "
                 "[--timezone TZ]")
            return EXIT_VALIDATION
        try:
            spec = load_spec_file(args.args[1])  # a single job OR a pipeline (B5)
            sched = schedule_add(spec, config=cfg, catchup=args.catchup, timezone=args.timezone)
        except (ValueError, TypeError) as exc:
            _err(f"error: {exc}")
            return EXIT_VALIDATION
        if args.json:
            print(json.dumps(sched.model_dump(mode="json"), indent=2, default=str))
            return EXIT_OK
        kind = "pipeline" if sched.is_pipeline else "job"
        print(f"scheduled: {sched.id}")
        print(f"{kind + ':':<11}{sched.spec.name}  [{sched.expr}]  tz={sched.timezone}  "
              f"catchup={sched.catchup.value}")
        print(f"next run:  {sched.next_run}")
        if sched.is_pipeline:
            print("run `hwsched schedule tick` to run the whole DAG on each due fire.")
        else:
            print("run `hwsched schedule tick` (then `hwsched dispatch`) to fire due runs.")
        return EXIT_OK

    if action == "list":
        from hwsched.api import native_cron_usage

        scheds = schedule_list(config=cfg)
        used, cap = native_cron_usage(config=cfg, provider=args.provider)
        if args.json:
            print(json.dumps({
                "schedules": [s.model_dump(mode="json") for s in scheds],
                "native_crons": {"used": used, "cap": cap},
            }, indent=2, default=str))
            return EXIT_OK
        print(f"native crons: {used}/{cap} deployed"
              + ("  (at cap -> use hwsched-managed schedules)" if used >= cap else ""))
        if not scheds:
            print("no hwsched-managed schedules.")
            return EXIT_OK
        print(f"{'id':<12} {'name':<20} {'expr':<14} {'next run':<26} {'catchup':<9} en")
        for s in scheds:
            print(f"{s.id[:12]:<12} {s.spec.name[:20]:<20} {s.expr[:14]:<14} "
                  f"{s.next_run[:26]:<26} {s.catchup.value:<9} {'y' if s.enabled else 'n'}")
        return EXIT_OK

    if action == "tick":
        report = schedule_tick(config=cfg, provider=args.provider)
        if args.json:
            print(json.dumps(asdict(report), indent=2))
            return EXIT_OK
        print(f"fired schedules: {len(report.fired)}")
        print(f"enqueued runs:   {len(report.enqueued)}")
        if report.ran:
            print(f"pipeline runs:   {len(report.ran)}  (ran inline through the DAG guard)")
        for w in report.warnings:
            print(f"  warn: {w}")
        for alert in report.alerts:
            print(f"  {alert}")
        if report.enqueued:
            print("run `hwsched dispatch` to admit the enqueued runs under caps + budget.")
        return EXIT_OK

    if action in ("rm", "remove"):
        if len(args.args) < 2:
            _err("usage: hwsched schedule rm <id>")
            return EXIT_VALIDATION
        if schedule_remove(args.args[1], config=cfg):
            print(f"removed {args.args[1]}")
            return EXIT_OK
        _err(f"no schedule {args.args[1]!r}")
        return EXIT_VALIDATION

    _err(f"unknown schedule action {action!r}; use add | list | tick | rm")
    return EXIT_VALIDATION


def cmd_not_implemented(args: argparse.Namespace) -> int:
    _err(f"'{args._command}' is planned for a later phase (docs/09 roadmap); not available yet.")
    return EXIT_VALIDATION


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--provider", default=None, help="override provider (e.g. modal, fake)")
    parent.add_argument("--config", default=None, help="path to hwsched.toml")
    parent.add_argument("--json", action="store_true", help="machine-readable JSON output")
    parent.add_argument("--verbose", action="store_true", help="verbose output")

    p = argparse.ArgumentParser(prog="hwsched", description=__doc__)
    sub = p.add_subparsers(dest="_command", required=True)

    v = sub.add_parser("validate", parents=[parent], help="parse + echo a normalized spec")
    v.add_argument("file")
    v.set_defaults(func=cmd_validate)

    pl = sub.add_parser("plan", parents=[parent], help="dry-run: size + cost + rationale")
    pl.add_argument("file")
    pl.add_argument("--objective", default=None,
                    choices=["balanced", "min_cost", "min_time", "max_throughput"])
    pl.add_argument("--max-spend", type=float, default=None, dest="max_spend")
    pl.add_argument("--llm", action="store_true", help="force the guardrailed LLM planner stage")
    pl.set_defaults(func=cmd_plan)

    rn = sub.add_parser("run", parents=[parent], help="plan + budget guard + submit")
    rn.add_argument("file")
    rn.add_argument("--objective", default=None,
                    choices=["balanced", "min_cost", "min_time", "max_throughput"])
    rn.add_argument("--dry-run", action="store_true", help="alias for plan (no spend)")
    rn.add_argument("--max-spend", type=float, default=None, dest="max_spend",
                    help="per-invocation kill switch")
    rn.add_argument("--force", action="store_true", help="ignore idempotency cache")
    rn.add_argument("--allow-scope-cut", action="store_true", dest="allow_scope_cut",
                    help="permit the guard to trim the sweep grid to fit budget")
    rn.add_argument("--llm", action="store_true", help="force the guardrailed LLM planner stage")
    rn.set_defaults(func=cmd_run)

    bg = sub.add_parser("budget", parents=[parent], help="spent / committed / remaining")
    bg.add_argument("--live", action="store_true",
                    help="read the provider's own bill now; used = max(ledger, bill)")
    bg.set_defaults(func=cmd_budget)

    sh = sub.add_parser("share", parents=[parent],
                        help="fair-share container leases of concurrent jobs")
    sh.add_argument("--workspace", default=None, help="workspace/profile (default MODAL_PROFILE)")
    sh.add_argument("--cap", type=int, default=None, help="workspace container cap (default 100)")
    sh.set_defaults(func=cmd_share)

    dr = sub.add_parser("doctor", parents=[parent],
                        help="check SDK, CLI, cpu pinning, stall guard, egress line speed")
    dr.add_argument("--url", default=None,
                    help="measure download throughput of this URL (~5 MB) through the egress line")
    dr.set_defaults(func=cmd_doctor)

    ru = sub.add_parser("runs", parents=[parent], help="recent RunRecords")
    ru.add_argument("--last", type=int, default=20)
    ru.set_defaults(func=cmd_runs)

    # Phase 2: priority queue + dispatcher.
    sm = sub.add_parser("submit", parents=[parent], help="enqueue a job on the priority queue")
    sm.add_argument("file")
    sm.add_argument("--priority", type=int, default=None, help="override JobSpec priority")
    sm.set_defaults(func=cmd_submit)

    qu = sub.add_parser("queue", parents=[parent], help="show the priority queue")
    qu.set_defaults(func=cmd_queue)

    dp = sub.add_parser("dispatch", parents=[parent],
                        help="admit queued jobs under caps + budget")
    dp.add_argument("--once", action="store_true", help="a single pass (not until idle)")
    dp.add_argument("--max-passes", type=int, default=None, dest="max_passes")
    dp.set_defaults(func=cmd_dispatch)

    st = sub.add_parser("status", parents=[parent], help="queue summary, or one entry by id")
    st.add_argument("args", nargs="*")
    st.set_defaults(func=cmd_status)

    cn = sub.add_parser("cancel", parents=[parent], help="cancel a queued/in-flight entry")
    cn.add_argument("args", nargs="*")
    cn.set_defaults(func=cmd_cancel)

    # Phase 3: recurring cron/period schedules.
    sc = sub.add_parser("schedule", parents=[parent],
                        help="recurring schedules: add <file> | list | tick | rm <id>")
    sc.add_argument("args", nargs="*", help="add <file> | list | tick | rm <id>")
    sc.add_argument("--catchup", choices=["skip", "run_once", "backfill"], default=None,
                    help="missed-tick policy for `add` (default skip)")
    sc.add_argument("--timezone", default=None, help="IANA timezone for `add` (default UTC)")
    sc.set_defaults(func=cmd_schedule)

    # Later-phase placeholders so the surface matches docs/10 and fails clearly.
    for name, helptext in [
        ("reproduce", "re-run a past run (Phase 5)"),
    ]:
        sp = sub.add_parser(name, parents=[parent], help=helptext)
        sp.add_argument("args", nargs="*")
        sp.set_defaults(func=cmd_not_implemented)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
