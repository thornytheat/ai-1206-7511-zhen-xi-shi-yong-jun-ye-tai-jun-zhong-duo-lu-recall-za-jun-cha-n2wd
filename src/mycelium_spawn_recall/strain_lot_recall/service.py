"""Three-channel heterogeneous liquid spawn retrieval with quantile/Z-score calibration and RRF."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from mycelium_spawn_recall.spawn_req_parser.contracts import ParsedSpawnQuery

from .contracts import (
    ChannelMatchScore,
    FusedLotCandidate,
    MultiPathRecallReport,
    RecallChannelConfig,
    SpawnLotRecord,
)

SUBSTRATE_PROFILES: dict[str, tuple[float, float, float, float, float]] = {
    "木屑": (0.90, 0.72, 0.55, 0.85, 0.45),
    "栎木屑": (0.86, 0.64, 0.48, 0.90, 0.55),
    "栗木屑": (0.85, 0.70, 0.56, 0.78, 0.48),
    "麦麸": (0.82, 0.76, 0.65, 0.80, 0.52),
    "棉籽壳": (0.84, 0.75, 0.60, 0.78, 0.46),
    "玉米芯": (0.80, 0.80, 0.54, 0.75, 0.44),
    "米糠": (0.78, 0.79, 0.58, 0.74, 0.48),
    "腐殖土": (0.62, 0.92, 0.86, 0.72, 0.74),
    "麦粒": (0.65, 0.90, 0.84, 0.70, 0.72),
    "大米": (0.36, 0.50, 0.91, 0.52, 0.87),
    "蚕蛹粉": (0.34, 0.47, 0.93, 0.50, 0.89),
}


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    dim = min(len(vec_a), len(vec_b))
    if dim == 0:
        return 0.0
    dot = sum(vec_a[i] * vec_b[i] for i in range(dim))
    norm_a = math.sqrt(sum(vec_a[i] * vec_a[i] for i in range(dim)))
    norm_b = math.sqrt(sum(vec_b[i] * vec_b[i] for i in range(dim)))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def calibrate_channel_scores(
    raw_scores: Mapping[str, float],
    mode: str = "quantile",
) -> dict[str, tuple[float, int]]:
    """Calibrate heterogeneous channel scores and assign deterministic 1-based ranks."""
    if not raw_scores:
        return {}
    ordered = sorted(raw_scores.items(), key=lambda kv: (-kv[1], kv[0]))
    n = len(ordered)
    values = [v for _, v in ordered]
    mean = sum(values) / n
    variance = sum((v - mean) ** 2 for v in values) / n
    std = math.sqrt(variance)

    calibrated: dict[str, tuple[float, int]] = {}
    for rank_idx, (lot_id, raw_val) in enumerate(ordered, start=1):
        quantile_val = 1.0 if n == 1 else (n - rank_idx) / (n - 1)
        if std <= 1e-12:
            z_val = 0.0
        else:
            z_val = (raw_val - mean) / std
        z_sigmoid = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z_val))))
        if mode == "zscore":
            cal = z_val
        elif mode == "hybrid":
            cal = 0.55 * quantile_val + 0.45 * z_sigmoid
        else:
            cal = quantile_val
        calibrated[lot_id] = (round(cal, 8), rank_idx)
    return calibrated


def fuse_with_rrf(
    channel_maps: Mapping[str, Mapping[str, float]],
    channel_weights: Mapping[str, float],
    calibration_mode: str = "quantile",
    rrf_k: int = 60,
) -> list[tuple[str, float, dict[str, ChannelMatchScore]]]:
    """Calibrate each channel independently and fuse with weighted Reciprocal Rank Fusion."""
    lot_ids = sorted({lid for scores in channel_maps.values() for lid in scores})
    if not lot_ids:
        return []

    calibrated_by_channel: dict[str, dict[str, tuple[float, int]]] = {}
    for ch_name, raw_map in channel_maps.items():
        full_raw = {lid: float(raw_map.get(lid, 0.0)) for lid in lot_ids}
        calibrated_by_channel[ch_name] = calibrate_channel_scores(full_raw, mode=calibration_mode)

    total_w = sum(max(0.0, channel_weights.get(ch, 0.0)) for ch in channel_maps) or 1.0
    fused_rows: list[tuple[str, float, dict[str, ChannelMatchScore]]] = []
    for lid in lot_ids:
        rrf_sum = 0.0
        details: dict[str, ChannelMatchScore] = {}
        for ch_name, raw_map in channel_maps.items():
            cal_score, rank = calibrated_by_channel[ch_name][lid]
            weight = max(0.0, channel_weights.get(ch_name, 0.0)) / total_w
            rrf_sum += weight / (rrf_k + rank)
            details[ch_name] = ChannelMatchScore(
                channel_name=ch_name,
                raw_score=float(raw_map.get(lid, 0.0)),
                calibrated_score=cal_score,
                rank=rank,
            )
        fused_rows.append((lid, rrf_sum, details))
    fused_rows.sort(key=lambda item: (-item[1], item[0]))
    return fused_rows


class MultiChannelLotRetriever:
    """Runs substrate dense, morphology sparse, and fruiting yield channels and fuses via RRF."""

    def __init__(self, lots: Sequence[SpawnLotRecord], config: RecallChannelConfig | None = None) -> None:
        self._lots = {lot.lot_id: lot for lot in lots}
        self._config = config or RecallChannelConfig()

    @property
    def lots(self) -> tuple[SpawnLotRecord, ...]:
        return tuple(self._lots.values())

    def recall(
        self,
        query: ParsedSpawnQuery,
        channel_multipliers: Mapping[str, float] | None = None,
    ) -> MultiPathRecallReport:
        if not self._lots:
            return MultiPathRecallReport(
                request_id=query.request_id,
                calibration_mode=self._config.calibration_mode,
                rrf_k=self._config.rrf_k,
                candidates=(),
            )
        mult = dict(channel_multipliers or {})
        dense_raw = self._score_substrate_dense(query)
        sparse_raw = self._score_morphology_sparse(query)
        yield_raw = self._score_fruiting_yield_hist(query)

        scaled_channels = {
            "substrate_dense": {k: v * float(mult.get("substrate_dense", 1.0)) for k, v in dense_raw.items()},
            "morphology_sparse": {k: v * float(mult.get("morphology_sparse", 1.0)) for k, v in sparse_raw.items()},
            "fruiting_yield_hist": {k: v * float(mult.get("fruiting_yield_hist", 1.0)) for k, v in yield_raw.items()},
        }
        weights = {
            "substrate_dense": self._config.substrate_weight,
            "morphology_sparse": self._config.morphology_weight,
            "fruiting_yield_hist": self._config.yield_weight,
        }
        fused = fuse_with_rrf(
            scaled_channels,
            channel_weights=weights,
            calibration_mode=self._config.calibration_mode,
            rrf_k=self._config.rrf_k,
        )

        candidates: list[FusedLotCandidate] = []
        for idx, (lid, rrf_val, ch_details) in enumerate(fused[: self._config.top_k], start=1):
            lot = self._lots[lid]
            cal_blend = (
                weights["substrate_dense"] * ch_details["substrate_dense"].calibrated_score
                + weights["morphology_sparse"] * ch_details["morphology_sparse"].calibrated_score
                + weights["fruiting_yield_hist"] * ch_details["fruiting_yield_hist"].calibrated_score
            )
            if query.strain_code and lot.strain_code != query.strain_code:
                logit_est = -3.2 + 2.0 * cal_blend
            else:
                logit_est = -0.8 + 4.8 * cal_blend
            candidates.append(
                FusedLotCandidate(
                    lot=lot,
                    channel_scores=ch_details,
                    rrf_score=rrf_val,
                    fused_rank=idx,
                    raw_logit_estimate=logit_est,
                )
            )
        return MultiPathRecallReport(
            request_id=query.request_id,
            calibration_mode=self._config.calibration_mode,
            rrf_k=self._config.rrf_k,
            candidates=tuple(candidates),
        )

    def _query_substrate_vector(self, query: ParsedSpawnQuery) -> tuple[float, float, float, float, float]:
        if not query.substrates:
            return (0.72, 0.72, 0.65, 0.72, 0.60)
        acc = [0.0, 0.0, 0.0, 0.0, 0.0]
        total_w = 0.0
        for pref in query.substrates:
            vec = SUBSTRATE_PROFILES.get(pref.substrate_name, (0.70, 0.70, 0.65, 0.70, 0.55))
            for i in range(5):
                acc[i] += vec[i] * pref.weight
            total_w += pref.weight
        return tuple(v / max(total_w, 1e-9) for v in acc)  # type: ignore[return-value]

    def _score_substrate_dense(self, query: ParsedSpawnQuery) -> dict[str, float]:
        q_vec = self._query_substrate_vector(query)
        q_subs = {pref.substrate_name for pref in query.substrates}
        scores: dict[str, float] = {}
        for lid, lot in self._lots.items():
            cos_sim = _cosine_similarity(q_vec, lot.substrate_vector)
            temp_fit = math.exp(-abs(query.target_temp_c - lot.optimal_temp_c) / 4.0)
            inoc_fit = math.exp(-abs(query.inoculation_ml_per_l - lot.target_inoculation_ml_per_l) / 25.0)
            sub_overlap = (
                len(q_subs & set(lot.substrates)) / max(len(q_subs), 1)
                if q_subs
                else 0.5
            )
            scores[lid] = round(0.50 * cos_sim + 0.25 * sub_overlap + 0.15 * temp_fit + 0.10 * inoc_fit, 6)
        return scores

    def _score_morphology_sparse(self, query: ParsedSpawnQuery) -> dict[str, float]:
        q_tokens = {tok.upper() if tok.isascii() else tok for tok in query.query_tokens}
        doc_count = max(len(self._lots), 1)
        doc_freq: dict[str, int] = {}
        lot_terms: dict[str, set[str]] = {}
        for lid, lot in self._lots.items():
            terms = {
                *(t.upper() if t.isascii() else t for t in lot.morphology_tokens),
                *(s for s in lot.substrates),
                lot.strain_code.upper(),
                lot.strain_name,
            }
            lot_terms[lid] = terms
            for term in terms:
                doc_freq[term] = doc_freq.get(term, 0) + 1

        scores: dict[str, float] = {}
        for lid, lot in self._lots.items():
            terms = lot_terms[lid]
            bm25 = 0.0
            for q_tok in q_tokens:
                if q_tok in terms:
                    df = doc_freq.get(q_tok, 1)
                    idf = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))
                    bm25 += idf * 1.4
            if query.strain_code and lot.strain_code == query.strain_code:
                bm25 += 2.2
            scores[lid] = round(bm25, 6)
        return scores

    def _score_fruiting_yield_hist(self, query: ParsedSpawnQuery) -> dict[str, float]:
        scores: dict[str, float] = {}
        for lid, lot in self._lots.items():
            be_norm = max(0.0, min(1.0, lot.historical_be_pct / 100.0))
            streak_norm = math.log1p(max(0, lot.contamination_free_streak)) / math.log1p(30)
            strain_prior = 0.20 if (query.strain_code and lot.strain_code == query.strain_code) else 0.0
            scores[lid] = round(0.45 * be_norm + 0.35 * lot.vigor_index + 0.20 * streak_norm + strain_prior, 6)
        return scores

    def verify_scale_invariance(self, query: ParsedSpawnQuery, channel_name: str, factor: float = 100.0) -> bool:
        """Confirm scaling one channel by a large positive constant preserves fused ranking order."""
        baseline = self.recall(query).ordered_lot_ids()
        scaled = self.recall(query, channel_multipliers={channel_name: factor}).ordered_lot_ids()
        return baseline == scaled
