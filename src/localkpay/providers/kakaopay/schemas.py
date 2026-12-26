"""Pydantic schemas for KakaoPay Online Payment v1 API."""

from __future__ import annotations

import html
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, Field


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
    safe_tid = html.escape(tid)
    safe_item = html.escape(item_name)
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <title>localkpay - KakaoPay Mock Checkout</title>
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
    a.approve {{ background: #fee500; color: #191919; }}
    a.cancel {{ background: #e5e7eb; color: #111827; }}
    a.fail {{ background: #fee2e2; color: #991b1b; }}
  </style>
</head>
<body>
  <h1>카카오페이 로컬 Mock 결제창</h1>
  <div class="meta">
    <div><strong>TID:</strong> {safe_tid}</div>
    <div><strong>상품명:</strong> {safe_item}</div>
    <div><strong>결제금액:</strong> {total_amount:,}원</div>
  </div>
  <div class="actions">
    <a class="btn approve" href="?action=approve">결제 승인</a>
    <a class="btn cancel" href="?action=cancel">결제 취소</a>
    <a class="btn fail" href="?action=fail">결제 실패</a>
  </div>
</body>
</html>"""


def append_query_param(url: str, key: str, value: str) -> str:
    """Append a URL-encoded query parameter safely, preserving existing query and fragment."""
    parts = urlsplit(url)
    query_items = parse_qsl(parts.query, keep_blank_values=True)
    query_items.append((key, value))
    new_query = urlencode(query_items)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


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
