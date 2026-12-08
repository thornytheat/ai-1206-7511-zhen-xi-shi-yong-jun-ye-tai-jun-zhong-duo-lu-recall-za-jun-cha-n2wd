"""Public facade for offline recall@k, NDCG@k, and MRR evaluation with empty-slice safety."""

from .contracts import (
    BucketMetrics,
    EvalCaseDiagnostic,
    EvalProbeReport,
    EvalQueryCase,
    SliceStatus,
)
from .service import MyceliumRecallEvaluator, compute_dcg_at_k, evaluate_query_case

__all__ = [
    "BucketMetrics",
    "EvalCaseDiagnostic",
    "EvalProbeReport",
    "EvalQueryCase",
    "MyceliumRecallEvaluator",
    "SliceStatus",
    "compute_dcg_at_k",
    "evaluate_query_case",
]
