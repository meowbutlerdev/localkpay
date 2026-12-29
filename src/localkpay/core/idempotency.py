"""Idempotency-Key persistence, replay, and payload mismatch (409) verification."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Literal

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
        with self._db.transaction() as conn:
            row = conn.execute(
                """
                SELECT request_hash, status_code, response_body, response_headers_json
                FROM idempotency_records
                WHERE provider = ? AND endpoint = ? AND idempotency_key = ?
                """,
                (provider, endpoint, idempotency_key),
            ).fetchone()
            if row is None:
                return IdempotencyLookup(outcome="miss")
            if row["request_hash"] != request_hash:
                conn.execute(
                    """
                    UPDATE idempotency_records
                    SET conflict_count = conflict_count + 1
                    WHERE provider = ? AND endpoint = ? AND idempotency_key = ?
                    """,
                    (provider, endpoint, idempotency_key),
                )
                return IdempotencyLookup(outcome="conflict")
            conn.execute(
                """
                UPDATE idempotency_records
                SET replay_count = replay_count + 1
                WHERE provider = ? AND endpoint = ? AND idempotency_key = ?
                """,
                (provider, endpoint, idempotency_key),
            )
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
        request_headers: dict[str, str] | None = None,
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO idempotency_records (
                    provider, endpoint, idempotency_key, request_hash,
                    status_code, request_headers_json, response_body,
                    response_headers_json, replay_count, conflict_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                """,
                (
                    provider,
                    endpoint,
                    idempotency_key,
                    request_hash,
                    status_code,
                    dumps_json(request_headers or {}),
                    response_body,
                    dumps_json(response_headers or {}),
                    now_utc_iso(),
                ),
            )

    def _build_filter_clause(
        self,
        *,
        provider: str | None = None,
        idempotency_key: str | None = None,
        q: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        if idempotency_key:
            clauses.append("idempotency_key = ?")
            params.append(idempotency_key)
        if q:
            like = f"%{q.lower()}%"
            clauses.append("(LOWER(idempotency_key) LIKE ? OR LOWER(endpoint) LIKE ?)")
            params.extend([like, like])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def count_records(
        self,
        *,
        provider: str | None = None,
        idempotency_key: str | None = None,
        q: str | None = None,
    ) -> int:
        where_sql, params = self._build_filter_clause(
            provider=provider,
            idempotency_key=idempotency_key,
            q=q,
        )
        row = self._db.fetchone(
            f"SELECT COUNT(*) AS cnt FROM idempotency_records {where_sql}",
            tuple(params),
        )
        return int(row["cnt"]) if row else 0

    def list_records(
        self,
        *,
        provider: str | None = None,
        idempotency_key: str | None = None,
        q: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._build_filter_clause(
            provider=provider,
            idempotency_key=idempotency_key,
            q=q,
        )
        params.extend([limit, offset])
        rows = self._db.fetchall(
            f"SELECT * FROM idempotency_records {where_sql} ORDER BY rowid DESC LIMIT ? OFFSET ?",
            tuple(params),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            req_hdrs = loads_json(item.pop("request_headers_json", "{}"))
            resp_hdrs = loads_json(item.pop("response_headers_json", "{}"))
            item["request_headers"] = {str(k): str(v) for k, v in req_hdrs.items()}
            item["response_headers"] = {str(k): str(v) for k, v in resp_hdrs.items()}
            item["replay_count"] = int(item.get("replay_count") or 0)
            item["conflict_count"] = int(item.get("conflict_count") or 0)
            result.append(item)
        return result
