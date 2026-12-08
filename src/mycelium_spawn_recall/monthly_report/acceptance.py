"""Canonical end-to-end acceptance walkthrough for the monthly report feature.

Scenario (driven by ``sample_data/monthly_reviews_acceptance.json``):

* one Hericium (猴头菇, HERI-01) dispatch order and one Morchella (羊肚菌, MORC-07);
* the dispatch ledger freezes each order's fine ranking under rule v1;
* a rule revision (v2) changes fusion weights so live recomputation reorders the
  old queries, while report generation keeps using the frozen ledger order;
* the first review batch (HERI only) is submitted concurrently with retries of
  the same review id and produces report edition ``MR-202612-001`` which
  publishes only the READY HERI strain;
* the second batch (late MORC review + duplicate retries) produces
  ``MR-202612-002`` covering both strains;
* both report numbers reproduce their frozen snapshots and scores;
* a pinned two-order cohort comparison aligns the editions over the same ids;
* all artifacts (report snapshots, comparison, ledger export, result bundle) are
  written to the work directory.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any

from mycelium_spawn_recall.pipeline import MyceliumDispatchPipeline, default_project_root

from .service import now_utc_iso


def default_fixture_path() -> Path:
    return default_project_root() / "sample_data" / "monthly_reviews_acceptance.json"


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".accept_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _version_inspection(report: dict[str, Any], k: int) -> dict[str, Any]:
    samples: list[dict[str, Any]] = []
    for section in report.get("strains", []):
        for sample in section.get("samples", []):
            diag = sample.get("diagnostic", {})
            samples.append(
                {
                    "dispatch_id": sample["query_id"],
                    "strain_code": sample["bucket"],
                    "strain_name": section.get("strain_name", ""),
                    "slice_status": diag.get("status"),
                    "recall_at_k": diag.get("recall_at_k"),
                    "ndcg_at_k": diag.get("ndcg_at_k"),
                    "mrr": diag.get("mrr"),
                    "top_k_predicted": list(sample.get("predicted_ids", [])[:k]),
                    "full_frozen_order": list(sample.get("predicted_ids", [])),
                    "relevance_map": sample.get("relevance_map", {}),
                    "review_ids": [src["review_id"] for src in sample.get("review_sources", [])],
                    "ranking_rule": sample.get("ranking_rule", {}),
                }
            )
    return {
        "report_no": report["report_no"],
        "period": report["period"],
        "edition": report["edition"],
        "content_hash": report["content_hash"],
        "created_at_utc": report["created_at_utc"],
        "published_by": report.get("published_by"),
        "k": report["k"],
        "published_strains": report.get("published_strains", []),
        "withheld_strains": report.get("withheld_strains", []),
        "included_dispatch_ids": report.get("scope", {}).get("included_dispatch_ids", []),
        "samples": samples,
        "bucket_metrics": {
            section["strain_code"]: section.get("bucket_metrics")
            for section in report.get("strains", [])
            if section.get("publishable")
        },
        "aggregate_metrics": {
            key: report.get("metrics", {}).get(key)
            for key in (
                "total_cases",
                "valid_cases",
                "mean_recall_at_k",
                "mean_ndcg_at_k",
                "mean_mrr",
            )
        },
        "ledger_seq_no": report.get("ledger_seq_no"),
    }


def run_acceptance(
    pipe: MyceliumDispatchPipeline,
    workdir: str | Path | None = None,
    fixture_path: str | Path | None = None,
    concurrent_workers: int | None = None,
) -> dict[str, Any]:
    fixture_file = Path(fixture_path) if fixture_path else default_fixture_path()
    fixture = json.loads(fixture_file.read_text(encoding="utf-8"))
    work = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="mycelium_monthly_accept_"))
    reports_dir = work / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    period = str(fixture["period"])
    k = int(fixture.get("k", 3))
    workers = int(concurrent_workers or fixture.get("concurrent_retries", 8))
    checks: dict[str, bool] = {}
    check_details: dict[str, Any] = {}

    def check(name: str, condition: bool, detail: Any = None) -> None:
        checks[name] = bool(condition)
        if detail is not None:
            check_details[name] = detail

    # ------------------------------------------------------------------ #
    # 1. Two acceptance dispatch orders (HERI + MORC), ranked under rule v1
    # ------------------------------------------------------------------ #
    dispatch_outputs: dict[str, Any] = {}
    snapshots_before: dict[str, Any] = {}
    for spec in fixture["dispatches"]:
        out = pipe.dispatch_request(
            raw_text=spec["raw_text"],
            request_id=spec["request_id"],
            check_time_utc=spec["check_time_utc"],
        )
        dispatch_outputs[spec["request_id"]] = {
            "request_id": out["request_id"],
            "active_rule": out["active_rule"],
            "allocated_bags": out["quota_report"]["total_allocated_bags"],
            "blocked_lot_ids": out["gate_summary"]["blocked_lot_ids"],
            "ledger_seq_no": out["ledger_receipt"]["seq_no"],
        }
        snapshots_before[spec["request_id"]] = pipe.monthly_reports.dispatch_snapshot(spec["request_id"])

    heri_id = fixture["dispatches"][0]["request_id"]
    morc_id = fixture["dispatches"][1]["request_id"]
    frozen_orders = {
        did: [row["lot_id"] for row in snap["fine_ranking"]]
        for did, snap in snapshots_before.items()
    }
    check(
        "both_dispatches_recorded_with_frozen_ranking",
        all(len(order) >= 2 for order in frozen_orders.values())
        and all(snap["ranking_rule"].get("version_seq") == 1 for snap in snapshots_before.values()),
        {"frozen_orders": frozen_orders, "dispatch_outputs": dispatch_outputs},
    )

    # ------------------------------------------------------------------ #
    # 2. Rule revision: live recomputation may move the old orders; the
    #    report path is required to keep using the ledger-frozen order.
    # ------------------------------------------------------------------ #
    rule_spec = fixture["rule_revision"]
    rule_publish = pipe.publish_policy(
        {
            "expected_version": int(rule_spec["expected_version"]),
            "policy": rule_spec["policy_patch"],
            "authored_by": rule_spec.get("authored_by", "rule-owner"),
            "change_note": rule_spec.get("change_note", "acceptance rule revision"),
        }
    )
    new_rule = rule_publish["active_revision"]

    recomputed_orders: dict[str, list[str]] = {}
    order_changed: dict[str, bool] = {}
    for spec in fixture["dispatches"]:
        parsed = pipe.parser.parse(raw_text=spec["raw_text"], request_id=spec["request_id"])
        retriever = pipe.build_retriever()
        recall = retriever.recall(parsed)
        recomputed = [candidate.lot.lot_id for candidate in recall.candidates]
        did = spec["request_id"]
        recomputed_orders[did] = recomputed
        order_changed[did] = recomputed != frozen_orders[did]
    check(
        "rule_revision_recomputes_old_orders_differently",
        any(order_changed.values()),
        {
            "new_rule": {"version_seq": new_rule["version_seq"], "config_hash": new_rule["config_hash"],
                         "policy": new_rule["policy"]},
            "frozen_orders": frozen_orders,
            "recomputed_under_new_rule": recomputed_orders,
            "order_changed": order_changed,
        },
    )

    # ------------------------------------------------------------------ #
    # 3. Pin the fixed comparison cohort (same dispatch orders everywhere)
    # ------------------------------------------------------------------ #
    cohort_spec = fixture["cohort"]
    cohort = pipe.monthly_reports.define_cohort(
        cohort_id=cohort_spec["cohort_id"],
        dispatch_ids=cohort_spec["dispatch_ids"],
        label=cohort_spec.get("label", ""),
        note=cohort_spec.get("note", ""),
    )
    check("cohort_pinned_to_exactly_two_orders", list(cohort.dispatch_ids) == [heri_id, morc_id],
          cohort.to_dict())

    # ------------------------------------------------------------------ #
    # 4. First review batch (HERI only) via concurrent identical retries
    # ------------------------------------------------------------------ #
    batch1 = fixture["batches"][0]
    b1_review = batch1["reviews"][0]
    barrier = threading.Barrier(workers)
    concurrent_outcomes: list[dict[str, Any]] = []

    def _concurrent_review() -> None:
        barrier.wait()
        result = pipe.monthly_reports.record_review(copy.deepcopy(b1_review))
        concurrent_outcomes.append(result.to_dict())

    threads = [threading.Thread(target=_concurrent_review, name=f"review-retry-{i}") for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    applied_count = sum(1 for outcome in concurrent_outcomes if outcome["applied"])
    duplicate_count = sum(1 for outcome in concurrent_outcomes if outcome["duplicate"])
    sequential_retry_1 = pipe.monthly_reports.record_review(copy.deepcopy(b1_review))

    b1_rows = pipe.monthly_reports.list_reviews(dispatch_id=heri_id)
    b1_ledger_entries = pipe.ledger.list_entries(limit=1000, request_id=b1_review["review_id"])
    b1_ledger_review_events = [e for e in b1_ledger_entries if e.event_kind == "REVIEW_SUPPLEMENT_RECORDED"]
    check(
        "batch1_concurrent_retries_single_effect",
        applied_count == 1
        and duplicate_count == workers - 1
        and sequential_retry_1.duplicate is True
        and len(b1_rows) == 1
        and len(b1_ledger_review_events) == 1,
        {
            "workers": workers,
            "applied_count": applied_count,
            "duplicate_count": duplicate_count,
            "concurrent_outcomes": concurrent_outcomes,
            "sequential_retry_duplicate": sequential_retry_1.duplicate,
            "review_rows": len(b1_rows),
            "ledger_review_events": len(b1_ledger_review_events),
        },
    )

    # ------------------------------------------------------------------ #
    # 5. Publish report edition v1: only the READY HERI strain is publishable
    # ------------------------------------------------------------------ #
    report_v1 = pipe.monthly_reports.publish_monthly_report(
        period=period, k=k, published_by="acceptance-runner", cohort_id=cohort.cohort_id
    )
    inspection_v1 = _version_inspection(report_v1, k)
    check(
        "report_v1_publishes_only_heri",
        report_v1["report_no"] == f"MR-{period.replace('-', '')}-001"
        and report_v1["published_strains"] == ["HERI-01"]
        and report_v1["scope"]["included_dispatch_ids"] == [heri_id]
        and len(report_v1["cases"]) == 1
        and [w["strain_code"] for w in report_v1["withheld_strains"]] == ["MORC-07"]
        and report_v1["withheld_strains"][0]["readiness"] == "MISSING"
        and inspection_v1["samples"][0]["dispatch_id"] == heri_id,
        inspection_v1,
    )
    _atomic_write_json(reports_dir / f"{report_v1['report_no']}.json", report_v1)

    # ------------------------------------------------------------------ #
    # 6. Second review batch (late MORC review) + sequential duplicate retries
    # ------------------------------------------------------------------ #
    batch2 = fixture["batches"][1]
    b2_review = batch2["reviews"][0]
    b2_result = pipe.monthly_reports.record_review(copy.deepcopy(b2_review))
    b2_retries = [pipe.monthly_reports.record_review(copy.deepcopy(b2_review)) for _ in range(3)]
    check(
        "batch2_late_morc_review_applies_and_retries_are_duplicates",
        b2_result.applied is True
        and all(r.duplicate for r in b2_retries)
        and len(pipe.monthly_reports.list_reviews(dispatch_id=morc_id)) == 1,
        {
            "first": b2_result.to_dict(),
            "retry_duplicates": [r.duplicate for r in b2_retries],
        },
    )

    # ------------------------------------------------------------------ #
    # 7. Publish report edition v2: both strains, late review caught up
    # ------------------------------------------------------------------ #
    report_v2 = pipe.monthly_reports.publish_monthly_report(
        period=period, k=k, published_by="acceptance-runner", cohort_id=cohort.cohort_id
    )
    inspection_v2 = _version_inspection(report_v2, k)
    check(
        "report_v2_includes_both_strains_and_two_samples",
        report_v2["report_no"] == f"MR-{period.replace('-', '')}-002"
        and report_v2["published_strains"] == ["HERI-01", "MORC-07"]
        and report_v2["scope"]["included_dispatch_ids"] == [heri_id, morc_id]
        and len(report_v2["cases"]) == 2
        and report_v2["withheld_strains"] == []
        and {s["strain_code"] for s in inspection_v2["samples"]} == {"HERI-01", "MORC-07"},
        inspection_v2,
    )
    _atomic_write_json(reports_dir / f"{report_v2['report_no']}.json", report_v2)

    # ------------------------------------------------------------------ #
    # 8. Reproducibility by original report number + immutability of v1
    # ------------------------------------------------------------------ #
    fetched_v1 = pipe.monthly_reports.get_report(report_v1["report_no"])
    fetched_v2 = pipe.monthly_reports.get_report(report_v2["report_no"])
    reproduce_v1 = pipe.monthly_reports.reproduce_report(report_v1["report_no"])
    reproduce_v2 = pipe.monthly_reports.reproduce_report(report_v2["report_no"])
    check(
        "published_reports_reproducible_by_original_number",
        fetched_v1["content_hash"] == report_v1["content_hash"]
        and fetched_v2["content_hash"] == report_v2["content_hash"]
        and reproduce_v1["metrics_reproducible"] is True
        and reproduce_v2["metrics_reproducible"] is True
        and reproduce_v1["content_hash_ok"] is True
        and reproduce_v2["content_hash_ok"] is True
        and fetched_v1["metrics"] == report_v1["metrics"]
        and fetched_v1["cases"] == report_v1["cases"],
        {"v1": reproduce_v1, "v2": reproduce_v2},
    )
    check(
        "report_v1_frozen_after_v2_and_rule_change",
        fetched_v1["content_hash"] == report_v1["content_hash"]
        and fetched_v1["published_strains"] == ["HERI-01"]
        and len(fetched_v1["cases"]) == 1
        and fetched_v1["metrics"]["mean_ndcg_at_k"] == report_v1["metrics"]["mean_ndcg_at_k"],
    )

    # The report cases must keep using the ledger-frozen order even though rule v2 is active.
    v1_heri_case = next(c for c in fetched_v1["cases"] if c["query_id"] == heri_id)
    v2_heri_case = next(c for c in fetched_v2["cases"] if c["query_id"] == heri_id)
    check(
        "report_scores_use_ledger_frozen_order_not_live_rule",
        v1_heri_case["predicted_ids"] == frozen_orders[heri_id]
        and v2_heri_case["predicted_ids"] == frozen_orders[heri_id]
        and all(
            next(c for c in fetched_v2["cases"] if c["query_id"] == did)["predicted_ids"]
            == frozen_orders[did]
            for did in (heri_id, morc_id)
        ),
        {
            "report_heri_order": v1_heri_case["predicted_ids"],
            "frozen_heri_order": frozen_orders[heri_id],
            "live_v2_heri_order": recomputed_orders[heri_id],
            "rule_reorder_observed": order_changed,
        },
    )

    # ------------------------------------------------------------------ #
    # 9. Cohort-pinned comparison between editions over the same two orders
    # ------------------------------------------------------------------ #
    comparison = pipe.monthly_reports.compare_reports(
        report_v1["report_no"], report_v2["report_no"], cohort_id=cohort.cohort_id
    )
    check(
        "cross_edition_comparison_uses_same_cohort_set",
        comparison["cohort"]["dispatch_ids"] == [heri_id, morc_id]
        and comparison["cohort_size"] == 2
        and [row["dispatch_id"] for row in comparison["alignment"]] == [heri_id, morc_id]
        and comparison["cohort_metrics_a"]["valid_cases"] == 1
        and comparison["cohort_metrics_b"]["valid_cases"] == 2
        and comparison["alignment"][1]["in_report_a"] is False
        and comparison["alignment"][1]["in_report_b"] is True,
        {
            "membership_consistent": comparison["membership_consistent"],
            "cohort_metrics_a": comparison["cohort_metrics_a"],
            "cohort_metrics_b": comparison["cohort_metrics_b"],
            "alignment": [
                {
                    "dispatch_id": row["dispatch_id"],
                    "strain_code": row["strain_code"],
                    "in_a": row["in_report_a"],
                    "in_b": row["in_report_b"],
                    "status_a": row["status_a"],
                    "status_b": row["status_b"],
                    "metric_delta": row["metric_delta"],
                    "withheld_reason_a": row["withheld_reason_a"],
                }
                for row in comparison["alignment"]
            ],
        },
    )
    _atomic_write_json(reports_dir / "comparison_v1_v2_cohort.json", comparison)

    # ------------------------------------------------------------------ #
    # 10. Ledger chain integrity + atomic export
    # ------------------------------------------------------------------ #
    chain = pipe.ledger.verify_chain(raise_on_tamper=False)
    export_receipt = pipe.ledger.export_atomic_json(work / "ledger_export.json")
    check("ledger_hash_chain_valid_and_exported", chain.valid and export_receipt.chain_valid,
          {"chain": chain.to_dict(), "export": export_receipt.to_dict()})

    all_passed = all(checks.values())
    result = {
        "scenario_id": fixture.get("scenario_id"),
        "run_at_utc": now_utc_iso(),
        "workdir": str(work),
        "fixture_path": str(fixture_file),
        "checks_passed": all_passed,
        "checks": checks,
        "check_details": check_details,
        "artifacts": {
            "report_v1": str(reports_dir / f"{report_v1['report_no']}.json"),
            "report_v2": str(reports_dir / f"{report_v2['report_no']}.json"),
            "comparison": str(reports_dir / "comparison_v1_v2_cohort.json"),
            "ledger_export": str(work / "ledger_export.json"),
        },
        "versions": {
            "v1": inspection_v1,
            "v2": inspection_v2,
        },
        "comparison_summary": {
            "report_a": comparison["report_a"],
            "report_b": comparison["report_b"],
            "cohort": comparison["cohort"],
            "cohort_metrics_a": comparison["cohort_metrics_a"],
            "cohort_metrics_b": comparison["cohort_metrics_b"],
            "alignment": [
                {
                    "dispatch_id": row["dispatch_id"],
                    "strain_code": row["strain_code"],
                    "in_report_a": row["in_report_a"],
                    "in_report_b": row["in_report_b"],
                    "metric_a": (row["cell_a"] or {}).get("diagnostic"),
                    "metric_b": (row["cell_b"] or {}).get("diagnostic"),
                    "metric_delta": row["metric_delta"],
                }
                for row in comparison["alignment"]
            ],
        },
        "reports_listing": pipe.monthly_reports.list_reports(period=period),
    }
    _atomic_write_json(work / "acceptance_result.json", result)
    if not all_passed:
        failed = [name for name, ok in checks.items() if not ok]
        raise AssertionError(f"monthly report acceptance checks failed: {failed}; see {work / 'acceptance_result.json'}")
    return result
