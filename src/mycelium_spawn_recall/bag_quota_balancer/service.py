"""Hamilton largest-remainder allocator preserving exact integer bag conservation."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from mycelium_spawn_recall.mycelium_ips_scorer.contracts import DebiasedLotScore

from .contracts import (
    GrowRoomDemand,
    LotAllocationLine,
    QuotaAllocationError,
    QuotaBalanceReport,
    RoomQuotaPlan,
)


def allocate_hamilton_integers(
    total_units: int,
    weights: Mapping[str, float],
    capacities: Mapping[str, int],
) -> tuple[dict[str, int], dict[str, tuple[float, float]]]:
    """Allocate integer units across keys with water-filling capacity caps and Hamilton remainders."""
    if total_units < 0:
        raise QuotaAllocationError("NEGATIVE_QUOTA_TARGET", "Total units to allocate cannot be negative")

    active_keys = [k for k in sorted(weights) if capacities.get(k, 0) > 0]
    if total_units == 0 or not active_keys:
        return {k: 0 for k in weights}, {k: (0.0, 0.0) for k in weights}

    max_possible = sum(max(0, capacities.get(k, 0)) for k in active_keys)
    target = min(total_units, max_possible)

    alloc: dict[str, int] = {k: 0 for k in weights}
    exact_stats: dict[str, tuple[float, float]] = {k: (0.0, 0.0) for k in weights}
    remaining_cap: dict[str, int] = {k: max(0, capacities.get(k, 0)) for k in active_keys}
    unassigned = target

    while unassigned > 0:
        pool = [k for k in active_keys if remaining_cap[k] > 0]
        if not pool:
            break
        weight_sum = sum(max(0.0, weights.get(k, 0.0)) for k in pool)
        if weight_sum <= 1e-12:
            norm_weights = {k: 1.0 / len(pool) for k in pool}
        else:
            norm_weights = {k: max(0.0, weights.get(k, 0.0)) / weight_sum for k in pool}

        round_floors: dict[str, int] = {}
        round_remainders: dict[str, float] = {}
        capped_overflow = False

        for key in pool:
            exact = unassigned * norm_weights[key]
            cap = remaining_cap[key]
            if exact >= cap:
                alloc[key] += cap
                remaining_cap[key] = 0
                unassigned -= cap
                exact_stats[key] = (exact, 0.0)
                capped_overflow = True
                break
            floored = math.floor(exact)
            round_floors[key] = floored
            round_remainders[key] = exact - floored
            exact_stats[key] = (exact, exact - floored)

        if capped_overflow:
            continue

        allocated_in_round = sum(round_floors.values())
        leftover = unassigned - allocated_in_round
        for key, fl in round_floors.items():
            alloc[key] += fl
            remaining_cap[key] -= fl

        ranked_for_remainder = sorted(
            [k for k in pool if remaining_cap[k] > 0],
            key=lambda k: (-round_remainders.get(k, 0.0), -weights.get(k, 0.0), k),
        )
        for key in ranked_for_remainder:
            if leftover <= 0:
                break
            alloc[key] += 1
            remaining_cap[key] -= 1
            leftover -= 1
        unassigned = leftover

    return alloc, exact_stats


class HamiltonBagQuotaBalancer:
    """Balances substrate bag quotas across grow rooms and eligible scored spawn lots."""

    def allocate(
        self,
        demands: Sequence[GrowRoomDemand],
        scored_lots: Sequence[DebiasedLotScore],
    ) -> QuotaBalanceReport:
        if not demands:
            raise QuotaAllocationError("EMPTY_ROOM_DEMANDS", "At least one grow room demand is required")
        for d in demands:
            if d.requested_bags < 0:
                raise QuotaAllocationError(
                    "NEGATIVE_ROOM_DEMAND", f"Room {d.room_id} requested_bags cannot be negative"
                )

        total_requested = sum(d.requested_bags for d in demands)
        lot_inventory: dict[str, int] = {lot.lot_id: max(0, lot.available_bags) for lot in scored_lots}
        lot_lookup: dict[str, DebiasedLotScore] = {lot.lot_id: lot for lot in scored_lots}
        total_capacity = sum(lot_inventory.values())

        if total_requested == 0 or total_capacity == 0:
            empty_plans = tuple(
                RoomQuotaPlan(
                    room_id=d.room_id,
                    requested_bags=d.requested_bags,
                    allocated_bags=0,
                    unfulfilled_bags=d.requested_bags,
                    lines=(),
                )
                for d in demands
            )
            return QuotaBalanceReport(
                total_requested_bags=total_requested,
                total_available_capacity=total_capacity,
                total_allocated_bags=0,
                unfulfilled_bags=total_requested,
                conservation_verified=True,
                room_plans=empty_plans,
                remaining_lot_inventory=dict(lot_inventory),
            )

        # First apportion global available supply across rooms with Hamilton largest remainder.
        global_supply = min(total_requested, total_capacity)
        room_weights = {d.room_id: max(0.01, float(d.requested_bags) * max(0.01, d.priority_weight)) for d in demands}
        room_caps = {d.room_id: d.requested_bags for d in demands}
        room_targets, _ = allocate_hamilton_integers(global_supply, room_weights, room_caps)

        lot_weights = {lot.lot_id: max(1e-6, lot.debiased_utility) for lot in scored_lots}
        room_plans: list[RoomQuotaPlan] = []
        grand_allocated = 0

        for demand in sorted(demands, key=lambda item: (-item.priority_weight, item.room_id)):
            room_target = room_targets.get(demand.room_id, 0)
            lot_alloc, stats = allocate_hamilton_integers(room_target, lot_weights, lot_inventory)
            lines: list[LotAllocationLine] = []
            room_sum = 0
            for lid in sorted(lot_alloc):
                qty = lot_alloc[lid]
                if qty <= 0:
                    continue
                lot_inventory[lid] -= qty
                room_sum += qty
                exact_q, rem = stats[lid]
                lot_meta = lot_lookup[lid]
                lines.append(
                    LotAllocationLine(
                        room_id=demand.room_id,
                        lot_id=lid,
                        strain_code=lot_meta.strain_code,
                        allocated_bags=qty,
                        utility_weight=lot_meta.debiased_utility,
                        exact_quota=exact_q,
                        remainder=rem,
                    )
                )
            lines.sort(key=lambda item: (-item.allocated_bags, item.lot_id))
            grand_allocated += room_sum
            room_plans.append(
                RoomQuotaPlan(
                    room_id=demand.room_id,
                    requested_bags=demand.requested_bags,
                    allocated_bags=room_sum,
                    unfulfilled_bags=demand.requested_bags - room_sum,
                    lines=tuple(lines),
                )
            )

        room_order = {d.room_id: idx for idx, d in enumerate(demands)}
        room_plans.sort(key=lambda rp: room_order.get(rp.room_id, 0))
        conserved = grand_allocated == min(total_requested, total_capacity) and all(
            v >= 0 for v in lot_inventory.values()
        )
        return QuotaBalanceReport(
            total_requested_bags=total_requested,
            total_available_capacity=total_capacity,
            total_allocated_bags=grand_allocated,
            unfulfilled_bags=total_requested - grand_allocated,
            conservation_verified=conserved,
            room_plans=tuple(room_plans),
            remaining_lot_inventory=dict(lot_inventory),
        )
