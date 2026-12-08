"""Pure stdlib ThreadingHTTPServer JSON API for mycelium_spawn_recall."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
from urllib.parse import parse_qs, urlparse

from mycelium_spawn_recall.bag_quota_balancer import QuotaAllocationError
from mycelium_spawn_recall.mycelium_ips_scorer import ScorerCandidateInput
from mycelium_spawn_recall.pipeline import MyceliumDispatchPipeline
from mycelium_spawn_recall.spawn_req_parser import SpawnRequestError
from mycelium_spawn_recall.sterile_rule_registry import (
    RuleValidationError,
    StaleVersionConflictError,
)
from mycelium_spawn_recall.trichoderma_expiry_gate import (
    LotInspectionRecord,
    OverlapWindowError,
)

ROUTE_CATALOG = (
    {"method": "GET", "path": "/healthz", "summary": "Service health, WAL status, and active config_hash"},
    {"method": "GET", "path": "/routes", "summary": "Available JSON API routes"},
    {"method": "POST", "path": "/api/recall/dispatch", "summary": "Parse, recall, gate, score, allocate, and record"},
    {"method": "POST", "path": "/api/gate/inspect", "summary": "Standalone Trichoderma & UTC half-open window gate"},
    {"method": "POST", "path": "/api/scorer/calibrate", "summary": "Standalone IPS debiasing and OOD free-energy scorer"},
    {"method": "GET", "path": "/api/rules/active", "summary": "Active sterile rule revision and history"},
    {"method": "POST", "path": "/api/rules/publish", "summary": "Publish rule revision with optimistic lock"},
    {"method": "POST", "path": "/api/rules/rollback", "summary": "Roll back sterile rule revision"},
    {"method": "GET", "path": "/api/ledger/entries", "summary": "Read hash-chained ledger entries"},
    {"method": "GET", "path": "/api/ledger/verify", "summary": "Verify SHA-256 ledger hash chain"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "Atomic temp-file fsync + os.replace JSON export"},
    {"method": "POST", "path": "/api/eval/run", "summary": "Run offline Recall@k, NDCG@k, and MRR evaluation"},
)


class MyceliumHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying a shared MyceliumDispatchPipeline instance."""

    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], pipeline: MyceliumDispatchPipeline) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, MyceliumRequestHandler)


class MyceliumRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP request handler with structured 400/404/409 error responses."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length_hdr = self.headers.get("Content-Length")
        if length_hdr is None:
            raise ValueError("Missing Content-Length header")
        try:
            length = int(length_hdr)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length <= 0 or length > 2_000_000:
            raise ValueError("Request body size out of bounds")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        pipe: MyceliumDispatchPipeline = self.server.pipeline  # type: ignore[attr-defined]

        if path == "/healthz":
            rev = pipe.registry.get_active_revision()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "mycelium_spawn_recall",
                    "wal": pipe.store.status().__dict__,
                    "active_version_seq": rev.version_seq,
                    "active_config_hash": rev.config_hash,
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)})
            return

        if path == "/api/rules/active":
            rev = pipe.registry.get_active_revision()
            revs = pipe.registry.list_revisions()
            self._send_json(
                HTTPStatus.OK,
                {
                    "active": rev.to_dict(),
                    "revisions": [r.to_dict() for r in revs],
                },
            )
            return

        if path == "/api/ledger/entries":
            qs = parse_qs(parsed_url.query)
            limit = int(qs.get("limit", ["50"])[0])
            req_id = qs.get("request_id", [None])[0]
            entries = pipe.ledger.list_entries(limit=limit, request_id=req_id)
            self._send_json(
                HTTPStatus.OK,
                {"count": len(entries), "entries": [e.to_dict() for e in entries]},
            )
            return

        if path == "/api/ledger/verify":
            ver = pipe.ledger.verify_chain(raise_on_tamper=False)
            self._send_json(HTTPStatus.OK, ver.to_dict())
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error_code": "NOT_FOUND", "path": path})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        pipe: MyceliumDispatchPipeline = self.server.pipeline  # type: ignore[attr-defined]

        try:
            body = self._read_json_body()
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error_code": "INVALID_JSON_PAYLOAD", "message": str(exc)},
            )
            return

        try:
            if path == "/api/recall/dispatch":
                raw_text = body.get("raw_text")
                if not isinstance(raw_text, str):
                    raise SpawnRequestError("MISSING_RAW_TEXT", "raw_text field must be a string")
                result = pipe.dispatch_request(
                    raw_text=raw_text,
                    request_id=str(body.get("request_id", "HTTP-REQ-001")),
                    check_time_utc=body.get("check_time_utc"),
                    room_demands=body.get("room_demands"),
                    channel_multipliers=body.get("channel_multipliers"),
                    strict_overlap=bool(body.get("strict_overlap", False)),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/gate/inspect":
                raw_records = body.get("records")
                check_time = body.get("check_time_utc")
                if not isinstance(raw_records, list) or not isinstance(check_time, str):
                    raise ValueError("records (list) and check_time_utc (string) are required")
                records = [LotInspectionRecord.from_dict(r) for r in raw_records]
                summary = pipe.gate.screen_lots(
                    records,
                    check_time_utc=check_time,
                    strict_overlap=bool(body.get("strict_overlap", False)),
                )
                self._send_json(HTTPStatus.OK, summary.to_dict())
                return

            if path == "/api/scorer/calibrate":
                raw_cands = body.get("candidates")
                if not isinstance(raw_cands, list):
                    raise ValueError("candidates list is required")
                cands = [
                    ScorerCandidateInput(
                        lot_id=str(c["lot_id"]),
                        strain_code=str(c.get("strain_code", "")),
                        raw_logit=float(c["raw_logit"]),
                        exposure_propensity=float(c.get("exposure_propensity", 0.5)),
                        available_bags=int(c.get("available_bags", 0)),
                    )
                    for c in raw_cands
                ]
                labels = body.get("observed_labels")
                report = pipe.scorer.score_candidates(cands, observed_labels=labels)
                self._send_json(HTTPStatus.OK, report.to_dict())
                return

            if path == "/api/rules/publish":
                if "expected_version" not in body:
                    raise ValueError("expected_version is required")
                self._send_json(HTTPStatus.OK, pipe.publish_policy(body))
                return

            if path == "/api/rules/rollback":
                if "expected_version" not in body or "target_version" not in body:
                    raise ValueError("expected_version and target_version are required")
                self._send_json(HTTPStatus.OK, pipe.rollback_policy(body))
                return

            if path == "/api/ledger/export":
                dest = body.get("destination_path")
                if not isinstance(dest, str) or not dest.strip():
                    raise ValueError("destination_path string is required")
                receipt = pipe.ledger.export_atomic_json(dest)
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return

            if path == "/api/eval/run":
                self._send_json(HTTPStatus.OK, pipe.run_eval_probe(body))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error_code": "NOT_FOUND", "path": path})
        except StaleVersionConflictError as exc:
            self._send_json(HTTPStatus.CONFLICT, exc.to_dict())
        except (
            SpawnRequestError,
            OverlapWindowError,
            QuotaAllocationError,
            RuleValidationError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "error_code": getattr(exc, "code", "INVALID_REQUEST"),
                    "message": str(exc),
                },
            )


def run_server() -> None:
    host = os.environ.get("MYCELIUM_HOST", "0.0.0.0")
    port = int(os.environ.get("MYCELIUM_PORT", "8000"))
    pipe = MyceliumDispatchPipeline()
    server = MyceliumHttpServer((host, port), pipe)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        pipe.close()


if __name__ == "__main__":
    run_server()
