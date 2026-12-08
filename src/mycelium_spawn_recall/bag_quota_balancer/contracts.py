"""Contracts for capacity-constrained Hamilton bag quota allocation across grow rooms."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class QuotaAllocationError(ValueError):
    """Raised when grow-room quota inputs violate structural preconditions."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, Any]:
        return {"error_code": self.code, "message": self.message}


@dataclass(frozen=True)
class GrowRoomDemand:
    """Cultivation room demand for liquid spawn inoculation bags."""

    room_id: str
    requested_bags: int
    priority_weight: float = 1.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "GrowRoomDemand":
        return cls(
            room_id=str(raw["room_id"]),
            requested_bags=int(raw["requested_bags"]),
            priority_weight=float(raw.get("priority_weight", 1.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LotAllocationLine:
    """Integer substrate bag allocation assigned from one spawn lot to one room."""

    room_id: str
    lot_id: str
    strain_code: str
    allocated_bags: int
    utility_weight: float
    exact_quota: float
    remainder: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "lot_id": self.lot_id,
            "strain_code": self.strain_code,
            "allocated_bags": self.allocated_bags,
            "utility_weight": round(self.utility_weight, 6),
            "exact_quota": round(self.exact_quota, 6),
            "remainder": round(self.remainder, 6),
        }


@dataclass(frozen=True)
class RoomQuotaPlan:
    """Summary of allocations fulfilled for a single grow room."""

    room_id: str
    requested_bags: int
    allocated_bags: int
    unfulfilled_bags: int
    lines: tuple[LotAllocationLine, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "requested_bags": self.requested_bags,
            "allocated_bags": self.allocated_bags,
            "unfulfilled_bags": self.unfulfilled_bags,
            "lines": [line.to_dict() for line in self.lines],
        }


@dataclass(frozen=True)
class QuotaBalanceReport:
    """Global bag conservation report across all rooms and eligible lots."""

    total_requested_bags: int
    total_available_capacity: int
    total_allocated_bags: int
    unfulfilled_bags: int
    conservation_verified: bool
    room_plans: tuple[RoomQuotaPlan, ...]
    remaining_lot_inventory: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_requested_bags": self.total_requested_bags,
            "total_available_capacity": self.total_available_capacity,
            "total_allocated_bags": self.total_allocated_bags,
            "unfulfilled_bags": self.unfulfilled_bags,
            "conservation_verified": self.conservation_verified,
            "room_plans": [rp.to_dict() for rp in self.room_plans],
            "remaining_lot_inventory": dict(self.remaining_lot_inventory),
        }
