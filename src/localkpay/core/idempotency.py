"""Idempotency-Key persistence, replay, and payload mismatch (409) verification."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal

from localkpay.core.db import Database, dumps_json, loads_json, now_utc_iso


@dataclass(frozen=True)
class IdempotencyLookup:
    """Outcome of checking an Idempotency-Key."""

    outcome: Literal["miss", "replay", "conflict"]
    status_code: int = 0
    response_body: str = ""
    response_headers: dict[str, str] | None = None


def hash_request_body(raw_body: bytes) -> str:
    """Compute a deterministic SHA-256 hash of a request payload."""
    if not raw_body:
        return hashlib.sha256(b"").hexdigest()
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
        canonical = json.dumps(
            parsed,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(raw_body).hexdigest()


def infer_provider_and_endpoint(path: str) -> tuple[str, str]:
    """Infer provider name and normalized endpoint path from URL path."""
    if path.startswith("/nicepay/"):
        return "nicepay", path[len("/nicepay") :]
    if path.startswith("/toss/"):
        return "toss", path[len("/toss") :]
    if path.startswith("/v1/"):
        return "toss", path
    if path.startswith("/naverpay/"):
        return "naverpay", path[len("/naverpay") :]
    if path.startswith(
        ("/payments/v1/", "/payments/v2/", "/payments/v2.2/", "/payments/recurrent/")
    ):
        return "naverpay", path
    if path.startswith("/portone/"):
        return "portone", path[len("/portone") :]
    if path.startswith(("/payments/", "/billing-keys", "/payment-schedules")):
        return "portone", path
    if path.startswith("/kakaopay/"):
        return "kakaopay", path[len("/kakaopay") :]
    if path.startswith("/online/"):
        return "kakaopay", path
    return "unknown", path


class IdempotencyStore:
    """SQLite-backed Idempotency-Key store."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def check(
        self,
        *,
        provider: str,
        endpoint: str,
        idempotency_key: str,
        request_hash: str,
    ) -> IdempotencyLookup:
        row = self._db.fetchone(
            """
            SELECT request_hash, status_code, response_body, response_headers_json
            FROM idempotency_records
            WHERE provider = ? AND endpoint = ? AND idempotency_key = ?
            """,
            (provider, endpoint, idempotency_key),
        )
        if row is None:
            return IdempotencyLookup(outcome="miss")
        if row["request_hash"] != request_hash:
            return IdempotencyLookup(outcome="conflict")
        headers_raw = loads_json(row["response_headers_json"])
        headers = {str(k): str(v) for k, v in headers_raw.items()}
        return IdempotencyLookup(
            outcome="replay",
            status_code=int(row["status_code"]),
            response_body=str(row["response_body"]),
            response_headers=headers,
        )

    def save(
        self,
        *,
        provider: str,
        endpoint: str,
        idempotency_key: str,
        request_hash: str,
        status_code: int,
        response_body: str,
        response_headers: dict[str, str] | None = None,
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO idempotency_records (
                    provider, endpoint, idempotency_key, request_hash,
                    status_code, response_body, response_headers_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    provider,
                    endpoint,
                    idempotency_key,
                    request_hash,
                    status_code,
                    response_body,
                    dumps_json(response_headers or {}),
                    now_utc_iso(),
                ),
            )
