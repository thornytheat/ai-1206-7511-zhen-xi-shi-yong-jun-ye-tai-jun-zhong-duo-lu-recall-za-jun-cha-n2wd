"""Public facade for ledger-frozen monthly dispatch evaluation reports.

Wires the existing offline ``mycelium_recall_eval`` probes to hash-chained
dispatch fine-ranking snapshots, idempotent review supplementation, immutable
numbered monthly report editions, and cohort-pinned cross-period comparison.
"""

from .contracts import (
    ComparisonCohort,
    DispatchSnapshotMissingError,
    MonthlyReportError,
    NoPublishableStrainError,
    ReportNotFoundError,
    CohortNotFoundError,
    ReviewGradeItem,
    ReviewIdempotencyConflictError,
    ReviewRecord,
    ReviewSubmission,
    ReviewSupplementResult,
    StrainReadiness,
)
from .service import (
    MonthlyReportService,
    canonical_json,
    period_of_iso,
    report_content_hash,
    sha256_text,
)

__all__ = [
    "ComparisonCohort",
    "CohortNotFoundError",
    "DispatchSnapshotMissingError",
    "MonthlyReportError",
    "MonthlyReportService",
    "NoPublishableStrainError",
    "ReportNotFoundError",
    "ReviewGradeItem",
    "ReviewIdempotencyConflictError",
    "ReviewRecord",
    "ReviewSubmission",
    "ReviewSupplementResult",
    "StrainReadiness",
    "canonical_json",
    "period_of_iso",
    "report_content_hash",
    "sha256_text",
]
