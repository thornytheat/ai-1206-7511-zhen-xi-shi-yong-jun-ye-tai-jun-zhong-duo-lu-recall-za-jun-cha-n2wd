"""Unit tests for Hamilton largest-remainder substrate bag quota allocation."""

from __future__ import annotations

import unittest

from mycelium_spawn_recall.bag_quota_balancer import (
    GrowRoomDemand,
    HamiltonBagQuotaBalancer,
    QuotaAllocationError,
    allocate_hamilton_integers,
)
from mycelium_spawn_recall.mycelium_ips_scorer import DebiasedLotScore


class TestBagQuotaBalancer(unittest.TestCase):
    """Covers exact total bag conservation, capacity capping, and largest-remainder tie breaks."""

    def test_hamilton_largest_remainder_exact_integer_conservation(self) -> None:
        weights = {"LOT-A": 0.333, "LOT-B": 0.333, "LOT-C": 0.334}
        caps = {"LOT-A": 50, "LOT-B": 50, "LOT-C": 50}
        alloc, _ = allocate_hamilton_integers(10, weights, caps)
        self.assertEqual(sum(alloc.values()), 10)
        self.assertEqual(alloc["LOT-C"], 4)
        self.assertEqual(alloc["LOT-A"], 3)
        self.assertEqual(alloc["LOT-B"], 3)

    def test_multi_room_conservation_under_abundant_inventory(self) -> None:
        balancer = HamiltonBagQuotaBalancer()
        demands = [
            GrowRoomDemand("ROOM-01", requested_bags=37, priority_weight=1.2),
            GrowRoomDemand("ROOM-02", requested_bags=29, priority_weight=1.0),
            GrowRoomDemand("ROOM-03", requested_bags=17, priority_weight=0.8),
        ]
        scored = [
            DebiasedLotScore("LOT-1", "HERI-01", 3.2, 1.5, 0.52, 0.78, available_bags=60),
            DebiasedLotScore("LOT-2", "HERI-01", 2.4, 1.1, 0.31, 0.34, available_bags=50),
            DebiasedLotScore("LOT-3", "HERI-01", 1.1, 0.8, 0.17, 0.136, available_bags=40),
        ]
        report = balancer.allocate(demands, scored)
        self.assertTrue(report.conservation_verified)
        self.assertEqual(report.total_allocated_bags, 83)
        self.assertEqual(report.unfulfilled_bags, 0)
        for lot_id, rem in report.remaining_lot_inventory.items():
            self.assertGreaterEqual(rem, 0, msg=f"Negative remaining stock for {lot_id}")

    def test_water_filling_redistributes_when_top_lot_hits_capacity_cap(self) -> None:
        balancer = HamiltonBagQuotaBalancer()
        demands = [GrowRoomDemand("ROOM-A", requested_bags=100)]
        scored = [
            DebiasedLotScore("LOT-CAP-SMALL", "MORC-07", 4.0, 2.0, 0.80, 1.60, available_bags=30),
            DebiasedLotScore("LOT-BACKUP", "MORC-07", 1.5, 1.0, 0.20, 0.20, available_bags=90),
        ]
        report = balancer.allocate(demands, scored)
        self.assertTrue(report.conservation_verified)
        self.assertEqual(report.total_allocated_bags, 100)
        lines = {line.lot_id: line.allocated_bags for line in report.room_plans[0].lines}
        self.assertEqual(lines["LOT-CAP-SMALL"], 30)
        self.assertEqual(lines["LOT-BACKUP"], 70)

    def test_scarce_supply_caps_at_total_available_capacity(self) -> None:
        balancer = HamiltonBagQuotaBalancer()
        demands = [
            GrowRoomDemand("ROOM-1", requested_bags=80, priority_weight=1.0),
            GrowRoomDemand("ROOM-2", requested_bags=40, priority_weight=1.0),
        ]
        scored = [
            DebiasedLotScore("LOT-X", "CORD-05", 3.0, 1.0, 0.7, 0.7, available_bags=25),
            DebiasedLotScore("LOT-Y", "CORD-05", 2.0, 1.0, 0.3, 0.3, available_bags=20),
        ]
        report = balancer.allocate(demands, scored)
        self.assertTrue(report.conservation_verified)
        self.assertEqual(report.total_allocated_bags, 45)
        self.assertEqual(report.unfulfilled_bags, 75)

    def test_zero_capacity_or_empty_scored_lots_yields_zero_allocation(self) -> None:
        balancer = HamiltonBagQuotaBalancer()
        demands = [GrowRoomDemand("ROOM-1", requested_bags=50)]
        report = balancer.allocate(demands, [])
        self.assertTrue(report.conservation_verified)
        self.assertEqual(report.total_allocated_bags, 0)
        self.assertEqual(report.unfulfilled_bags, 50)

    def test_invalid_negative_demands_rejected(self) -> None:
        balancer = HamiltonBagQuotaBalancer()
        with self.assertRaises(QuotaAllocationError):
            balancer.allocate([], [])
        with self.assertRaises(QuotaAllocationError):
            balancer.allocate([GrowRoomDemand("ROOM-BAD", requested_bags=-5)], [])


if __name__ == "__main__":
    unittest.main()
