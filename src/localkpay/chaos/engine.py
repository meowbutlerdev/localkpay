"""Chaos fault matching, hit counting, and PG-specific error payload generation."""

from __future__ import annotations

import fnmatch
import sqlite3
import uuid
from typing import Any

from localkpay.chaos.models import FaultRule, FaultRuleCreate
from localkpay.core.db import Database, now_utc_iso
from localkpay.core.idempotency import infer_provider_and_endpoint


class ChaosEngine:
    """SQLite-backed chaos fault injection engine."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def add_rule(
        self,
        rule: FaultRuleCreate,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> FaultRule:
        rule_id = f"flt_{uuid.uuid4().hex[:12]}"
        created_at = now_utc_iso()
        method_norm = rule.method.upper() if rule.method else None
        provider_norm = rule.provider.lower() if rule.provider else None
        params = (
            rule_id,
            rule.path,
            method_norm,
            provider_norm,
            rule.mode,
            rule.status_code,
            rule.delay_ms,
            rule.times,
            rule.error_code,
            rule.error_message,
            created_at,
        )
        sql = """
            INSERT INTO fault_rules (
                id, path, method, provider, mode, status_code,
                delay_ms, times, hit_count, error_code, error_message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
        """
        if conn is not None:
            conn.execute(sql, params)
        else:
            with self._db.transaction() as tx_conn:
                tx_conn.execute(sql, params)
        return FaultRule(
            id=rule_id,
            path=rule.path,
            method=method_norm,
            provider=provider_norm,
            mode=rule.mode,
            status_code=rule.status_code,
            delay_ms=rule.delay_ms,
            times=rule.times,
            hit_count=0,
            error_code=rule.error_code,
            error_message=rule.error_message,
            created_at=created_at,
        )

    def list_rules(self) -> list[FaultRule]:
        rows = self._db.fetchall(
            "SELECT * FROM fault_rules ORDER BY created_at ASC, id ASC"
        )
        return [self._row_to_rule(r) for r in rows]

    def clear_rules(self) -> int:
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM fault_rules")
            return cursor.rowcount

    def match_and_consume(self, path: str, method: str) -> FaultRule | None:
        """Find the first matching active fault rule and consume one hit atomically."""
        req_provider, norm_path = infer_provider_and_endpoint(path)
        req_method = method.upper()

        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM fault_rules ORDER BY created_at ASC, id ASC"
            ).fetchall()
            for row in rows:
                rule = self._row_to_rule(dict(row))
                if rule.method and rule.method.upper() != req_method:
                    continue
                if rule.provider and rule.provider.lower() != req_provider:
                    continue
                if not self._path_matches(rule.path, path, norm_path):
                    continue

                new_hits = rule.hit_count + 1
                if rule.times > 0 and new_hits >= rule.times:
                    conn.execute("DELETE FROM fault_rules WHERE id = ?", (rule.id,))
                else:
                    conn.execute(
                        "UPDATE fault_rules SET hit_count = ? WHERE id = ?",
                        (new_hits, rule.id),
                    )
                return rule.model_copy(update={"hit_count": new_hits})
        return None

    @staticmethod
    def _path_matches(pattern: str, raw_path: str, norm_path: str) -> bool:
        _, norm_pattern = infer_provider_and_endpoint(pattern)
        candidates = {raw_path, norm_path}
        patterns = {pattern, norm_pattern}
        for pat in patterns:
            for cand in candidates:
                if pat == cand or fnmatch.fnmatch(cand, pat):
                    return True
        return False

    @staticmethod
    def _row_to_rule(row: dict[str, Any]) -> FaultRule:
        return FaultRule(
            id=str(row["id"]),
            path=str(row["path"]),
            method=row["method"],
            provider=row["provider"],
            mode=row["mode"],
            status_code=int(row["status_code"]),
            delay_ms=int(row["delay_ms"]),
            times=int(row["times"]),
            hit_count=int(row["hit_count"]),
            error_code=row["error_code"],
            error_message=row["error_message"],
            created_at=str(row["created_at"]),
        )


def build_fault_error_body(provider: str, rule: FaultRule) -> dict[str, Any]:
    """Build a provider-compatible error payload for chaos-injected failures."""
    default_msg = (
        "Gateway Timeout (simulated commit_then_fail: payment was committed on PG side)"
        if rule.mode == "commit_then_fail"
        else f"Simulated PG failure ({rule.mode}, HTTP {rule.status_code})"
    )
    message = rule.error_message or default_msg

    if provider == "portone":
        return {
            "type": rule.error_code or "PG_PROVIDER_ERROR",
            "message": message,
        }
    if provider == "kakaopay":
        return {
            "error_code": -780,
            "error_message": message,
            "extras": {
                "method_result_code": rule.error_code or str(rule.status_code),
                "method_result_message": message,
            },
        }
    if provider == "nicepay":
        return {
            "resultCode": rule.error_code or str(rule.status_code),
            "resultMsg": message,
        }
    return {
        "code": rule.error_code or "PROVIDER_ERROR",
        "message": message,
    }
