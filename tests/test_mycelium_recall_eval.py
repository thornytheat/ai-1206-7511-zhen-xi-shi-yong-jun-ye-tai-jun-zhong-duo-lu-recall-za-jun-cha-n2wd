"""Unit tests for offline Recall@k, NDCG@k, and MRR evaluation with degenerate slices."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from mycelium_spawn_recall.mycelium_recall_eval import (
    EvalQueryCase,
    MyceliumRecallEvaluator,
    SliceStatus,
    compute_dcg_at_k,
    evaluate_query_case,
)


class TestMyceliumRecallEval(unittest.TestCase):
    """Covers standard IR metrics and safe EMPTY_RELEVANT_SET / EMPTY_PREDICTIONS / ALL_NEGATIVE_BUCKET."""

    def test_all_negative_and_empty_slices_safe_no_zero_division(self) -> None:
        evaluator = MyceliumRecallEvaluator()
        cases = [
            EvalQueryCase("Q-EMPTY-REL", "B1", ("LOT-1", "LOT-2"), {}),
            EvalQueryCase("Q-EMPTY-PRED", "B2", (), {"LOT-1": 2.0}),
            EvalQueryCase("Q-ALL-NEG", "B3", ("LOT-1", "LOT-2"), {"LOT-1": 0.0, "LOT-2": -1.0}),
        ]
        report = evaluator.evaluate(cases, k=3)
        self.assertEqual(report.total_cases, 3)
        self.assertEqual(report.valid_cases, 1)  # Only EMPTY_PREDICTIONS belongs to valid denominator
        self.assertEqual(report.empty_relevant_count, 1)
        self.assertEqual(report.empty_prediction_count, 1)
        self.assertEqual(report.all_negative_count, 1)
        self.assertEqual(report.mean_recall_at_k, 0.0)
        self.assertEqual(report.mean_ndcg_at_k, 0.0)
        self.assertEqual(report.mean_mrr, 0.0)

    def test_ideal_ranking_achieves_unit_recall_ndcg_and_mrr(self) -> None:
        case = EvalQueryCase(
            query_id="Q-IDEAL",
            bucket="HERI-01",
            predicted_ids=("LOT-1", "LOT-2", "LOT-3"),
            relevance_map={"LOT-1": 3.0, "LOT-2": 2.0},
        )
        diag = evaluate_query_case(case, k=3)
        self.assertEqual(diag.status, SliceStatus.VALID)
        self.assertAlmostEqual(diag.recall_at_k, 1.0)
        self.assertAlmostEqual(diag.ndcg_at_k, 1.0)
        self.assertAlmostEqual(diag.mrr, 1.0)

    def test_suboptimal_ranking_computes_exact_mrr_and_ndcg(self) -> None:
        case = EvalQueryCase(
            query_id="Q-SUBOPT",
            bucket="MORC-07",
            predicted_ids=("LOT-X", "LOT-REL", "LOT-Y"),
            relevance_map={"LOT-REL": 2.0},
        )
        diag = evaluate_query_case(case, k=3)
        self.assertAlmostEqual(diag.recall_at_k, 1.0)
        self.assertAlmostEqual(diag.mrr, 0.5)
        expected_ndcg = compute_dcg_at_k([0.0, 2.0, 0.0], 3) / compute_dcg_at_k([2.0], 3)
        self.assertAlmostEqual(diag.ndcg_at_k, expected_ndcg, places=6)

    def test_sample_eval_slices_mixed_dataset(self) -> None:
        sample_path = Path(__file__).resolve().parents[1] / "sample_data" / "eval_slices_mixed.json"
        raw = json.loads(sample_path.read_text(encoding="utf-8"))
        cases = [EvalQueryCase.from_dict(item) for item in raw["cases"]]
        report = MyceliumRecallEvaluator().evaluate(cases, k=int(raw["k"]))
        self.assertEqual(report.total_cases, 5)
        self.assertEqual(report.empty_relevant_count, 1)
        self.assertEqual(report.empty_prediction_count, 1)
        self.assertEqual(report.all_negative_count, 1)
        self.assertEqual(report.valid_cases, 3)
        self.assertGreater(report.mean_ndcg_at_k, 0.4)

    def test_empty_case_list_returns_zero_report(self) -> None:
        report = MyceliumRecallEvaluator().evaluate([], k=5)
        self.assertEqual(report.total_cases, 0)
        self.assertEqual(report.valid_cases, 0)
        self.assertEqual(report.mean_recall_at_k, 0.0)

    def test_non_positive_cutoff_k_raises_value_error(self) -> None:
        evaluator = MyceliumRecallEvaluator()
        with self.assertRaises(ValueError):
            evaluator.evaluate([], k=0)


if __name__ == "__main__":
    unittest.main()
