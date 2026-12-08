"""Contracts for hash-chained spawn dispatch/prohibition ledger and atomic export."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class LedgerTamperError(RuntimeError):
    """Raised when hash-chain verification detects tampering or link corruption."""

    def __init__(self, seq_no: int, reason: str) -> None:
        self.code = "TAMPER_DETECTED"
        self.seq_no = seq_no
        self.reason = reason
        super().__init__(f"{self.code} at seq_no={seq_no}: {reason}")


@dataclass(frozen=True)
class LedgerEntry:
    """Single immutable SHA-256 hash-chained record in the spawn audit ledger."""

    seq_no: int
    event_kind: str
    request_id: str
    config_hash: str
    payload: dict[str, Any]
    created_at_utc: str
    prev_hash: str
    entry_hash: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LedgerChainVerification:
    """Result of full-chain cryptographic verification across all ledger entries."""

    valid: bool
    total_entries: int
    head_hash: str
    broken_seq_no: int | None = None
    failure_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExportArtifactReceipt:
    """Metadata describing an atomically written and fsynced JSON export artifact."""

    destination_path: str
    byte_size: int
    entry_count: int
    head_hash: str
    chain_valid: bool
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
