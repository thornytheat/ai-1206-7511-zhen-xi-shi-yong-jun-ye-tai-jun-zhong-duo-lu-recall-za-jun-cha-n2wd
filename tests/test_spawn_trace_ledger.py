"""Unit tests for SHA-256 hash-chained spawn audit ledger and atomic JSON export."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from mycelium_spawn_recall.spawn_trace_ledger import (
    GENESIS_HASH,
    LedgerTamperError,
    SpawnAuditLedger,
)
from mycelium_spawn_recall.sterile_wal_db import SterileWalStore


class TestSpawnTraceLedger(unittest.TestCase):
    """Covers hash-chain continuity, tamper detection, config_hash cache, and atomic export."""

    def test_hash_chain_links_sequentially_from_genesis(self) -> None:
        store = SterileWalStore(":memory:")
        try:
            ledger = SpawnAuditLedger(store, active_config_hash="cfg-1")
            e1 = ledger.append_event("DISPATCH", "REQ-1", {"bags": 50})
            e2 = ledger.append_event("QUARANTINE", "REQ-2", {"lot_id": "LOT-BAD"})
            self.assertEqual(e1.seq_no, 1)
            self.assertEqual(e1.prev_hash, GENESIS_HASH)
            self.assertEqual(e2.seq_no, 2)
            self.assertEqual(e2.prev_hash, e1.entry_hash)

            ver = ledger.verify_chain(raise_on_tamper=True)
            self.assertTrue(ver.valid)
            self.assertEqual(ver.total_entries, 2)
            self.assertEqual(ver.head_hash, e2.entry_hash)
        finally:
            store.close()

    def test_tamper_detection_catches_payload_mutation(self) -> None:
        store = SterileWalStore(":memory:")
        try:
            ledger = SpawnAuditLedger(store, active_config_hash="cfg-1")
            ledger.append_event("DISPATCH", "REQ-1", {"bags": 80})
            ledger.append_event("DISPATCH", "REQ-2", {"bags": 40})

            with store.write_tx() as conn:
                conn.execute(
                    "UPDATE spawn_audit_chain SET payload_json = '{\"bags\":999}' WHERE seq_no = 1"
                )

            ver = ledger.verify_chain(raise_on_tamper=False)
            self.assertFalse(ver.valid)
            self.assertEqual(ver.broken_seq_no, 1)
            self.assertEqual(ver.failure_reason, "entry_hash_mismatch")

            with self.assertRaises(LedgerTamperError) as ctx:
                ledger.verify_chain(raise_on_tamper=True)
            self.assertEqual(ctx.exception.code, "TAMPER_DETECTED")
        finally:
            store.close()

    def test_summary_snapshot_cache_hit_and_invalidation(self) -> None:
        store = SterileWalStore(":memory:")
        try:
            ledger = SpawnAuditLedger(store, active_config_hash="cfg-A")
            ledger.append_event("DISPATCH", "REQ-1", {"bags": 30})
            s1 = ledger.summary_snapshot(limit=10)
            s2 = ledger.summary_snapshot(limit=10)
            self.assertFalse(s1["cache_hit"])
            self.assertTrue(s2["cache_hit"])

            ledger.invalidate_cache(new_config_hash="cfg-B")
            self.assertEqual(ledger.cache_size(), 0)
            s3 = ledger.summary_snapshot(limit=10)
            self.assertFalse(s3["cache_hit"])
            self.assertEqual(s3["config_hash"], "cfg-B")
        finally:
            store.close()

    def test_atomic_json_export_fsync_and_replace_leaves_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SterileWalStore(Path(tmp) / "ledger.sqlite")
            try:
                ledger = SpawnAuditLedger(store, active_config_hash="cfg-exp")
                ledger.append_event("DISPATCH", "REQ-EXP-1", {"lot": "LOT-HERI-261201-A"})
                dest = Path(tmp) / "exports" / "audit_ledger.json"
                receipt = ledger.export_atomic_json(dest)
                self.assertTrue(dest.is_file())
                self.assertTrue(receipt.chain_valid)
                self.assertEqual(receipt.entry_count, 1)

                leftover_tmps = list((Path(tmp) / "exports").glob(".ledger_export_*"))
                self.assertEqual(leftover_tmps, [])
                exported = json.loads(dest.read_text(encoding="utf-8"))
                self.assertEqual(len(exported["entries"]), 1)
                self.assertTrue(exported["verification"]["valid"])
            finally:
                store.close()

    def test_atomic_export_fails_cleanly_when_parent_blocked_by_regular_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SterileWalStore(":memory:")
            try:
                ledger = SpawnAuditLedger(store)
                ledger.append_event("DISPATCH", "REQ-1", {"ok": True})
                blocker = Path(tmp) / "blocker_file"
                blocker.write_text("blocker", encoding="utf-8")
                with self.assertRaises(NotADirectoryError):
                    ledger.export_atomic_json(blocker / "nested.json")
            finally:
                store.close()

    def test_filter_entries_by_request_id(self) -> None:
        store = SterileWalStore(":memory:")
        try:
            ledger = SpawnAuditLedger(store)
            ledger.append_event("DISPATCH", "REQ-ALPHA", {"k": 1})
            ledger.append_event("DISPATCH", "REQ-BETA", {"k": 2})
            ledger.append_event("QUARANTINE", "REQ-ALPHA", {"k": 3})
            alpha = ledger.list_entries(request_id="REQ-ALPHA")
            self.assertEqual(len(alpha), 2)
            self.assertEqual([e.seq_no for e in alpha], [1, 3])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
