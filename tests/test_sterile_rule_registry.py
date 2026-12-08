"""Unit tests for SQLite WAL optimistic-locked sterile rule registry and cache invalidation."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from mycelium_spawn_recall.mycelium_ips_scorer import MyceliumPropensityScorer, ScorerCandidateInput
from mycelium_spawn_recall.spawn_trace_ledger import SpawnAuditLedger
from mycelium_spawn_recall.sterile_rule_registry import (
    RulePublishRequest,
    RuleRollbackRequest,
    RuleValidationError,
    StaleVersionConflictError,
    SterilePolicyPayload,
    SterileRuleRegistry,
)
from mycelium_spawn_recall.sterile_wal_db import SterileWalStore
from mycelium_spawn_recall.trichoderma_expiry_gate import (
    LotInspectionRecord,
    TrichodermaAndThermalGate,
)


class TestSterileRuleRegistry(unittest.TestCase):
    """Covers BEGIN IMMEDIATE optimistic lock, rollback, cache invalidation, and DB fallback."""

    def test_initial_seed_starts_at_version_one_with_wal_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sterile.sqlite"
            store = SterileWalStore(db_path)
            try:
                status = store.status()
                self.assertEqual(status.journal_mode, "WAL")
                self.assertFalse(status.degraded)
                reg = SterileRuleRegistry(store)
                active = reg.get_active_revision()
                self.assertEqual(active.version_seq, 1)
                self.assertEqual(active.status, "ACTIVE")
            finally:
                store.close()

    def test_stale_expected_version_rejected_with_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SterileWalStore(Path(tmp) / "lock_test.sqlite")
            try:
                reg = SterileRuleRegistry(store)
                base_policy = reg.get_active_revision().policy
                updated = SterilePolicyPayload.from_dict(
                    {**base_policy.to_dict(), "max_trichoderma_cfu_ml": 2.5, "version_tag": "v2"}
                )
                v2, _ = reg.publish_revision(
                    RulePublishRequest(expected_version=1, policy=updated, change_note="tighten mold")
                )
                self.assertEqual(v2.version_seq, 2)

                stale_patch = SterilePolicyPayload.from_dict(
                    {**base_policy.to_dict(), "max_trichoderma_cfu_ml": 9.0, "version_tag": "v-stale"}
                )
                with self.assertRaises(StaleVersionConflictError) as ctx:
                    reg.publish_revision(RulePublishRequest(expected_version=1, policy=stale_patch))
                self.assertEqual(ctx.exception.code, "STALE_VERSION_CONFLICT")
                self.assertEqual(ctx.exception.actual_version, 2)
                self.assertEqual(reg.get_active_revision().version_seq, 2)
            finally:
                store.close()

    def test_publish_and_rollback_broadcast_cache_invalidation_to_all_three_services(self) -> None:
        store = SterileWalStore(":memory:")
        try:
            gate = TrichodermaAndThermalGate()
            scorer = MyceliumPropensityScorer()
            ledger = SpawnAuditLedger(store)
            reg = SterileRuleRegistry(
                store,
                gate_service=gate,
                scorer_service=scorer,
                ledger_service=ledger,
            )

            lot_rec = LotInspectionRecord(
                lot_id="LOT-RULE-TEST",
                strain_code="HERI-01",
                trichoderma_cfu_ml=4.0,
                plate_spot_count=0,
                seal_intact=True,
                min_recorded_temp_c=2.0,
                peak_temp_c=4.0,
                excursion_minutes=0,
                valid_from_utc="2026-12-01T00:00:00Z",
                valid_until_utc="2026-12-20T00:00:00Z",
            )
            cands = [ScorerCandidateInput("LOT-RULE-TEST", "HERI-01", 1.5, 0.5, 80)]

            # Warm caches in gate, scorer, and ledger under v1.
            self.assertEqual(gate.screen_lots([lot_rec], "2026-12-06T08:00:00Z").allowed_lot_ids, ("LOT-RULE-TEST",))
            scorer.score_candidates(cands)
            ledger.summary_snapshot()
            self.assertGreater(gate.cache_size(), 0)
            self.assertGreater(scorer.cache_size(), 0)
            self.assertGreater(ledger.cache_size(), 0)

            # Publish v2 tightening max_trichoderma_cfu_ml to 3.0 -> must invalidate all 3 caches.
            pol_v2 = SterilePolicyPayload.from_dict(
                {**reg.get_active_revision().policy.to_dict(), "max_trichoderma_cfu_ml": 3.0}
            )
            v2, event = reg.publish_revision(RulePublishRequest(expected_version=1, policy=pol_v2))
            self.assertEqual(
                set(event.invalidated_components),
                {"trichoderma_expiry_gate", "mycelium_ips_scorer", "spawn_trace_ledger"},
            )
            self.assertEqual(gate.cache_size(), 0)
            self.assertEqual(scorer.cache_size(), 0)
            self.assertEqual(ledger.cache_size(), 0)
            self.assertEqual(gate.config.config_hash, v2.config_hash)
            self.assertEqual(scorer.config.config_hash, v2.config_hash)
            self.assertEqual(ledger.active_config_hash, v2.config_hash)
            self.assertEqual(
                gate.screen_lots([lot_rec], "2026-12-06T08:00:00Z").blocked_lot_ids,
                ("LOT-RULE-TEST",),
            )

            # Roll back to v1 -> version_seq increases monotonically to 3 and restores 5.0 CFU limit.
            v3, _ = reg.rollback_revision(RuleRollbackRequest(expected_version=2, target_version=1))
            self.assertEqual(v3.version_seq, 3)
            self.assertEqual(v3.policy.max_trichoderma_cfu_ml, 5.0)
            self.assertEqual(
                gate.screen_lots([lot_rec], "2026-12-06T08:00:00Z").allowed_lot_ids,
                ("LOT-RULE-TEST",),
            )
        finally:
            store.close()

    def test_unwritable_blocker_regular_file_triggers_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker_file"
            blocker.write_text("regular file preventing mkdir", encoding="utf-8")
            blocked_target = blocker / "nested.sqlite"
            store = SterileWalStore(blocked_target)
            try:
                status = store.status()
                self.assertTrue(status.degraded)
                self.assertIsNotNone(status.fallback_reason)
                reg = SterileRuleRegistry(store)
                self.assertEqual(reg.get_active_revision().version_seq, 1)
            finally:
                store.close()

    def test_invalid_policy_thresholds_rejected_before_write(self) -> None:
        store = SterileWalStore(":memory:")
        try:
            reg = SterileRuleRegistry(store)
            bad = SterilePolicyPayload.from_dict(
                {**reg.get_active_revision().policy.to_dict(), "min_cold_temp_c": 8.0, "max_cold_temp_c": 4.0}
            )
            with self.assertRaises(RuleValidationError) as ctx:
                reg.publish_revision(RulePublishRequest(expected_version=1, policy=bad))
            self.assertEqual(ctx.exception.code, "INVALID_COLD_WINDOW")
        finally:
            store.close()

    def test_rollback_missing_target_version_rejected(self) -> None:
        store = SterileWalStore(":memory:")
        try:
            reg = SterileRuleRegistry(store)
            with self.assertRaises(RuleValidationError) as ctx:
                reg.rollback_revision(RuleRollbackRequest(expected_version=1, target_version=99))
            self.assertEqual(ctx.exception.code, "TARGET_REVISION_NOT_FOUND")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
