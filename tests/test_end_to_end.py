"""End-to-end integration tests covering pipeline, CLI subcommands, and HTTP JSON API."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from mycelium_spawn_recall.cli import main as cli_main
from mycelium_spawn_recall.pipeline import MyceliumDispatchPipeline
from mycelium_spawn_recall.server import MyceliumHttpServer


class TestEndToEnd(unittest.TestCase):
    """Verifies full pipeline orchestration, CLI subcommands, HTTP routes, and degraded DB fallback."""

    def test_end_to_end_dispatch_blocks_mold_and_excursion_while_conserving_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = MyceliumDispatchPipeline(db_path=Path(tmp) / "e2e.sqlite")
            try:
                out = pipe.dispatch_request(
                    raw_text="\ufeff🍄猴头菇\u200b HERI-01 木屑 接种量 20mL/L 冷链 3.0°C 120袋",
                    request_id="E2E-HERI-01",
                    check_time_utc="2026-12-06T08:00:00Z",
                    room_demands=[
                        {"room_id": "ROOM-1", "requested_bags": 70},
                        {"room_id": "ROOM-2", "requested_bags": 50},
                    ],
                )
                blocked = set(out["gate_summary"]["blocked_lot_ids"])
                self.assertIn("LOT-HERI-261125-TRICH", blocked)
                self.assertIn("LOT-MORC-261202-HOT", blocked)
                self.assertIn("LOT-GRIF-261201-EXP", blocked)
                self.assertTrue(out["quota_report"]["conservation_verified"])
                self.assertEqual(out["quota_report"]["total_allocated_bags"], 120)
                self.assertTrue(pipe.ledger.verify_chain(raise_on_tamper=True).valid)
            finally:
                pipe.close()

    def test_end_to_end_degraded_blocker_file_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker_file"
            blocker.write_text("regular-file-blocker", encoding="utf-8")
            pipe = MyceliumDispatchPipeline(db_path=blocker / "nested.sqlite")
            try:
                degraded_out = pipe.run_degraded_scenario(blocker / "nested.sqlite")
                self.assertTrue(degraded_out["wal_status"]["degraded"])
                self.assertTrue(degraded_out["extreme_logit_stability"]["within_1e_6"])
                self.assertTrue(
                    degraded_out["ood_dispatch_probe"]["scorer_report"]["diagnostics"]["ood_rejected"]
                )
            finally:
                pipe.close()

    def test_cli_subcommands_demo_degraded_recall_rules_eval(self) -> None:
        self.assertEqual(cli_main(["demo"]), 0)
        self.assertEqual(cli_main(["degraded"]), 0)
        self.assertEqual(cli_main(["recall", "--query", "HERI-01 木屑 20ml/L 3°C 60袋"]), 0)
        self.assertEqual(cli_main(["rules", "show"]), 0)
        self.assertEqual(cli_main(["eval", "--k", "3"]), 0)

    def test_http_server_healthz_routes_dispatch_and_400_error(self) -> None:
        pipe = MyceliumDispatchPipeline(db_path=":memory:")
        server = MyceliumHttpServer(("127.0.0.1", 0), pipe)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 10)

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/recall/dispatch",
                data=json.dumps(
                    {
                        "raw_text": "MORC-07 羊肚菌 腐殖土 26mL/L 2.2°C 50袋",
                        "request_id": "HTTP-MORC-01",
                        "check_time_utc": "2026-12-06T08:00:00Z",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(payload["quota_report"]["total_allocated_bags"], 50)

            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/recall/dispatch",
                data=b'{"raw_text": ""}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(err_ctx.exception.code, 400)
        finally:
            server.shutdown()
            server.server_close()
            pipe.close()

    def test_http_server_rule_publish_conflict_returns_409(self) -> None:
        pipe = MyceliumDispatchPipeline(db_path=":memory:")
        server = MyceliumHttpServer(("127.0.0.1", 0), pipe)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            pub_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/rules/publish",
                data=json.dumps({"expected_version": 99, "policy": {"max_cold_temp_c": 5.5}}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                urllib.request.urlopen(pub_req, timeout=3)
            self.assertEqual(err_ctx.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()
            pipe.close()

    def test_http_server_eval_and_atomic_ledger_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = MyceliumDispatchPipeline(db_path=Path(tmp) / "http_ledger.sqlite")
            server = MyceliumHttpServer(("127.0.0.1", 0), pipe)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                pipe.dispatch_request("HERI-01 木屑 20mL/L 3°C 40袋", check_time_utc="2026-12-06T08:00:00Z")
                export_path = str(Path(tmp) / "http_export.json")
                exp_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/ledger/export",
                    data=json.dumps({"destination_path": export_path}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(exp_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    receipt = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(receipt["chain_valid"])
                    self.assertTrue(Path(export_path).is_file())
            finally:
                server.shutdown()
                server.server_close()
                pipe.close()


if __name__ == "__main__":
    unittest.main()
