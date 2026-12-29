"""Shared SQLite repository helpers for payments and cancels across providers."""

from __future__ import annotations

import sqlite3
from typing import Any

from localkpay.core.db import Database, dumps_json
from localkpay.core.errors import DomainError
from localkpay.core.models import AmountBreakdown, CancelTransition, ProviderName


def insert_payment(
    conn: sqlite3.Connection,
    *,
    internal_id: str,
    provider: ProviderName,
    payment_key: str | None,
    order_id: str | None,
    status: str,
    breakdown: AmountBreakdown,
    created_at: str,
    updated_at: str,
    currency: str = "KRW",
    secret: str | None = None,
    method: str | None = None,
    customer_key: str | None = None,
    billing_key: str | None = None,
    pg_token: str | None = None,
    pg_token_used: bool = False,
    cid: str | None = None,
    sid: str | None = None,
    item_name: str | None = None,
    metadata: dict[str, Any] | None = None,
    approved_at: str | None = None,
) -> dict[str, Any]:
    """Insert a new payment row inside an active transaction and return it."""
    try:
        conn.execute(
            """
            INSERT INTO payments (
                id, provider, payment_key, order_id, status, currency,
                total_amount, balance_amount, supplied_amount, vat,
                tax_free_amount, canceled_amount, secret, method,
                customer_key, billing_key, pg_token, pg_token_used,
                cid, sid, item_name, metadata_json,
                created_at, updated_at, approved_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, 0, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?
            )
            """,
            (
                internal_id,
                provider,
                payment_key,
                order_id,
                status,
                currency,
                breakdown.total_amount,
                breakdown.balance_amount,
                breakdown.supplied_amount,
                breakdown.vat,
                breakdown.tax_free_amount,
                secret,
                method,
                customer_key,
                billing_key,
                pg_token,
                1 if pg_token_used else 0,
                cid,
                sid,
                item_name,
                dumps_json(metadata or {}),
                created_at,
                updated_at,
                approved_at,
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise DomainError(
            code="DUPLICATED_PAYMENT",
            message=(
                f"이미 존재하는 {provider} 결제입니다 "
                f"(order_id={order_id!r}, payment_key={payment_key!r})."
            ),
            status_code=409,
        ) from exc
    row = conn.execute("SELECT * FROM payments WHERE id = ?", (internal_id,)).fetchone()
    assert row is not None
    return dict(row)


def insert_cancel(
    conn: sqlite3.Connection,
    *,
    cancel_id: str,
    payment_id: str,
    provider: ProviderName,
    transition: CancelTransition,
    cancel_reason: str,
    canceled_at: str,
    status: str = "DONE",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Insert a validated cancellation row inside an active transaction and return it."""
    conn.execute(
        """
        INSERT INTO cancels (
            id, payment_id, provider, cancel_amount, tax_free_amount,
            vat_amount, cancel_reason, refundable_amount, status,
            metadata_json, canceled_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cancel_id,
            payment_id,
            provider,
            transition.cancel_amount,
            transition.cancel_tax_free_amount,
            transition.cancel_vat_amount,
            cancel_reason,
            transition.new_balance_amount,
            status,
            dumps_json(metadata or {}),
            canceled_at,
        ),
    )
    row = conn.execute("SELECT * FROM cancels WHERE id = ?", (cancel_id,)).fetchone()
    assert row is not None
    return dict(row)


def fetch_cancels_for_payment(db: Database, payment_id: str) -> list[dict[str, Any]]:
    """Return all cancels for a payment ordered chronologically."""
    return db.fetchall(
        "SELECT * FROM cancels WHERE payment_id = ? ORDER BY canceled_at ASC",
        (payment_id,),
    )


def fetch_all_cancels_grouped(
    db: Database, *, provider: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Fetch cancels in a single query and group them by payment_id."""
    if provider:
        rows = db.fetchall(
            "SELECT * FROM cancels WHERE provider = ? ORDER BY canceled_at ASC",
            (provider,),
        )
    else:
        rows = db.fetchall("SELECT * FROM cancels ORDER BY canceled_at ASC")
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["payment_id"]), []).append(row)
    return grouped
