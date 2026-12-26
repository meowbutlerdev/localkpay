"""Pydantic schemas and HTML helpers for NaverPay Payment REST API."""

from __future__ import annotations

import html
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, Field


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


def append_query_params(url: str, params: dict[str, str]) -> str:
    """Safely append one or more URL-encoded query parameters, preserving fragment."""
    parts = urlsplit(url)
    query_items = parse_qsl(parts.query, keep_blank_values=True)
    query_items.extend(params.items())
    new_query = urlencode(query_items)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def render_naverpay_checkout_html(
    reserve_id: str,
    product_name: str,
    total_pay_amount: int,
) -> str:
    """Render lightweight local Mock checkout HTML page for NaverPay."""
    safe_reserve_id = html.escape(reserve_id)
    safe_product = html.escape(product_name)
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <title>localkpay - NaverPay Mock Checkout</title>
  <style>
    body {{
      font-family: -apple-system, sans-serif;
      max-width: 420px; margin: 48px auto; padding: 24px;
      border: 1px solid #e5e7eb; border-radius: 12px;
    }}
    h1 {{ font-size: 18px; margin-bottom: 12px; }}
    .meta {{ color: #4b5563; font-size: 14px; margin-bottom: 20px; }}
    .actions {{ display: flex; flex-direction: column; gap: 10px; }}
    a.btn {{
      display: block; text-align: center; padding: 12px;
      border-radius: 8px; text-decoration: none; font-weight: 600;
    }}
    a.approve {{ background: #03c75a; color: #ffffff; }}
    a.cancel {{ background: #e5e7eb; color: #111827; }}
    a.fail {{ background: #fee2e2; color: #991b1b; }}
  </style>
</head>
<body>
  <h1>네이버페이 로컬 Mock 결제창</h1>
  <div class="meta">
    <div><strong>Reserve ID:</strong> {safe_reserve_id}</div>
    <div><strong>상품명:</strong> {safe_product}</div>
    <div><strong>결제금액:</strong> {total_pay_amount:,}원</div>
  </div>
  <div class="actions">
    <a class="btn approve" href="?action=approve">결제 승인</a>
    <a class="btn cancel" href="?action=cancel">결제 취소</a>
    <a class="btn fail" href="?action=fail">결제 실패</a>
  </div>
</body>
</html>"""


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
