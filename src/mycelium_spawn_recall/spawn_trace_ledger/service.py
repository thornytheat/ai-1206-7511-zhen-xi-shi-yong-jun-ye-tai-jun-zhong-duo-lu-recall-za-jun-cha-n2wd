"""SHA-256 hash-chained spawn dispatch/quarantine ledger with config_hash cache and atomic export."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any

from mycelium_spawn_recall.sterile_wal_db import SterileWalStore

from .contracts import (
    ExportArtifactReceipt,
    LedgerChainVerification,
    LedgerEntry,
    LedgerTamperError,
)

GENESIS_HASH = "0" * 64


def compute_entry_hash(
    seq_no: int,
    event_kind: str,
    request_id: str,
    config_hash: str,
    payload_json: str,
    created_at_utc: str,
    prev_hash: str,
) -> str:
    """Compute canonical SHA-256 hash binding sequence, content, config_hash, and previous link."""
    canonical = json.dumps(
        {
            "seq_no": seq_no,
            "event_kind": event_kind,
            "request_id": request_id,
            "config_hash": config_hash,
            "payload_json": payload_json,
            "created_at_utc": created_at_utc,
            "prev_hash": prev_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class SpawnAuditLedger:
    """Append-only SQLite WAL hash-chain ledger with config_hash query cache and atomic export."""

    def __init__(self, store: SterileWalStore, active_config_hash: str = "bootstrap") -> None:
        self._store = store
        self._config_hash = active_config_hash
        self._lock = threading.RLock()
        self._summary_cache: dict[tuple[str, int], dict[str, Any]] = {}
        self.cache_invalidations = 0

    @property
    def active_config_hash(self) -> str:
        with self._lock:
            return self._config_hash

    def cache_size(self) -> int:
        with self._lock:
            return len(self._summary_cache)

    def invalidate_cache(self, new_config_hash: str | None = None) -> None:
        with self._lock:
            self._summary_cache.clear()
            self.cache_invalidations += 1
            if new_config_hash is not None:
                self._config_hash = new_config_hash

    def append_event(
        self,
        event_kind: str,
        request_id: str,
        payload: dict[str, Any],
        config_hash: str | None = None,
        created_at_utc: str | None = None,
    ) -> LedgerEntry:
        """Append one hash-linked entry inside a BEGIN IMMEDIATE WAL transaction."""
        now_iso = created_at_utc or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._lock:
            cfg_hash = config_hash or self._config_hash
            with self._store.write_tx() as conn:
                row = conn.execute(
                    "SELECT seq_no, entry_hash FROM spawn_audit_chain ORDER BY seq_no DESC LIMIT 1"
                ).fetchone()
                if row is None:
                    next_seq = 1
                    prev_hash = GENESIS_HASH
                else:
                    next_seq = int(row["seq_no"]) + 1
                    prev_hash = str(row["entry_hash"])
                entry_hash = compute_entry_hash(
                    seq_no=next_seq,
                    event_kind=event_kind,
                    request_id=request_id,
                    config_hash=cfg_hash,
                    payload_json=payload_json,
                    created_at_utc=now_iso,
                    prev_hash=prev_hash,
                )
                conn.execute(
                    """
                    INSERT INTO spawn_audit_chain (
                        seq_no, event_kind, request_id, config_hash,
                        payload_json, created_at_utc, prev_hash, entry_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (next_seq, event_kind, request_id, cfg_hash, payload_json, now_iso, prev_hash, entry_hash),
                )
            self._summary_cache.clear()
            return LedgerEntry(
                seq_no=next_seq,
                event_kind=event_kind,
                request_id=request_id,
                config_hash=cfg_hash,
                payload=json.loads(payload_json),
                created_at_utc=now_iso,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
            )

    def list_entries(self, limit: int = 50, request_id: str | None = None) -> list[LedgerEntry]:
        with self._store.read_cursor() as conn:
            if request_id:
                rows = conn.execute(
                    "SELECT * FROM spawn_audit_chain WHERE request_id = ? ORDER BY seq_no DESC LIMIT ?",
                    (request_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM spawn_audit_chain ORDER BY seq_no DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            LedgerEntry(
                seq_no=int(r["seq_no"]),
                event_kind=str(r["event_kind"]),
                request_id=str(r["request_id"]),
                config_hash=str(r["config_hash"]),
                payload=json.loads(str(r["payload_json"])),
                created_at_utc=str(r["created_at_utc"]),
                prev_hash=str(r["prev_hash"]),
                entry_hash=str(r["entry_hash"]),
            )
            for r in reversed(rows)
        ]

    def summary_snapshot(self, limit: int = 20) -> dict[str, Any]:
        """Return config_hash-cached ledger verification and tail summary."""
        with self._lock:
            key = (self._config_hash, limit)
            cached = self._summary_cache.get(key)
            if cached is not None:
                snap = dict(cached)
                snap["cache_hit"] = True
                return snap

        verification = self.verify_chain(raise_on_tamper=False)
        tail = self.list_entries(limit=limit)
        snap = {
            "config_hash": self._config_hash,
            "verification": verification.to_dict(),
            "recent_entries": [e.to_dict() for e in tail],
            "cache_hit": False,
        }
        with self._lock:
            self._summary_cache[(self._config_hash, limit)] = dict(snap)
        return snap

    def verify_chain(self, raise_on_tamper: bool = False) -> LedgerChainVerification:
        """Recompute every entry hash and verify prev_hash continuity from genesis."""
        with self._store.read_cursor() as conn:
            rows = conn.execute("SELECT * FROM spawn_audit_chain ORDER BY seq_no ASC").fetchall()

        expected_prev = GENESIS_HASH
        expected_seq = 1
        head_hash = GENESIS_HASH
        for row in rows:
            seq_no = int(row["seq_no"])
            if seq_no != expected_seq:
                reason = f"sequence_gap:expected={expected_seq},actual={seq_no}"
                if raise_on_tamper:
                    raise LedgerTamperError(seq_no, reason)
                return LedgerChainVerification(False, len(rows), head_hash, seq_no, reason)

            if str(row["prev_hash"]) != expected_prev:
                reason = "prev_hash_mismatch"
                if raise_on_tamper:
                    raise LedgerTamperError(seq_no, reason)
                return LedgerChainVerification(False, len(rows), head_hash, seq_no, reason)

            recomputed = compute_entry_hash(
                seq_no=seq_no,
                event_kind=str(row["event_kind"]),
                request_id=str(row["request_id"]),
                config_hash=str(row["config_hash"]),
                payload_json=str(row["payload_json"]),
                created_at_utc=str(row["created_at_utc"]),
                prev_hash=expected_prev,
            )
            if recomputed != str(row["entry_hash"]):
                reason = "entry_hash_mismatch"
                if raise_on_tamper:
                    raise LedgerTamperError(seq_no, reason)
                return LedgerChainVerification(False, len(rows), head_hash, seq_no, reason)

            expected_prev = recomputed
            head_hash = recomputed
            expected_seq += 1

        return LedgerChainVerification(True, len(rows), head_hash, None, None)

    def export_atomic_json(self, dest_path: str | Path) -> ExportArtifactReceipt:
        """Write ledger export to a same-directory temp file, fsync, and os.replace."""
        target = Path(dest_path)
        for ancestor in [target.parent, *target.parent.parents]:
            if ancestor.exists() and not ancestor.is_dir():
                raise NotADirectoryError(f"Export parent blocked by regular file: {ancestor}")
        target.parent.mkdir(parents=True, exist_ok=True)

        verification = self.verify_chain(raise_on_tamper=True)
        entries = self.list_entries(limit=100000)
        bundle = {
            "exported_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "active_config_hash": self._config_hash,
            "verification": verification.to_dict(),
            "entries": [e.to_dict() for e in entries],
        }
        encoded = (json.dumps(bundle, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

        fd, tmp_name = tempfile.mkstemp(prefix=".ledger_export_", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        return ExportArtifactReceipt(
            destination_path=str(target),
            byte_size=len(encoded),
            entry_count=len(entries),
            head_hash=verification.head_hash,
            chain_valid=verification.valid,
            config_hash=self._config_hash,
        )
