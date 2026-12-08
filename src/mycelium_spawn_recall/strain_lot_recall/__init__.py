"""Public facade for multi-channel liquid spawn lot recall and fusion."""

from .contracts import (
    ChannelMatchScore,
    FusedLotCandidate,
    MultiPathRecallReport,
    RecallChannelConfig,
    SpawnLotRecord,
)
from .service import MultiChannelLotRetriever, calibrate_channel_scores, fuse_with_rrf

__all__ = [
    "ChannelMatchScore",
    "FusedLotCandidate",
    "MultiChannelLotRetriever",
    "MultiPathRecallReport",
    "RecallChannelConfig",
    "SpawnLotRecord",
    "calibrate_channel_scores",
    "fuse_with_rrf",
]
