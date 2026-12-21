"""Pydantic schemas for PortOne V2 API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class PortOnePreRegisterRequest(BaseModel):
    totalAmount: int
    taxFreeAmount: int = Field(default=0, ge=0)
    currency: str = Field(default="KRW")
    storeId: str | None = None
    orderName: str | None = None


class PortOneCancelRequest(BaseModel):
    amount: int | None = None
    taxFreeAmount: int | None = None
    reason: str = Field(..., min_length=1)
    storeId: str | None = None


class PortOneAmountInput(BaseModel):
    total: int
    taxFree: int = Field(default=0, ge=0)


class PortOneBillingKeyPayRequest(BaseModel):
    billingKey: str = Field(..., min_length=1)
    orderName: str = Field(..., min_length=1)
    amount: PortOneAmountInput
    currency: str = Field(default="KRW")
    storeId: str | None = None
    customer: dict[str, Any] | None = None


def format_portone_cancellation(cancel_row: dict[str, Any]) -> dict[str, Any]:
    """Convert internal cancel row into PortOne V2 Cancellation object."""
    return {
        "status": "SUCCEEDED",
        "id": cancel_row["id"],
        "pgCancellationId": f"pg_{cancel_row['id']}",
        "totalAmount": int(cancel_row["cancel_amount"]),
        "taxFreeAmount": int(cancel_row["tax_free_amount"]),
        "vatAmount": int(cancel_row["vat_amount"]),
        "reason": cancel_row["cancel_reason"],
        "cancelledAt": cancel_row["canceled_at"],
    }


def format_portone_payment(
    row: dict[str, Any],
    cancels: list[dict[str, Any]],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Convert internal payment row + cancels into PortOne V2 Payment object."""
    status = str(row["status"])
    total = int(row["total_amount"])
    canceled = int(row["canceled_amount"])
    balance = int(row["balance_amount"])
    is_paid_state = status in {"PAID", "PARTIAL_CANCELLED", "CANCELLED"}

    return {
        "status": status,
        "id": row["payment_key"],
        "transactionId": metadata.get("transaction_id", row["id"]),
        "merchantId": "merchant-localkpay",
        "storeId": metadata.get("store_id", "store-localkpay"),
        "orderName": row.get("item_name") or f"주문 {row['payment_key']}",
        "currency": row["currency"],
        "amount": {
            "total": total,
            "taxFree": int(row["tax_free_amount"]),
            "vat": int(row["vat"]),
            "supply": int(row["supplied_amount"]),
            "paid": total if is_paid_state else 0,
            "cancelled": canceled,
            "cancellable": balance if is_paid_state else 0,
        },
        "requestedAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "paidAt": row["approved_at"],
        "cancellations": [format_portone_cancellation(c) for c in cancels],
    }
