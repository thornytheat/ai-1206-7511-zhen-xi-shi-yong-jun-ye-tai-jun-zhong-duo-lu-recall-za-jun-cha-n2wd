"""Unit tests for three-channel liquid spawn recall, score calibration, and RRF fusion."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from mycelium_spawn_recall.spawn_req_parser import parse_spawn_request
from mycelium_spawn_recall.strain_lot_recall import (
    MultiChannelLotRetriever,
    RecallChannelConfig,
    SpawnLotRecord,
    calibrate_channel_scores,
    fuse_with_rrf,
)


def _load_seed_records() -> list[SpawnLotRecord]:
    seed_file = Path(__file__).resolve().parents[1] / "configs" / "spawn_lots_seed.json"
    raw = json.loads(seed_file.read_text(encoding="utf-8"))
    return [SpawnLotRecord.from_dict(item) for item in raw["lots"]]


class TestStrainLotRecall(unittest.TestCase):
    """Covers heterogeneous 3-channel retrieval and 100x channel scaling invariance."""

    def setUp(self) -> None:
        self.lots = _load_seed_records()

    def test_three_channels_prioritize_matching_strain_and_substrate(self) -> None:
        retriever = MultiChannelLotRetriever(self.lots, RecallChannelConfig(calibration_mode="quantile"))
        query = parse_spawn_request("猴头菇 HERI-01 木屑 麦麸 20mL/L 3°C", request_id="REC-1")
        report = retriever.recall(query)
        self.assertEqual(len(report.candidates), len(self.lots))
        top_three = report.ordered_lot_ids()[:3]
        self.assertTrue(all(lid.startswith("LOT-HERI-") for lid in top_three))
        self.assertEqual(top_three[0], "LOT-HERI-261201-A")

    def test_scaling_one_channel_100x_preserves_fused_order_quantile(self) -> None:
        retriever = MultiChannelLotRetriever(self.lots, RecallChannelConfig(calibration_mode="quantile"))
        query = parse_spawn_request("MORC-07 羊肚菌 腐殖土 麦粒 26mL/L 2.2°C", request_id="REC-SCALE-Q")
        for channel in ("substrate_dense", "morphology_sparse", "fruiting_yield_hist"):
            self.assertTrue(
                retriever.verify_scale_invariance(query, channel_name=channel, factor=100.0),
                f"100x scaling of {channel} skewed fused ordering",
            )

    def test_scaling_one_channel_100x_preserves_fused_order_zscore_and_hybrid(self) -> None:
        for mode in ("zscore", "hybrid"):
            retriever = MultiChannelLotRetriever(self.lots, RecallChannelConfig(calibration_mode=mode))
            query = parse_spawn_request("赤灵芝 GANO-03 栎木屑 16mL/L 4°C", request_id=f"REC-{mode}")
            base = retriever.recall(query).ordered_lot_ids()
            scaled = retriever.recall(query, channel_multipliers={"fruiting_yield_hist": 100.0}).ordered_lot_ids()
            self.assertEqual(base, scaled)

    def test_calibrate_channel_scores_handles_ties_and_flat_scores(self) -> None:
        flat = {"LOT-A": 5.0, "LOT-B": 5.0, "LOT-C": 5.0}
        res_z = calibrate_channel_scores(flat, mode="zscore")
        self.assertEqual(res_z["LOT-A"][0], 0.0)
        self.assertEqual(res_z["LOT-A"][1], 1)
        self.assertEqual(res_z["LOT-C"][1], 3)

    def test_fuse_with_rrf_deterministic_ranking_and_missing_channel_entries(self) -> None:
        channels = {
            "substrate_dense": {"LOT-1": 0.95, "LOT-2": 0.40},
            "morphology_sparse": {"LOT-2": 4.2, "LOT-3": 1.1},
            "fruiting_yield_hist": {"LOT-1": 0.88, "LOT-2": 0.91, "LOT-3": 0.70},
        }
        weights = {"substrate_dense": 0.4, "morphology_sparse": 0.35, "fruiting_yield_hist": 0.25}
        base = fuse_with_rrf(channels, weights, calibration_mode="quantile", rrf_k=60)
        scaled_channels = {
            **channels,
            "morphology_sparse": {k: v * 100.0 for k, v in channels["morphology_sparse"].items()},
        }
        scaled = fuse_with_rrf(scaled_channels, weights, calibration_mode="quantile", rrf_k=60)
        self.assertEqual([r[0] for r in base], [r[0] for r in scaled])

    def test_empty_catalog_returns_empty_recall_report(self) -> None:
        retriever = MultiChannelLotRetriever([])
        query = parse_spawn_request("HERI-01 木屑 20mL/L 3°C")
        report = retriever.recall(query)
        self.assertEqual(report.candidates, ())
        self.assertEqual(report.ordered_lot_ids(), [])


if __name__ == "__main__":
    unittest.main()
