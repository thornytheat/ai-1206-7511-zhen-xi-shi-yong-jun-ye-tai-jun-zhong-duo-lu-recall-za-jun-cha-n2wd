"""Contracts for ledger-frozen monthly dispatch evaluation reports.

The monthly report layer turns hash-chained dispatch orders (each carrying the
fine-ranking order frozen at dispatch time) plus idempotently supplemented
review records into ``mycelium_recall_eval`` cases.  Published report editions
are immutable snapshots addressed by their original report number; late reviews
only affect later editions.  Cross-period/edition comparison is always pinned
to one explicit cohort of dispatch order ids.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


PERIOD_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
REPORT_NO_PREFIX = "MR"
COHORT_PREFIX = "COHORT-"


class MonthlyReportError(RuntimeError):
    """Base class for monthly report domain errors with an HTTP status hint."""

    code = "MONTHLY_REPORT_ERROR"
    http_status = 400

    def __init__(self, code: str, message: str, http_status: int | None = None) -> None:
        self.code = code
        self.message = message
        if http_status is not None:
            self.http_status = http_status
        super().__init__(f"{self.code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"error_code": self.code, "message": self.message}


class ReviewIdempotencyConflictError(MonthlyReportError):
    """Same review_id retried with a different payload (idempotency key clash)."""

    code = "REVIEW_IDEMPOTENCY_CONTENT_CONFLICT"
    http_status = 409

    def __init__(self, review_id: str, existing_hash: str, incoming_hash: str) -> None:
        self.review_id = review_id
        self.existing_hash = existing_hash
        self.incoming_hash = incoming_hash
        super().__init__(
            self.code,
            f"review_id={review_id} already recorded with content_hash={existing_hash[:12]}; "
            f"incoming content_hash={incoming_hash[:12]}",
            http_status=409,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "review_id": self.review_id,
            "existing_content_hash": self.existing_hash,
            "incoming_content_hash": self.incoming_hash,
        }


class ReportNotFoundError(MonthlyReportError):
    code = "REPORT_NOT_FOUND"
    http_status = 404


class CohortNotFoundError(MonthlyReportError):
    code = "COHORT_NOT_FOUND"
    http_status = 404


class DispatchSnapshotMissingError(MonthlyReportError):
    code = "DISPATCH_SNAPSHOT_MISSING"
    http_status = 409


class NoPublishableStrainError(MonthlyReportError):
    """Raised when no strain has complete review coverage for the period."""

    code = "NO_PUBLISHABLE_STRAIN"
    http_status = 422


class StrainReadiness(str, Enum):
    """Per-strain review completeness decision driving publish eligibility."""

    READY = "READY"        # Every dispatch order of the strain has review coverage
    PARTIAL = "PARTIAL"    # Only some dispatch orders have reviews
    MISSING = "MISSING"    # No review records at all for the strain


@dataclass(frozen=True)
class ReviewGradeItem:
    """One lot-level graded review verdict attached to a dispatch order."""

    lot_id: str
    relevance: float
    verdict: str = ""
    note: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ReviewGradeItem":
        if not isinstance(raw, dict):
            raise MonthlyReportError("INVALID_REVIEW_ITEM", "review item must be an object")
        lot_id = str(raw.get("lot_id") or "").strip()
        if not lot_id:
            raise MonthlyReportError("INVALID_REVIEW_ITEM", "review item.lot_id is required")
        if "relevance" not in raw:
            raise MonthlyReportError("INVALID_REVIEW_ITEM", f"review item for {lot_id} requires relevance")
        try:
            relevance = float(raw["relevance"])
        except (TypeError, ValueError) as exc:
            raise MonthlyReportError(
                "INVALID_REVIEW_ITEM", f"relevance for {lot_id} must be numeric"
            ) from exc
        return cls(
            lot_id=lot_id,
            relevance=relevance,
            verdict=str(raw.get("verdict", "") or ""),
            note=str(raw.get("note", "") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "relevance": self.relevance,
            "verdict": self.verdict,
            "note": self.note,
        }


@dataclass(frozen=True)
class ReviewSubmission:
    """One supplementary review document; ``review_id`` is the idempotency key."""

    review_id: str
    dispatch_id: str
    items: tuple[ReviewGradeItem, ...]
    period: str | None = None
    batch_id: str = ""
    reviewer: str = "qa-operator"
    reviewed_at_utc: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ReviewSubmission":
        if not isinstance(raw, dict):
            raise MonthlyReportError("INVALID_REVIEW_SUBMISSION", "review submission must be an object")
        review_id = str(raw.get("review_id") or raw.get("idempotency_key") or "").strip()
        dispatch_id = str(raw.get("dispatch_id") or raw.get("request_id") or "").strip()
        if not review_id:
            raise MonthlyReportError("INVALID_REVIEW_SUBMISSION", "review_id is required (idempotency key)")
        if not dispatch_id:
            raise MonthlyReportError("INVALID_REVIEW_SUBMISSION", "dispatch_id is required")
        raw_items = raw.get("items") or raw.get("grades") or []
        if not isinstance(raw_items, list) or not raw_items:
            raise MonthlyReportError(
                "INVALID_REVIEW_SUBMISSION", f"review {review_id} must contain at least one graded item"
            )
        items = tuple(ReviewGradeItem.from_dict(item) for item in raw_items)
        period = raw.get("period")
        return cls(
            review_id=review_id,
            dispatch_id=dispatch_id,
            items=items,
            period=str(period).strip() if period else None,
            batch_id=str(raw.get("batch_id", "") or ""),
            reviewer=str(raw.get("reviewer", "qa-operator") or "qa-operator"),
            reviewed_at_utc=str(raw["reviewed_at_utc"]) if raw.get("reviewed_at_utc") else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "dispatch_id": self.dispatch_id,
            "period": self.period,
            "batch_id": self.batch_id,
            "reviewer": self.reviewer,
            "reviewed_at_utc": self.reviewed_at_utc,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True)
class ReviewRecord:
    """Persisted, deduplicated review record."""

    review_id: str
    dispatch_id: str
    period: str
    batch_id: str
    reviewer: str
    reviewed_at_utc: str
    items: tuple[ReviewGradeItem, ...]
    content_hash: str
    received_at_utc: str
    ledger_seq_no: int | None = None

    @classmethod
    def from_row(cls, row: Any, items: tuple[ReviewGradeItem, ...]) -> "ReviewRecord":
        return cls(
            review_id=str(row["review_id"]),
            dispatch_id=str(row["dispatch_id"]),
            period=str(row["period"]),
            batch_id=str(row["batch_id"]),
            reviewer=str(row["reviewer"]),
            reviewed_at_utc=str(row["reviewed_at_utc"]),
            items=items,
            content_hash=str(row["content_hash"]),
            received_at_utc=str(row["received_at_utc"]),
            ledger_seq_no=int(row["ledger_seq_no"]) if row["ledger_seq_no"] is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "dispatch_id": self.dispatch_id,
            "period": self.period,
            "batch_id": self.batch_id,
            "reviewer": self.reviewer,
            "reviewed_at_utc": self.reviewed_at_utc,
            "items": [item.to_dict() for item in self.items],
            "content_hash": self.content_hash,
            "received_at_utc": self.received_at_utc,
            "ledger_seq_no": self.ledger_seq_no,
        }


@dataclass(frozen=True)
class ReviewSupplementResult:
    """Outcome of a review supplement call; duplicates never take effect twice."""

    record: ReviewRecord
    applied: bool
    duplicate: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "duplicate": self.duplicate,
            "review": self.record.to_dict(),
        }


@dataclass(frozen=True)
class ComparisonCohort:
    """An immutable, explicitly pinned ordered set of dispatch order ids."""

    cohort_id: str
    label: str
    dispatch_ids: tuple[str, ...]
    note: str
    created_at_utc: str

    @classmethod
    def from_row(cls, row: Any, dispatch_ids: tuple[str, ...]) -> "ComparisonCohort":
        return cls(
            cohort_id=str(row["cohort_id"]),
            label=str(row["label"]),
            dispatch_ids=dispatch_ids,
            note=str(row["note"]),
            created_at_utc=str(row["created_at_utc"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "label": self.label,
            "dispatch_ids": list(self.dispatch_ids),
            "dispatch_count": len(self.dispatch_ids),
            "note": self.note,
            "created_at_utc": self.created_at_utc,
        }
