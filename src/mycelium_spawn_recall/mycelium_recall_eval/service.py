"""Offline recall@k, NDCG@k, and MRR evaluator with safe degenerate-slice handling."""

from __future__ import annotations

import math
from typing import Sequence

from .contracts import (
    BucketMetrics,
    EvalCaseDiagnostic,
    EvalProbeReport,
    EvalQueryCase,
    SliceStatus,
)


def compute_dcg_at_k(relevances: Sequence[float], k: int) -> float:
    """Compute Discounted Cumulative Gain at cutoff k using positive graded relevance."""
    if k <= 0 or not relevances:
        return 0.0
    total = 0.0
    for rank_idx, rel in enumerate(relevances[:k], start=1):
        gain = max(0.0, float(rel))
        if gain > 0.0:
            total += ((2.0 ** gain) - 1.0) / math.log2(rank_idx + 1.0)
    return total


def evaluate_query_case(case: EvalQueryCase, k: int) -> EvalCaseDiagnostic:
    """Evaluate a single query while safely isolating empty-relevant, empty-pred, and all-negative slices."""
    if k <= 0:
        raise ValueError("k must be a positive integer")

    if not case.relevance_map:
        return EvalCaseDiagnostic(
            query_id=case.query_id,
            bucket=case.bucket,
            status=SliceStatus.EMPTY_RELEVANT_SET,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            included_in_valid_mean=False,
        )

    positive_rels = {lid: val for lid, val in case.relevance_map.items() if val > 0.0}
    if not positive_rels:
        return EvalCaseDiagnostic(
            query_id=case.query_id,
            bucket=case.bucket,
            status=SliceStatus.ALL_NEGATIVE_BUCKET,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            included_in_valid_mean=False,
        )

    if not case.predicted_ids:
        return EvalCaseDiagnostic(
            query_id=case.query_id,
            bucket=case.bucket,
            status=SliceStatus.EMPTY_PREDICTIONS,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            included_in_valid_mean=True,
        )

    top_k = list(case.predicted_ids[:k])
    hits = [lid for lid in top_k if lid in positive_rels]
    recall = len(set(hits)) / len(positive_rels)

    pred_gains = [max(0.0, float(case.relevance_map.get(lid, 0.0))) for lid in top_k]
    ideal_gains = sorted(positive_rels.values(), reverse=True)
    idcg = compute_dcg_at_k(ideal_gains, k)
    dcg = compute_dcg_at_k(pred_gains, k)
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0

    mrr = 0.0
    for rank_idx, lid in enumerate(case.predicted_ids, start=1):
        if lid in positive_rels:
            mrr = 1.0 / rank_idx
            break

    return EvalCaseDiagnostic(
        query_id=case.query_id,
        bucket=case.bucket,
        status=SliceStatus.VALID,
        recall_at_k=recall,
        ndcg_at_k=ndcg,
        mrr=mrr,
        included_in_valid_mean=True,
    )


class MyceliumRecallEvaluator:
    """Aggregates per-query and per-bucket Recall@k, NDCG@k, and MRR metrics."""

    def evaluate(self, cases: Sequence[EvalQueryCase], k: int = 3) -> EvalProbeReport:
        if k <= 0:
            raise ValueError("Evaluation cutoff k must be >= 1")
        diagnostics = [evaluate_query_case(case, k=k) for case in cases]

        by_bucket: dict[str, list[EvalCaseDiagnostic]] = {}
        for diag in diagnostics:
            by_bucket.setdefault(diag.bucket, []).append(diag)

        bucket_reports: list[BucketMetrics] = []
        for bucket_name in sorted(by_bucket):
            items = by_bucket[bucket_name]
            valid_items = [d for d in items if d.included_in_valid_mean]
            v_count = len(valid_items)
            bucket_reports.append(
                BucketMetrics(
                    bucket=bucket_name,
                    total_cases=len(items),
                    valid_cases=v_count,
                    empty_relevant_count=sum(
                        1 for d in items if d.status == SliceStatus.EMPTY_RELEVANT_SET
                    ),
                    empty_prediction_count=sum(
                        1 for d in items if d.status == SliceStatus.EMPTY_PREDICTIONS
                    ),
                    all_negative_count=sum(
                        1 for d in items if d.status == SliceStatus.ALL_NEGATIVE_BUCKET
                    ),
                    mean_recall_at_k=(
                        sum(d.recall_at_k for d in valid_items) / v_count if v_count > 0 else 0.0
                    ),
                    mean_ndcg_at_k=(
                        sum(d.ndcg_at_k for d in valid_items) / v_count if v_count > 0 else 0.0
                    ),
                    mean_mrr=(sum(d.mrr for d in valid_items) / v_count if v_count > 0 else 0.0),
                )
            )

        valid_all = [d for d in diagnostics if d.included_in_valid_mean]
        total_valid = len(valid_all)
        return EvalProbeReport(
            k=k,
            total_cases=len(diagnostics),
            valid_cases=total_valid,
            empty_relevant_count=sum(
                1 for d in diagnostics if d.status == SliceStatus.EMPTY_RELEVANT_SET
            ),
            empty_prediction_count=sum(
                1 for d in diagnostics if d.status == SliceStatus.EMPTY_PREDICTIONS
            ),
            all_negative_count=sum(
                1 for d in diagnostics if d.status == SliceStatus.ALL_NEGATIVE_BUCKET
            ),
            mean_recall_at_k=(
                sum(d.recall_at_k for d in valid_all) / total_valid if total_valid > 0 else 0.0
            ),
            mean_ndcg_at_k=(
                sum(d.ndcg_at_k for d in valid_all) / total_valid if total_valid > 0 else 0.0
            ),
            mean_mrr=(sum(d.mrr for d in valid_all) / total_valid if total_valid > 0 else 0.0),
            buckets=tuple(bucket_reports),
            case_diagnostics=tuple(diagnostics),
        )
