"""Pydantic schemas for KakaoPay Online Payment v1 API."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from localkpay.providers._shared import append_query_params, render_mock_checkout_html


class KakaoReadyRequest(BaseModel):
    cid: str = Field(..., min_length=1)
    partner_order_id: str = Field(..., min_length=1)
    partner_user_id: str = Field(..., min_length=1)
    item_name: str = Field(..., min_length=1)
    quantity: int = Field(..., ge=1)
    total_amount: int
    tax_free_amount: int = Field(default=0, ge=0)
    vat_amount: int | None = None
    approval_url: str = Field(..., min_length=1)
    cancel_url: str = Field(..., min_length=1)
    fail_url: str = Field(..., min_length=1)


class KakaoApproveRequest(BaseModel):
    cid: str = Field(..., min_length=1)
    tid: str = Field(..., min_length=1)
    partner_order_id: str = Field(..., min_length=1)
    partner_user_id: str = Field(..., min_length=1)
    pg_token: str = Field(..., min_length=1)


class KakaoCancelRequest(BaseModel):
    cid: str = Field(..., min_length=1)
    tid: str = Field(..., min_length=1)
    cancel_amount: int
    cancel_tax_free_amount: int | None = Field(default=None, ge=0)
    cancel_vat_amount: int | None = None
    payload: str | None = None


class KakaoOrderRequest(BaseModel):
    cid: str = Field(..., min_length=1)
    tid: str = Field(..., min_length=1)


class KakaoSubscriptionRequest(BaseModel):
    cid: str = Field(..., min_length=1)
    cid_secret: str | None = None
    sid: str = Field(..., min_length=1)
    partner_order_id: str = Field(..., min_length=1)
    partner_user_id: str = Field(..., min_length=1)
    item_name: str = Field(..., min_length=1)
    quantity: int = Field(..., ge=1)
    total_amount: int
    tax_free_amount: int = Field(default=0, ge=0)
    vat_amount: int | None = None


class KakaoSubscriptionManageRequest(BaseModel):
    """Request payload for /online/v1/payment/manage/subscription/{status,inactive}."""

    cid: str = Field(..., min_length=1)
    cid_secret: str | None = None
    sid: str = Field(..., min_length=1)


def amount_obj(total: int, tax_free: int, vat: int) -> dict[str, int]:
    """Standard KakaoPay Amount object."""
    return {
        "total": total,
        "tax_free": tax_free,
        "vat": vat,
        "point": 0,
        "discount": 0,
        "green_deposit": 0,
    }


def render_checkout_html(tid: str, item_name: str, total_amount: int) -> str:
    """Render lightweight local mock checkout HTML page for browser / E2E testing."""
    return render_mock_checkout_html(
        page_title="localkpay - KakaoPay Mock Checkout",
        heading="카카오페이 로컬 Mock 결제창",
        id_label="TID",
        item_id=tid,
        item_name=item_name,
        amount=total_amount,
        approve_bg="#fee500",
        approve_fg="#191919",
    )


def append_query_param(url: str, key: str, value: str) -> str:
    """Append a URL-encoded query parameter safely, preserving existing query and fragment."""
    return append_query_params(url, {key: value})


def build_action_details(
    payment: dict[str, Any], cancels: list[dict[str, Any]], metadata: dict[str, Any]
) -> list[dict[str, Any]]:
    """Build KakaoPay payment_action_details array."""
    details: list[dict[str, Any]] = []
    if payment.get("approved_at"):
        details.append(
            {
                "aid": metadata.get("approve_aid", f"A{payment['id']}"),
                "approved_at": payment["approved_at"],
                "amount": int(payment["total_amount"]),
                "point_amount": 0,
                "discount_amount": 0,
                "green_deposit": 0,
                "payment_action_type": "PAYMENT",
                "payload": "",
            }
        )
    for c in cancels:
        details.append(
            {
                "aid": c["id"],
                "approved_at": c["canceled_at"],
                "amount": int(c["cancel_amount"]),
                "point_amount": 0,
                "discount_amount": 0,
                "green_deposit": 0,
                "payment_action_type": "CANCEL",
                "payload": c["cancel_reason"],
            }
        )
    return details
