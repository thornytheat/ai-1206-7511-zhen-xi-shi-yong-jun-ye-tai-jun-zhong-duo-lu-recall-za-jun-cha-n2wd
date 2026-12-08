"""Monthly report service: frozen-ranking cases, idempotent reviews, immutable editions, cohort compare.

Data flow
---------
1. ``MyceliumDispatchPipeline.dispatch_request`` writes the dispatch ledger event
   with a ``fine_ranking`` snapshot (ordered lot ids + RRF scores) and the rule
   revision that produced it.  The ledger is the system of record for the order
   that was actually presented at dispatch time.
2. Review supplements are stored in ``dispatch_reviews`` keyed by the client
   supplied ``review_id`` (idempotency key).  Concurrent retries of the same
   review insert once; identical retries return the stored record as
   ``duplicate``; same id with different content is a 409 conflict.  Every
   first-time review also appends one ``REVIEW_SUPPLEMENT_RECORDED`` ledger event.
3. ``publish_monthly_report`` groups the period's dispatch orders by strain,
   applies the per-strain completeness gate (only ``READY`` strains are
   published), builds :class:`EvalQueryCase` objects from the *frozen* ranking
   plus merged review grades, runs the existing
   :class:`MyceliumRecallEvaluator`, and persists an immutable snapshot under the
   original report number ``MR-YYYYMM-NNN`` plus a ``MONTHLY_REPORT_PUBLISHED``
   ledger event.  Republish after late reviews allocates a new edition/number;
   earlier numbers always return their original snapshot.
4. ``compare_reports`` aligns two report editions over one explicitly pinned
   cohort of dispatch order ids; both cohort aggregates are scored over exactly
   that same id set, with missing samples aligned rather than replaced.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
import threading
from typing import Any, Sequence

from mycelium_spawn_recall.mycelium_recall_eval import (
    EvalQueryCase,
    MyceliumRecallEvaluator,
)
from mycelium_spawn_recall.spawn_trace_ledger import SpawnAuditLedger
from mycelium_spawn_recall.trichoderma_expiry_gate.service import normalize_utc_timestamp
from mycelium_spawn_recall.sterile_wal_db import SterileWalStore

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

PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
REPORT_NO_PREFIX = "MR"
DISPATCH_EVENT_KIND = "SPAWN_DISPATCH_AND_GATE"
REVIEW_EVENT_KIND = "REVIEW_SUPPLEMENT_RECORDED"
REPORT_EVENT_KIND = "MONTHLY_REPORT_PUBLISHED"


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def period_of_iso(ts_raw: str | datetime) -> str:
    """Derive the UTC reporting period ``YYYY-MM`` from an ISO-8601 timestamp."""
    dt = normalize_utc_timestamp(ts_raw)
    return f"{dt.year:04d}-{dt.month:02d}"


def canonical_json(doc: Any) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def report_content_hash(report_doc: dict[str, Any]) -> str:
    """Hash the report body excluding signature/linkage metadata.

    ``content_hash`` is the signature itself; ``ledger_seq_no`` is a relational
    pointer back to the publication ledger event and is maintained as a column,
    so neither participates in the signed report content.
    """
    body = {k: v for k, v in report_doc.items() if k not in ("content_hash", "ledger_seq_no")}
    return sha256_text(canonical_json(body))


class MonthlyReportService:
    """Coordinates review ingestion, monthly edition publication, reproduction, and cohort comparison."""

    def __init__(
        self,
        store: SterileWalStore,
        ledger: SpawnAuditLedger,
        evaluator: MyceliumRecallEvaluator | None = None,
    ) -> None:
        self._store = store
        self._ledger = ledger
        self._evaluator = evaluator or MyceliumRecallEvaluator()
        self._publish_lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # Ledger-backed dispatch resolution (the frozen ranking source)
    # ------------------------------------------------------------------ #

    def _dispatch_entry(self, dispatch_id: str):
        entries = self._ledger.list_entries(limit=100000, request_id=dispatch_id)
        for entry in entries:  # list_entries returns ascending seq order
            if entry.event_kind == DISPATCH_EVENT_KIND:
                return entry
        raise MonthlyReportError(
            "DISPATCH_NOT_FOUND",
            f"no {DISPATCH_EVENT_KIND} ledger entry for dispatch_id={dispatch_id}",
            http_status=404,
        )

    def frozen_ranking(self, dispatch_id: str) -> list[dict[str, Any]]:
        """Return the exact fine-ranking snapshot frozen in the dispatch ledger."""
        entry = self._dispatch_entry(dispatch_id)
        ranking = entry.payload.get("fine_ranking")
        if not isinstance(ranking, list) or not ranking:
            raise DispatchSnapshotMissingError(
                "RANKING_SNAPSHOT_MISSING",
                f"dispatch_id={dispatch_id} ledger entry seq={entry.seq_no} has no fine_ranking snapshot",
            )
        return [dict(row) for row in ranking]

    def dispatch_snapshot(self, dispatch_id: str) -> dict[str, Any]:
        """Return the full frozen dispatch snapshot (ranking + rule basis + link)."""
        entry = self._dispatch_entry(dispatch_id)
        return {
            "dispatch_id": dispatch_id,
            "period": entry.payload.get("period") or self.dispatch_period(dispatch_id),
            "check_time_utc": entry.payload.get("check_time_utc"),
            "strain_code": entry.payload.get("strain_code"),
            "fine_ranking": [dict(row) for row in entry.payload.get("fine_ranking", [])],
            "ranking_rule": dict(entry.payload.get("ranking_rule") or {}),
            "allowed_lot_ids": list(entry.payload.get("allowed_lot_ids", [])),
            "blocked_lot_ids": list(entry.payload.get("blocked_lot_ids", [])),
            "ledger_seq_no": entry.seq_no,
            "entry_hash": entry.entry_hash,
            "config_hash": entry.config_hash,
        }

    def dispatch_period(self, dispatch_id: str) -> str:
        entry = self._dispatch_entry(dispatch_id)
        payload_period = entry.payload.get("period")
        if isinstance(payload_period, str) and PERIOD_RE.match(payload_period):
            return payload_period
        check_time = entry.payload.get("check_time_utc") or entry.created_at_utc
        return period_of_iso(str(check_time))

    def list_period_dispatch_ids(self, period: str) -> list[str]:
        """All dispatch order ids attributed to ``period``, in ledger sequence order."""
        self._validate_period(period)
        ids: list[str] = []
        for entry in self._ledger.list_entries(limit=100000):
            if entry.event_kind != DISPATCH_EVENT_KIND:
                continue
            payload_period = entry.payload.get("period")
            if not (isinstance(payload_period, str) and PERIOD_RE.match(payload_period)):
                check_time = entry.payload.get("check_time_utc") or entry.created_at_utc
                payload_period = period_of_iso(str(check_time))
            if payload_period == period:
                ids.append(entry.request_id)
        return ids

    def list_dispatch_strain(self, dispatch_id: str) -> str:
        entry = self._dispatch_entry(dispatch_id)
        strain = entry.payload.get("strain_code")
        if isinstance(strain, str) and strain.strip():
            return strain.strip()
        ranking = entry.payload.get("fine_ranking") or []
        if ranking and isinstance(ranking[0], dict) and ranking[0].get("strain_code"):
            return str(ranking[0]["strain_code"])
        return "UNKNOWN"

    # ------------------------------------------------------------------ #
    # Review supplementation (idempotent under concurrent retries)
    # ------------------------------------------------------------------ #

    def _row_to_review(self, row: sqlite3.Row) -> ReviewRecord:
        items_raw = json.loads(str(row["items_json"]))
        items = tuple(ReviewGradeItem.from_dict(item) for item in items_raw)
        return ReviewRecord.from_row(row, items)

    def _list_review_rows(self, dispatch_id: str) -> list[ReviewRecord]:
        with self._store.read_cursor() as conn:
            rows = conn.execute(
                "SELECT * FROM dispatch_reviews WHERE dispatch_id = ? ORDER BY rowid ASC",
                (dispatch_id,),
            ).fetchall()
        return [self._row_to_review(row) for row in rows]

    def list_reviews(
        self, dispatch_id: str | None = None, period: str | None = None
    ) -> list[ReviewRecord]:
        with self._store.read_cursor() as conn:
            if dispatch_id:
                rows = conn.execute(
                    "SELECT * FROM dispatch_reviews WHERE dispatch_id = ? ORDER BY rowid ASC",
                    (dispatch_id,),
                ).fetchall()
            elif period:
                self._validate_period(period)
                rows = conn.execute(
                    "SELECT * FROM dispatch_reviews WHERE period = ? ORDER BY rowid ASC",
                    (period,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM dispatch_reviews ORDER BY rowid ASC"
                ).fetchall()
        return [self._row_to_review(row) for row in rows]

    def record_review(self, submission: ReviewSubmission | dict[str, Any]) -> ReviewSupplementResult:
        """Record one review exactly once; duplicate retries are idempotent."""
        sub = submission if isinstance(submission, ReviewSubmission) else ReviewSubmission.from_dict(submission)

        # The dispatch must exist in the hash-chained ledger and carry its frozen ranking.
        entry = self._dispatch_entry(sub.dispatch_id)
        self.frozen_ranking(sub.dispatch_id)

        period = sub.period or str(entry.payload.get("period") or "")
        if not period:
            period = self.dispatch_period(sub.dispatch_id)
        self._validate_period(period)
        entry_period = entry.payload.get("period")
        if isinstance(entry_period, str) and PERIOD_RE.match(entry_period) and sub.period and sub.period != entry_period:
            raise MonthlyReportError(
                "REVIEW_PERIOD_MISMATCH",
                f"review period={sub.period} does not match dispatch period={entry_period}",
                http_status=400,
            )

        reviewed_at = sub.reviewed_at_utc or now_utc_iso()
        received_at = now_utc_iso()
        content_hash = sha256_text(canonical_json(sub.to_dict()))

        with self._store.write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM dispatch_reviews WHERE review_id = ?", (sub.review_id,)
            ).fetchone()
            if existing is not None:
                if str(existing["content_hash"]) != content_hash:
                    raise ReviewIdempotencyConflictError(
                        sub.review_id, str(existing["content_hash"]), content_hash
                    )
                record = self._row_to_review(existing)
                return ReviewSupplementResult(record=record, applied=False, duplicate=True)

            try:
                conn.execute(
                    """
                    INSERT INTO dispatch_reviews (
                        review_id, dispatch_id, period, batch_id, reviewer,
                        reviewed_at_utc, items_json, content_hash, received_at_utc, ledger_seq_no
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        sub.review_id,
                        sub.dispatch_id,
                        period,
                        sub.batch_id,
                        sub.reviewer,
                        reviewed_at,
                        json.dumps([item.to_dict() for item in sub.items], sort_keys=True, ensure_ascii=False),
                        content_hash,
                        received_at,
                    ),
                )
            except sqlite3.IntegrityError:
                # Concurrent first-writer won the primary key race; resolve as duplicate/conflict.
                existing = conn.execute(
                    "SELECT * FROM dispatch_reviews WHERE review_id = ?", (sub.review_id,)
                ).fetchone()
                if existing is None:  # pragma: no cover - defensive
                    raise
                if str(existing["content_hash"]) != content_hash:
                    raise ReviewIdempotencyConflictError(
                        sub.review_id, str(existing["content_hash"]), content_hash
                    )
                record = self._row_to_review(existing)
                return ReviewSupplementResult(record=record, applied=False, duplicate=True)

        # First-time effect: one hash-chained ledger event, outside the review transaction.
        ledger_entry = self._ledger.append_event(
            event_kind=REVIEW_EVENT_KIND,
            request_id=sub.review_id,
            payload={
                "review_id": sub.review_id,
                "dispatch_id": sub.dispatch_id,
                "period": period,
                "batch_id": sub.batch_id,
                "reviewer": sub.reviewer,
                "item_count": len(sub.items),
                "graded_lot_ids": [item.lot_id for item in sub.items],
                "content_hash": content_hash,
            },
            config_hash=str(entry.config_hash),
        )
        with self._store.write_tx() as conn:
            conn.execute(
                "UPDATE dispatch_reviews SET ledger_seq_no = ? WHERE review_id = ?",
                (ledger_entry.seq_no, sub.review_id),
            )

        record = ReviewRecord(
            review_id=sub.review_id,
            dispatch_id=sub.dispatch_id,
            period=period,
            batch_id=sub.batch_id,
            reviewer=sub.reviewer,
            reviewed_at_utc=reviewed_at,
            items=sub.items,
            content_hash=content_hash,
            received_at_utc=received_at,
            ledger_seq_no=ledger_entry.seq_no,
        )
        return ReviewSupplementResult(record=record, applied=True, duplicate=False)

    # ------------------------------------------------------------------ #
    # Case construction from frozen ranking + merged reviews
    # ------------------------------------------------------------------ #

    def build_dispatch_case(self, dispatch_id: str) -> tuple[EvalQueryCase, dict[str, Any]]:
        """Build the evaluator case for one dispatch using its frozen order only."""
        entry = self._dispatch_entry(dispatch_id)
        ranking = self.frozen_ranking(dispatch_id)
        predicted_ids = tuple(str(row["lot_id"]) for row in ranking)
        strain_code = self.list_dispatch_strain(dispatch_id)

        relevance_map: dict[str, float] = {}
        sources: list[dict[str, Any]] = []
        for review in self._list_review_rows(dispatch_id):
            graded: list[str] = []
            for item in review.items:
                # Reviews arrive in supplement order; a later grade for the same lot wins.
                relevance_map[item.lot_id] = item.relevance
                graded.append(item.lot_id)
            sources.append(
                {
                    "review_id": review.review_id,
                    "batch_id": review.batch_id,
                    "reviewer": review.reviewer,
                    "reviewed_at_utc": review.reviewed_at_utc,
                    "received_at_utc": review.received_at_utc,
                    "content_hash": review.content_hash,
                    "ledger_seq_no": review.ledger_seq_no,
                    "graded_lot_ids": graded,
                }
            )

        case = EvalQueryCase(
            query_id=dispatch_id,
            bucket=strain_code,
            predicted_ids=predicted_ids,
            relevance_map=relevance_map,
        )
        provenance = {
            "strain_code": strain_code,
            "ranking_source": "spawn_audit_chain.fine_ranking",
            "ranking_rule": entry.payload.get("ranking_rule") or {},
            "ranking_entries": ranking,
            "review_sources": sources,
            "review_count": len(sources),
        }
        return case, provenance

    # ------------------------------------------------------------------ #
    # Per-strain completeness decision
    # ------------------------------------------------------------------ #

    def assess_strains(self, period: str, dispatch_ids: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """Decide publish readiness for every strain present in the period cohort."""
        ids = list(dispatch_ids) if dispatch_ids is not None else self.list_period_dispatch_ids(period)
        groups: dict[str, list[str]] = {}
        strain_names: dict[str, str] = {}
        for dispatch_id in ids:
            strain = self.list_dispatch_strain(dispatch_id)
            groups.setdefault(strain, []).append(dispatch_id)
            ranking = self.frozen_ranking(dispatch_id)
            for row in ranking:
                if row.get("strain_code") == strain and row.get("strain_name"):
                    strain_names[strain] = str(row["strain_name"])
                    break

        assessments: list[dict[str, Any]] = []
        for strain in sorted(groups):
            dids = groups[strain]
            reviewed_ids = [d for d in dids if self._list_review_rows(d)]
            ranked_lots: set[str] = set()
            graded_lots: set[str] = set()
            for d in dids:
                for row in self.frozen_ranking(d):
                    ranked_lots.add(str(row["lot_id"]))
                for review in self._list_review_rows(d):
                    for item in review.items:
                        graded_lots.add(item.lot_id)
            if len(reviewed_ids) == len(dids):
                readiness = StrainReadiness.READY.value
                reason = None
            elif reviewed_ids:
                readiness = StrainReadiness.PARTIAL.value
                reason = "REVIEW_COVERAGE_INCOMPLETE"
            else:
                readiness = StrainReadiness.MISSING.value
                reason = "NO_REVIEW_RECORDS"
            assessments.append(
                {
                    "strain_code": strain,
                    "strain_name": strain_names.get(strain, ""),
                    "readiness": readiness,
                    "publishable": readiness == StrainReadiness.READY.value,
                    "reason": reason,
                    "dispatch_ids": dids,
                    "reviewed_dispatch_ids": reviewed_ids,
                    "dispatch_count": len(dids),
                    "reviewed_dispatch_count": len(reviewed_ids),
                    "ranked_lot_count": len(ranked_lots),
                    "graded_lot_count": len(graded_lots),
                }
            )
        return assessments

    # ------------------------------------------------------------------ #
    # Report publication (immutable numbered editions)
    # ------------------------------------------------------------------ #

    def publish_monthly_report(
        self,
        period: str,
        k: int = 3,
        published_by: str = "operator",
        dispatch_ids: Sequence[str] | None = None,
        cohort_id: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Build and persist the next immutable monthly report edition for ``period``."""
        self._validate_period(period)
        if not isinstance(k, int) or k <= 0:
            raise MonthlyReportError("INVALID_K", "evaluation cutoff k must be a positive integer")

        with self._publish_lock:
            scope_ids = list(dispatch_ids) if dispatch_ids is not None else self.list_period_dispatch_ids(period)
            if not scope_ids:
                raise MonthlyReportError(
                    "NO_DISPATCHES_IN_PERIOD",
                    f"period={period} has no dispatch orders in the ledger",
                    http_status=422,
                )
            # Validate explicit scope ids and keep the caller's order.
            for did in scope_ids:
                self._dispatch_entry(did)
                self.frozen_ranking(did)
            if cohort_id is not None:
                cohort = self.get_cohort(cohort_id)
                missing = [d for d in cohort.dispatch_ids if d not in set(scope_ids)]
                if missing:
                    raise MonthlyReportError(
                        "COHORT_OUTSIDE_REPORT_SCOPE",
                        f"cohort {cohort_id} contains dispatch ids outside period scope: {missing}",
                        http_status=400,
                    )

            assessments = self.assess_strains(period, scope_ids)
            ready = [a for a in assessments if a["publishable"]]
            if not ready:
                raise NoPublishableStrainError(
                    "NO_PUBLISHABLE_STRAIN",
                    f"period={period}: no strain has complete review coverage; "
                    f"assessments={[(a['strain_code'], a['readiness']) for a in assessments]}",
                )
            ready_strains = {a["strain_code"] for a in ready}
            included_ids = [
                did for did in scope_ids if self.list_dispatch_strain(did) in ready_strains
            ]

            cases: list[EvalQueryCase] = []
            provenance_by_id: dict[str, dict[str, Any]] = {}
            for did in included_ids:
                case, provenance = self.build_dispatch_case(did)
                cases.append(case)
                provenance_by_id[did] = provenance

            eval_report = self._evaluator.evaluate(cases, k=k)
            bucket_by_strain = {b["bucket"]: b for b in eval_report.to_dict()["buckets"]}
            diag_by_query = {d.query_id: d for d in eval_report.case_diagnostics}

            strain_sections: list[dict[str, Any]] = []
            for assessment in assessments:
                strain = assessment["strain_code"]
                strain_samples: list[dict[str, Any]] = []
                for did in assessment["dispatch_ids"]:
                    if strain not in ready_strains:
                        continue
                    prov = provenance_by_id[did]
                    case = next(c for c in cases if c.query_id == did)
                    diag = diag_by_query[did]
                    strain_samples.append(
                        {
                            "query_id": did,
                            "bucket": strain,
                            "predicted_ids": list(case.predicted_ids),
                            "relevance_map": dict(case.relevance_map),
                            "review_sources": prov["review_sources"],
                            "ranking_rule": prov["ranking_rule"],
                            "ranking_order": prov["ranking_entries"],
                            "diagnostic": diag.to_dict(),
                        }
                    )
                section = dict(assessment)
                section["samples"] = strain_samples
                section["bucket_metrics"] = bucket_by_strain.get(strain)
                section["scoreable_valid_cases"] = (
                    bucket_by_strain[strain]["valid_cases"] if strain in bucket_by_strain else 0
                )
                strain_sections.append(section)

            with self._store.read_cursor() as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX(edition), 0) AS max_edition FROM monthly_report_snapshots WHERE period = ?",
                    (period,),
                ).fetchone()
                edition = int(row["max_edition"]) + 1
            report_no = f"{REPORT_NO_PREFIX}-{period.replace('-', '')}-{edition:03d}"
            created_at = now_utc_iso()
            ledger_head = self._ledger.verify_chain(raise_on_tamper=False).head_hash

            report_doc: dict[str, Any] = {
                "report_no": report_no,
                "period": period,
                "edition": edition,
                "report_kind": "MONTHLY",
                "status": "PUBLISHED",
                "k": k,
                "created_at_utc": created_at,
                "published_by": published_by,
                "note": note,
                "basis": {
                    "ranking_source": "spawn_audit_chain.fine_ranking",
                    "ranking_recomputed": False,
                    "ledger_head_hash_at_publish": ledger_head,
                    "rule_basis": {
                        did: provenance_by_id[did]["ranking_rule"] for did in included_ids
                    },
                },
                "scope": {
                    "period": period,
                    "period_dispatch_ids": scope_ids,
                    "included_dispatch_ids": included_ids,
                    "cohort_id": cohort_id,
                },
                "published_strains": sorted(ready_strains),
                "withheld_strains": [
                    {
                        "strain_code": a["strain_code"],
                        "strain_name": a["strain_name"],
                        "readiness": a["readiness"],
                        "reason": a["reason"],
                        "dispatch_count": a["dispatch_count"],
                        "reviewed_dispatch_count": a["reviewed_dispatch_count"],
                    }
                    for a in assessments
                    if not a["publishable"]
                ],
                "strains": strain_sections,
                "cases": [
                    {"query_id": c.query_id, "bucket": c.bucket,
                     "predicted_ids": list(c.predicted_ids), "relevance_map": dict(c.relevance_map)}
                    for c in cases
                ],
                "metrics": eval_report.to_dict(),
            }
            content_hash = report_content_hash(report_doc)
            report_doc["content_hash"] = content_hash

            snapshot_json = json.dumps(report_doc, sort_keys=True, ensure_ascii=False)
            with self._store.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO monthly_report_snapshots (
                        report_no, period, edition, report_kind, status,
                        content_hash, snapshot_json, created_at_utc, published_by, ledger_seq_no
                    ) VALUES (?, ?, ?, 'MONTHLY', 'PUBLISHED', ?, ?, ?, ?, NULL)
                    """,
                    (report_no, period, edition, content_hash, snapshot_json, created_at, published_by),
                )

            ledger_entry = self._ledger.append_event(
                event_kind=REPORT_EVENT_KIND,
                request_id=report_no,
                payload={
                    "report_no": report_no,
                    "period": period,
                    "edition": edition,
                    "content_hash": content_hash,
                    "k": k,
                    "included_dispatch_ids": included_ids,
                    "published_strains": sorted(ready_strains),
                    "withheld_strains": [w["strain_code"] for w in report_doc["withheld_strains"]],
                    "total_cases": eval_report.total_cases,
                    "valid_cases": eval_report.valid_cases,
                    "mean_recall_at_k": round(eval_report.mean_recall_at_k, 6),
                    "mean_ndcg_at_k": round(eval_report.mean_ndcg_at_k, 6),
                    "mean_mrr": round(eval_report.mean_mrr, 6),
                },
            )
            with self._store.write_tx() as conn:
                conn.execute(
                    "UPDATE monthly_report_snapshots SET ledger_seq_no = ? WHERE report_no = ?",
                    (ledger_entry.seq_no, report_no),
                )
            report_doc["ledger_seq_no"] = ledger_entry.seq_no
            return report_doc

    # ------------------------------------------------------------------ #
    # Report retrieval and reproduction by original number
    # ------------------------------------------------------------------ #

    def get_report(self, report_no: str) -> dict[str, Any]:
        """Return the immutable published snapshot stored under ``report_no``."""
        with self._store.read_cursor() as conn:
            row = conn.execute(
                "SELECT * FROM monthly_report_snapshots WHERE report_no = ?", (report_no,)
            ).fetchone()
        if row is None:
            raise ReportNotFoundError("REPORT_NOT_FOUND", f"monthly report {report_no} does not exist", http_status=404)
        doc = json.loads(str(row["snapshot_json"]))
        stored_hash = str(row["content_hash"])
        recomputed = report_content_hash(doc)
        if stored_hash != recomputed or doc.get("content_hash") != stored_hash:
            raise MonthlyReportError(
                "REPORT_SNAPSHOT_CORRUPTED",
                f"report {report_no} content hash verification failed",
                http_status=500,
            )
        doc["ledger_seq_no"] = int(row["ledger_seq_no"]) if row["ledger_seq_no"] is not None else None
        return doc

    def list_reports(self, period: str | None = None) -> list[dict[str, Any]]:
        with self._store.read_cursor() as conn:
            if period:
                self._validate_period(period)
                rows = conn.execute(
                    "SELECT * FROM monthly_report_snapshots WHERE period = ? ORDER BY edition ASC",
                    (period,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM monthly_report_snapshots ORDER BY period ASC, edition ASC"
                ).fetchall()
        summaries: list[dict[str, Any]] = []
        for row in rows:
            doc = json.loads(str(row["snapshot_json"]))
            summaries.append(
                {
                    "report_no": str(row["report_no"]),
                    "period": str(row["period"]),
                    "edition": int(row["edition"]),
                    "status": str(row["status"]),
                    "created_at_utc": str(row["created_at_utc"]),
                    "published_by": str(row["published_by"]),
                    "content_hash": str(row["content_hash"]),
                    "ledger_seq_no": int(row["ledger_seq_no"]) if row["ledger_seq_no"] is not None else None,
                    "published_strains": doc.get("published_strains", []),
                    "withheld_strains": [w["strain_code"] for w in doc.get("withheld_strains", [])],
                    "included_dispatch_ids": doc.get("scope", {}).get("included_dispatch_ids", []),
                    "metrics_summary": {
                        "total_cases": doc.get("metrics", {}).get("total_cases"),
                        "valid_cases": doc.get("metrics", {}).get("valid_cases"),
                        "mean_recall_at_k": doc.get("metrics", {}).get("mean_recall_at_k"),
                        "mean_ndcg_at_k": doc.get("metrics", {}).get("mean_ndcg_at_k"),
                        "mean_mrr": doc.get("metrics", {}).get("mean_mrr"),
                    },
                }
            )
        return summaries

    def reproduce_report(self, report_no: str) -> dict[str, Any]:
        """Re-run the offline evaluator over the snapshot's embedded frozen cases."""
        doc = self.get_report(report_no)
        cases = [EvalQueryCase.from_dict(c) for c in doc.get("cases", [])]
        reproduced = self._evaluator.evaluate(cases, k=int(doc["k"])).to_dict()
        stored_metrics = doc.get("metrics", {})
        scores_match = reproduced == stored_metrics
        hash_ok = doc["content_hash"] == report_content_hash(doc)
        return {
            "report_no": report_no,
            "period": doc["period"],
            "edition": doc["edition"],
            "content_hash_ok": hash_ok,
            "metrics_reproducible": scores_match,
            "stored_metrics": stored_metrics,
            "recomputed_metrics": reproduced,
            "reproduced_sample_count": len(cases),
            "ranking_source": doc.get("basis", {}).get("ranking_source"),
        }

    # ------------------------------------------------------------------ #
    # Pinned cohorts and cross-report / cross-period comparison
    # ------------------------------------------------------------------ #

    def define_cohort(
        self,
        cohort_id: str,
        dispatch_ids: Sequence[str],
        label: str = "",
        note: str = "",
    ) -> ComparisonCohort:
        """Define (or idempotently return) an immutable pinned dispatch-order cohort."""
        cid = str(cohort_id or "").strip()
        if not cid:
            raise MonthlyReportError("INVALID_COHORT", "cohort_id is required")
        ids: list[str] = []
        for raw_id in dispatch_ids:
            did = str(raw_id).strip()
            if not did:
                continue
            self._dispatch_entry(did)
            self.frozen_ranking(did)
            if did not in ids:
                ids.append(did)
        if not ids:
            raise MonthlyReportError("INVALID_COHORT", f"cohort {cid} requires at least one dispatch_id")
        created_at = now_utc_iso()
        ids_json = json.dumps(ids, ensure_ascii=False)
        with self._store.write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM report_cohorts WHERE cohort_id = ?", (cid,)
            ).fetchone()
            if existing is not None:
                existing_ids = tuple(json.loads(str(existing["dispatch_ids_json"])))
                if list(existing_ids) != ids:
                    raise MonthlyReportError(
                        "COHORT_CONTENT_CONFLICT",
                        f"cohort {cid} already defined with a different dispatch set",
                        http_status=409,
                    )
                return ComparisonCohort.from_row(existing, existing_ids)
            conn.execute(
                """
                INSERT INTO report_cohorts (cohort_id, label, dispatch_ids_json, created_at_utc, note)
                VALUES (?, ?, ?, ?, ?)
                """,
                (cid, str(label), ids_json, created_at, str(note)),
            )
        return ComparisonCohort(cid, str(label), tuple(ids), str(note), created_at)

    def get_cohort(self, cohort_id: str) -> ComparisonCohort:
        with self._store.read_cursor() as conn:
            row = conn.execute(
                "SELECT * FROM report_cohorts WHERE cohort_id = ?", (cohort_id,)
            ).fetchone()
        if row is None:
            raise CohortNotFoundError("COHORT_NOT_FOUND", f"cohort {cohort_id} does not exist", http_status=404)
        return ComparisonCohort.from_row(row, tuple(json.loads(str(row["dispatch_ids_json"]))))

    def list_cohorts(self) -> list[dict[str, Any]]:
        with self._store.read_cursor() as conn:
            rows = conn.execute("SELECT * FROM report_cohorts ORDER BY rowid ASC").fetchall()
        return [
            ComparisonCohort.from_row(row, tuple(json.loads(str(row["dispatch_ids_json"])))).to_dict()
            for row in rows
        ]

    @staticmethod
    def _case_index(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {c["query_id"]: c for c in doc.get("cases", [])}

    @staticmethod
    def _diag_index(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {d["query_id"]: d for d in doc.get("metrics", {}).get("case_diagnostics", [])}

    def _cohort_scoped_metrics(self, doc: dict[str, Any], id_set: set[str]) -> dict[str, Any] | None:
        cases = [EvalQueryCase.from_dict(c) for c in doc.get("cases", []) if c["query_id"] in id_set]
        if not cases:
            return None
        return self._evaluator.evaluate(cases, k=int(doc["k"])).to_dict()

    def compare_reports(
        self,
        report_no_a: str,
        report_no_b: str,
        cohort_id: str | None = None,
        dispatch_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Align two report editions over the SAME pinned dispatch-order cohort."""
        doc_a = self.get_report(report_no_a)
        doc_b = self.get_report(report_no_b)

        if cohort_id is not None:
            cohort = self.get_cohort(cohort_id)
            pinned_ids = list(cohort.dispatch_ids)
            cohort_ref: dict[str, Any] = cohort.to_dict()
        elif dispatch_ids is not None:
            pinned_ids = list(dict.fromkeys(str(d) for d in dispatch_ids if str(d).strip()))
            if not pinned_ids:
                raise MonthlyReportError("INVALID_COHORT", "dispatch_ids must not be empty")
            for did in pinned_ids:  # validate against the ledger
                self._dispatch_entry(did)
                self.frozen_ranking(did)
            cohort_ref = {"cohort_id": None, "label": "ad-hoc-pinned", "dispatch_ids": pinned_ids,
                           "dispatch_count": len(pinned_ids), "note": "caller supplied fixed dispatch set"}
        else:
            raise MonthlyReportError(
                "COHORT_REQUIRED",
                "compare_reports requires cohort_id or explicit dispatch_ids so both sides use the same orders",
            )

        id_set = set(pinned_ids)
        idx_a, idx_b = self._case_index(doc_a), self._case_index(doc_b)
        diag_a, diag_b = self._diag_index(doc_a), self._diag_index(doc_b)

        withheld_a = {w["strain_code"] for w in doc_a.get("withheld_strains", [])}
        withheld_b = {w["strain_code"] for w in doc_b.get("withheld_strains", [])}
        strain_of: dict[str, str] = {}
        for section in doc_a.get("strains", []) + doc_b.get("strains", []):
            for sample in section.get("samples", []):
                strain_of[sample["query_id"]] = section["strain_code"]

        alignment: list[dict[str, Any]] = []
        both_observed: list[str] = []
        for did in pinned_ids:
            case_a, case_b = idx_a.get(did), idx_b.get(did)
            da, db = diag_a.get(did), diag_b.get(did)
            strain = strain_of.get(did) or self.list_dispatch_strain(did)

            def _cell(case: dict[str, Any] | None, diag: dict[str, Any] | None) -> dict[str, Any] | None:
                if case is None:
                    return None
                return {
                    "included": True,
                    "predicted_ids": case.get("predicted_ids", []),
                    "relevance_map": case.get("relevance_map", {}),
                    "diagnostic": diag,
                }

            cell_a, cell_b = _cell(case_a, da), _cell(case_b, db)
            if cell_a is not None and cell_b is not None:
                both_observed.append(did)
            alignment.append(
                {
                    "dispatch_id": did,
                    "strain_code": strain,
                    "in_report_a": cell_a is not None,
                    "in_report_b": cell_b is not None,
                    "status_a": (da or {}).get("status") if cell_a else "NOT_INCLUDED",
                    "status_b": (db or {}).get("status") if cell_b else "NOT_INCLUDED",
                    "cell_a": cell_a,
                    "cell_b": cell_b,
                    "metric_delta": (
                        {
                            "recall_at_k": round((db or {}).get("recall_at_k", 0.0) - (da or {}).get("recall_at_k", 0.0), 6),
                            "ndcg_at_k": round((db or {}).get("ndcg_at_k", 0.0) - (da or {}).get("ndcg_at_k", 0.0), 6),
                            "mrr": round((db or {}).get("mrr", 0.0) - (da or {}).get("mrr", 0.0), 6),
                        }
                        if cell_a is not None and cell_b is not None
                        else None
                    ),
                    "withheld_reason_a": (
                        next((w["reason"] for w in doc_a.get("withheld_strains", []) if w["strain_code"] == strain), None)
                        if cell_a is None and strain in withheld_a else None
                    ),
                    "withheld_reason_b": (
                        next((w["reason"] for w in doc_b.get("withheld_strains", []) if w["strain_code"] == strain), None)
                        if cell_b is None and strain in withheld_b else None
                    ),
                }
            )

        metrics_a = self._cohort_scoped_metrics(doc_a, id_set)
        metrics_b = self._cohort_scoped_metrics(doc_b, id_set)
        return {
            "comparison_kind": "COHORT_PINNED",
            "cohort": cohort_ref,
            "report_a": self._report_ref(doc_a),
            "report_b": self._report_ref(doc_b),
            "alignment": alignment,
            "cohort_metrics_a": metrics_a,
            "cohort_metrics_b": metrics_b,
            "both_observed_dispatch_ids": both_observed,
            "cohort_size": len(pinned_ids),
            "membership_consistent": all(row["in_report_a"] == row["in_report_b"] for row in alignment),
            "guarantee": "Both sides are scored over the identical pinned dispatch-order set; "
            "orders missing from an edition are aligned as NOT_INCLUDED instead of being swapped.",
        }

    def compare_periods(
        self,
        period_a: str,
        period_b: str,
        cohort_id: str | None = None,
        dispatch_ids: Sequence[str] | None = None,
        edition_a: int | str = "latest",
        edition_b: int | str = "latest",
    ) -> dict[str, Any]:
        """Cross-period comparison resolving each period's selected edition first."""
        self._validate_period(period_a)
        self._validate_period(period_b)
        reports_a = self.list_reports(period_a)
        reports_b = self.list_reports(period_b)
        if not reports_a:
            raise ReportNotFoundError("REPORT_NOT_FOUND", f"no published report for period={period_a}", http_status=404)
        if not reports_b:
            raise ReportNotFoundError("REPORT_NOT_FOUND", f"no published report for period={period_b}", http_status=404)

        def _pick(reports: list[dict[str, Any]], edition: int | str) -> str:
            if edition == "latest":
                return reports[-1]["report_no"]
            wanted = int(edition)
            for summary in reports:
                if summary["edition"] == wanted:
                    return summary["report_no"]
            raise ReportNotFoundError("REPORT_NOT_FOUND", f"edition {wanted} not found for period", http_status=404)

        return self.compare_reports(
            _pick(reports_a, edition_a),
            _pick(reports_b, edition_b),
            cohort_id=cohort_id,
            dispatch_ids=dispatch_ids,
        )

    @staticmethod
    def _report_ref(doc: dict[str, Any]) -> dict[str, Any]:
        return {
            "report_no": doc["report_no"],
            "period": doc["period"],
            "edition": doc["edition"],
            "created_at_utc": doc["created_at_utc"],
            "published_strains": doc.get("published_strains", []),
        }

    @staticmethod
    def _validate_period(period: str) -> None:
        if not isinstance(period, str) or not PERIOD_RE.match(period):
            raise MonthlyReportError(
                "INVALID_PERIOD", f"period must be YYYY-MM (UTC), got {period!r}", http_status=400
            )
