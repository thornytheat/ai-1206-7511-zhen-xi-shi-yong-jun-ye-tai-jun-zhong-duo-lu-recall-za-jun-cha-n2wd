"""Unit tests for Trichoderma contamination blocking and UTC half-open expiry windows."""

from __future__ import annotations

import unittest

from mycelium_spawn_recall.trichoderma_expiry_gate import (
    GateBlockReason,
    LotInspectionRecord,
    OverlapWindowError,
    SterileGateConfig,
    TrichodermaAndThermalGate,
    normalize_utc_timestamp,
)


class TestTrichodermaExpiryGate(unittest.TestCase):
    """Covers half-open [start, end) boundaries, timezone overlap, and mold/thermal blocks."""

    def test_half_open_window_boundaries_and_timezone_normalization(self) -> None:
        gate = TrichodermaAndThermalGate(SterileGateConfig(config_hash="cfg-v1"))
        rec = LotInspectionRecord(
            lot_id="LOT-BOUNDARY-01",
            strain_code="HERI-01",
            trichoderma_cfu_ml=0.0,
            plate_spot_count=0,
            seal_intact=True,
            min_recorded_temp_c=2.0,
            peak_temp_c=4.0,
            excursion_minutes=0,
            valid_from_utc="2026-12-06T08:00:00+08:00",  # 00:00:00Z
            valid_until_utc="2026-12-06T16:00:00+08:00",  # 08:00:00Z
        )
        at_start = gate.screen_lots([rec], check_time_utc="2026-12-06T00:00:00Z")
        self.assertEqual(at_start.allowed_lot_ids, ("LOT-BOUNDARY-01",))

        before_start = gate.screen_lots([rec], check_time_utc="2026-12-05T23:59:59Z")
        self.assertEqual(before_start.blocked_lot_ids, ("LOT-BOUNDARY-01",))
        self.assertIn(GateBlockReason.NOT_YET_RELEASED, before_start.decisions[0].reasons)

        at_end = gate.screen_lots([rec], check_time_utc="2026-12-06T08:00:00Z")
        self.assertEqual(at_end.blocked_lot_ids, ("LOT-BOUNDARY-01",))
        self.assertIn(GateBlockReason.SHELF_LIFE_EXPIRED, at_end.decisions[0].reasons)

    def test_overlap_detection_across_mixed_timezones(self) -> None:
        gate = TrichodermaAndThermalGate()
        r1 = LotInspectionRecord(
            lot_id="LOT-OVL-01",
            strain_code="MORC-07",
            trichoderma_cfu_ml=0.0,
            plate_spot_count=0,
            seal_intact=True,
            min_recorded_temp_c=2.0,
            peak_temp_c=3.5,
            excursion_minutes=0,
            valid_from_utc="2026-12-06T00:00:00Z",
            valid_until_utc="2026-12-08T00:00:00Z",
        )
        r2 = LotInspectionRecord(
            lot_id="LOT-OVL-01",
            strain_code="MORC-07",
            trichoderma_cfu_ml=0.0,
            plate_spot_count=0,
            seal_intact=True,
            min_recorded_temp_c=2.0,
            peak_temp_c=3.5,
            excursion_minutes=0,
            valid_from_utc="2026-12-07T08:00:00+08:00",  # 2026-12-07T00:00:00Z
            valid_until_utc="2026-12-10T00:00:00Z",
        )
        with self.assertRaises(OverlapWindowError) as ctx:
            gate.screen_lots([r1, r2], check_time_utc="2026-12-07T12:00:00Z", strict_overlap=True)
        self.assertEqual(ctx.exception.code, "OVERLAP_WINDOW_CONFLICT")

        non_strict = gate.screen_lots([r1, r2], check_time_utc="2026-12-07T12:00:00Z", strict_overlap=False)
        self.assertEqual(len(non_strict.blocked_lot_ids), 2)
        self.assertIn(GateBlockReason.OVERLAP_WINDOW_CONFLICT, non_strict.decisions[0].reasons)

    def test_adjacent_half_open_windows_do_not_overlap(self) -> None:
        gate = TrichodermaAndThermalGate()
        r1 = LotInspectionRecord(
            lot_id="LOT-ADJ-01",
            strain_code="GANO-03",
            trichoderma_cfu_ml=0.0,
            plate_spot_count=0,
            seal_intact=True,
            min_recorded_temp_c=2.5,
            peak_temp_c=4.0,
            excursion_minutes=0,
            valid_from_utc="2026-12-01T00:00:00Z",
            valid_until_utc="2026-12-05T00:00:00Z",
        )
        r2 = LotInspectionRecord(
            lot_id="LOT-ADJ-01",
            strain_code="GANO-03",
            trichoderma_cfu_ml=0.0,
            plate_spot_count=0,
            seal_intact=True,
            min_recorded_temp_c=2.5,
            peak_temp_c=4.0,
            excursion_minutes=0,
            valid_from_utc="2026-12-05T08:00:00+08:00",  # exact 2026-12-05T00:00:00Z
            valid_until_utc="2026-12-10T00:00:00Z",
        )
        overlaps = gate.detect_window_overlaps([r1, r2], raise_on_overlap=True)
        self.assertEqual(overlaps, {})

    def test_trichoderma_and_seal_breach_issue_prohibition_ticket(self) -> None:
        gate = TrichodermaAndThermalGate(SterileGateConfig(max_trichoderma_cfu_ml=5.0, max_plate_spots=0))
        bad_lot = LotInspectionRecord(
            lot_id="LOT-MOLD-99",
            strain_code="HERI-01",
            trichoderma_cfu_ml=12.5,
            plate_spot_count=2,
            seal_intact=False,
            min_recorded_temp_c=2.2,
            peak_temp_c=4.0,
            excursion_minutes=0,
            valid_from_utc="2026-12-01T00:00:00Z",
            valid_until_utc="2026-12-20T00:00:00Z",
        )
        summary = gate.screen_lots([bad_lot], check_time_utc="2026-12-06T08:00:00Z")
        self.assertEqual(summary.allowed_lot_ids, ())
        self.assertEqual(len(summary.intercept_tickets), 1)
        ticket = summary.intercept_tickets[0]
        self.assertTrue(ticket.ticket_id.startswith("BAN-"))
        self.assertIn(GateBlockReason.TRICHODERMA_CONTAMINATED, ticket.reasons)
        self.assertIn(GateBlockReason.SEAL_COMPROMISED, ticket.reasons)

    def test_thermal_excursion_and_freeze_injury_blocked(self) -> None:
        gate = TrichodermaAndThermalGate(
            SterileGateConfig(min_cold_temp_c=0.5, max_cold_temp_c=6.0, max_excursion_minutes=30)
        )
        hot_lot = LotInspectionRecord(
            lot_id="LOT-HOT",
            strain_code="MORC-07",
            trichoderma_cfu_ml=0.0,
            plate_spot_count=0,
            seal_intact=True,
            min_recorded_temp_c=2.0,
            peak_temp_c=8.5,
            excursion_minutes=50,
            valid_from_utc="2026-12-01T00:00:00Z",
            valid_until_utc="2026-12-20T00:00:00Z",
        )
        frozen_lot = LotInspectionRecord(
            lot_id="LOT-FROZEN",
            strain_code="CORD-05",
            trichoderma_cfu_ml=0.0,
            plate_spot_count=0,
            seal_intact=True,
            min_recorded_temp_c=-0.8,
            peak_temp_c=3.2,
            excursion_minutes=0,
            valid_from_utc="2026-12-01T00:00:00Z",
            valid_until_utc="2026-12-20T00:00:00Z",
        )
        summary = gate.screen_lots([hot_lot, frozen_lot], check_time_utc="2026-12-06T08:00:00Z")
        self.assertIn(GateBlockReason.COLD_CHAIN_EXCURSION, summary.decisions[0].reasons)
        self.assertIn(GateBlockReason.COLD_FREEZE_INJURY, summary.decisions[1].reasons)

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        gate = TrichodermaAndThermalGate(SterileGateConfig(config_hash="hash-A", max_cold_temp_c=6.0))
        rec = LotInspectionRecord(
            lot_id="LOT-CACHE-01",
            strain_code="HERI-01",
            trichoderma_cfu_ml=0.0,
            plate_spot_count=0,
            seal_intact=True,
            min_recorded_temp_c=2.0,
            peak_temp_c=5.5,
            excursion_minutes=10,
            valid_from_utc="2026-12-01T00:00:00Z",
            valid_until_utc="2026-12-20T00:00:00Z",
        )
        first = gate.screen_lots([rec], check_time_utc="2026-12-06T08:00:00Z")
        second = gate.screen_lots([rec], check_time_utc="2026-12-06T08:00:00Z")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(second.allowed_lot_ids, ("LOT-CACHE-01",))

        gate.invalidate_cache(SterileGateConfig(config_hash="hash-B", max_cold_temp_c=5.0))
        self.assertEqual(gate.cache_size(), 0)
        third = gate.screen_lots([rec], check_time_utc="2026-12-06T08:00:00Z")
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.blocked_lot_ids, ("LOT-CACHE-01",))
        self.assertEqual(normalize_utc_timestamp("2026-12-06T08:00:00+08:00").hour, 0)


if __name__ == "__main__":
    unittest.main()
