"""Liquid spawn request parser handling BOM, zero-width runes, and unit conversion."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from .contracts import (
    CharByteSpan,
    ParsedSpawnQuery,
    SpawnParseDiagnostic,
    SpawnRequestError,
    SubstratePreference,
)

ZERO_WIDTH_SET = frozenset({"\ufeff", "\u200b", "\u200c", "\u200d", "\u2060", "\u180e", "\u00ad"})

STRAIN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "HERI-01": ("HERI-01", "猴头菇", "猴头菌", "HERICIUM", "刺猬菌"),
    "MORC-07": ("MORC-07", "羊肚菌", "MORCHELLA", "羊肚蘑"),
    "GANO-03": ("GANO-03", "赤灵芝", "灵芝", "GANODERMA", "红灵芝"),
    "CORD-05": ("CORD-05", "蛹虫草", "北虫草", "CORDYCEPS"),
    "GRIF-09": ("GRIF-09", "灰树花", "舞茸", "GRIFOLA", "贝叶多孔菌"),
    "PLEU-12": ("PLEU-12", "杏鲍菇", "PLEUROTUS", "刺芹侧耳"),
    "TREM-04": ("TREM-04", "银耳", "白木耳", "TREMELLA"),
    "PHOL-08": ("PHOL-08", "滑子菇", "滑菇", "PHOLIOTA"),
}

SUBSTRATE_SYNONYMS: dict[str, str] = {
    "栎木屑": "oak_sawdust",
    "栗木屑": "chestnut_sawdust",
    "木屑": "hardwood_sawdust",
    "麦麸": "wheat_bran",
    "棉籽壳": "cottonseed_hull",
    "玉米芯": "corncob",
    "米糠": "rice_bran",
    "腐殖土": "humus_soil",
    "麦粒": "wheat_grain",
    "大米": "rice_grain",
    "蚕蛹粉": "silkworm_pupa",
}

INOC_PATTERN = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mL/L|ml/L|cc/L|毫升/升|%|％)",
    re.IGNORECASE,
)
TEMP_PATTERN = re.compile(
    r"(-?\d+(?:\.\d+)?)\s*(°C|℃|°F|℉|K(?![A-Za-z])|度)",
    re.IGNORECASE,
)
BAG_COUNT_PATTERN = re.compile(r"(\d{1,6})\s*(?:袋|bags?)", re.IGNORECASE)
TOKEN_SPLIT_PATTERN = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*|[\u4e00-\u9fff]{2,}")


def _build_char_and_byte_maps(raw_text: str) -> tuple[str, list[int], list[int], int]:
    """Normalize characters while keeping exact 1-to-1 maps back to raw char/UTF-8 byte indices."""
    raw_bytes = raw_text.encode("utf-8")
    byte_offsets: list[int] = [0]
    acc = 0
    for ch in raw_text:
        acc += len(ch.encode("utf-8"))
        byte_offsets.append(acc)
    if acc != len(raw_bytes):
        raise SpawnRequestError("ENCODING_OFFSET_MISMATCH", "UTF-8 byte length calculation mismatch")

    cleaned_chars: list[str] = []
    clean_to_raw_char: list[int] = []
    removed = 0
    for idx, ch in enumerate(raw_text):
        if ch in ZERO_WIDTH_SET or unicodedata.category(ch) == "Cf":
            removed += 1
            continue
        if ch in ("\r", "\n", "\t"):
            cleaned_chars.append(" ")
            clean_to_raw_char.append(idx)
            continue
        if unicodedata.category(ch).startswith("C"):
            removed += 1
            continue
        folded = unicodedata.normalize("NFKC", ch)
        if not folded:
            removed += 1
            continue
        for sub_ch in folded:
            cleaned_chars.append(sub_ch)
            clean_to_raw_char.append(idx)
    return "".join(cleaned_chars), clean_to_raw_char, byte_offsets, removed


def _make_span(
    field_name: str,
    normalized_value: str,
    clean_start: int,
    clean_end: int,
    raw_text: str,
    clean_to_raw_char: list[int],
    byte_offsets: list[int],
) -> CharByteSpan:
    raw_c_start = clean_to_raw_char[clean_start]
    raw_c_end = clean_to_raw_char[clean_end - 1] + 1
    raw_b_start = byte_offsets[raw_c_start]
    raw_b_end = byte_offsets[raw_c_end]
    matched = raw_text[raw_c_start:raw_c_end]
    return CharByteSpan(
        field_name=field_name,
        matched_text=matched,
        normalized_value=normalized_value,
        char_start=raw_c_start,
        char_end=raw_c_end,
        byte_start=raw_b_start,
        byte_end=raw_b_end,
    )


class LiquidSpawnQueryParser:
    """Stateful-config parser converting dirty factory requests into typed queries."""

    def __init__(
        self,
        default_inoculation_ml_per_l: float = 20.0,
        default_temp_c: float = 3.0,
        default_bags: int = 100,
    ) -> None:
        self.default_inoculation_ml_per_l = default_inoculation_ml_per_l
        self.default_temp_c = default_temp_c
        self.default_bags = default_bags

    def parse(
        self,
        raw_text: str,
        request_id: str = "REQ-AUTO",
        preferred_substrates: Iterable[str] | None = None,
        requested_bags_override: int | None = None,
    ) -> ParsedSpawnQuery:
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise SpawnRequestError("EMPTY_SPAWN_QUERY", "Spawn query text must be a non-empty string")

        cleaned, c_map, b_offsets, removed_cnt = _build_char_and_byte_maps(raw_text)
        if not cleaned.strip():
            raise SpawnRequestError(
                "EMPTY_AFTER_SANITIZATION",
                "Spawn query contains only invisible or control characters",
                {"removed_control_chars": removed_cnt},
            )

        spans: list[CharByteSpan] = []
        diagnostics: list[SpawnParseDiagnostic] = []
        if removed_cnt > 0:
            diagnostics.append(
                SpawnParseDiagnostic(
                    severity="info",
                    code="STRIPPED_INVISIBLE_CHARS",
                    note=f"Removed {removed_cnt} BOM/zero-width/control characters before parsing",
                )
            )

        strain_code, strain_aliases, strain_span = self._extract_strain(
            cleaned, raw_text, c_map, b_offsets
        )
        if strain_span is not None:
            spans.append(strain_span)
        else:
            diagnostics.append(
                SpawnParseDiagnostic(
                    severity="warning",
                    code="UNRECOGNIZED_STRAIN_TOKEN",
                    note="No known rare mushroom strain code detected; relying on substrate and yield recall",
                )
            )

        inoc_ml_l, inoc_span = self._extract_inoculation(cleaned, raw_text, c_map, b_offsets, diagnostics)
        if inoc_span is not None:
            spans.append(inoc_span)

        temp_c, temp_span = self._extract_temperature(cleaned, raw_text, c_map, b_offsets, diagnostics)
        if temp_span is not None:
            spans.append(temp_span)

        bag_count, bag_span = self._extract_bag_count(
            cleaned, raw_text, c_map, b_offsets, requested_bags_override
        )
        if bag_span is not None:
            spans.append(bag_span)

        substrates, sub_spans = self._extract_substrates(
            cleaned, raw_text, c_map, b_offsets, preferred_substrates
        )
        spans.extend(sub_spans)

        tokens = self._collect_query_tokens(cleaned, strain_code, strain_aliases, substrates)
        return ParsedSpawnQuery(
            request_id=request_id.strip() or "REQ-AUTO",
            raw_text=raw_text,
            cleaned_text=" ".join(cleaned.split()),
            strain_code=strain_code,
            strain_aliases=strain_aliases,
            inoculation_ml_per_l=round(inoc_ml_l, 4),
            target_temp_c=round(temp_c, 4),
            requested_total_bags=bag_count,
            substrates=substrates,
            query_tokens=tokens,
            spans=tuple(spans),
            diagnostics=tuple(diagnostics),
            removed_control_chars=removed_cnt,
        )

    def _extract_strain(
        self,
        cleaned: str,
        raw_text: str,
        c_map: list[int],
        b_offsets: list[int],
    ) -> tuple[str | None, tuple[str, ...], CharByteSpan | None]:
        upper_clean = cleaned.upper()
        for code, aliases in STRAIN_SYNONYMS.items():
            for alias in aliases:
                pos = upper_clean.find(alias.upper())
                if pos != -1:
                    span = _make_span(
                        "strain_code",
                        code,
                        pos,
                        pos + len(alias),
                        raw_text,
                        c_map,
                        b_offsets,
                    )
                    return code, aliases, span
        return None, (), None

    def _extract_inoculation(
        self,
        cleaned: str,
        raw_text: str,
        c_map: list[int],
        b_offsets: list[int],
        diagnostics: list[SpawnParseDiagnostic],
    ) -> tuple[float, CharByteSpan | None]:
        match = INOC_PATTERN.search(cleaned)
        if match is None:
            diagnostics.append(
                SpawnParseDiagnostic(
                    severity="info",
                    code="DEFAULT_INOCULATION_APPLIED",
                    note=f"Used default inoculation rate {self.default_inoculation_ml_per_l} mL/L",
                )
            )
            return self.default_inoculation_ml_per_l, None
        value = float(match.group(1))
        unit = match.group(2).lower()
        converted = value * 10.0 if unit in {"%", "％"} else value
        if converted <= 0.0 or converted > 250.0:
            raise SpawnRequestError(
                "NON_POSITIVE_INOCULATION_RATE",
                f"Inoculation rate {converted} mL/L outside valid range (0, 250]",
                {"parsed_ml_per_l": converted},
            )
        span = _make_span(
            "inoculation_ml_per_l",
            f"{converted:.2f}",
            match.start(),
            match.end(),
            raw_text,
            c_map,
            b_offsets,
        )
        return converted, span

    def _extract_temperature(
        self,
        cleaned: str,
        raw_text: str,
        c_map: list[int],
        b_offsets: list[int],
        diagnostics: list[SpawnParseDiagnostic],
    ) -> tuple[float, CharByteSpan | None]:
        match = TEMP_PATTERN.search(cleaned)
        if match is None:
            diagnostics.append(
                SpawnParseDiagnostic(
                    severity="info",
                    code="DEFAULT_COLD_CHAIN_TEMP_APPLIED",
                    note=f"Used default target cold-chain temperature {self.default_temp_c} C",
                )
            )
            return self.default_temp_c, None
        val = float(match.group(1))
        unit = match.group(2).upper()
        if unit in {"°F", "℉"}:
            temp_c = (val - 32.0) * 5.0 / 9.0
        elif unit == "K":
            temp_c = val - 273.15
        else:
            temp_c = val
        if temp_c < -20.0 or temp_c > 45.0:
            raise SpawnRequestError(
                "INVALID_TEMPERATURE_RANGE",
                f"Target cold-chain temperature {temp_c:.2f} C outside valid bounds [-20, 45]",
                {"parsed_temp_c": temp_c},
            )
        span = _make_span(
            "target_temp_c",
            f"{temp_c:.2f}",
            match.start(),
            match.end(),
            raw_text,
            c_map,
            b_offsets,
        )
        return temp_c, span

    def _extract_bag_count(
        self,
        cleaned: str,
        raw_text: str,
        c_map: list[int],
        b_offsets: list[int],
        override: int | None,
    ) -> tuple[int, CharByteSpan | None]:
        if override is not None:
            if override <= 0:
                raise SpawnRequestError("INVALID_BAG_COUNT", "Requested bags must be positive")
            return override, None
        match = BAG_COUNT_PATTERN.search(cleaned)
        if match is None:
            return self.default_bags, None
        bags = int(match.group(1))
        if bags <= 0:
            raise SpawnRequestError("INVALID_BAG_COUNT", "Parsed bag count must be positive")
        span = _make_span(
            "requested_total_bags",
            str(bags),
            match.start(),
            match.end(),
            raw_text,
            c_map,
            b_offsets,
        )
        return bags, span

    def _extract_substrates(
        self,
        cleaned: str,
        raw_text: str,
        c_map: list[int],
        b_offsets: list[int],
        extra_substrates: Iterable[str] | None,
    ) -> tuple[tuple[SubstratePreference, ...], list[CharByteSpan]]:
        prefs: list[SubstratePreference] = []
        spans: list[CharByteSpan] = []
        seen: set[str] = set()
        for label, canonical in sorted(SUBSTRATE_SYNONYMS.items(), key=lambda item: -len(item[0])):
            pos = cleaned.find(label)
            if pos != -1 and canonical not in seen:
                if any(s.char_start <= c_map[pos] < s.char_end for s in spans):
                    continue
                seen.add(canonical)
                prefs.append(SubstratePreference(substrate_name=label, canonical_key=canonical, weight=1.0))
                spans.append(
                    _make_span(
                        "substrate",
                        canonical,
                        pos,
                        pos + len(label),
                        raw_text,
                        c_map,
                        b_offsets,
                    )
                )
        if extra_substrates:
            for item in extra_substrates:
                key = SUBSTRATE_SYNONYMS.get(item.strip(), item.strip().lower())
                if key and key not in seen:
                    seen.add(key)
                    prefs.append(SubstratePreference(substrate_name=item.strip(), canonical_key=key, weight=0.9))
        return tuple(prefs), spans

    @staticmethod
    def _collect_query_tokens(
        cleaned: str,
        strain_code: str | None,
        strain_aliases: tuple[str, ...],
        substrates: tuple[SubstratePreference, ...],
    ) -> tuple[str, ...]:
        tokens: list[str] = []
        seen: set[str] = set()
        for raw_tok in TOKEN_SPLIT_PATTERN.findall(cleaned):
            norm = raw_tok.upper() if raw_tok.isascii() else raw_tok
            if norm not in seen:
                seen.add(norm)
                tokens.append(norm)
        if strain_code and strain_code not in seen:
            seen.add(strain_code)
            tokens.append(strain_code)
        for alias in strain_aliases[:2]:
            norm = alias.upper() if alias.isascii() else alias
            if norm not in seen:
                seen.add(norm)
                tokens.append(norm)
        for sub in substrates:
            if sub.substrate_name not in seen:
                seen.add(sub.substrate_name)
                tokens.append(sub.substrate_name)
        return tuple(tokens)


def parse_spawn_request(raw_text: str, request_id: str = "REQ-AUTO") -> ParsedSpawnQuery:
    """Convenience wrapper parsing a raw liquid spawn request."""
    return LiquidSpawnQueryParser().parse(raw_text=raw_text, request_id=request_id)
