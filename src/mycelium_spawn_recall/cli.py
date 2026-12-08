"""Command-line interface for mycelium_spawn_recall (demo, degraded, recall, rules, eval)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Sequence

from mycelium_spawn_recall.pipeline import MyceliumDispatchPipeline


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m mycelium_spawn_recall.cli",
        description="Rare edible fungi liquid spawn multi-channel recall & sterile gating CLI",
    )
    parser.add_argument("--db-path", default=None, help="SQLite WAL database path (default :memory:)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run full end-to-end recall, sterile gating, scoring, and ledger demo")

    deg = sub.add_parser("degraded", help="Verify unwritable DB fallback, +/-500 stability, and OOD guard")
    deg.add_argument("--blocker-path", default=None, help="Optional blocker path override")

    rec = sub.add_parser("recall", help="Parse liquid spawn query and execute recall + sterile gate")
    rec.add_argument("--query", required=True, help="Raw liquid spawn request string")
    rec.add_argument("--request-id", default="CLI-REQ-001")
    rec.add_argument("--check-time-utc", default="2026-12-06T08:00:00Z")

    rules = sub.add_parser("rules", help="Inspect, publish, or roll back sterile policy revisions")
    rules_sub = rules.add_subparsers(dest="rules_action", required=True)
    rules_sub.add_parser("show", help="Show active sterile policy revision and version history")
    pub = rules_sub.add_parser("publish", help="Publish updated sterile thresholds with expected_version")
    pub.add_argument("--expected-version", type=int, required=True)
    pub.add_argument("--max-trichoderma-cfu", type=float, default=None)
    pub.add_argument("--max-cold-temp-c", type=float, default=None)
    pub.add_argument("--note", default="cli publish")
    rb = rules_sub.add_parser("rollback", help="Roll back to a prior version_seq")
    rb.add_argument("--expected-version", type=int, required=True)
    rb.add_argument("--target-version", type=int, required=True)

    ev = sub.add_parser("eval", help="Run offline recall@k, NDCG@k, and MRR evaluation probe")
    ev.add_argument("--input", default=None, help="Path to evaluation JSON file")
    ev.add_argument("--k", type=int, default=None, help="Cutoff k override")

    monthly = sub.add_parser("monthly", help="Ledger-frozen monthly dispatch reports, reviews, cohorts, comparison")
    monthly_sub = monthly.add_subparsers(dest="monthly_action", required=True)

    acc = monthly_sub.add_parser("acceptance", help="Run the HERI+MORC two-batch acceptance walkthrough")
    acc.add_argument("--workdir", default=None, help="Artifact directory (default: ./tmp/monthly_acceptance)")
    acc.add_argument("--fixture", default=None, help="Override acceptance fixture JSON path")

    mr = monthly_sub.add_parser("review", help="Supplement one idempotent review record from a JSON file")
    mr.add_argument("--input", required=True, help="Review submission JSON (or {'reviews': [...]})")

    mp = monthly_sub.add_parser("publish", help="Publish the next immutable monthly report edition for a period")
    mp.add_argument("--period", required=True, help="Reporting period YYYY-MM (UTC)")
    mp.add_argument("--k", type=int, default=3, help="Evaluation cutoff k")
    mp.add_argument("--by", default="cli-operator", help="Published-by operator")
    mp.add_argument("--cohort", default=None, help="Optional pinned cohort id to bind to the report scope")
    mp.add_argument("--dispatch-ids", default=None, help="Comma-separated explicit scope dispatch ids")
    mp.add_argument("--note", default="", help="Publication note")

    ms = monthly_sub.add_parser("show", help="Fetch a published monthly report by its original number")
    ms.add_argument("--report-no", required=True)

    mrep = monthly_sub.add_parser("reproduce", help="Re-run evaluation over a report's embedded frozen cases")
    mrep.add_argument("--report-no", required=True)

    mc = monthly_sub.add_parser("compare", help="Compare two report editions over one pinned cohort")
    mc.add_argument("--a", required=True, help="Report number A")
    mc.add_argument("--b", required=True, help="Report number B")
    mc.add_argument("--cohort", default=None, help="Pinned cohort id")
    mc.add_argument("--dispatch-ids", default=None, help="Comma-separated pinned dispatch ids (ad-hoc cohort)")

    mlist = monthly_sub.add_parser("list", help="List monthly report editions (optionally --period)")
    mlist.add_argument("--period", default=None)

    mco = monthly_sub.add_parser("cohort", help="Define/show/list pinned dispatch cohorts")
    mco_sub = mco.add_subparsers(dest="cohort_action", required=True)
    mco_def = mco_sub.add_parser("define", help="Define an immutable cohort of dispatch ids")
    mco_def.add_argument("--cohort-id", required=True)
    mco_def.add_argument("--dispatch-ids", required=True, help="Comma-separated dispatch order ids")
    mco_def.add_argument("--label", default="")
    mco_def.add_argument("--note", default="")
    mco_show = mco_sub.add_parser("show", help="Show one cohort")
    mco_show.add_argument("--cohort-id", required=True)
    mco_sub.add_parser("list", help="List cohorts")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "degraded":
        if args.blocker_path:
            pipe = MyceliumDispatchPipeline(db_path=args.blocker_path)
            try:
                _print_json(pipe.run_degraded_scenario(args.blocker_path))
                return 0
            finally:
                pipe.close()
        with tempfile.TemporaryDirectory(prefix="mycelium_cli_deg_") as tmp_dir:
            blocker = Path(tmp_dir) / "blocker_file"
            blocker.write_text("regular-file-blocker", encoding="utf-8")
            blocked_target = blocker / "nested.sqlite"
            pipe = MyceliumDispatchPipeline(db_path=blocked_target)
            try:
                _print_json(pipe.run_degraded_scenario(blocked_target))
                return 0
            finally:
                pipe.close()

    pipe = MyceliumDispatchPipeline(db_path=args.db_path or ":memory:")
    try:
        if args.command == "demo":
            _print_json(pipe.run_demo_scenario())
            return 0
        if args.command == "recall":
            out = pipe.dispatch_request(
                raw_text=args.query,
                request_id=args.request_id,
                check_time_utc=args.check_time_utc,
            )
            _print_json(out)
            return 0
        if args.command == "rules":
            if args.rules_action == "show":
                _print_json(
                    {
                        "active": pipe.registry.get_active_revision().to_dict(),
                        "revisions": [r.to_dict() for r in pipe.registry.list_revisions()],
                    }
                )
                return 0
            if args.rules_action == "publish":
                patch: dict[str, Any] = {}
                if args.max_trichoderma_cfu is not None:
                    patch["max_trichoderma_cfu_ml"] = args.max_trichoderma_cfu
                if args.max_cold_temp_c is not None:
                    patch["max_cold_temp_c"] = args.max_cold_temp_c
                res = pipe.publish_policy(
                    {
                        "expected_version": args.expected_version,
                        "policy": patch,
                        "change_note": args.note,
                    }
                )
                _print_json(res)
                return 0
            if args.rules_action == "rollback":
                res = pipe.rollback_policy(
                    {
                        "expected_version": args.expected_version,
                        "target_version": args.target_version,
                    }
                )
                _print_json(res)
                return 0
        if args.command == "eval":
            payload = None
            if args.input:
                payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
                if args.k is not None:
                    payload["k"] = args.k
            elif args.k is not None:
                from mycelium_spawn_recall.pipeline import default_project_root

                sample = default_project_root() / "sample_data" / "eval_slices_mixed.json"
                payload = json.loads(sample.read_text(encoding="utf-8"))
                payload["k"] = args.k
            _print_json(pipe.run_eval_probe(payload))
            return 0
        if args.command == "monthly":
            return _run_monthly(pipe, args)
    except Exception as exc:
        _print_json({"error": type(exc).__name__, "message": str(exc)})
        return 2
    finally:
        pipe.close()
    return 1


def _split_ids(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


def _run_monthly(pipe: MyceliumDispatchPipeline, args: argparse.Namespace) -> int:
    service = pipe.monthly_reports
    action = args.monthly_action

    if action == "acceptance":
        from mycelium_spawn_recall.monthly_report.acceptance import run_acceptance

        workdir = args.workdir or str(Path.cwd() / "tmp" / "monthly_acceptance")
        result = run_acceptance(pipe, workdir=workdir, fixture_path=args.fixture)
        _print_json(result)
        return 0 if result["checks_passed"] else 1

    if action == "review":
        payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
        reviews: list[dict[str, Any]]
        if isinstance(payload, list):
            reviews = payload
        elif isinstance(payload, dict) and "reviews" in payload:
            reviews = list(payload["reviews"])
        elif isinstance(payload, dict) and "batches" in payload:
            reviews = [review for batch in payload["batches"] for review in batch.get("reviews", [])]
        elif isinstance(payload, dict):
            reviews = [payload]
        else:
            raise ValueError("review input must be a submission object, {'reviews': [...]}, or batch fixture")
        results = [service.record_review(item).to_dict() for item in reviews]
        _print_json({"count": len(results), "applied": sum(1 for r in results if r["applied"]),
                     "duplicates": sum(1 for r in results if r["duplicate"]), "results": results})
        return 0

    if action == "publish":
        report = service.publish_monthly_report(
            period=args.period,
            k=args.k,
            published_by=args.by,
            dispatch_ids=_split_ids(args.dispatch_ids),
            cohort_id=args.cohort,
            note=args.note,
        )
        _print_json(report)
        return 0

    if action == "show":
        _print_json(service.get_report(args.report_no))
        return 0

    if action == "reproduce":
        _print_json(service.reproduce_report(args.report_no))
        return 0

    if action == "compare":
        _print_json(
            service.compare_reports(
                args.a,
                args.b,
                cohort_id=args.cohort,
                dispatch_ids=_split_ids(args.dispatch_ids),
            )
        )
        return 0

    if action == "list":
        _print_json({"reports": service.list_reports(period=args.period)})
        return 0

    if action == "cohort":
        if args.cohort_action == "define":
            cohort = service.define_cohort(
                cohort_id=args.cohort_id,
                dispatch_ids=_split_ids(args.dispatch_ids) or [],
                label=args.label,
                note=args.note,
            )
            _print_json(cohort.to_dict())
            return 0
        if args.cohort_action == "show":
            _print_json(service.get_cohort(args.cohort_id).to_dict())
            return 0
        if args.cohort_action == "list":
            _print_json({"cohorts": service.list_cohorts()})
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
