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
    except Exception as exc:
        _print_json({"error": type(exc).__name__, "message": str(exc)})
        return 2
    finally:
        pipe.close()
    return 1


if __name__ == "__main__":
    sys.exit(main())
