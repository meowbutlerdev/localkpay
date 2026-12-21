"""Pydantic schemas for Toss Payments v2 API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class TossConfirmRequest(BaseModel):
    paymentKey: str = Field(..., min_length=1)
    orderId: str = Field(..., min_length=1)
    amount: int


class TossRefundReceiveAccount(BaseModel):
    bank: str
    accountNumber: str
    holderName: str


class TossCancelRequest(BaseModel):
    cancelReason: str = Field(..., min_length=1)
    cancelAmount: int | None = None
    taxFreeAmount: int | None = None
    refundReceiveAccount: TossRefundReceiveAccount | None = None


class TossVirtualAccountRequest(BaseModel):
    amount: int
    orderId: str = Field(..., min_length=1)
    orderName: str = Field(..., min_length=1)
    customerName: str = Field(..., min_length=1)
    bank: str = Field(default="신한")
    validHours: int = Field(default=24, ge=1)
    taxFreeAmount: int = Field(default=0, ge=0)
    customerKey: str | None = None


class TossBillingIssueRequest(BaseModel):
    authKey: str = Field(..., min_length=1)
    customerKey: str = Field(..., min_length=1)
    cardNumber: str | None = None


class TossBillingApproveRequest(BaseModel):
    customerKey: str = Field(..., min_length=1)
    amount: int
    orderId: str = Field(..., min_length=1)
    orderName: str = Field(..., min_length=1)
    taxFreeAmount: int = Field(default=0, ge=0)
    cardInstallmentPlan: int | None = None
    customerEmail: str | None = None
    customerName: str | None = None


def format_toss_payment(
    row: dict[str, Any],
    cancels: list[dict[str, Any]],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Convert internal SQLite payment row + cancels into Toss Payments v2 JSON shape."""
    formatted_cancels = [
        {
            "transactionKey": c["id"],
            "cancelReason": c["cancel_reason"],
            "cancelAmount": int(c["cancel_amount"]),
            "taxFreeAmount": int(c["tax_free_amount"]),
            "taxExemptionAmount": 0,
            "refundableAmount": int(c["refundable_amount"]),
            "easyPayDiscountAmount": 0,
            "canceledAt": c["canceled_at"],
            "cancelStatus": c["status"],
        }
        for c in cancels
    ]

    method_display = {
        "CARD": "카드",
        "VIRTUAL_ACCOUNT": "가상계좌",
        "BILLING": "카드",
        "TRANSFER": "계좌이체",
    }.get(str(row.get("method") or "CARD").upper(), str(row.get("method") or "카드"))

    payload: dict[str, Any] = {
        "version": "2022-11-16",
        "mId": "tvivarepublica",
        "lastTransactionKey": (
            formatted_cancels[-1]["transactionKey"]
            if formatted_cancels
            else metadata.get("transaction_id", row["id"])
        ),
        "paymentKey": row["payment_key"],
        "orderId": row["order_id"],
        "orderName": row.get("item_name") or "localkpay 주문",
        "status": row["status"],
        "requestedAt": row["created_at"],
        "approvedAt": row["approved_at"],
        "currency": row["currency"],
        "totalAmount": int(row["total_amount"]),
        "balanceAmount": int(row["balance_amount"]),
        "suppliedAmount": int(row["supplied_amount"]),
        "vat": int(row["vat"]),
        "taxFreeAmount": int(row["tax_free_amount"]),
        "method": method_display,
        "secret": row["secret"],
        "cancels": formatted_cancels,
    }
    if "virtualAccount" in metadata:
        payload["virtualAccount"] = metadata["virtualAccount"]
    if row.get("billing_key"):
        payload["billingKey"] = row["billing_key"]
    return payload
