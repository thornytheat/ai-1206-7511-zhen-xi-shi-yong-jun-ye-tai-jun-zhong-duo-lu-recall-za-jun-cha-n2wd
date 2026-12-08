"""IPS exposure debiasing, +/-500 shifted LogSumExp/Softmax, and Helmholtz OOD rejection."""

from __future__ import annotations

from decimal import Decimal, localcontext
import hashlib
import json
import math
import threading
from typing import Sequence

from .contracts import (
    CalibrationDiagnostics,
    DebiasedLotScore,
    IpsScorerConfig,
    ScorerCandidateInput,
    ScorerReport,
)


def stable_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute log(sum(exp(x / T))) using max-shift stabilization for extreme logits."""
    if not logits:
        raise ValueError("logits must be non-empty for stable_logsumexp")
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    scaled = [float(x) / temperature for x in logits]
    peak = max(scaled)
    if math.isinf(peak):
        return peak
    summed = sum(math.exp(val - peak) for val in scaled)
    return peak + math.log(summed)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute numerically stable temperature-scaled Softmax probabilities."""
    if not logits:
        return []
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    scaled = [float(x) / temperature for x in logits]
    peak = max(scaled)
    exps = [math.exp(val - peak) for val in scaled]
    denom = sum(exps)
    if denom <= 0.0:
        return [1.0 / len(logits)] * len(logits)
    return [val / denom for val in exps]


def decimal_oracle_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> Decimal:
    """High-precision 50-digit Decimal oracle for LogSumExp verification."""
    if not logits:
        raise ValueError("logits must be non-empty")
    with localcontext() as ctx:
        ctx.prec = 50
        t_dec = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / t_dec for x in logits]
        peak = max(scaled)
        shifted_sum = sum((val - peak).exp() for val in scaled)
        return peak + shifted_sum.ln()


def decimal_oracle_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[Decimal]:
    """High-precision 50-digit Decimal oracle for Softmax verification."""
    if not logits:
        return []
    with localcontext() as ctx:
        ctx.prec = 50
        t_dec = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / t_dec for x in logits]
        peak = max(scaled)
        exps = [(val - peak).exp() for val in scaled]
        denom = sum(exps)
        return [val / denom for val in exps]


def helmholtz_free_energy(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute Helmholtz free energy F(x) = -T * log(sum(exp(logit / T)))."""
    return -temperature * stable_logsumexp(logits, temperature=temperature)


def compute_ece(
    confidences: Sequence[float],
    outcomes: Sequence[int],
    num_bins: int = 5,
) -> float:
    """Compute Expected Calibration Error across uniform probability bins."""
    if not confidences or len(confidences) != len(outcomes):
        return 0.0
    total = len(confidences)
    ece = 0.0
    for bin_idx in range(num_bins):
        low = bin_idx / num_bins
        high = (bin_idx + 1) / num_bins
        members = [
            (conf, y)
            for conf, y in zip(confidences, outcomes)
            if (low <= conf < high) or (bin_idx == num_bins - 1 and conf == 1.0)
        ]
        if not members:
            continue
        avg_conf = sum(c for c, _ in members) / len(members)
        avg_acc = sum(y for _, y in members) / len(members)
        ece += (len(members) / total) * abs(avg_acc - avg_conf)
    return round(ece, 8)


class MyceliumPropensityScorer:
    """Scores gated spawn lots with IPS debiasing, stable softmax, and Helmholtz OOD check."""

    def __init__(self, config: IpsScorerConfig | None = None) -> None:
        self._config = config or IpsScorerConfig()
        self._lock = threading.RLock()
        self._cache: dict[tuple[str, str], ScorerReport] = {}
        self.cache_invalidations = 0

    @property
    def config(self) -> IpsScorerConfig:
        with self._lock:
            return self._config

    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def invalidate_cache(self, new_config: IpsScorerConfig | None = None) -> None:
        with self._lock:
            self._cache.clear()
            self.cache_invalidations += 1
            if new_config is not None:
                self._config = new_config

    def score_candidates(
        self,
        candidates: Sequence[ScorerCandidateInput],
        observed_labels: Sequence[int] | None = None,
    ) -> ScorerReport:
        with self._lock:
            cfg = self._config
            key_payload = json.dumps(
                {
                    "candidates": [c.to_dict() for c in candidates],
                    "labels": list(observed_labels) if observed_labels is not None else None,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            batch_hash = hashlib.sha256(key_payload.encode("utf-8")).hexdigest()
            cached = self._cache.get((cfg.config_hash, batch_hash))
            if cached is not None:
                return ScorerReport(
                    config_hash=cached.config_hash,
                    diagnostics=cached.diagnostics,
                    scored_lots=cached.scored_lots,
                    cache_hit=True,
                )

        if not candidates:
            empty_diag = CalibrationDiagnostics(
                logsumexp_value=0.0,
                helmholtz_free_energy=0.0,
                ood_rejected=True,
                ood_reason="OOD_REJECTED:EMPTY_CANDIDATE_POOL",
                ece=None,
            )
            return ScorerReport(config_hash=cfg.config_hash, diagnostics=empty_diag, scored_lots=(), cache_hit=False)

        logits = [c.raw_logit for c in candidates]
        lse_val = stable_logsumexp(logits, temperature=cfg.temperature)
        probs = stable_softmax(logits, temperature=cfg.temperature)
        free_energy = -cfg.temperature * lse_val
        ood_rejected = free_energy > cfg.ood_energy_threshold
        ood_reason = (
            f"OOD_REJECTED:free_energy={free_energy:.4f}>{cfg.ood_energy_threshold:.4f}"
            if ood_rejected
            else None
        )

        raw_ips = [1.0 / max(c.exposure_propensity, cfg.min_propensity_clip) for c in candidates]
        if cfg.use_snips:
            ips_sum = sum(raw_ips) or 1.0
            norm_ips = [w * len(raw_ips) / ips_sum for w in raw_ips]
        else:
            norm_ips = raw_ips

        scored: list[DebiasedLotScore] = []
        for cand, prob, ips_w in zip(candidates, probs, norm_ips):
            utility = prob * ips_w
            scored.append(
                DebiasedLotScore(
                    lot_id=cand.lot_id,
                    strain_code=cand.strain_code,
                    raw_logit=cand.raw_logit,
                    ips_weight=ips_w,
                    calibrated_prob=prob,
                    debiased_utility=utility,
                    available_bags=cand.available_bags,
                )
            )
        scored.sort(key=lambda item: (-item.debiased_utility, item.lot_id))

        ece_val = None
        if observed_labels is not None and len(observed_labels) == len(probs):
            ece_val = compute_ece(probs, observed_labels, num_bins=cfg.ece_bins)

        diag = CalibrationDiagnostics(
            logsumexp_value=round(lse_val, 8),
            helmholtz_free_energy=round(free_energy, 8),
            ood_rejected=ood_rejected,
            ood_reason=ood_reason,
            ece=ece_val,
        )
        report = ScorerReport(
            config_hash=cfg.config_hash,
            diagnostics=diag,
            scored_lots=tuple(scored),
            cache_hit=False,
        )
        with self._lock:
            if self._config.config_hash == cfg.config_hash:
                self._cache[(cfg.config_hash, batch_hash)] = report
        return report
