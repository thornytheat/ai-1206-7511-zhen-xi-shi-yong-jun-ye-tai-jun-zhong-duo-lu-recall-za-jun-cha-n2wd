#!/usr/bin/env python3
"""Standalone acceptance walkthrough for the monthly dispatch report feature.

Runs the canonical Hericium (猴头菇) + Morchella (羊肚菌) scenario against a
file-backed SQLite WAL database under ``tmp/monthly_acceptance/`` (reset on
every run), performs the two review batches (first batch under concurrent
retries), publishes report editions v1/v2, and prints the samples and scores
included in each edition plus all invariant checks.

Usage:
    python3 scripts/acceptance_monthly_report.py [--workdir DIR] [--json]
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mycelium_spawn_recall.monthly_report.acceptance import run_acceptance  # noqa: E402
from mycelium_spawn_recall.pipeline import MyceliumDispatchPipeline  # noqa: E402


def print_version_inspection(title: str, inspection: dict) -> None:
    print(f"\n=== {title}：{inspection['report_no']}（period={inspection['period']} edition={inspection['edition']} k={inspection['k']}）===")
    print(f"  content_hash      : {inspection['content_hash'][:24]}...")
    print(f"  published strains: {', '.join(inspection['published_strains']) or '(none)'}")
    if inspection["withheld_strains"]:
        for w in inspection["withheld_strains"]:
            print(
                f"  withheld strain   : {w['strain_code']} {w.get('strain_name', '')} "
                f"readiness={w['readiness']} reason={w['reason']} "
                f"reviewed={w['reviewed_dispatch_count']}/{w['dispatch_count']}"
            )
    agg = inspection["aggregate_metrics"]
    print(
        f"  aggregate metrics : cases={agg['total_cases']} valid={agg['valid_cases']} "
        f"Recall@{inspection['k']}={agg['mean_recall_at_k']:.6f} "
        f"NDCG@{inspection['k']}={agg['mean_ndcg_at_k']:.6f} MRR={agg['mean_mrr']:.6f}"
    )
    for sample in inspection["samples"]:
        print(
            f"  - sample {sample['dispatch_id']} bucket={sample['strain_code']} "
            f"({sample['strain_name']}) status={sample['slice_status']}"
        )
        print(
            f"      scores: Recall@{inspection['k']}={sample['recall_at_k']:.6f} "
            f"NDCG@{inspection['k']}={sample['ndcg_at_k']:.6f} MRR={sample['mrr']:.6f} "
            f"reviews={sample['review_ids']}"
        )
        print(f"      top{inspection['k']} frozen order: {sample['top_k_predicted']}")
        print(f"      relevance      : {json.dumps(sample['relevance_map'], ensure_ascii=False, sort_keys=True)}")
        rule = sample.get("ranking_rule", {})
        if rule:
            print(
                f"      ranking basis  : rule v{rule.get('version_seq')} "
                f"hash={str(rule.get('config_hash', ''))[:12]} "
                f"calib={rule.get('calibration_mode')} rrf_k={rule.get('rrf_k')} (ledger-frozen)"
            )
    for strain, bucket in inspection["bucket_metrics"].items():
        if bucket:
            print(
                f"  bucket {strain}: cases={bucket['total_cases']} valid={bucket['valid_cases']} "
                f"mean Recall={bucket['mean_recall_at_k']:.6f} "
                f"mean NDCG={bucket['mean_ndcg_at_k']:.6f} mean MRR={bucket['mean_mrr']:.6f}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monthly report acceptance walkthrough")
    parser.add_argument("--workdir", default=str(ROOT / "tmp" / "monthly_acceptance"),
                        help="Artifact + SQLite directory (default: tmp/monthly_acceptance under repo)")
    parser.add_argument("--json", action="store_true", help="Print the full result JSON")
    args = parser.parse_args(argv)

    workdir = Path(args.workdir)
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "monthly_acceptance.sqlite"

    pipe = MyceliumDispatchPipeline(db_path=db_path)
    try:
        result = run_acceptance(pipe, workdir=workdir)
    finally:
        pipe.close()

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["checks_passed"] else 1

    print("=" * 78)
    print("菌种调拨月报验收：猴头菇 DISP-HERI-202612-01 + 羊肚菌 DISP-MORC-202612-01")
    print(f"工作目录: {workdir}")
    print("=" * 78)

    rule_detail = result["check_details"]["rule_revision_recomputes_old_orders_differently"]
    print("\n[规则换版] 新规则 v%s (%s)" % (
        rule_detail["new_rule"]["version_seq"], rule_detail["new_rule"]["config_hash"][:12]))
    for did, changed in rule_detail["order_changed"].items():
        print(f"  {did}: 重算顺序与台账冻结顺序不同 = {changed}")
        print(f"    frozen: {rule_detail['frozen_orders'][did]}")
        print(f"    recomputed under v2: {rule_detail['recomputed_under_new_rule'][did]}")

    conc = result["check_details"]["batch1_concurrent_retries_single_effect"]
    print("\n[第一批补复核·并发重试] 8 线程同一份 REV-ACCEPT-202612-B1-HERI："
          f"生效 {conc['applied_count']} 份，重复 {conc['duplicate_count']} 份；"
          f"库内复核行={conc['review_rows']}，台账复核事件={conc['ledger_review_events']}")

    b2 = result["check_details"]["batch2_late_morc_review_applies_and_retries_are_duplicates"]
    print(f"[第二批补复核·迟到羊肚菌] 首次生效={b2['first']['applied']}，"
          f"3 次顺序重试均重复={b2['retry_duplicates']}")

    print_version_inspection("第一版报告（仅猴头菇补齐，部分菌株可发布）", result["versions"]["v1"])
    print_version_inspection("第二版报告（迟到羊肚菌赶上本期对比，两菌株齐发）", result["versions"]["v2"])

    comp = result["comparison_summary"]
    print("\n[跨版/跨期固定队列对比] cohort =", comp["cohort"]["cohort_id"], comp["cohort"]["dispatch_ids"])
    for row in comp["alignment"]:
        ma = row["metric_a"] or {}
        mb = row["metric_b"] or {}
        print(
            f"  {row['dispatch_id']} ({row['strain_code']}): "
            f"v1纳入={row['in_report_a']} R@k={ma.get('recall_at_k')} NDCG={ma.get('ndcg_at_k')} MRR={ma.get('mrr')} | "
            f"v2纳入={row['in_report_b']} R@k={mb.get('recall_at_k')} NDCG={mb.get('ndcg_at_k')} MRR={mb.get('mrr')} "
            f"delta={row['metric_delta']}"
        )
    ca, cb = comp["cohort_metrics_a"], comp["cohort_metrics_b"]
    if ca:
        print(f"  队列聚合 v1: valid={ca['valid_cases']} R={ca['mean_recall_at_k']:.6f} "
              f"NDCG={ca['mean_ndcg_at_k']:.6f} MRR={ca['mean_mrr']:.6f}")
    if cb:
        print(f"  队列聚合 v2: valid={cb['valid_cases']} R={cb['mean_recall_at_k']:.6f} "
              f"NDCG={cb['mean_ndcg_at_k']:.6f} MRR={cb['mean_mrr']:.6f}")

    print("\n[验收检查]")
    for name, ok in result["checks"].items():
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    print(f"\n全部检查通过: {result['checks_passed']}")
    print("产物:")
    for key, path in result["artifacts"].items():
        print(f"  {key}: {path}")
    print(f"  result: {workdir / 'acceptance_result.json'}")
    return 0 if result["checks_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
