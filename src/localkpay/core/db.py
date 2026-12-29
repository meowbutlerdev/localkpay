"""SQLite storage layer for localkpay."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))


def now_kst_iso() -> str:
    """Return current timestamp in ISO 8601 format with +09:00 offset."""
    return datetime.now(KST).replace(microsecond=0).isoformat()


def now_utc_iso() -> str:
    """Return current UTC timestamp in ISO 8601 format with Z suffix."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    payment_key TEXT,
    order_id TEXT,
    status TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'KRW',
    total_amount INTEGER NOT NULL,
    balance_amount INTEGER NOT NULL,
    supplied_amount INTEGER NOT NULL,
    vat INTEGER NOT NULL,
    tax_free_amount INTEGER NOT NULL DEFAULT 0,
    canceled_amount INTEGER NOT NULL DEFAULT 0,
    secret TEXT,
    method TEXT,
    customer_key TEXT,
    billing_key TEXT,
    pg_token TEXT,
    pg_token_used INTEGER NOT NULL DEFAULT 0,
    cid TEXT,
    sid TEXT,
    item_name TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_provider_key
    ON payments(provider, payment_key)
    WHERE payment_key IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_provider_order
    ON payments(provider, order_id)
    WHERE order_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS cancels (
    id TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    cancel_amount INTEGER NOT NULL,
    tax_free_amount INTEGER NOT NULL DEFAULT 0,
    vat_amount INTEGER NOT NULL DEFAULT 0,
    cancel_reason TEXT NOT NULL,
    refundable_amount INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'DONE',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    canceled_at TEXT NOT NULL,
    FOREIGN KEY(payment_id) REFERENCES payments(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_cancels_payment_id ON cancels(payment_id);

CREATE TABLE IF NOT EXISTS billing_keys (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    billing_key TEXT NOT NULL,
    customer_key TEXT,
    card_number TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(provider, billing_key)
);

CREATE TABLE IF NOT EXISTS idempotency_records (
    provider TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    request_headers_json TEXT NOT NULL DEFAULT '{}',
    response_body TEXT NOT NULL,
    response_headers_json TEXT NOT NULL DEFAULT '{}',
    replay_count INTEGER NOT NULL DEFAULT 0,
    conflict_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY(provider, endpoint, idempotency_key)
);

CREATE TABLE IF NOT EXISTS fault_rules (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    method TEXT,
    provider TEXT,
    mode TEXT NOT NULL,
    status_code INTEGER NOT NULL DEFAULT 504,
    delay_ms INTEGER NOT NULL DEFAULT 0,
    times INTEGER NOT NULL DEFAULT 1,
    hit_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    event_type TEXT NOT NULL,
    event_id TEXT NOT NULL,
    target_url TEXT NOT NULL,
    request_headers_json TEXT NOT NULL,
    request_body TEXT NOT NULL,
    response_status INTEGER,
    response_body TEXT,
    duration_ms REAL,
    attempt INTEGER NOT NULL DEFAULT 1,
    success INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS request_logs (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    idempotency_key TEXT,
    idempotency_outcome TEXT,
    fault_mode TEXT,
    request_headers_json TEXT NOT NULL DEFAULT '{}',
    request_body TEXT NOT NULL DEFAULT '',
    status_code INTEGER NOT NULL,
    response_headers_json TEXT NOT NULL DEFAULT '{}',
    response_body TEXT NOT NULL DEFAULT '',
    duration_ms REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_request_logs_provider ON request_logs(provider);
CREATE INDEX IF NOT EXISTS idx_request_logs_idem
    ON request_logs(idempotency_key)
    WHERE idempotency_key IS NOT NULL;
"""


class Database:
    """Thread-safe SQLite wrapper supporting in-memory and file-backed persistence."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            parent = Path(db_path).parent
            parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._reset_hooks: list[Callable[[], None]] = []
        self._pending_reset_hooks = False
        self._conn = sqlite3.connect(
            db_path,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.executescript(SCHEMA_SQL)
            idem_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(idempotency_records)").fetchall()
            }
            if "request_headers_json" not in idem_cols:
                self._conn.execute(
                    "ALTER TABLE idempotency_records "
                    "ADD COLUMN request_headers_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "replay_count" not in idem_cols:
                self._conn.execute(
                    "ALTER TABLE idempotency_records "
                    "ADD COLUMN replay_count INTEGER NOT NULL DEFAULT 0"
                )
            if "conflict_count" not in idem_cols:
                self._conn.execute(
                    "ALTER TABLE idempotency_records "
                    "ADD COLUMN conflict_count INTEGER NOT NULL DEFAULT 0"
                )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute statements inside an atomic SQLite transaction."""
        hooks_to_run: list[Callable[[], None]] = []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            self._pending_reset_hooks = False
            try:
                yield self._conn
                self._conn.execute("COMMIT;")
            except Exception:
                self._pending_reset_hooks = False
                self._conn.execute("ROLLBACK;")
                raise
            if self._pending_reset_hooks:
                self._pending_reset_hooks = False
                hooks_to_run = list(self._reset_hooks)
        for hook in hooks_to_run:
            hook()

    def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        with self._lock:
            self._conn.execute(sql, params)

    def register_reset_hook(self, hook: Callable[[], None]) -> None:
        """Register an in-memory state cleanup callback invoked on sandbox reset."""
        with self._lock:
            self._reset_hooks.append(hook)

    def reset(self, conn: sqlite3.Connection | None = None) -> None:
        """Delete all sandbox state across every table and notify reset hooks."""
        def _clear(c: sqlite3.Connection) -> None:
            c.execute("DELETE FROM cancels;")
            c.execute("DELETE FROM payments;")
            c.execute("DELETE FROM billing_keys;")
            c.execute("DELETE FROM idempotency_records;")
            c.execute("DELETE FROM fault_rules;")
            c.execute("DELETE FROM webhook_deliveries;")
            c.execute("DELETE FROM request_logs;")

        if conn is not None:
            _clear(conn)
            self._pending_reset_hooks = True
        else:
            with self.transaction() as tx_conn:
                _clear(tx_conn)
                self._pending_reset_hooks = True

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def dumps_json(data: Any) -> str:
    """Serialize data to compact UTF-8 JSON string."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def loads_json(raw: str | None) -> dict[str, Any]:
    """Deserialize JSON string into dict safely."""
    if not raw:
        return {}
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}
