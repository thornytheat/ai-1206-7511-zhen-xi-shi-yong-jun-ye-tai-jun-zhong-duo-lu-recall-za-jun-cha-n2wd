"""Tests for ledger-frozen monthly reports: frozen ranking, idempotent reviews,
partial-strain publish gate, immutable numbered editions, reproduction,
concurrent deduplication, and cohort-pinned cross-report comparison."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from mycelium_spawn_recall.cli import main as cli_main
from mycelium_spawn_recall.monthly_report import (
    MonthlyReportError,
    NoPublishableStrainError,
    ReviewIdempotencyConflictError,
)
from mycelium_spawn_recall.monthly_report.acceptance import run_acceptance
from mycelium_spawn_recall.pipeline import MyceliumDispatchPipeline
from mycelium_spawn_recall.server import MyceliumHttpServer

HERI_TEXT = "﻿猴头菇 HERI-01 木屑 接种量 20mL/L 冷链 3.0°C 120袋"
MORC_TEXT = "羊肚菌 MORC-07 腐殖土 麦粒 木屑 接种量 26mL/L 冷链 2.2°C 50袋"
GRIF_TEXT = "灰树花 GRIF-09 栗木屑 木屑 接种量 24mL/L 3.2°C 60袋"

HERI_ID = "DISP-HERI-202612-01"
MORC_ID = "DISP-MORC-202612-01"
GRIF_ID = "DISP-GRIF-202611-01"

HERI_REVIEW = {
    "review_id": "REV-TEST-HERI-1",
    "dispatch_id": HERI_ID,
    "batch_id": "BATCH-T1",
    "reviewer": "qa-test",
    "reviewed_at_utc": "2026-12-07T02:00:00Z",
    "items": [
        {"lot_id": "LOT-HERI-261201-A", "relevance": 3},
        {"lot_id": "LOT-HERI-261201-B", "relevance": 2},
        {"lot_id": "LOT-HERI-261125-TRICH", "relevance": -1},
        {"lot_id": "LOT-GRIF-261201-EXP", "relevance": 0},
        {"lot_id": "LOT-GANO-261201-A", "relevance": 0},
        {"lot_id": "LOT-MORC-261203-A", "relevance": 0},
    ],
}

MORC_REVIEW = {
    "review_id": "REV-TEST-MORC-1",
    "dispatch_id": MORC_ID,
    "batch_id": "BATCH-T2",
    "reviewer": "qa-test",
    "reviewed_at_utc": "2026-12-08T01:00:00Z",
    "items": [
        {"lot_id": "LOT-MORC-261203-A", "relevance": 3},
        {"lot_id": "LOT-MORC-261202-HOT", "relevance": -1},
        {"lot_id": "LOT-GRIF-261201-EXP", "relevance": 0},
        {"lot_id": "LOT-HERI-261201-A", "relevance": 0},
    ],
}

RULE_V2_PATCH = {
    "expected_version": 1,
    "policy": {
        "version_tag": "v2-test-yield-prior",
        "calibration_mode": "quantile",
        "rrf_k": 20,
        "channel_weights": {
            "substrate_dense": 0.2,
            "morphology_sparse": 0.2,
            "fruiting_yield_hist": 0.6,
        },
    },
    "change_note": "test rule reweight",
}


class MonthlyReportTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="monthly_test_")
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "monthly_test.sqlite"
        self.pipe = MyceliumDispatchPipeline(db_path=self.db_path)
        self.service = self.pipe.monthly_reports

    def tearDown(self) -> None:
        self.pipe.close()
        self._tmp.cleanup()

    def dispatch_heri(self) -> dict:
        return self.pipe.dispatch_request(
            raw_text=HERI_TEXT, request_id=HERI_ID, check_time_utc="2026-12-06T08:00:00Z"
        )

    def dispatch_morc(self) -> dict:
        return self.pipe.dispatch_request(
            raw_text=MORC_TEXT, request_id=MORC_ID, check_time_utc="2026-12-06T08:30:00Z"
        )

    def dispatch_grif_november(self) -> dict:
        return self.pipe.dispatch_request(
            raw_text=GRIF_TEXT, request_id=GRIF_ID, check_time_utc="2026-11-20T08:00:00Z"
        )

    def publish_rule_v2(self) -> None:
        self.pipe.publish_policy(RULE_V2_PATCH)

    def full_two_batch_scenario(self) -> tuple[dict, dict]:
        self.dispatch_heri()
        self.dispatch_morc()
        self.service.record_review(dict(HERI_REVIEW))
        v1 = self.service.publish_monthly_report(period="2026-12", k=3, published_by="test")
        self.service.record_review(dict(MORC_REVIEW))
        v2 = self.service.publish_monthly_report(period="2026-12", k=3, published_by="test")
        return v1, v2


class TestFrozenRankingLedger(MonthlyReportTestBase):
    def test_dispatch_ledger_persists_exact_fine_ranking_with_rule_basis_and_period(self) -> None:
        out = self.dispatch_heri()
        snapshot = self.service.dispatch_snapshot(HERI_ID)
        recall_order = [c["lot_id"] for c in out["recall_report"]["candidates"]]
        frozen_order = [row["lot_id"] for row in snapshot["fine_ranking"]]
        self.assertEqual(frozen_order, recall_order)
        self.assertEqual(snapshot["period"], "2026-12")
        self.assertEqual(snapshot["strain_code"], "HERI-01")
        self.assertEqual(snapshot["ranking_rule"]["version_seq"], 1)
        self.assertEqual(snapshot["ranking_rule"]["config_hash"], out["active_rule"]["config_hash"])
        self.assertEqual(snapshot["ranking_rule"]["rrf_k"], 60)
        # Hash chain still valid after the enriched payload.
        self.assertTrue(self.pipe.ledger.verify_chain(raise_on_tamper=True).valid)

    def test_live_recompute_under_new_rule_can_reorder_but_report_keeps_frozen_order(self) -> None:
        self.dispatch_heri()
        self.dispatch_morc()
        frozen_heri = self.service.frozen_ranking(HERI_ID)
        frozen_morc = self.service.frozen_ranking(MORC_ID)
        frozen_heri_ids = [r["lot_id"] for r in frozen_heri]
        frozen_morc_ids = [r["lot_id"] for r in frozen_morc]

        self.publish_rule_v2()

        # Live recomputation with the new rule genuinely changes both old orders.
        for raw, rid, frozen in (
            (HERI_TEXT, HERI_ID, frozen_heri_ids),
            (MORC_TEXT, MORC_ID, frozen_morc_ids),
        ):
            parsed = self.pipe.parser.parse(raw_text=raw, request_id=rid)
            live = [c.lot.lot_id for c in self.pipe.build_retriever().recall(parsed).candidates]
            self.assertNotEqual(live, frozen)

        # The report case builder must still project the ledger-frozen order.
        self.service.record_review(dict(HERI_REVIEW))
        case, provenance = self.service.build_dispatch_case(HERI_ID)
        self.assertEqual(list(case.predicted_ids), frozen_heri_ids)
        self.assertEqual(provenance["ranking_rule"]["version_seq"], 1)
        self.assertEqual(provenance["ranking_source"], "spawn_audit_chain.fine_ranking")


class TestReviewIdempotency(MonthlyReportTestBase):
    def test_concurrent_identical_retries_apply_review_exactly_once(self) -> None:
        self.dispatch_heri()
        review = {
            "review_id": "REV-CONC-001",
            "dispatch_id": HERI_ID,
            "items": [{"lot_id": "LOT-HERI-261201-A", "relevance": 3}],
        }
        workers = 16
        barrier = threading.Barrier(workers)
        outcomes: list[dict] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            result = self.service.record_review(dict(review))
            with lock:
                outcomes.append(result.to_dict())

        threads = [threading.Thread(target=worker) for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        applied = [o for o in outcomes if o["applied"]]
        duplicates = [o for o in outcomes if o["duplicate"]]
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(duplicates), workers - 1)
        self.assertEqual(len(self.service.list_reviews(dispatch_id=HERI_ID)), 1)
        ledger_events = self.pipe.ledger.list_entries(limit=1000, request_id="REV-CONC-001")
        review_events = [e for e in ledger_events if e.event_kind == "REVIEW_SUPPLEMENT_RECORDED"]
        self.assertEqual(len(review_events), 1)

        # A later sequential retry is also a duplicate with the same stored record.
        retry = self.service.record_review(dict(review))
        self.assertTrue(retry.duplicate)
        self.assertFalse(retry.applied)
        self.assertEqual(retry.record.ledger_seq_no, review_events[0].seq_no)

    def test_same_review_id_different_content_is_conflict(self) -> None:
        self.dispatch_heri()
        self.service.record_review({"review_id": "REV-CONFLICT", "dispatch_id": HERI_ID,
                                    "items": [{"lot_id": "LOT-HERI-261201-A", "relevance": 3}]})
        with self.assertRaises(ReviewIdempotencyConflictError) as ctx:
            self.service.record_review({"review_id": "REV-CONFLICT", "dispatch_id": HERI_ID,
                                        "items": [{"lot_id": "LOT-HERI-261201-A", "relevance": 1}]})
        self.assertEqual(ctx.exception.http_status, 409)
        # Original grade remains in effect.
        case, _ = self.service.build_dispatch_case(HERI_ID)
        self.assertEqual(case.relevance_map["LOT-HERI-261201-A"], 3.0)

    def test_duplicate_retry_leaves_evaluation_unchanged(self) -> None:
        self.dispatch_heri()
        self.service.record_review(dict(HERI_REVIEW))
        case_before, _ = self.service.build_dispatch_case(HERI_ID)
        diag_before = self.pipe.evaluator.evaluate([case_before], k=3).case_diagnostics[0]
        for _ in range(5):
            result = self.service.record_review(dict(HERI_REVIEW))
            self.assertTrue(result.duplicate)
        case_after, _ = self.service.build_dispatch_case(HERI_ID)
        diag_after = self.pipe.evaluator.evaluate([case_after], k=3).case_diagnostics[0]
        self.assertEqual(case_after.relevance_map, case_before.relevance_map)
        self.assertEqual(diag_after.ndcg_at_k, diag_before.ndcg_at_k)
        self.assertEqual(diag_after.mrr, diag_before.mrr)

    def test_late_review_for_same_dispatch_merges_with_latest_grade_wins(self) -> None:
        self.dispatch_heri()
        self.service.record_review({"review_id": "REV-LATE-1", "dispatch_id": HERI_ID,
                                    "items": [{"lot_id": "LOT-HERI-261201-A", "relevance": 3}]})
        case1, prov1 = self.service.build_dispatch_case(HERI_ID)
        self.assertEqual(case1.relevance_map["LOT-HERI-261201-A"], 3.0)
        self.assertEqual(prov1["review_count"], 1)

        # A late supplementary review revises the grade for the same lot.
        self.service.record_review({"review_id": "REV-LATE-2", "dispatch_id": HERI_ID,
                                    "batch_id": "BATCH-LATE",
                                    "items": [{"lot_id": "LOT-HERI-261201-A", "relevance": 1},
                                              {"lot_id": "LOT-HERI-261201-B", "relevance": 2}]})
        case2, prov2 = self.service.build_dispatch_case(HERI_ID)
        self.assertEqual(case2.relevance_map["LOT-HERI-261201-A"], 1.0)
        self.assertEqual(case2.relevance_map["LOT-HERI-261201-B"], 2.0)
        self.assertEqual(prov2["review_count"], 2)
        self.assertEqual([s["review_id"] for s in prov2["review_sources"]],
                         ["REV-LATE-1", "REV-LATE-2"])

    def test_review_validation_and_unknown_dispatch(self) -> None:
        # Well-formed review for a dispatch that does not exist in the ledger.
        with self.assertRaises(MonthlyReportError) as ctx:
            self.service.record_review(
                {"review_id": "R1", "dispatch_id": "DISP-NOPE",
                 "items": [{"lot_id": "LOT-X", "relevance": 1}]}
            )
        self.assertEqual(ctx.exception.code, "DISPATCH_NOT_FOUND")
        self.dispatch_heri()
        with self.assertRaises(MonthlyReportError) as ctx:
            self.service.record_review({"review_id": "R2", "dispatch_id": HERI_ID, "items": []})
        self.assertEqual(ctx.exception.code, "INVALID_REVIEW_SUBMISSION")
        with self.assertRaises(MonthlyReportError) as ctx:
            self.service.record_review({"review_id": "R3", "dispatch_id": HERI_ID,
                                        "items": [{"lot_id": "LOT-X"}]})
        self.assertEqual(ctx.exception.code, "INVALID_REVIEW_ITEM")


class TestMonthlyReportEditions(MonthlyReportTestBase):
    def test_partial_strain_completion_publishes_only_ready_strain_with_exact_scores(self) -> None:
        self.dispatch_heri()
        self.dispatch_morc()
        self.service.record_review(dict(HERI_REVIEW))

        v1 = self.service.publish_monthly_report(period="2026-12", k=3, published_by="qa")
        self.assertEqual(v1["report_no"], "MR-202612-001")
        self.assertEqual(v1["edition"], 1)
        self.assertEqual(v1["published_strains"], ["HERI-01"])
        self.assertEqual(v1["scope"]["included_dispatch_ids"], [HERI_ID])
        self.assertEqual(len(v1["cases"]), 1)
        withheld = v1["withheld_strains"]
        self.assertEqual(len(withheld), 1)
        self.assertEqual(withheld[0]["strain_code"], "MORC-07")
        self.assertEqual(withheld[0]["readiness"], "MISSING")
        self.assertEqual(withheld[0]["reason"], "NO_REVIEW_RECORDS")

        heri_bucket = v1["strains"][0]["bucket_metrics"]
        self.assertEqual(heri_bucket["bucket"], "HERI-01")
        self.assertEqual(heri_bucket["valid_cases"], 1)
        self.assertAlmostEqual(heri_bucket["mean_recall_at_k"], 1.0, places=6)
        self.assertAlmostEqual(heri_bucket["mean_ndcg_at_k"], 0.665315, places=5)
        self.assertAlmostEqual(heri_bucket["mean_mrr"], 0.5, places=6)
        self.assertAlmostEqual(v1["metrics"]["mean_ndcg_at_k"], 0.665315, places=5)

        # Publication is audited in the hash chain.
        report_events = [e for e in self.pipe.ledger.list_entries(limit=1000, request_id=v1["report_no"])
                         if e.event_kind == "MONTHLY_REPORT_PUBLISHED"]
        self.assertEqual(len(report_events), 1)
        self.assertTrue(self.pipe.ledger.verify_chain(raise_on_tamper=True).valid)

    def test_late_second_batch_publishes_edition_two_with_both_strains(self) -> None:
        v1, v2 = self.full_two_batch_scenario()
        self.assertEqual(v1["report_no"], "MR-202612-001")
        self.assertEqual(v2["report_no"], "MR-202612-002")
        self.assertEqual(v2["published_strains"], ["HERI-01", "MORC-07"])
        self.assertEqual(v2["scope"]["included_dispatch_ids"], [HERI_ID, MORC_ID])
        self.assertEqual(len(v2["cases"]), 2)
        self.assertEqual(v2["withheld_strains"], [])

        buckets = {b["bucket"]: b for b in v2["metrics"]["buckets"]}
        self.assertAlmostEqual(buckets["HERI-01"]["mean_ndcg_at_k"], 0.665315, places=5)
        self.assertAlmostEqual(buckets["MORC-07"]["mean_recall_at_k"], 1.0, places=6)
        self.assertAlmostEqual(buckets["MORC-07"]["mean_ndcg_at_k"], 1.0, places=6)
        self.assertAlmostEqual(buckets["MORC-07"]["mean_mrr"], 1.0, places=6)
        self.assertAlmostEqual(v2["metrics"]["mean_ndcg_at_k"], 0.832658, places=5)
        self.assertAlmostEqual(v2["metrics"]["mean_mrr"], 0.75, places=6)

        # v1 stays frozen at its original number and content after v2.
        fetched_v1 = self.service.get_report("MR-202612-001")
        self.assertEqual(fetched_v1["content_hash"], v1["content_hash"])
        self.assertEqual(fetched_v1["published_strains"], ["HERI-01"])
        self.assertEqual(len(fetched_v1["cases"]), 1)
        self.assertEqual(fetched_v1["metrics"], v1["metrics"])

    def test_published_report_reproduces_by_original_number(self) -> None:
        v1, v2 = self.full_two_batch_scenario()
        for report in (v1, v2):
            repro = self.service.reproduce_report(report["report_no"])
            self.assertTrue(repro["content_hash_ok"])
            self.assertTrue(repro["metrics_reproducible"], f"reproduction mismatch for {report['report_no']}")
            self.assertEqual(repro["reproduced_sample_count"], len(report["cases"]))
            self.assertEqual(repro["ranking_source"], "spawn_audit_chain.fine_ranking")

        with self.assertRaises(MonthlyReportError) as ctx:
            self.service.get_report("MR-202612-999")
        self.assertEqual(ctx.exception.code, "REPORT_NOT_FOUND")
        self.assertEqual(ctx.exception.http_status, 404)

    def test_report_survives_pipeline_restart_via_file_db(self) -> None:
        self.dispatch_heri()
        self.service.record_review(dict(HERI_REVIEW))
        v1 = self.service.publish_monthly_report(period="2026-12", k=3)
        report_no = v1["report_no"]
        content_hash = v1["content_hash"]
        self.pipe.close()

        restarted = MyceliumDispatchPipeline(db_path=self.db_path)
        try:
            doc = restarted.monthly_reports.get_report(report_no)
            self.assertEqual(doc["content_hash"], content_hash)
            repro = restarted.monthly_reports.reproduce_report(report_no)
            self.assertTrue(repro["metrics_reproducible"])
            self.assertEqual(
                restarted.monthly_reports.list_reports(period="2026-12")[0]["report_no"], report_no
            )
            self.assertTrue(restarted.ledger.verify_chain(raise_on_tamper=True).valid)
        finally:
            restarted.close()

    def test_no_publishable_strain_when_no_reviews(self) -> None:
        self.dispatch_heri()
        with self.assertRaises(NoPublishableStrainError) as ctx:
            self.service.publish_monthly_report(period="2026-12")
        self.assertEqual(ctx.exception.code, "NO_PUBLISHABLE_STRAIN")
        self.assertEqual(self.service.list_reports(period="2026-12"), [])

    def test_empty_period_and_bad_period_rejected(self) -> None:
        with self.assertRaises(MonthlyReportError) as ctx:
            self.service.publish_monthly_report(period="2026-11")
        self.assertEqual(ctx.exception.code, "NO_DISPATCHES_IN_PERIOD")
        with self.assertRaises(MonthlyReportError):
            self.service.list_period_dispatch_ids("2026/12")


class TestCohortComparison(MonthlyReportTestBase):
    def test_cohort_pinned_comparison_aligns_same_dispatch_set(self) -> None:
        v1, v2 = self.full_two_batch_scenario()
        cohort = self.service.define_cohort(
            "COHORT-TEST", [HERI_ID, MORC_ID], label="acceptance cohort"
        )
        self.assertEqual(cohort.dispatch_ids, (HERI_ID, MORC_ID))

        comparison = self.service.compare_reports(v1["report_no"], v2["report_no"],
                                                   cohort_id="COHORT-TEST")
        self.assertEqual(comparison["cohort"]["dispatch_ids"], [HERI_ID, MORC_ID])
        self.assertEqual([r["dispatch_id"] for r in comparison["alignment"]], [HERI_ID, MORC_ID])
        self.assertTrue(comparison["guarantee"])
        row_heri, row_morc = comparison["alignment"]
        self.assertTrue(row_heri["in_report_a"] and row_heri["in_report_b"])
        self.assertFalse(row_morc["in_report_a"])
        self.assertTrue(row_morc["in_report_b"])
        self.assertIsNone(row_morc["cell_a"])
        self.assertIsNotNone(row_morc["cell_b"])
        self.assertEqual(comparison["cohort_metrics_a"]["valid_cases"], 1)
        self.assertEqual(comparison["cohort_metrics_b"]["valid_cases"], 2)
        # HERI scores are unchanged across editions (its review did not change).
        self.assertEqual(row_heri["metric_delta"]["ndcg_at_k"], 0.0)
        self.assertFalse(comparison["membership_consistent"])

        # Ad-hoc explicit id set works without a stored cohort.
        adhoc = self.service.compare_reports(v1["report_no"], v2["report_no"],
                                             dispatch_ids=[HERI_ID])
        self.assertEqual(adhoc["cohort"]["dispatch_ids"], [HERI_ID])
        self.assertEqual(adhoc["cohort_metrics_a"]["valid_cases"], 1)

        # Missing cohort / missing comparison basis are explicit errors.
        with self.assertRaises(MonthlyReportError) as ctx:
            self.service.compare_reports(v1["report_no"], v2["report_no"], cohort_id="NOPE")
        self.assertEqual(ctx.exception.code, "COHORT_NOT_FOUND")
        with self.assertRaises(MonthlyReportError) as ctx:
            self.service.compare_reports(v1["report_no"], v2["report_no"])
        self.assertEqual(ctx.exception.code, "COHORT_REQUIRED")

    def test_cohort_definition_rejects_unknown_dispatch_and_conflicting_redefinition(self) -> None:
        self.dispatch_heri()
        self.dispatch_morc()
        with self.assertRaises(MonthlyReportError) as ctx:
            self.service.define_cohort("C-BAD", [HERI_ID, "DISP-GHOST"])
        self.assertEqual(ctx.exception.code, "DISPATCH_NOT_FOUND")
        self.service.define_cohort("C-1", [HERI_ID])
        # Idempotent redefinition with the same set returns the cohort.
        again = self.service.define_cohort("C-1", [HERI_ID])
        self.assertEqual(again.cohort_id, "C-1")
        with self.assertRaises(MonthlyReportError) as ctx:
            self.service.define_cohort("C-1", [HERI_ID, MORC_ID])
        self.assertEqual(ctx.exception.code, "COHORT_CONTENT_CONFLICT")

    def test_compare_periods_uses_pinned_cohort_across_months(self) -> None:
        # November GRIF order + review + November report.
        self.dispatch_grif_november()
        self.service.record_review({
            "review_id": "REV-TEST-GRIF-1",
            "dispatch_id": GRIF_ID,
            "items": [{"lot_id": "LOT-GRIF-261201-EXP", "relevance": 3}],
        })
        nov = self.service.publish_monthly_report(period="2026-11", k=3)
        # December HERI order + review + December report.
        self.dispatch_heri()
        self.service.record_review(dict(HERI_REVIEW))
        dec = self.service.publish_monthly_report(period="2026-12", k=3)

        comparison = self.service.compare_periods(
            "2026-11", "2026-12", dispatch_ids=[GRIF_ID, HERI_ID]
        )
        self.assertEqual(comparison["report_a"]["report_no"], nov["report_no"])
        self.assertEqual(comparison["report_b"]["report_no"], dec["report_no"])
        ids = [r["dispatch_id"] for r in comparison["alignment"]]
        self.assertEqual(ids, [GRIF_ID, HERI_ID])
        grif_row, heri_row = comparison["alignment"]
        self.assertTrue(grif_row["in_report_a"] and not grif_row["in_report_b"])
        self.assertFalse(heri_row["in_report_a"] and heri_row["in_report_b"])


class TestAcceptanceRunnerAndCli(unittest.TestCase):
    def test_canonical_acceptance_runner_all_checks_pass_and_artifacts_written(self) -> None:
        with tempfile.TemporaryDirectory(prefix="accept_runner_") as tmp:
            workdir = Path(tmp) / "work"
            pipe = MyceliumDispatchPipeline(db_path=Path(tmp) / "acc.sqlite")
            try:
                result = run_acceptance(pipe, workdir=workdir)
            finally:
                pipe.close()
            self.assertTrue(result["checks_passed"], msg=json.dumps(result["checks"], ensure_ascii=False))
            self.assertTrue(all(result["checks"].values()))
            self.assertEqual(
                result["versions"]["v1"]["report_no"], "MR-202612-001"
            )
            self.assertEqual(
                result["versions"]["v2"]["report_no"], "MR-202612-002"
            )
            self.assertTrue((workdir / "acceptance_result.json").is_file())
            self.assertTrue((workdir / "reports" / "MR-202612-001.json").is_file())
            self.assertTrue((workdir / "reports" / "MR-202612-002.json").is_file())
            self.assertTrue((workdir / "ledger_export.json").is_file())

    def test_cli_monthly_acceptance_command(self) -> None:
        with tempfile.TemporaryDirectory(prefix="accept_cli_") as tmp:
            workdir = Path(tmp) / "cli_work"
            rc = cli_main(["monthly", "acceptance", "--workdir", str(workdir)])
            self.assertEqual(rc, 0)
            result = json.loads((workdir / "acceptance_result.json").read_text(encoding="utf-8"))
            self.assertTrue(result["checks_passed"])

    def test_cli_monthly_list_empty_on_fresh_memory_pipe(self) -> None:
        self.assertEqual(cli_main(["monthly", "list"]), 0)


class TestMonthlyHttpApi(unittest.TestCase):
    def test_monthly_http_routes_review_publish_reproduce_compare_404(self) -> None:
        with tempfile.TemporaryDirectory(prefix="monthly_http_") as tmp:
            pipe = MyceliumDispatchPipeline(db_path=Path(tmp) / "http_monthly.sqlite")
            server = MyceliumHttpServer(("127.0.0.1", 0), pipe)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                pipe.dispatch_request(
                    raw_text=HERI_TEXT, request_id=HERI_ID, check_time_utc="2026-12-06T08:00:00Z"
                )

                def post(path: str, body: dict):
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                def get(path: str):
                    with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                status, review_out = post("/api/monthly/reviews", HERI_REVIEW)
                self.assertEqual(status, 200)
                self.assertTrue(review_out["applied"])
                # Duplicate retry over HTTP is idempotent.
                _, dup_out = post("/api/monthly/reviews", HERI_REVIEW)
                self.assertTrue(dup_out["duplicate"])

                status, published = post("/api/monthly/reports/publish",
                                         {"period": "2026-12", "k": 3})
                self.assertEqual(status, 200)
                report_no = published["report_no"]
                self.assertEqual(report_no, "MR-202612-001")
                self.assertEqual(published["published_strains"], ["HERI-01"])

                status, fetched = get(f"/api/monthly/reports/{report_no}")
                self.assertEqual(status, 200)
                self.assertEqual(fetched["report_no"], report_no)

                status, repro = post(f"/api/monthly/reports/{report_no}/reproduce", {})
                self.assertEqual(status, 200)
                self.assertTrue(repro["metrics_reproducible"])

                status, listing = get("/api/monthly/reports?period=2026-12")
                self.assertEqual(status, 200)
                self.assertEqual(listing["count"], 1)

                status, cohorts = post("/api/monthly/cohorts",
                                       {"cohort_id": "C-HTTP", "dispatch_ids": [HERI_ID]})
                self.assertEqual(status, 200)
                self.assertEqual(cohorts["dispatch_count"], 1)
                status, cohort_get = get("/api/monthly/cohorts/C-HTTP")
                self.assertEqual(status, 200)
                self.assertEqual(cohort_get["cohort_id"], "C-HTTP")

                # Unknown report -> structured 404.
                with self.assertRaises(urllib.error.HTTPError) as err:
                    get("/api/monthly/reports/MR-202612-999")
                self.assertEqual(err.exception.code, 404)
                body = json.loads(err.exception.read().decode("utf-8"))
                self.assertEqual(body["error_code"], "REPORT_NOT_FOUND")

                # Compare requires a pinned cohort.
                with self.assertRaises(urllib.error.HTTPError) as err:
                    post("/api/monthly/compare",
                         {"report_no_a": report_no, "report_no_b": report_no})
                self.assertEqual(err.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()
                pipe.close()


if __name__ == "__main__":
    unittest.main()
