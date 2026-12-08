"""Contracts for three-channel liquid spawn recall, score calibration, and RRF fusion."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class SpawnLotRecord:
    """Inventory and biological profile of a factory liquid spawn production lot."""

    lot_id: str
    strain_code: str
    strain_name: str
    latin_name: str
    substrates: tuple[str, ...]
    morphology_tokens: tuple[str, ...]
    substrate_vector: tuple[float, ...]
    target_inoculation_ml_per_l: float
    optimal_temp_c: float
    historical_be_pct: float
    contamination_free_streak: int
    vigor_index: float
    exposure_propensity: float
    available_bags: int
    inspection: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SpawnLotRecord":
        return cls(
            lot_id=str(raw["lot_id"]),
            strain_code=str(raw["strain_code"]),
            strain_name=str(raw["strain_name"]),
            latin_name=str(raw.get("latin_name", "")),
            substrates=tuple(str(x) for x in raw.get("substrates", ())),
            morphology_tokens=tuple(str(x) for x in raw.get("morphology_tokens", ())),
            substrate_vector=tuple(float(x) for x in raw.get("substrate_vector", (0.5, 0.5, 0.5, 0.5, 0.5))),
            target_inoculation_ml_per_l=float(raw.get("target_inoculation_ml_per_l", 20.0)),
            optimal_temp_c=float(raw.get("optimal_temp_c", 3.0)),
            historical_be_pct=float(raw.get("historical_be_pct", 80.0)),
            contamination_free_streak=int(raw.get("contamination_free_streak", 0)),
            vigor_index=float(raw.get("vigor_index", 0.8)),
            exposure_propensity=float(raw.get("exposure_propensity", 0.5)),
            available_bags=int(raw.get("available_bags", 0)),
            inspection=dict(raw.get("inspection", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "strain_code": self.strain_code,
            "strain_name": self.strain_name,
            "latin_name": self.latin_name,
            "substrates": list(self.substrates),
            "morphology_tokens": list(self.morphology_tokens),
            "substrate_vector": list(self.substrate_vector),
            "target_inoculation_ml_per_l": self.target_inoculation_ml_per_l,
            "optimal_temp_c": self.optimal_temp_c,
            "historical_be_pct": self.historical_be_pct,
            "contamination_free_streak": self.contamination_free_streak,
            "vigor_index": self.vigor_index,
            "exposure_propensity": self.exposure_propensity,
            "available_bags": self.available_bags,
            "inspection": dict(self.inspection),
        }


@dataclass(frozen=True)
class RecallChannelConfig:
    """Calibration and RRF fusion parameters across the three recall channels."""

    calibration_mode: str = "quantile"
    rrf_k: int = 60
    substrate_weight: float = 0.42
    morphology_weight: float = 0.33
    yield_weight: float = 0.25
    top_k: int = 20


@dataclass(frozen=True)
class ChannelMatchScore:
    """Raw, calibrated, and rank diagnostics for one recall channel on a lot."""

    channel_name: str
    raw_score: float
    calibrated_score: float
    rank: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FusedLotCandidate:
    """Recalled liquid spawn lot with three-channel diagnostics and RRF fused score."""

    lot: SpawnLotRecord
    channel_scores: dict[str, ChannelMatchScore]
    rrf_score: float
    fused_rank: int
    raw_logit_estimate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot.lot_id,
            "strain_code": self.lot.strain_code,
            "strain_name": self.lot.strain_name,
            "rrf_score": round(self.rrf_score, 8),
            "fused_rank": self.fused_rank,
            "raw_logit_estimate": round(self.raw_logit_estimate, 6),
            "available_bags": self.lot.available_bags,
            "exposure_propensity": self.lot.exposure_propensity,
            "channels": {k: v.to_dict() for k, v in self.channel_scores.items()},
        }


@dataclass(frozen=True)
class MultiPathRecallReport:
    """Complete multi-channel recall result for a parsed spawn request."""

    request_id: str
    calibration_mode: str
    rrf_k: int
    candidates: tuple[FusedLotCandidate, ...]

    def ordered_lot_ids(self) -> list[str]:
        return [item.lot.lot_id for item in self.candidates]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "calibration_mode": self.calibration_mode,
            "rrf_k": self.rrf_k,
            "candidate_count": len(self.candidates),
            "candidates": [c.to_dict() for c in self.candidates],
        }
