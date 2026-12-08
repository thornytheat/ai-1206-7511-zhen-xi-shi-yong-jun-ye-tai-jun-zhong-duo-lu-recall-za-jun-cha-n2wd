"""Contracts for offline mycelium retrieval evaluation and degenerate slice classification."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any


class SliceStatus(str, Enum):
    """Explicit classification of evaluation slices to prevent zero-division distortion."""

    VALID = "VALID"
    EMPTY_RELEVANT_SET = "EMPTY_RELEVANT_SET"
    EMPTY_PREDICTIONS = "EMPTY_PREDICTIONS"
    ALL_NEGATIVE_BUCKET = "ALL_NEGATIVE_BUCKET"


@dataclass(frozen=True)
class EvalQueryCase:
    """Single offline ranking evaluation query with predicted lot IDs and graded relevance."""

    query_id: str
    bucket: str
    predicted_ids: tuple[str, ...]
    relevance_map: dict[str, float]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EvalQueryCase":
        return cls(
            query_id=str(raw["query_id"]),
            bucket=str(raw.get("bucket", "default")),
            predicted_ids=tuple(str(x) for x in raw.get("predicted_ids", ())),
            relevance_map={str(k): float(v) for k, v in dict(raw.get("relevance_map", {})).items()},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "bucket": self.bucket,
            "predicted_ids": list(self.predicted_ids),
            "relevance_map": dict(self.relevance_map),
        }


@dataclass(frozen=True)
class EvalCaseDiagnostic:
    """Computed metrics and degenerate-slice classification for one query case."""

    query_id: str
    bucket: str
    status: SliceStatus
    recall_at_k: float
    ndcg_at_k: float
    mrr: float
    included_in_valid_mean: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "bucket": self.bucket,
            "status": self.status.value,
            "recall_at_k": round(self.recall_at_k, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "mrr": round(self.mrr, 6),
            "included_in_valid_mean": self.included_in_valid_mean,
        }


@dataclass(frozen=True)
class BucketMetrics:
    """Aggregated offline evaluation metrics for one strain or diagnostic bucket."""

    bucket: str
    total_cases: int
    valid_cases: int
    empty_relevant_count: int
    empty_prediction_count: int
    all_negative_count: int
    mean_recall_at_k: float
    mean_ndcg_at_k: float
    mean_mrr: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "total_cases": self.total_cases,
            "valid_cases": self.valid_cases,
            "empty_relevant_count": self.empty_relevant_count,
            "empty_prediction_count": self.empty_prediction_count,
            "all_negative_count": self.all_negative_count,
            "mean_recall_at_k": round(self.mean_recall_at_k, 6),
            "mean_ndcg_at_k": round(self.mean_ndcg_at_k, 6),
            "mean_mrr": round(self.mean_mrr, 6),
        }


@dataclass(frozen=True)
class EvalProbeReport:
    """Complete offline evaluation summary separating valid means from degenerate buckets."""

    k: int
    total_cases: int
    valid_cases: int
    empty_relevant_count: int
    empty_prediction_count: int
    all_negative_count: int
    mean_recall_at_k: float
    mean_ndcg_at_k: float
    mean_mrr: float
    buckets: tuple[BucketMetrics, ...]
    case_diagnostics: tuple[EvalCaseDiagnostic, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "total_cases": self.total_cases,
            "valid_cases": self.valid_cases,
            "empty_relevant_count": self.empty_relevant_count,
            "empty_prediction_count": self.empty_prediction_count,
            "all_negative_count": self.all_negative_count,
            "mean_recall_at_k": round(self.mean_recall_at_k, 6),
            "mean_ndcg_at_k": round(self.mean_ndcg_at_k, 6),
            "mean_mrr": round(self.mean_mrr, 6),
            "buckets": [b.to_dict() for b in self.buckets],
            "case_diagnostics": [c.to_dict() for c in self.case_diagnostics],
        }
