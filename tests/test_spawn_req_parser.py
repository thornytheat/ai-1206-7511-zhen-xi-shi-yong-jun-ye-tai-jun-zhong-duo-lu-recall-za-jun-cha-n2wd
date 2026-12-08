"""Unit tests for liquid spawn request normalization and char/byte span alignment."""

from __future__ import annotations

import unittest

from mycelium_spawn_recall.spawn_req_parser import (
    LiquidSpawnQueryParser,
    SpawnRequestError,
    parse_spawn_request,
)


class TestSpawnReqParser(unittest.TestCase):
    """Covers BOM/zero-width stripping, unit conversion, and UTF-8 offset conservation."""

    def test_bom_zero_width_emoji_utf8_byte_offsets(self) -> None:
        raw = "\ufeff🍄猴头菇\u200b HERI-01 木屑\u200c接种量 ２０mL/L 冷链 ３.0℃ 需 120 袋"
        parsed = parse_spawn_request(raw, request_id="REQ-BOM-01")
        self.assertEqual(parsed.strain_code, "HERI-01")
        self.assertAlmostEqual(parsed.inoculation_ml_per_l, 20.0)
        self.assertAlmostEqual(parsed.target_temp_c, 3.0)
        self.assertEqual(parsed.requested_total_bags, 120)
        self.assertGreaterEqual(parsed.removed_control_chars, 3)
        self.assertGreaterEqual(len(parsed.spans), 4)
        for span in parsed.spans:
            self.assertTrue(span.verify_against_source(raw))

    def test_percentage_inoculation_and_fahrenheit_conversion(self) -> None:
        raw = "MORC-07 羊肚菌 腐殖土 接种 2.5% 冷链 35.6°F 70袋"
        parsed = parse_spawn_request(raw, request_id="REQ-UNIT-02")
        self.assertEqual(parsed.strain_code, "MORC-07")
        self.assertAlmostEqual(parsed.inoculation_ml_per_l, 25.0, places=3)
        self.assertAlmostEqual(parsed.target_temp_c, 2.0, places=3)
        self.assertEqual(parsed.requested_total_bags, 70)
        self.assertEqual([s.canonical_key for s in parsed.substrates], ["humus_soil"])

    def test_kelvin_temperature_and_multiple_substrates(self) -> None:
        raw = "赤灵芝 栎木屑 麦麸 16cc/L 277.15K 90 bags"
        parsed = parse_spawn_request(raw, request_id="REQ-KELVIN-03")
        self.assertEqual(parsed.strain_code, "GANO-03")
        self.assertAlmostEqual(parsed.inoculation_ml_per_l, 16.0, places=3)
        self.assertAlmostEqual(parsed.target_temp_c, 4.0, places=2)
        self.assertEqual(parsed.requested_total_bags, 90)
        keys = {s.canonical_key for s in parsed.substrates}
        self.assertIn("oak_sawdust", keys)
        self.assertIn("wheat_bran", keys)

    def test_empty_or_only_zero_width_rejected(self) -> None:
        with self.assertRaises(SpawnRequestError) as ctx_empty:
            parse_spawn_request("   \t  ")
        self.assertEqual(ctx_empty.exception.code, "EMPTY_SPAWN_QUERY")

        with self.assertRaises(SpawnRequestError) as ctx_zw:
            parse_spawn_request("\ufeff\u200b\u200c\u2060")
        self.assertEqual(ctx_zw.exception.code, "EMPTY_AFTER_SANITIZATION")

    def test_out_of_range_temperature_and_inoculation_rejected(self) -> None:
        with self.assertRaises(SpawnRequestError) as ctx_temp:
            parse_spawn_request("HERI-01 木屑 20ml/L 85°C")
        self.assertEqual(ctx_temp.exception.code, "INVALID_TEMPERATURE_RANGE")

        with self.assertRaises(SpawnRequestError) as ctx_inoc:
            parse_spawn_request("HERI-01 木屑 0ml/L 3°C")
        self.assertEqual(ctx_inoc.exception.code, "NON_POSITIVE_INOCULATION_RATE")

    def test_unknown_strain_falls_back_with_diagnostic_and_defaults(self) -> None:
        parser = LiquidSpawnQueryParser(default_inoculation_ml_per_l=18.0, default_temp_c=3.5, default_bags=60)
        parsed = parser.parse("未知野生菌株 WILD-77 棉籽壳", request_id="REQ-UNK-06", preferred_substrates=["木屑"])
        self.assertIsNone(parsed.strain_code)
        self.assertAlmostEqual(parsed.inoculation_ml_per_l, 18.0)
        self.assertAlmostEqual(parsed.target_temp_c, 3.5)
        self.assertEqual(parsed.requested_total_bags, 60)
        codes = {d.code for d in parsed.diagnostics}
        self.assertIn("UNRECOGNIZED_STRAIN_TOKEN", codes)
        self.assertIn("DEFAULT_INOCULATION_APPLIED", codes)


if __name__ == "__main__":
    unittest.main()
