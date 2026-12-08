"""Public facade for IPS propensity debiasing, stable softmax, and Helmholtz OOD rejection."""

from .contracts import (
    CalibrationDiagnostics,
    DebiasedLotScore,
    IpsScorerConfig,
    ScorerCandidateInput,
    ScorerReport,
)
from .service import (
    MyceliumPropensityScorer,
    compute_ece,
    decimal_oracle_logsumexp,
    decimal_oracle_softmax,
    helmholtz_free_energy,
    stable_logsumexp,
    stable_softmax,
)

__all__ = [
    "CalibrationDiagnostics",
    "DebiasedLotScore",
    "IpsScorerConfig",
    "MyceliumPropensityScorer",
    "ScorerCandidateInput",
    "ScorerReport",
    "compute_ece",
    "decimal_oracle_logsumexp",
    "decimal_oracle_softmax",
    "helmholtz_free_energy",
    "stable_logsumexp",
    "stable_softmax",
]
