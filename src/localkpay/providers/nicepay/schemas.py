"""Pydantic schemas and response formatters for NicePayments REST API v1."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from localkpay.webhooks.signer import sign_nicepay_signature


class NicePayApproveRequest(BaseModel):
    """Request payload for POST /nicepay/v1/payments/{tid}."""

    amount: int
    orderId: str | None = None
    goodsName: str = Field(default="나이스페이 테스트 상품")
    taxFreeAmt: int = Field(default=0, ge=0)
    ediDate: str | None = None
    signData: str | None = None


class NicePayCancelRequest(BaseModel):
    """Request payload for POST /nicepay/v1/payments/{tid}/cancel."""

    reason: str = Field(..., min_length=1)
    orderId: str = Field(..., min_length=1)
    cancelAmt: int | None = None
    taxFreeAmt: int | None = Field(default=None, ge=0)
    ediDate: str | None = None
    signData: str | None = None


def format_nicepay_payment(
    payment: dict[str, Any],
    cancels: list[dict[str, Any]],
    metadata: dict[str, Any],
    *,
    secret_key: str,
) -> dict[str, Any]:
    """Format an internal payment row into NicePayments v1 response JSON."""
    tid = str(payment["payment_key"])
    amount = int(payment["total_amount"])
    edi_date = str(metadata.get("edi_date") or payment["updated_at"])
    sig = sign_nicepay_signature(tid, amount, edi_date, secret_key)

    formatted_cancels = [
        {
            "tid": c["id"],
            "amount": int(c["cancel_amount"]),
            "cancelledAt": c["canceled_at"],
            "reason": c["cancel_reason"],
            "receiptUrl": f"/_mock/nicepay/receipt/{c['id']}",
            "couponAmt": 0,
        }
        for c in cancels
    ]

    return {
        "resultCode": "0000",
        "resultMsg": "정상 처리되었습니다.",
        "tid": tid,
        "cancelledTid": cancels[-1]["id"] if cancels else None,
        "orderId": payment["order_id"],
        "ediDate": edi_date,
        "signature": sig,
        "status": payment["status"],
        "paidAt": payment.get("approved_at"),
        "failedAt": None,
        "cancelledAt": cancels[-1]["canceled_at"] if cancels else None,
        "payMethod": str(payment.get("method") or "card").lower(),
        "amount": amount,
        "balanceAmt": int(payment["balance_amount"]),
        "cancelledAmt": int(payment["canceled_amount"]),
        "goodsName": payment.get("item_name") or "",
        "currency": payment.get("currency") or "KRW",
        "channel": "pc",
        "approveNo": metadata.get("approve_no", "00001234"),
        "useEscrow": False,
        "cancels": formatted_cancels,
    }
