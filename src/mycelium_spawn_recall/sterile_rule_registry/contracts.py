"""Contracts for sterile rule versioning, optimistic locking, and cache invalidation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class StaleVersionConflictError(RuntimeError):
    """Raised when rule publish or rollback carries an outdated expected_version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.code = "STALE_VERSION_CONFLICT"
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"{self.code}: expected_version={expected_version}, active_version={actual_version}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "expected_version": self.expected_version,
            "actual_version": self.actual_version,
        }


class RuleValidationError(ValueError):
    """Raised when a sterile policy payload violates physical or numerical invariants."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, Any]:
        return {"error_code": self.code, "message": self.message}


@dataclass(frozen=True)
class SterilePolicyPayload:
    """Complete parameter set governing sterile gating, recall weights, and OOD scoring."""

    policy_name: str
    version_tag: str
    max_trichoderma_cfu_ml: float
    max_plate_spots: int
    require_intact_seal: bool
    min_cold_temp_c: float
    max_cold_temp_c: float
    max_excursion_minutes: int
    calibration_mode: str
    rrf_k: int
    channel_weights: dict[str, float]
    softmax_temperature: float
    min_propensity_clip: float
    ood_energy_threshold: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SterilePolicyPayload":
        return cls(
            policy_name=str(raw.get("policy_name", "rare-edible-fungi-sterile")),
            version_tag=str(raw.get("version_tag", "v1")),
            max_trichoderma_cfu_ml=float(raw.get("max_trichoderma_cfu_ml", 5.0)),
            max_plate_spots=int(raw.get("max_plate_spots", 0)),
            require_intact_seal=bool(raw.get("require_intact_seal", True)),
            min_cold_temp_c=float(raw.get("min_cold_temp_c", 0.5)),
            max_cold_temp_c=float(raw.get("max_cold_temp_c", 6.0)),
            max_excursion_minutes=int(raw.get("max_excursion_minutes", 45)),
            calibration_mode=str(raw.get("calibration_mode", "quantile")),
            rrf_k=int(raw.get("rrf_k", 60)),
            channel_weights={str(k): float(v) for k, v in dict(raw.get("channel_weights", {})).items()},
            softmax_temperature=float(raw.get("softmax_temperature", 1.25)),
            min_propensity_clip=float(raw.get("min_propensity_clip", 0.08)),
            ood_energy_threshold=float(raw.get("ood_energy_threshold", -0.35)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SterilePolicyVersion:
    """Persisted sterile policy revision row with config_hash and monotonic version_seq."""

    version_seq: int
    status: str
    config_hash: str
    policy: SterilePolicyPayload
    authored_by: str
    change_note: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_seq": self.version_seq,
            "status": self.status,
            "config_hash": self.config_hash,
            "policy": self.policy.to_dict(),
            "authored_by": self.authored_by,
            "change_note": self.change_note,
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class RulePublishRequest:
    """Optimistic-locked sterile policy publish request."""

    expected_version: int
    policy: SterilePolicyPayload
    authored_by: str = "qa-operator"
    change_note: str = "policy update"


@dataclass(frozen=True)
class RuleRollbackRequest:
    """Optimistic-locked rollback request targeting a prior policy revision."""

    expected_version: int
    target_version: int
    authored_by: str = "qa-operator"
    change_note: str = "rollback to prior sterile revision"


@dataclass(frozen=True)
class CacheInvalidationEvent:
    """Audit record emitted whenever rule state updates invalidate downstream caches."""

    new_version_seq: int
    new_config_hash: str
    invalidated_components: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "new_version_seq": self.new_version_seq,
            "new_config_hash": self.new_config_hash,
            "invalidated_components": list(self.invalidated_components),
        }
