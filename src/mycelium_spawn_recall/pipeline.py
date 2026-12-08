"""End-to-end orchestration pipeline for liquid spawn recall, gating, scoring, and dispatch."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Sequence

from mycelium_spawn_recall.bag_quota_balancer import (
    GrowRoomDemand,
    HamiltonBagQuotaBalancer,
)
from mycelium_spawn_recall.monthly_report import MonthlyReportService, period_of_iso
from mycelium_spawn_recall.mycelium_ips_scorer import (
    MyceliumPropensityScorer,
    ScorerCandidateInput,
    decimal_oracle_logsumexp,
    stable_logsumexp,
)
from mycelium_spawn_recall.mycelium_recall_eval import EvalQueryCase, MyceliumRecallEvaluator
from mycelium_spawn_recall.spawn_req_parser import LiquidSpawnQueryParser
from mycelium_spawn_recall.spawn_trace_ledger import SpawnAuditLedger
from mycelium_spawn_recall.sterile_rule_registry import (
    RulePublishRequest,
    RuleRollbackRequest,
    SterilePolicyPayload,
    SterileRuleRegistry,
)
from mycelium_spawn_recall.sterile_wal_db import SterileWalStore
from mycelium_spawn_recall.strain_lot_recall import (
    MultiChannelLotRetriever,
    RecallChannelConfig,
    SpawnLotRecord,
)
from mycelium_spawn_recall.trichoderma_expiry_gate import (
    LotInspectionRecord,
    TrichodermaAndThermalGate,
)


def default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_policy_payload(policy_path: str | Path | None = None) -> SterilePolicyPayload:
    path = Path(policy_path) if policy_path else (default_project_root() / "configs" / "sterile_policy.json")
    if not path.is_file():
        return SterilePolicyPayload.from_dict({})
    data = json.loads(path.read_text(encoding="utf-8"))
    return SterilePolicyPayload.from_dict(data)


def load_seed_lots(seed_path: str | Path | None = None) -> list[SpawnLotRecord]:
    path = Path(seed_path) if seed_path else (default_project_root() / "configs" / "spawn_lots_seed.json")
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [SpawnLotRecord.from_dict(item) for item in data.get("lots", [])]


class MyceliumDispatchPipeline:
    """Coordinates all eight mycelium spawn recall, gating, scoring, and audit modules."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        resolved_db = db_path or os.environ.get("MYCELIUM_DB_PATH") or ":memory:"
        resolved_policy = policy_path or os.environ.get("MYCELIUM_POLICY_PATH")
        resolved_seed = seed_path or os.environ.get("MYCELIUM_SEED_PATH")

        self.store = SterileWalStore(resolved_db)
        self.lots = load_seed_lots(resolved_seed)
        initial_policy = load_policy_payload(resolved_policy)

        self.parser = LiquidSpawnQueryParser()
        self.gate = TrichodermaAndThermalGate()
        self.scorer = MyceliumPropensityScorer()
        self.ledger = SpawnAuditLedger(self.store)
        self.registry = SterileRuleRegistry(
            store=self.store,
            initial_policy=initial_policy,
            gate_service=self.gate,
            scorer_service=self.scorer,
            ledger_service=self.ledger,
        )
        self.balancer = HamiltonBagQuotaBalancer()
        self.evaluator = MyceliumRecallEvaluator()
        self.monthly_reports = MonthlyReportService(
            store=self.store,
            ledger=self.ledger,
            evaluator=self.evaluator,
        )

    def close(self) -> None:
        self.store.close()

    def build_retriever(self) -> MultiChannelLotRetriever:
        pol = self.registry.get_active_revision().policy
        cfg = RecallChannelConfig(
            calibration_mode=pol.calibration_mode,
            rrf_k=pol.rrf_k,
            substrate_weight=float(pol.channel_weights.get("substrate_dense", 0.42)),
            morphology_weight=float(pol.channel_weights.get("morphology_sparse", 0.33)),
            yield_weight=float(pol.channel_weights.get("fruiting_yield_hist", 0.25)),
        )
        return MultiChannelLotRetriever(self.lots, config=cfg)

    def dispatch_request(
        self,
        raw_text: str,
        request_id: str = "REQ-LIVE-001",
        check_time_utc: str | None = None,
        room_demands: Sequence[dict[str, Any]] | None = None,
        channel_multipliers: dict[str, float] | None = None,
        strict_overlap: bool = False,
    ) -> dict[str, Any]:
        eval_ts = check_time_utc or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        period_utc = period_of_iso(eval_ts)
        parsed = self.parser.parse(raw_text=raw_text, request_id=request_id)
        active_rev = self.registry.get_active_revision()
        retriever = self.build_retriever()
        recall_report = retriever.recall(parsed, channel_multipliers=channel_multipliers)

        inspection_records: list[LotInspectionRecord] = []
        candidate_by_id = {}
        for cand in recall_report.candidates:
            candidate_by_id[cand.lot.lot_id] = cand
            insp = dict(cand.lot.inspection)
            insp["lot_id"] = cand.lot.lot_id
            insp["strain_code"] = cand.lot.strain_code
            inspection_records.append(LotInspectionRecord.from_dict(insp))

        gate_summary = self.gate.screen_lots(
            inspection_records, check_time_utc=eval_ts, strict_overlap=strict_overlap
        )

        eligible_inputs = [
            ScorerCandidateInput.from_fused_candidate(candidate_by_id[lid])
            for lid in gate_summary.allowed_lot_ids
            if lid in candidate_by_id
        ]
        if parsed.strain_code is None:
            eligible_inputs = [
                ScorerCandidateInput(
                    lot_id=item.lot_id,
                    strain_code=item.strain_code,
                    raw_logit=min(item.raw_logit, -2.5),
                    exposure_propensity=item.exposure_propensity,
                    available_bags=item.available_bags,
                    rrf_score=item.rrf_score,
                )
                for item in eligible_inputs
            ]

        scorer_report = self.scorer.score_candidates(eligible_inputs)

        if room_demands:
            demands = [GrowRoomDemand.from_dict(r) for r in room_demands]
        else:
            demands = [GrowRoomDemand(room_id="ROOM-MAIN-01", requested_bags=parsed.requested_total_bags)]

        if scorer_report.diagnostics.ood_rejected:
            quota_report = self.balancer.allocate(demands, [])
        else:
            quota_report = self.balancer.allocate(demands, scorer_report.scored_lots)

        # Freeze the exact fine-ranking order produced under the active rule revision.
        # Monthly report recomputation always reads this snapshot; a later rule
        # version must never rewrite the order of an already dispatched order.
        fine_ranking = [
            {
                "rank": candidate.fused_rank,
                "lot_id": candidate.lot.lot_id,
                "strain_code": candidate.lot.strain_code,
                "strain_name": candidate.lot.strain_name,
                "rrf_score": candidate.rrf_score,
                "raw_logit_estimate": candidate.raw_logit_estimate,
            }
            for candidate in recall_report.candidates
        ]
        ledger_entry = self.ledger.append_event(
            event_kind="SPAWN_DISPATCH_AND_GATE",
            request_id=parsed.request_id,
            payload={
                "strain_code": parsed.strain_code,
                "check_time_utc": eval_ts,
                "period": period_utc,
                "fine_ranking": fine_ranking,
                "ranking_rule": {
                    "version_seq": active_rev.version_seq,
                    "config_hash": active_rev.config_hash,
                    "calibration_mode": recall_report.calibration_mode,
                    "rrf_k": recall_report.rrf_k,
                },
                "allowed_lot_ids": list(gate_summary.allowed_lot_ids),
                "blocked_lot_ids": list(gate_summary.blocked_lot_ids),
                "ood_rejected": scorer_report.diagnostics.ood_rejected,
                "allocated_bags": quota_report.total_allocated_bags,
                "intercept_ticket_ids": [t.ticket_id for t in gate_summary.intercept_tickets],
            },
            config_hash=active_rev.config_hash,
        )

        return {
            "request_id": parsed.request_id,
            "wal_status": self.store.status().__dict__,
            "active_rule": {
                "version_seq": active_rev.version_seq,
                "config_hash": active_rev.config_hash,
            },
            "parsed_query": parsed.to_dict(),
            "recall_report": recall_report.to_dict(),
            "gate_summary": gate_summary.to_dict(),
            "scorer_report": scorer_report.to_dict(),
            "quota_report": quota_report.to_dict(),
            "ledger_receipt": ledger_entry.to_dict(),
        }

    def run_demo_scenario(self) -> dict[str, Any]:
        sample_file = default_project_root() / "sample_data" / "dirty_spawn_requests.json"
        if sample_file.is_file():
            requests = json.loads(sample_file.read_text(encoding="utf-8"))
            req = requests[0]
            dispatch_out = self.dispatch_request(
                raw_text=req["raw_text"],
                request_id=req["request_id"],
                check_time_utc=req["check_time_utc"],
                room_demands=req["room_demands"],
            )
        else:
            dispatch_out = self.dispatch_request(
                raw_text="\ufeff猴头菇 HERI-01 木屑 接种量 20mL/L 冷链 3.0°C 120袋",
                request_id="DEMO-HERI-001",
                check_time_utc="2026-12-06T08:00:00Z",
            )
        chain_check = self.ledger.verify_chain(raise_on_tamper=False)
        return {
            "mode": "demo",
            "dispatch": dispatch_out,
            "ledger_verification": chain_check.to_dict(),
        }

    def run_degraded_scenario(self, blocked_db_path: str | Path | None = None) -> dict[str, Any]:
        extreme_logits = [500.0, 499.2, -500.0]
        lse_float = stable_logsumexp(extreme_logits, temperature=1.0)
        lse_dec = decimal_oracle_logsumexp(extreme_logits, temperature=1.0)
        err = abs(lse_float - float(lse_dec))

        ood_out = self.dispatch_request(
            raw_text="未知野生菌株 WILD-999 木屑 15ml/L 276.15K 50袋",
            request_id="DEGRADED-OOD-001",
            check_time_utc="2026-12-06T08:00:00Z",
        )
        return {
            "mode": "degraded",
            "requested_db_path": str(blocked_db_path) if blocked_db_path else self.store.status().requested_path,
            "wal_status": self.store.status().__dict__,
            "extreme_logit_stability": {
                "logits": extreme_logits,
                "stable_logsumexp": lse_float,
                "decimal_oracle": str(lse_dec),
                "abs_error": err,
                "within_1e_6": err < 1e-6,
            },
            "ood_dispatch_probe": ood_out,
        }

    def publish_policy(self, body: dict[str, Any]) -> dict[str, Any]:
        current = self.registry.get_active_revision().policy.to_dict()
        merged = {**current, **dict(body.get("policy", {}))}
        req = RulePublishRequest(
            expected_version=int(body["expected_version"]),
            policy=SterilePolicyPayload.from_dict(merged),
            authored_by=str(body.get("authored_by", "operator")),
            change_note=str(body.get("change_note", "policy publish")),
        )
        ver, event = self.registry.publish_revision(req)
        return {"active_revision": ver.to_dict(), "cache_invalidation": event.to_dict()}

    def rollback_policy(self, body: dict[str, Any]) -> dict[str, Any]:
        req = RuleRollbackRequest(
            expected_version=int(body["expected_version"]),
            target_version=int(body["target_version"]),
            authored_by=str(body.get("authored_by", "operator")),
            change_note=str(body.get("change_note", "policy rollback")),
        )
        ver, event = self.registry.rollback_revision(req)
        return {"active_revision": ver.to_dict(), "cache_invalidation": event.to_dict()}

    def run_eval_probe(self, eval_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if eval_payload is None:
            sample_eval = default_project_root() / "sample_data" / "eval_slices_mixed.json"
            eval_payload = json.loads(sample_eval.read_text(encoding="utf-8"))
        k = int(eval_payload.get("k", 3))
        cases = [EvalQueryCase.from_dict(item) for item in eval_payload.get("cases", [])]
        report = self.evaluator.evaluate(cases, k=k)
        return report.to_dict()
