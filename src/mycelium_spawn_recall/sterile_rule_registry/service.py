"""SQLite WAL optimistic-locked sterile rule registry and downstream cache invalidator."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any

from mycelium_spawn_recall.mycelium_ips_scorer.contracts import IpsScorerConfig
from mycelium_spawn_recall.mycelium_ips_scorer.service import MyceliumPropensityScorer
from mycelium_spawn_recall.spawn_trace_ledger.service import SpawnAuditLedger
from mycelium_spawn_recall.sterile_wal_db import SterileWalStore
from mycelium_spawn_recall.trichoderma_expiry_gate.contracts import SterileGateConfig
from mycelium_spawn_recall.trichoderma_expiry_gate.service import TrichodermaAndThermalGate

from .contracts import (
    CacheInvalidationEvent,
    RulePublishRequest,
    RuleRollbackRequest,
    RuleValidationError,
    StaleVersionConflictError,
    SterilePolicyPayload,
    SterilePolicyVersion,
)


def compute_policy_hash(policy: SterilePolicyPayload) -> str:
    """Deterministic SHA-256 hash over canonical sterile policy parameters."""
    canonical = json.dumps(policy.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_policy_payload(policy: SterilePolicyPayload) -> None:
    if policy.max_trichoderma_cfu_ml < 0.0:
        raise RuleValidationError("NEGATIVE_CFU_LIMIT", "max_trichoderma_cfu_ml must be >= 0")
    if policy.max_plate_spots < 0:
        raise RuleValidationError("NEGATIVE_PLATE_SPOTS", "max_plate_spots must be >= 0")
    if policy.min_cold_temp_c >= policy.max_cold_temp_c:
        raise RuleValidationError("INVALID_COLD_WINDOW", "min_cold_temp_c must be < max_cold_temp_c")
    if policy.max_excursion_minutes < 0:
        raise RuleValidationError("NEGATIVE_EXCURSION_MINUTES", "max_excursion_minutes must be >= 0")
    if policy.rrf_k <= 0:
        raise RuleValidationError("INVALID_RRF_K", "rrf_k must be > 0")
    if policy.softmax_temperature <= 0.0:
        raise RuleValidationError("INVALID_TEMPERATURE", "softmax_temperature must be > 0")
    if not (0.0 < policy.min_propensity_clip <= 1.0):
        raise RuleValidationError("INVALID_PROPENSITY_CLIP", "min_propensity_clip must be in (0, 1]")


class SterileRuleRegistry:
    """Manages sterile rule revisions with BEGIN IMMEDIATE optimistic locking and cache broadcast."""

    def __init__(
        self,
        store: SterileWalStore,
        initial_policy: SterilePolicyPayload | None = None,
        gate_service: TrichodermaAndThermalGate | None = None,
        scorer_service: MyceliumPropensityScorer | None = None,
        ledger_service: SpawnAuditLedger | None = None,
    ) -> None:
        self._store = store
        self._gate = gate_service
        self._scorer = scorer_service
        self._ledger = ledger_service
        self.invalidation_history: list[CacheInvalidationEvent] = []
        self._ensure_seeded(initial_policy or SterilePolicyPayload.from_dict({}))

    def attach_subscribers(
        self,
        gate_service: TrichodermaAndThermalGate | None = None,
        scorer_service: MyceliumPropensityScorer | None = None,
        ledger_service: SpawnAuditLedger | None = None,
    ) -> None:
        if gate_service is not None:
            self._gate = gate_service
        if scorer_service is not None:
            self._scorer = scorer_service
        if ledger_service is not None:
            self._ledger = ledger_service
        active = self.get_active_revision()
        self._broadcast_invalidation(active)

    def _ensure_seeded(self, default_policy: SterilePolicyPayload) -> None:
        validate_policy_payload(default_policy)
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        cfg_hash = compute_policy_hash(default_policy)
        policy_json = json.dumps(default_policy.to_dict(), sort_keys=True, ensure_ascii=False)
        with self._store.write_tx() as conn:
            cursor_row = conn.execute(
                "SELECT active_version_seq FROM active_sterile_cursor WHERE slot_id = 1"
            ).fetchone()
            if cursor_row is None:
                conn.execute(
                    """
                    INSERT INTO sterile_policy_revisions (
                        version_seq, version_tag, policy_name, status, config_hash,
                        policy_json, authored_by, change_note, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        1,
                        default_policy.version_tag,
                        default_policy.policy_name,
                        "ACTIVE",
                        cfg_hash,
                        policy_json,
                        "system-seed",
                        "initial sterile policy seed",
                        now_iso,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO active_sterile_cursor (
                        slot_id, active_version_seq, active_config_hash, updated_at_utc
                    ) VALUES (1, 1, ?, ?)
                    """,
                    (cfg_hash, now_iso),
                )
        self._broadcast_invalidation(self.get_active_revision())

    def get_active_revision(self) -> SterilePolicyVersion:
        with self._store.read_cursor() as conn:
            row = conn.execute(
                """
                SELECT r.*
                FROM active_sterile_cursor c
                JOIN sterile_policy_revisions r ON r.version_seq = c.active_version_seq
                WHERE c.slot_id = 1
                """
            ).fetchone()
        if row is None:
            raise RuntimeError("active_sterile_cursor is missing")
        return self._row_to_version(row)

    def list_revisions(self) -> list[SterilePolicyVersion]:
        with self._store.read_cursor() as conn:
            rows = conn.execute(
                "SELECT * FROM sterile_policy_revisions ORDER BY version_seq ASC"
            ).fetchall()
        return [self._row_to_version(r) for r in rows]

    def publish_revision(self, req: RulePublishRequest) -> tuple[SterilePolicyVersion, CacheInvalidationEvent]:
        """Publish a new sterile rule revision if expected_version matches active cursor."""
        validate_policy_payload(req.policy)
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        cfg_hash = compute_policy_hash(req.policy)
        policy_json = json.dumps(req.policy.to_dict(), sort_keys=True, ensure_ascii=False)

        with self._store.write_tx() as conn:
            cursor_row = conn.execute(
                "SELECT active_version_seq FROM active_sterile_cursor WHERE slot_id = 1"
            ).fetchone()
            actual_ver = int(cursor_row["active_version_seq"]) if cursor_row else 0
            if req.expected_version != actual_ver:
                raise StaleVersionConflictError(req.expected_version, actual_ver)

            max_row = conn.execute("SELECT MAX(version_seq) AS max_seq FROM sterile_policy_revisions").fetchone()
            next_seq = (int(max_row["max_seq"]) if max_row and max_row["max_seq"] is not None else 0) + 1

            conn.execute(
                "UPDATE sterile_policy_revisions SET status = 'SUPERSEDED' WHERE version_seq = ?",
                (actual_ver,),
            )
            conn.execute(
                """
                INSERT INTO sterile_policy_revisions (
                    version_seq, version_tag, policy_name, status, config_hash,
                    policy_json, authored_by, change_note, created_at_utc
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?)
                """,
                (
                    next_seq,
                    req.policy.version_tag,
                    req.policy.policy_name,
                    cfg_hash,
                    policy_json,
                    req.authored_by,
                    req.change_note,
                    now_iso,
                ),
            )
            conn.execute(
                """
                UPDATE active_sterile_cursor
                SET active_version_seq = ?, active_config_hash = ?, updated_at_utc = ?
                WHERE slot_id = 1
                """,
                (next_seq, cfg_hash, now_iso),
            )

        active = self.get_active_revision()
        event = self._broadcast_invalidation(active)
        if self._ledger is not None:
            self._ledger.append_event(
                event_kind="RULE_PUBLISHED",
                request_id=f"RULE-PUB-V{active.version_seq}",
                payload={
                    "version_seq": active.version_seq,
                    "previous_version_seq": req.expected_version,
                    "config_hash": active.config_hash,
                    "authored_by": req.authored_by,
                    "change_note": req.change_note,
                },
                config_hash=active.config_hash,
            )
        return active, event

    def rollback_revision(self, req: RuleRollbackRequest) -> tuple[SterilePolicyVersion, CacheInvalidationEvent]:
        """Roll back to an earlier policy snapshot while monotonically advancing version_seq."""
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self._store.write_tx() as conn:
            cursor_row = conn.execute(
                "SELECT active_version_seq FROM active_sterile_cursor WHERE slot_id = 1"
            ).fetchone()
            actual_ver = int(cursor_row["active_version_seq"]) if cursor_row else 0
            if req.expected_version != actual_ver:
                raise StaleVersionConflictError(req.expected_version, actual_ver)

            target_row = conn.execute(
                "SELECT * FROM sterile_policy_revisions WHERE version_seq = ?",
                (req.target_version,),
            ).fetchone()
            if target_row is None:
                raise RuleValidationError(
                    "TARGET_REVISION_NOT_FOUND",
                    f"Target version_seq={req.target_version} does not exist",
                )

            target_policy = SterilePolicyPayload.from_dict(json.loads(str(target_row["policy_json"])))
            cfg_hash = compute_policy_hash(target_policy)
            policy_json = json.dumps(target_policy.to_dict(), sort_keys=True, ensure_ascii=False)
            max_row = conn.execute("SELECT MAX(version_seq) AS max_seq FROM sterile_policy_revisions").fetchone()
            next_seq = (int(max_row["max_seq"]) if max_row and max_row["max_seq"] is not None else 0) + 1

            conn.execute(
                "UPDATE sterile_policy_revisions SET status = 'ROLLED_BACK' WHERE version_seq = ?",
                (actual_ver,),
            )
            conn.execute(
                """
                INSERT INTO sterile_policy_revisions (
                    version_seq, version_tag, policy_name, status, config_hash,
                    policy_json, authored_by, change_note, created_at_utc
                ) VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?)
                """,
                (
                    next_seq,
                    target_policy.version_tag,
                    target_policy.policy_name,
                    cfg_hash,
                    policy_json,
                    req.authored_by,
                    f"{req.change_note} (target=v{req.target_version})",
                    now_iso,
                ),
            )
            conn.execute(
                """
                UPDATE active_sterile_cursor
                SET active_version_seq = ?, active_config_hash = ?, updated_at_utc = ?
                WHERE slot_id = 1
                """,
                (next_seq, cfg_hash, now_iso),
            )

        active = self.get_active_revision()
        event = self._broadcast_invalidation(active)
        if self._ledger is not None:
            self._ledger.append_event(
                event_kind="RULE_ROLLED_BACK",
                request_id=f"RULE-RB-V{active.version_seq}",
                payload={
                    "version_seq": active.version_seq,
                    "rolled_back_from": req.expected_version,
                    "restored_from_version": req.target_version,
                    "config_hash": active.config_hash,
                    "authored_by": req.authored_by,
                },
                config_hash=active.config_hash,
            )
        return active, event

    def _broadcast_invalidation(self, active: SterilePolicyVersion) -> CacheInvalidationEvent:
        invalidated: list[str] = []
        pol = active.policy
        if self._gate is not None:
            new_gate_cfg = SterileGateConfig(
                config_hash=active.config_hash,
                max_trichoderma_cfu_ml=pol.max_trichoderma_cfu_ml,
                max_plate_spots=pol.max_plate_spots,
                require_intact_seal=pol.require_intact_seal,
                min_cold_temp_c=pol.min_cold_temp_c,
                max_cold_temp_c=pol.max_cold_temp_c,
                max_excursion_minutes=pol.max_excursion_minutes,
            )
            self._gate.invalidate_cache(new_config=new_gate_cfg)
            invalidated.append("trichoderma_expiry_gate")

        if self._scorer is not None:
            new_scorer_cfg = IpsScorerConfig(
                config_hash=active.config_hash,
                temperature=pol.softmax_temperature,
                min_propensity_clip=pol.min_propensity_clip,
                ood_energy_threshold=pol.ood_energy_threshold,
            )
            self._scorer.invalidate_cache(new_config=new_scorer_cfg)
            invalidated.append("mycelium_ips_scorer")

        if self._ledger is not None:
            self._ledger.invalidate_cache(new_config_hash=active.config_hash)
            invalidated.append("spawn_trace_ledger")

        event = CacheInvalidationEvent(
            new_version_seq=active.version_seq,
            new_config_hash=active.config_hash,
            invalidated_components=tuple(invalidated),
        )
        self.invalidation_history.append(event)
        return event

    @staticmethod
    def _row_to_version(row: Any) -> SterilePolicyVersion:
        return SterilePolicyVersion(
            version_seq=int(row["version_seq"]),
            status=str(row["status"]),
            config_hash=str(row["config_hash"]),
            policy=SterilePolicyPayload.from_dict(json.loads(str(row["policy_json"]))),
            authored_by=str(row["authored_by"]),
            change_note=str(row["change_note"]),
            created_at_utc=str(row["created_at_utc"]),
        )
