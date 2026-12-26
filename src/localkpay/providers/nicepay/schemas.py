"""Pydantic schemas and response formatters for NicePayments REST API v1."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from localkpay.webhooks.signer import sign_nicepay_signature

VBANK_BANKS: dict[str, str] = {
    "003": "IBK기업은행",
    "004": "KB국민은행",
    "011": "NH농협은행",
    "020": "우리은행",
    "081": "하나은행",
    "088": "신한은행",
    "090": "카카오뱅크",
}


class NicePayApproveRequest(BaseModel):
    """Request payload for POST /nicepay/v1/payments/{tid}."""

    amount: int
    orderId: str | None = None
    goodsName: str = Field(default="나이스페이 테스트 상품")
    taxFreeAmt: int = Field(default=0, ge=0)
    ediDate: str | None = None
    signData: str | None = None
    payMethod: str | None = None
    vbankCode: str | None = None
    vbankName: str | None = None
    vbankHolder: str | None = None
    vbankExpDate: str | None = None


class NicePayCancelRequest(BaseModel):
    """Request payload for POST /nicepay/v1/payments/{tid}/cancel."""

    reason: str = Field(..., min_length=1)
    orderId: str = Field(..., min_length=1)
    cancelAmt: int | None = None
    taxFreeAmt: int | None = Field(default=None, ge=0)
    ediDate: str | None = None
    signData: str | None = None
    refundAccount: str | None = None
    refundBankCode: str | None = None
    refundHolder: str | None = None


class NicePaySubscribeRegistRequest(BaseModel):
    """Request payload for POST /nicepay/v1/subscribe/regist (key-in billing key)."""

    orderId: str = Field(..., min_length=1)
    encData: str | None = None
    encMode: str | None = None
    cardNo: str | None = None
    expYear: str | None = None
    expMonth: str | None = None
    idNo: str | None = None
    cardPw: str | None = None
    buyerName: str | None = None
    buyerEmail: str | None = None
    buyerTel: str | None = None
    mallUserId: str | None = None
    ediDate: str | None = None
    signData: str | None = None
    returnCharSet: str | None = None


class NicePaySubscribeIssueRequest(BaseModel):
    """Request payload for POST /nicepay/v1/subscribe/{tid}/issue (2TR billing confirm)."""

    amount: int = 0
    orderId: str | None = None
    mallUserId: str | None = None
    ediDate: str | None = None
    signData: str | None = None
    returnCharSet: str | None = None


class NicePaySubscribePayRequest(BaseModel):
    """Request payload for POST /nicepay/v1/subscribe/{bid}/payments."""

    orderId: str = Field(..., min_length=1)
    amount: int = Field(..., gt=0)
    goodsName: str = Field(..., min_length=1)
    cardQuota: int | str = Field(default="0")
    useShopInterest: bool = Field(default=False)
    buyerName: str | None = None
    buyerTel: str | None = None
    buyerEmail: str | None = None
    taxFreeAmt: int = Field(default=0, ge=0)
    mallReserved: str | None = None
    ediDate: str | None = None
    signData: str | None = None
    returnCharSet: str | None = None


class NicePaySubscribeExpireRequest(BaseModel):
    """Request payload for POST /nicepay/v1/subscribe/{bid}/expire."""

    orderId: str = Field(..., min_length=1)
    ediDate: str | None = None
    signData: str | None = None
    returnCharSet: str | None = None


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

    pay_method = str(payment.get("method") or "card").lower()
    result: dict[str, Any] = {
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
        "payMethod": pay_method,
        "amount": amount,
        "balanceAmt": int(payment["balance_amount"]),
        "cancelledAmt": int(payment["canceled_amount"]),
        "goodsName": payment.get("item_name") or "",
        "currency": payment.get("currency") or "KRW",
        "channel": "pc",
        "approveNo": metadata.get("approve_no")
        if pay_method == "vbank" and payment["status"] == "ready"
        else metadata.get("approve_no", "00001234"),
        "useEscrow": False,
        "receiptUrl": f"/_mock/nicepay/receipt/{tid}",
        "issuedCashReceipt": False,
        "card": metadata.get("card"),
        "vbank": metadata.get("vbank"),
        "cancels": formatted_cancels,
    }
    for opt_key in ("buyerName", "buyerTel", "buyerEmail", "mallReserved", "mallUserId"):
        if opt_key in metadata and metadata[opt_key] is not None:
            result[opt_key] = metadata[opt_key]
    return result


def format_nicepay_billing_issue(
    row: dict[str, Any],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Format an internal billing_keys row into NicePayments v1 issue/regist response."""
    return {
        "resultCode": "0000",
        "resultMsg": "정상 처리되었습니다.",
        "tid": str(metadata.get("tid") or row["id"]),
        "orderId": str(metadata.get("orderId") or ""),
        "bid": str(row["billing_key"]),
        "authDate": str(metadata.get("authDate") or row["created_at"]),
        "cardCode": str(metadata.get("cardCode") or "06"),
        "cardName": str(metadata.get("cardName") or "신한"),
        "mallUserId": row.get("customer_key"),
        "status": str(metadata.get("issueStatus") or "issued"),
        "messageSource": "nicepay",
    }


def format_nicepay_billing_expire(
    *,
    tid: str,
    order_id: str,
    bid: str,
    auth_date: str,
) -> dict[str, Any]:
    """Format NicePayments v1 billing key expiration response."""
    return {
        "resultCode": "0000",
        "resultMsg": "정상 처리되었습니다.",
        "tid": tid,
        "orderId": order_id,
        "bid": bid,
        "authDate": auth_date,
    }
