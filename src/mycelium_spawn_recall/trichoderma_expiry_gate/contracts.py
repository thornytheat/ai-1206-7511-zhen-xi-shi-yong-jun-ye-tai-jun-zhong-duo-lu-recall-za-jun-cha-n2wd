"""Contracts for green mold inspection, cold-chain thermal limits, and half-open UTC windows."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class GateBlockReason(str, Enum):
    """Enumerated sterile quarantine and cold-chain prohibition codes."""

    TRICHODERMA_CONTAMINATED = "TRICHODERMA_CONTAMINATED"
    SEAL_COMPROMISED = "SEAL_COMPROMISED"
    COLD_CHAIN_EXCURSION = "COLD_CHAIN_EXCURSION"
    COLD_FREEZE_INJURY = "COLD_FREEZE_INJURY"
    SHELF_LIFE_EXPIRED = "SHELF_LIFE_EXPIRED"
    NOT_YET_RELEASED = "NOT_YET_RELEASED"
    OVERLAP_WINDOW_CONFLICT = "OVERLAP_WINDOW_CONFLICT"


class OverlapWindowError(ValueError):
    """Raised when two validity windows for the same spawn lot overlap in UTC."""

    def __init__(self, lot_id: str, first_window: str, second_window: str) -> None:
        self.code = GateBlockReason.OVERLAP_WINDOW_CONFLICT.value
        self.lot_id = lot_id
        self.first_window = first_window
        self.second_window = second_window
        super().__init__(f"{self.code} on {lot_id}: {first_window} overlaps {second_window}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "lot_id": self.lot_id,
            "first_window": self.first_window,
            "second_window": self.second_window,
        }


@dataclass(frozen=True)
class ColdChainWindow:
    """UTC half-open validity interval [valid_from_utc, valid_until_utc)."""

    valid_from_utc: datetime
    valid_until_utc: datetime

    def contains(self, instant_utc: datetime) -> bool:
        return self.valid_from_utc <= instant_utc < self.valid_until_utc

    def overlaps(self, other: "ColdChainWindow") -> bool:
        return max(self.valid_from_utc, other.valid_from_utc) < min(
            self.valid_until_utc, other.valid_until_utc
        )

    def format_iso(self) -> str:
        start_s = self.valid_from_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        end_s = self.valid_until_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return f"[{start_s}, {end_s})"


@dataclass(frozen=True)
class LotInspectionRecord:
    """Laboratory green-mold plate check and cold-chain logger telemetry for one spawn lot."""

    lot_id: str
    strain_code: str
    trichoderma_cfu_ml: float
    plate_spot_count: int
    seal_intact: bool
    min_recorded_temp_c: float
    peak_temp_c: float
    excursion_minutes: int
    valid_from_utc: str
    valid_until_utc: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LotInspectionRecord":
        return cls(
            lot_id=str(raw["lot_id"]),
            strain_code=str(raw.get("strain_code", "")),
            trichoderma_cfu_ml=float(raw.get("trichoderma_cfu_ml", 0.0)),
            plate_spot_count=int(raw.get("plate_spot_count", 0)),
            seal_intact=bool(raw.get("seal_intact", True)),
            min_recorded_temp_c=float(raw.get("min_recorded_temp_c", 2.0)),
            peak_temp_c=float(raw.get("peak_temp_c", 3.5)),
            excursion_minutes=int(raw.get("excursion_minutes", 0)),
            valid_from_utc=str(raw["valid_from_utc"]),
            valid_until_utc=str(raw["valid_until_utc"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SterileGateConfig:
    """Active sterile thresholds bound to a policy config_hash."""

    config_hash: str = "default-sterile-gate"
    max_trichoderma_cfu_ml: float = 5.0
    max_plate_spots: int = 0
    require_intact_seal: bool = True
    min_cold_temp_c: float = 0.5
    max_cold_temp_c: float = 6.0
    max_excursion_minutes: int = 45

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProhibitionInterceptTicket:
    """Quarantine and prohibition order generated for an unsafe spawn lot."""

    ticket_id: str
    lot_id: str
    strain_code: str
    reasons: tuple[GateBlockReason, ...]
    check_time_utc: str
    window_iso: str
    evidence: dict[str, Any]
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "lot_id": self.lot_id,
            "strain_code": self.strain_code,
            "reasons": [r.value for r in self.reasons],
            "check_time_utc": self.check_time_utc,
            "window_iso": self.window_iso,
            "evidence": dict(self.evidence),
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class GatedLotDecision:
    """Per-lot sterile pass/block verdict with optional prohibition ticket."""

    lot_id: str
    allowed: bool
    reasons: tuple[GateBlockReason, ...]
    window_iso: str
    ticket: ProhibitionInterceptTicket | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "allowed": self.allowed,
            "reasons": [r.value for r in self.reasons],
            "window_iso": self.window_iso,
            "ticket": self.ticket.to_dict() if self.ticket else None,
        }


@dataclass(frozen=True)
class SterileGateSummary:
    """Batch sterile screening output separating clean pool from blocked lots."""

    config_hash: str
    check_time_utc: str
    allowed_lot_ids: tuple[str, ...]
    blocked_lot_ids: tuple[str, ...]
    decisions: tuple[GatedLotDecision, ...]
    intercept_tickets: tuple[ProhibitionInterceptTicket, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "check_time_utc": self.check_time_utc,
            "allowed_count": len(self.allowed_lot_ids),
            "blocked_count": len(self.blocked_lot_ids),
            "allowed_lot_ids": list(self.allowed_lot_ids),
            "blocked_lot_ids": list(self.blocked_lot_ids),
            "intercept_tickets": [t.to_dict() for t in self.intercept_tickets],
            "decisions": [d.to_dict() for d in self.decisions],
            "cache_hit": self.cache_hit,
        }
