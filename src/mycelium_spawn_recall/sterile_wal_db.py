"""SQLite WAL persistence engine with automatic unwritable-path fallback."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import tempfile
import threading
from typing import Iterator


SCHEMA_DDL = (
    """
    CREATE TABLE IF NOT EXISTS sterile_policy_revisions (
        version_seq INTEGER PRIMARY KEY,
        version_tag TEXT NOT NULL,
        policy_name TEXT NOT NULL,
        status TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        policy_json TEXT NOT NULL,
        authored_by TEXT NOT NULL,
        change_note TEXT NOT NULL,
        created_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS active_sterile_cursor (
        slot_id INTEGER PRIMARY KEY CHECK (slot_id = 1),
        active_version_seq INTEGER NOT NULL,
        active_config_hash TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS spawn_audit_chain (
        seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
        event_kind TEXT NOT NULL,
        request_id TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at_utc TEXT NOT NULL,
        prev_hash TEXT NOT NULL,
        entry_hash TEXT NOT NULL UNIQUE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_audit_chain_req
    ON spawn_audit_chain (request_id, seq_no)
    """,
)


@dataclass(frozen=True)
class WalConnectionStatus:
    """Snapshot describing whether the WAL engine uses disk or fallback storage."""

    requested_path: str
    effective_path: str
    journal_mode: str
    degraded: bool
    fallback_reason: str | None


class SterileWalStore:
    """Thread-safe SQLite WAL store with BEGIN IMMEDIATE locking and fallback."""

    def __init__(self, db_path: str | Path) -> None:
        self._requested_path = str(db_path)
        self._lock = threading.RLock()
        self._degraded = False
        self._fallback_reason: str | None = None
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._effective_path = self._requested_path
        self._journal_mode = "WAL"
        self._conn = self._open_with_fallback(self._requested_path)
        self._bootstrap_schema()

    def _open_with_fallback(self, raw_path: str) -> sqlite3.Connection:
        if raw_path == ":memory:":
            self._effective_path = ":memory:"
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            conn.row_factory = sqlite3.Row
            self._journal_mode = self._apply_pragmas(conn, memory=True)
            return conn
        target = Path(raw_path)
        try:
            self._validate_parent_chain(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(target), timeout=5.0, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            self._journal_mode = self._apply_pragmas(conn, memory=False)
            self._effective_path = str(target)
            return conn
        except (OSError, sqlite3.Error) as exc:
            self._degraded = True
            self._fallback_reason = f"db_path_unwritable:{type(exc).__name__}:{exc}"
            try:
                tmp_dir = tempfile.TemporaryDirectory(prefix="mycelium_wal_fb_")
                self._temp_dir = tmp_dir
                fb_file = Path(tmp_dir.name) / "fallback_sterile.sqlite"
                conn = sqlite3.connect(str(fb_file), timeout=5.0, isolation_level=None, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                self._journal_mode = self._apply_pragmas(conn, memory=False)
                self._effective_path = str(fb_file)
                return conn
            except (OSError, sqlite3.Error) as inner_exc:
                self._fallback_reason = f"{self._fallback_reason}|tmp_failed:{inner_exc}"
                conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                self._journal_mode = self._apply_pragmas(conn, memory=True)
                self._effective_path = ":memory:"
                return conn

    @staticmethod
    def _validate_parent_chain(target: Path) -> None:
        for ancestor in [target.parent, *target.parent.parents]:
            if ancestor.exists() and not ancestor.is_dir():
                raise NotADirectoryError(f"blocker regular file at ancestor: {ancestor}")
        if target.exists() and target.is_dir():
            raise IsADirectoryError(f"target db path is a directory: {target}")

    @staticmethod
    def _apply_pragmas(conn: sqlite3.Connection, memory: bool) -> str:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        if memory:
            row = conn.execute("PRAGMA journal_mode = MEMORY").fetchone()
            return str(row[0]).upper() if row else "MEMORY"
        row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
        conn.execute("PRAGMA synchronous = NORMAL")
        return str(row[0]).upper() if row else "WAL"

    def _bootstrap_schema(self) -> None:
        with self.write_tx() as conn:
            for ddl in SCHEMA_DDL:
                conn.execute(ddl)

    def status(self) -> WalConnectionStatus:
        with self._lock:
            return WalConnectionStatus(
                requested_path=self._requested_path,
                effective_path=self._effective_path,
                journal_mode=self._journal_mode,
                degraded=self._degraded,
                fallback_reason=self._fallback_reason,
            )

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def read_cursor(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            finally:
                if self._temp_dir is not None:
                    self._temp_dir.cleanup()
                    self._temp_dir = None
