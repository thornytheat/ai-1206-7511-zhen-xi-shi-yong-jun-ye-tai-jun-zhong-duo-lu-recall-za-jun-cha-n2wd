"""Public facade for Hamilton largest-remainder substrate bag quota allocation."""

from .contracts import (
    GrowRoomDemand,
    LotAllocationLine,
    QuotaAllocationError,
    QuotaBalanceReport,
    RoomQuotaPlan,
)
from .service import HamiltonBagQuotaBalancer, allocate_hamilton_integers

__all__ = [
    "GrowRoomDemand",
    "HamiltonBagQuotaBalancer",
    "LotAllocationLine",
    "QuotaAllocationError",
    "QuotaBalanceReport",
    "RoomQuotaPlan",
    "allocate_hamilton_integers",
]
