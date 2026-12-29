"""Pydantic schemas and HTML helpers for NaverPay Payment REST API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from localkpay.providers._shared import (
    append_query_params as append_query_params,
)
from localkpay.providers._shared import (
    render_mock_checkout_html,
)


class NaverPayReserveRequest(BaseModel):
    """Request payload for POST /payments/v2/reserve."""

    merchantPayKey: str = Field(..., min_length=1)
    productName: str = Field(..., min_length=1)
    totalPayAmount: int
    taxScopeAmount: int = Field(default=0, ge=0)
    taxExScopeAmount: int = Field(default=0, ge=0)
    returnUrl: str = Field(..., min_length=1)
    merchantUserKey: str | None = None
    productCount: int = Field(default=1, ge=1)


class NaverPayApplyRequest(BaseModel):
    """Request payload for POST /payments/v2/apply/payment."""

    paymentId: str = Field(..., min_length=1)


class NaverPayCancelRequest(BaseModel):
    """Request payload for POST /payments/v1/cancel."""

    paymentId: str = Field(..., min_length=1)
    cancelAmount: int
    cancelReason: str = Field(..., min_length=1)
    cancelRequester: str = Field(default="2")
    taxScopeAmount: int | None = Field(default=None, ge=0)
    taxExScopeAmount: int | None = Field(default=None, ge=0)


class NaverPayHistoryRequest(BaseModel):
    """Request payload for POST /payments/v2.2/list/history."""

    paymentId: str = Field(..., min_length=1)


class NaverPayRecurrentRegistReserveRequest(BaseModel):
    """Request payload for POST /payments/recurrent/regist/v1/reserve."""

    actionType: str = Field(default="NEW")
    productCode: str = Field(default="PROD_SUB", min_length=1)
    productName: str = Field(..., min_length=1)
    totalPayAmount: int = Field(default=0, ge=0)
    returnUrl: str = Field(..., min_length=1)
    merchantUserId: str | None = None
    merchantPayId: str | None = None


class NaverPayRecurrentRegistApprovalRequest(BaseModel):
    """Request payload for POST /payments/recurrent/regist/v1/approval."""

    reserveId: str = Field(..., min_length=1)
    tempReceiptId: str | None = None


class NaverPayRecurrentPayReserveRequest(BaseModel):
    """Request payload for POST /payments/recurrent/pay/v3/reserve."""

    recurrentId: str = Field(..., min_length=1)
    totalPayAmount: int
    taxScopeAmount: int = Field(default=0, ge=0)
    taxExScopeAmount: int = Field(default=0, ge=0)
    productName: str = Field(..., min_length=1)
    merchantPayId: str = Field(..., min_length=1)
    merchantUserId: str | None = None
    productCount: int = Field(default=1, ge=1)


class NaverPayRecurrentPayApprovalRequest(BaseModel):
    """Request payload for POST /payments/recurrent/pay/v3/approval."""

    recurrentId: str = Field(..., min_length=1)
    paymentId: str = Field(..., min_length=1)


class NaverPayRecurrentListRequest(BaseModel):
    """Request payload for POST /payments/recurrent/v1/list."""

    recurrentId: str | None = None
    state: str | None = None


class NaverPayRecurrentExpireRequest(BaseModel):
    """Request payload for POST /payments/recurrent/expire/v1/request."""

    recurrentId: str = Field(..., min_length=1)
    expireRequester: str = Field(default="2")
    expireReason: str = Field(default="사용자 해지", min_length=1)


def render_naverpay_checkout_html(
    reserve_id: str,
    product_name: str,
    total_pay_amount: int,
) -> str:
    """Render lightweight local Mock checkout HTML page for NaverPay."""
    return render_mock_checkout_html(
        page_title="localkpay - NaverPay Mock Checkout",
        heading="네이버페이 로컬 Mock 결제창",
        id_label="Reserve ID",
        item_id=reserve_id,
        item_name=product_name,
        amount=total_pay_amount,
        approve_bg="#03c75a",
        approve_fg="#ffffff",
    )


def build_naverpay_history_items(
    payment: dict[str, Any],
    cancels: list[dict[str, Any]],
    metadata: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build NaverPay v2.2/list/history list entries."""
    items: list[dict[str, Any]] = []
    if payment.get("approved_at"):
        orig_tax_ex = int(metadata.get("original_tax_free", payment["tax_free_amount"]))
        orig_tax_scope = int(payment["total_amount"]) - orig_tax_ex
        items.append(
            {
                "paymentId": payment["payment_key"],
                "payHistId": metadata.get("approve_hist_id", f"NH_{payment['id']}"),
                "merchantPayKey": payment["order_id"],
                "productName": payment.get("item_name") or "",
                "admissionTypeCode": "01",
                "admissionState": "SUCCESS",
                "totalPayAmount": int(payment["total_amount"]),
                "taxScopeAmount": orig_tax_scope,
                "taxExScopeAmount": orig_tax_ex,
                "admissionYmdt": payment["approved_at"],
            }
        )
    for c in cancels:
        c_amount = int(c["cancel_amount"])
        c_tax_ex = int(c["tax_free_amount"])
        c_tax_scope = c_amount - c_tax_ex
        items.append(
            {
                "paymentId": payment["payment_key"],
                "payHistId": c["id"],
                "merchantPayKey": payment["order_id"],
                "productName": payment.get("item_name") or "",
                "admissionTypeCode": "03",
                "admissionState": "SUCCESS",
                "totalPayAmount": c_amount,
                "taxScopeAmount": c_tax_scope,
                "taxExScopeAmount": c_tax_ex,
                "cancelReason": c["cancel_reason"],
                "admissionYmdt": c["canceled_at"],
            }
        )
    return items
