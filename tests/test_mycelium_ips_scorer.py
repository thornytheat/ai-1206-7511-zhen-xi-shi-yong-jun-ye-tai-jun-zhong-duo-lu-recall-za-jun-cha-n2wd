"""Unit tests for IPS propensity debiasing, +/-500 LogSumExp stability, and Helmholtz OOD."""

from __future__ import annotations

import math
import unittest

from mycelium_spawn_recall.mycelium_ips_scorer import (
    IpsScorerConfig,
    MyceliumPropensityScorer,
    ScorerCandidateInput,
    compute_ece,
    decimal_oracle_logsumexp,
    decimal_oracle_softmax,
    helmholtz_free_energy,
    stable_logsumexp,
    stable_softmax,
)


class TestMyceliumIpsScorer(unittest.TestCase):
    """Covers +/-500 Decimal oracle comparison, IPS debiasing, ECE, and OOD rejection."""

    def test_extreme_logits_match_decimal_oracle(self) -> None:
        logits = [500.0, 498.5, -500.0, 499.75]
        for temp in (0.75, 1.0, 1.5):
            lse = stable_logsumexp(logits, temperature=temp)
            lse_oracle = float(decimal_oracle_logsumexp(logits, temperature=temp))
            self.assertFalse(math.isnan(lse) or math.isinf(lse))
            self.assertLess(abs(lse - lse_oracle), 1e-6)

            probs = stable_softmax(logits, temperature=temp)
            probs_oracle = [float(p) for p in decimal_oracle_softmax(logits, temperature=temp)]
            self.assertAlmostEqual(sum(probs), 1.0, places=9)
            for p_val, p_ref in zip(probs, probs_oracle):
                self.assertLess(abs(p_val - p_ref), 1e-6)

    def test_ips_debiasing_lifts_underexposed_rare_strain(self) -> None:
        scorer = MyceliumPropensityScorer(IpsScorerConfig(min_propensity_clip=0.05, use_snips=True))
        candidates = [
            ScorerCandidateInput("LOT-POPULAR", "HERI-01", raw_logit=2.4, exposure_propensity=0.85, available_bags=100),
            ScorerCandidateInput("LOT-RARE", "HERI-01", raw_logit=2.2, exposure_propensity=0.10, available_bags=60),
        ]
        report = scorer.score_candidates(candidates)
        self.assertEqual(report.scored_lots[0].lot_id, "LOT-RARE")
        self.assertGreater(report.scored_lots[0].ips_weight, report.scored_lots[1].ips_weight)

    def test_propensity_clipping_prevents_blowup(self) -> None:
        scorer = MyceliumPropensityScorer(IpsScorerConfig(min_propensity_clip=0.10, use_snips=False))
        candidates = [
            ScorerCandidateInput("LOT-ZERO-PROP", "CORD-05", raw_logit=3.0, exposure_propensity=0.0001, available_bags=50),
        ]
        report = scorer.score_candidates(candidates)
        self.assertAlmostEqual(report.scored_lots[0].ips_weight, 10.0, places=6)

    def test_helmholtz_free_energy_rejects_ood_flat_noise(self) -> None:
        scorer = MyceliumPropensityScorer(
            IpsScorerConfig(temperature=1.25, ood_energy_threshold=-0.5)
        )
        ood_candidates = [
            ScorerCandidateInput("LOT-1", "HERI-01", raw_logit=-2.8, exposure_propensity=0.5, available_bags=40),
            ScorerCandidateInput("LOT-2", "MORC-07", raw_logit=-3.1, exposure_propensity=0.4, available_bags=40),
            ScorerCandidateInput("LOT-3", "GANO-03", raw_logit=-2.9, exposure_propensity=0.6, available_bags=40),
        ]
        report = scorer.score_candidates(ood_candidates)
        self.assertTrue(report.diagnostics.ood_rejected)
        self.assertIsNotNone(report.diagnostics.ood_reason)
        self.assertIn("OOD_REJECTED", report.diagnostics.ood_reason or "")

        in_dist_energy = helmholtz_free_energy([3.8, 1.2, -0.5], temperature=1.25)
        self.assertLess(in_dist_energy, -0.5)

    def test_temperature_scaled_ece_computed_and_bounded(self) -> None:
        ece = compute_ece([0.9, 0.85, 0.2, 0.1], [1, 1, 0, 0], num_bins=5)
        self.assertGreaterEqual(ece, 0.0)
        self.assertLess(ece, 0.2)

        scorer = MyceliumPropensityScorer()
        cands = [
            ScorerCandidateInput("LOT-A", "HERI-01", raw_logit=3.2, exposure_propensity=0.5, available_bags=50),
            ScorerCandidateInput("LOT-B", "HERI-01", raw_logit=-1.0, exposure_propensity=0.5, available_bags=50),
        ]
        rep = scorer.score_candidates(cands, observed_labels=[1, 0])
        self.assertIsNotNone(rep.diagnostics.ece)

    def test_cache_invalidation_on_config_hash_change(self) -> None:
        scorer = MyceliumPropensityScorer(IpsScorerConfig(config_hash="v1", ood_energy_threshold=-0.5))
        cands = [
            ScorerCandidateInput("LOT-A", "HERI-01", raw_logit=0.5, exposure_propensity=0.5, available_bags=50),
        ]
        r1 = scorer.score_candidates(cands)
        r2 = scorer.score_candidates(cands)
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.assertFalse(r2.diagnostics.ood_rejected)

        scorer.invalidate_cache(IpsScorerConfig(config_hash="v2", ood_energy_threshold=-2.0))
        self.assertEqual(scorer.cache_size(), 0)
        r3 = scorer.score_candidates(cands)
        self.assertFalse(r3.cache_hit)
        self.assertTrue(r3.diagnostics.ood_rejected)


if __name__ == "__main__":
    unittest.main()
