"""Contracts for IPS exposure debiasing, logit calibration, and OOD rejection."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from mycelium_spawn_recall.strain_lot_recall.contracts import FusedLotCandidate


@dataclass(frozen=True)
class IpsScorerConfig:
    """Configuration for IPS clipping, temperature scaling, and Helmholtz OOD gating."""

    config_hash: str = "default-ips-scorer"
    temperature: float = 1.25
    min_propensity_clip: float = 0.08
    ood_energy_threshold: float = -0.35
    use_snips: bool = True
    ece_bins: int = 5

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ScorerCandidateInput:
    """Candidate lot feature vector passed into IPS propensity & OOD scoring."""

    lot_id: str
    strain_code: str
    raw_logit: float
    exposure_propensity: float
    available_bags: int
    rrf_score: float = 0.0

    @classmethod
    def from_fused_candidate(cls, candidate: FusedLotCandidate) -> "ScorerCandidateInput":
        return cls(
            lot_id=candidate.lot.lot_id,
            strain_code=candidate.lot.strain_code,
            raw_logit=candidate.raw_logit_estimate,
            exposure_propensity=candidate.lot.exposure_propensity,
            available_bags=candidate.lot.available_bags,
            rrf_score=candidate.rrf_score,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DebiasedLotScore:
    """Per-lot calibrated probability, IPS weight, and final ranking weight."""

    lot_id: str
    strain_code: str
    raw_logit: float
    ips_weight: float
    calibrated_prob: float
    debiased_utility: float
    available_bags: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "strain_code": self.strain_code,
            "raw_logit": round(self.raw_logit, 6),
            "ips_weight": round(self.ips_weight, 6),
            "calibrated_prob": round(self.calibrated_prob, 8),
            "debiased_utility": round(self.debiased_utility, 8),
            "available_bags": self.available_bags,
        }


@dataclass(frozen=True)
class CalibrationDiagnostics:
    """Numerical and calibration diagnostics including Helmholtz energy and ECE."""

    logsumexp_value: float
    helmholtz_free_energy: float
    ood_rejected: bool
    ood_reason: str | None
    ece: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ScorerReport:
    """Complete IPS-debiased and OOD-checked scoring report."""

    config_hash: str
    diagnostics: CalibrationDiagnostics
    scored_lots: tuple[DebiasedLotScore, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "diagnostics": self.diagnostics.to_dict(),
            "scored_lots": [item.to_dict() for item in self.scored_lots],
            "cache_hit": self.cache_hit,
        }
