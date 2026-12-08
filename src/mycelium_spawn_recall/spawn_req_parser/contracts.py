"""Contracts and typed structures for liquid spawn request parsing."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class SpawnRequestError(ValueError):
    """Raised when an incoming liquid spawn request is malformed or out of bounds."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class CharByteSpan:
    """Exact mapping between cleaned token and original character/UTF-8 byte offsets."""

    field_name: str
    matched_text: str
    normalized_value: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int

    def verify_against_source(self, raw_text: str) -> bool:
        raw_bytes = raw_text.encode("utf-8")
        char_slice = raw_text[self.char_start : self.char_end]
        byte_slice = raw_bytes[self.byte_start : self.byte_end].decode("utf-8")
        return char_slice == byte_slice == self.matched_text

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SubstratePreference:
    """Extracted substrate cultivation medium preference and weight."""

    substrate_name: str
    canonical_key: str
    weight: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SpawnParseDiagnostic:
    """Structured warning or normalization audit note produced during parsing."""

    severity: str
    code: str
    note: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ParsedSpawnQuery:
    """Normalized representation of a factory liquid spawn dispatch query."""

    request_id: str
    raw_text: str
    cleaned_text: str
    strain_code: str | None
    strain_aliases: tuple[str, ...]
    inoculation_ml_per_l: float
    target_temp_c: float
    requested_total_bags: int
    substrates: tuple[SubstratePreference, ...]
    query_tokens: tuple[str, ...]
    spans: tuple[CharByteSpan, ...] = field(default_factory=tuple)
    diagnostics: tuple[SpawnParseDiagnostic, ...] = field(default_factory=tuple)
    removed_control_chars: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "raw_text": self.raw_text,
            "cleaned_text": self.cleaned_text,
            "strain_code": self.strain_code,
            "strain_aliases": list(self.strain_aliases),
            "inoculation_ml_per_l": self.inoculation_ml_per_l,
            "target_temp_c": self.target_temp_c,
            "requested_total_bags": self.requested_total_bags,
            "substrates": [s.to_dict() for s in self.substrates],
            "query_tokens": list(self.query_tokens),
            "spans": [sp.to_dict() for sp in self.spans],
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "removed_control_chars": self.removed_control_chars,
        }
