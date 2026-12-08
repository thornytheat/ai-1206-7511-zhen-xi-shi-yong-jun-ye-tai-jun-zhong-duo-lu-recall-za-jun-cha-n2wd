"""Trichoderma green mold screening and UTC half-open cold-chain expiry gate."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import threading
from typing import Sequence

from .contracts import (
    ColdChainWindow,
    GateBlockReason,
    GatedLotDecision,
    LotInspectionRecord,
    OverlapWindowError,
    ProhibitionInterceptTicket,
    SterileGateConfig,
    SterileGateSummary,
)


def normalize_utc_timestamp(ts_raw: str | datetime) -> datetime:
    """Parse an ISO-8601 string or datetime and normalize strictly to UTC."""
    if isinstance(ts_raw, datetime):
        dt = ts_raw
    elif isinstance(ts_raw, str):
        cleaned = ts_raw.strip()
        if not cleaned:
            raise ValueError("Empty timestamp string cannot be normalized to UTC")
        if cleaned.endswith("Z") or cleaned.endswith("z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
    else:
        raise TypeError(f"Unsupported timestamp type: {type(ts_raw).__name__}")

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def build_half_open_window(start_raw: str | datetime, end_raw: str | datetime) -> ColdChainWindow:
    """Construct and validate a half-open [start_utc, end_utc) interval."""
    start_utc = normalize_utc_timestamp(start_raw)
    end_utc = normalize_utc_timestamp(end_raw)
    if end_utc <= start_utc:
        raise ValueError(
            f"Half-open window must satisfy start < end, got {start_utc.isoformat()} >= {end_utc.isoformat()}"
        )
    return ColdChainWindow(valid_from_utc=start_utc, valid_until_utc=end_utc)


class TrichodermaAndThermalGate:
    """Enforces sterile mold thresholds, thermal bounds, and config_hash-bound caching."""

    def __init__(self, config: SterileGateConfig | None = None) -> None:
        self._config = config or SterileGateConfig()
        self._lock = threading.RLock()
        self._cache: dict[tuple[str, str], SterileGateSummary] = {}
        self.cache_invalidations = 0

    @property
    def config(self) -> SterileGateConfig:
        with self._lock:
            return self._config

    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def invalidate_cache(self, new_config: SterileGateConfig | None = None) -> None:
        """Clear cached sterile verdicts and optionally install refreshed policy bounds."""
        with self._lock:
            self._cache.clear()
            self.cache_invalidations += 1
            if new_config is not None:
                self._config = new_config

    def detect_window_overlaps(
        self,
        records: Sequence[LotInspectionRecord],
        raise_on_overlap: bool = False,
    ) -> dict[str, list[tuple[ColdChainWindow, ColdChainWindow]]]:
        """Group inspection windows by lot_id and flag any half-open UTC overlap."""
        grouped: dict[str, list[ColdChainWindow]] = {}
        for rec in records:
            win = build_half_open_window(rec.valid_from_utc, rec.valid_until_utc)
            grouped.setdefault(rec.lot_id, []).append(win)

        overlaps: dict[str, list[tuple[ColdChainWindow, ColdChainWindow]]] = {}
        for lot_id, windows in grouped.items():
            ordered = sorted(windows, key=lambda w: (w.valid_from_utc, w.valid_until_utc))
            for idx in range(len(ordered) - 1):
                cur = ordered[idx]
                nxt = ordered[idx + 1]
                if cur.overlaps(nxt):
                    if raise_on_overlap:
                        raise OverlapWindowError(lot_id, cur.format_iso(), nxt.format_iso())
                    overlaps.setdefault(lot_id, []).append((cur, nxt))
        return overlaps

    def screen_lots(
        self,
        records: Sequence[LotInspectionRecord],
        check_time_utc: str | datetime,
        strict_overlap: bool = False,
    ) -> SterileGateSummary:
        """Screen lot inspection records against green-mold, cold-chain, and half-open windows."""
        eval_utc = normalize_utc_timestamp(check_time_utc)
        eval_iso = eval_utc.isoformat().replace("+00:00", "Z")
        with self._lock:
            cfg = self._config
            digest_payload = json.dumps(
                [r.to_dict() for r in records] + [eval_iso, strict_overlap],
                sort_keys=True,
                ensure_ascii=False,
            )
            batch_key = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()
            cache_key = (cfg.config_hash, batch_key)
            cached = self._cache.get(cache_key)
            if cached is not None:
                return SterileGateSummary(
                    config_hash=cached.config_hash,
                    check_time_utc=cached.check_time_utc,
                    allowed_lot_ids=cached.allowed_lot_ids,
                    blocked_lot_ids=cached.blocked_lot_ids,
                    decisions=cached.decisions,
                    intercept_tickets=cached.intercept_tickets,
                    cache_hit=True,
                )

        overlaps = self.detect_window_overlaps(records, raise_on_overlap=strict_overlap)
        decisions: list[GatedLotDecision] = []
        tickets: list[ProhibitionInterceptTicket] = []
        allowed_ids: list[str] = []
        blocked_ids: list[str] = []

        for rec in records:
            decision = self._evaluate_single(rec, eval_utc, eval_iso, cfg, rec.lot_id in overlaps)
            decisions.append(decision)
            if decision.allowed:
                allowed_ids.append(rec.lot_id)
            else:
                blocked_ids.append(rec.lot_id)
                if decision.ticket is not None:
                    tickets.append(decision.ticket)

        summary = SterileGateSummary(
            config_hash=cfg.config_hash,
            check_time_utc=eval_iso,
            allowed_lot_ids=tuple(allowed_ids),
            blocked_lot_ids=tuple(blocked_ids),
            decisions=tuple(decisions),
            intercept_tickets=tuple(tickets),
            cache_hit=False,
        )
        with self._lock:
            if self._config.config_hash == cfg.config_hash:
                self._cache[(cfg.config_hash, batch_key)] = summary
        return summary

    def _evaluate_single(
        self,
        rec: LotInspectionRecord,
        eval_utc: datetime,
        eval_iso: str,
        cfg: SterileGateConfig,
        has_overlap: bool,
    ) -> GatedLotDecision:
        window = build_half_open_window(rec.valid_from_utc, rec.valid_until_utc)
        reasons: list[GateBlockReason] = []

        if has_overlap:
            reasons.append(GateBlockReason.OVERLAP_WINDOW_CONFLICT)
        if eval_utc < window.valid_from_utc:
            reasons.append(GateBlockReason.NOT_YET_RELEASED)
        elif eval_utc >= window.valid_until_utc:
            reasons.append(GateBlockReason.SHELF_LIFE_EXPIRED)

        if rec.trichoderma_cfu_ml > cfg.max_trichoderma_cfu_ml or rec.plate_spot_count > cfg.max_plate_spots:
            reasons.append(GateBlockReason.TRICHODERMA_CONTAMINATED)
        if cfg.require_intact_seal and not rec.seal_intact:
            reasons.append(GateBlockReason.SEAL_COMPROMISED)
        if rec.min_recorded_temp_c < cfg.min_cold_temp_c:
            reasons.append(GateBlockReason.COLD_FREEZE_INJURY)
        if rec.peak_temp_c > cfg.max_cold_temp_c or rec.excursion_minutes > cfg.max_excursion_minutes:
            reasons.append(GateBlockReason.COLD_CHAIN_EXCURSION)

        if not reasons:
            return GatedLotDecision(
                lot_id=rec.lot_id,
                allowed=True,
                reasons=(),
                window_iso=window.format_iso(),
                ticket=None,
            )

        ticket_seed = f"{rec.lot_id}:{eval_iso}:{cfg.config_hash}:{','.join(r.value for r in reasons)}"
        ticket_id = "BAN-" + hashlib.sha256(ticket_seed.encode("utf-8")).hexdigest()[:12].upper()
        ticket = ProhibitionInterceptTicket(
            ticket_id=ticket_id,
            lot_id=rec.lot_id,
            strain_code=rec.strain_code,
            reasons=tuple(reasons),
            check_time_utc=eval_iso,
            window_iso=window.format_iso(),
            evidence={
                "trichoderma_cfu_ml": rec.trichoderma_cfu_ml,
                "max_trichoderma_cfu_ml": cfg.max_trichoderma_cfu_ml,
                "plate_spot_count": rec.plate_spot_count,
                "seal_intact": rec.seal_intact,
                "min_recorded_temp_c": rec.min_recorded_temp_c,
                "peak_temp_c": rec.peak_temp_c,
                "excursion_minutes": rec.excursion_minutes,
                "allowed_temp_range_c": [cfg.min_cold_temp_c, cfg.max_cold_temp_c],
            },
            config_hash=cfg.config_hash,
        )
        return GatedLotDecision(
            lot_id=rec.lot_id,
            allowed=False,
            reasons=tuple(reasons),
            window_iso=window.format_iso(),
            ticket=ticket,
        )
