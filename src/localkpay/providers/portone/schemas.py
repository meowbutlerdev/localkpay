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


class PortOneIssueBillingKeyRequest(BaseModel):
    storeId: str | None = None
    channelKey: str | None = None
    customer: dict[str, Any] | None = None
    method: dict[str, Any] = Field(default_factory=dict)
    customData: str | None = None


class PortOnePaymentSchedulePaymentInput(BaseModel):
    billingKey: str = Field(..., min_length=1)
    orderName: str = Field(..., min_length=1)
    amount: PortOneAmountInput
    currency: str = Field(default="KRW")
    storeId: str | None = None
    channelKey: str | None = None
    customer: dict[str, Any] | None = None
    isCulturalExpense: bool = False
    isEscrow: bool = False
    customData: str | None = None


class PortOneCreatePaymentScheduleRequest(BaseModel):
    payment: PortOnePaymentSchedulePaymentInput
    timeToPay: str = Field(..., min_length=1)


class PortOneRevokePaymentSchedulesRequest(BaseModel):
    storeId: str | None = None
    billingKey: str | None = None
    scheduleIds: list[str] | None = None


def build_portone_channel(channel_key: str) -> dict[str, str]:
    """Build a PortOne V2 SelectedChannel object satisfying SDK required fields."""
    return {
        "type": "TEST",
        "id": "channel-localkpay",
        "key": channel_key,
        "pgProvider": "TOSSPAYMENTS",
        "pgMerchantId": "pg-merchant-localkpay",
    }


def format_portone_billing_key(
    row: dict[str, Any],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Convert internal billing_keys row into PortOne V2 BillingKeyInfo object."""
    status = str(row["status"])
    channel_key = str(metadata.get("channel_key", "channel-key-localkpay"))
    result: dict[str, Any] = {
        "status": status,
        "billingKey": row["billing_key"],
        "merchantId": "merchant-localkpay",
        "storeId": metadata.get("store_id", "store-localkpay"),
        "channels": [build_portone_channel(channel_key)],
        "methods": [
            {
                "type": "BillingKeyPaymentMethodCard",
                "card": {
                    "number": row.get("card_number") or "433012******1234",
                },
            }
        ],
        "issuedAt": row["created_at"],
    }
    if metadata.get("customer"):
        result["customer"] = metadata["customer"]
    elif row.get("customer_key"):
        result["customer"] = {"id": row["customer_key"]}
    if metadata.get("custom_data") is not None:
        result["customData"] = metadata["custom_data"]
    if status == "DELETED" and metadata.get("deleted_at"):
        result["deletedAt"] = metadata["deleted_at"]
    return result


def format_portone_payment_schedule(
    row: dict[str, Any],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Convert internal scheduled payment row into PortOne V2 PaymentSchedule object."""
    status = str(row["status"])
    customer = metadata.get("customer") or (
        {"id": row["customer_key"]} if row.get("customer_key") else {}
    )
    custom_data = metadata.get("custom_data")
    result: dict[str, Any] = {
        "status": status,
        "id": metadata.get("schedule_id", row["id"]),
        "merchantId": "merchant-localkpay",
        "storeId": metadata.get("store_id", "store-localkpay"),
        "paymentId": row["payment_key"],
        "billingKey": row["billing_key"],
        "orderName": row.get("item_name") or f"주문 {row['payment_key']}",
        "totalAmount": int(row["total_amount"]),
        "taxFreeAmount": int(row["tax_free_amount"]),
        "currency": row["currency"],
        "isCulturalExpense": bool(metadata.get("is_cultural_expense", False)),
        "isEscrow": bool(metadata.get("is_escrow", False)),
        "customer": customer,
        "customData": "" if custom_data is None else str(custom_data),
        "timeToPay": metadata.get("time_to_pay"),
        "createdAt": row["created_at"],
    }
    if status == "REVOKED" and metadata.get("revoked_at"):
        result["revokedAt"] = metadata["revoked_at"]
    return result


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
