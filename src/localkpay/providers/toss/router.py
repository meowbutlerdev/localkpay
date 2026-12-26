"""Toss Payments v2 FastAPI router supporting both /v1/... and /toss/v1/... paths."""

from __future__ import annotations

import base64
import hmac
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from localkpay.core.errors import DomainError
from localkpay.providers.toss.schemas import (
    TossBillingApproveRequest,
    TossBillingIssueRequest,
    TossCancelRequest,
    TossConfirmRequest,
    TossVirtualAccountRequest,
)
from localkpay.providers.toss.service import TossService

_toss_basic_scheme = HTTPBasic(
    scheme_name="TossBasicAuth",
    description="Toss Payments v2 Basic Auth. Username=`test_sk_localkpay`, Password=(empty).",
    auto_error=False,
)


def verify_toss_auth(
    request: Request,
    _credentials: HTTPBasicCredentials | None = Depends(_toss_basic_scheme),
) -> None:
    """Validate Toss Payments Basic Auth header: `Basic base64(secretKey + ':')`."""
    auth = request.headers.get("Authorization")
    if not auth or not auth.startswith("Basic "):
        raise DomainError(
            code="UNAUTHORIZED_KEY",
            message=(
                "인증되지 않은 시크릿 키 혹은 클라이언트 키 입니다. "
                "Authorization: Basic {base64(secretKey + ':')} 형식을 사용하세요."
            ),
            status_code=401,
        )
    token = auth[len("Basic ") :].strip()
    try:
        decoded = base64.b64decode(token).decode("utf-8")
    except Exception as exc:
        raise DomainError(
            code="UNAUTHORIZED_KEY",
            message="Basic 인증 헤더의 Base64 디코딩에 실패했습니다.",
            status_code=401,
        ) from exc

    expected_secret: str = request.app.state.config.toss_secret_key
    if not hmac.compare_digest(decoded.encode("utf-8"), f"{expected_secret}:".encode()):
        raise DomainError(
            code="UNAUTHORIZED_KEY",
            message="시크릿 키가 올바르지 않습니다.",
            status_code=401,
        )


def _get_service(request: Request) -> TossService:
    return TossService(request.app.state.db, request.app.state.config)


def build_toss_router(prefix: str = "") -> APIRouter:
    """Build Toss Payments v2 router mountable at root or /toss."""
    router = APIRouter(
        prefix=prefix,
        tags=["toss-v2"],
        dependencies=[Depends(verify_toss_auth)],
    )

    @router.post("/v1/payments/confirm")
    async def confirm_payment(
        payload: TossConfirmRequest,
        request: Request,
        svc: TossService = Depends(_get_service),
    ) -> dict[str, Any]:
        result = svc.confirm_payment(payload)
        await request.app.state.webhook_dispatcher.dispatch_auto_if_enabled(
            provider="toss",
            event="payment.done",
            payment_ref=str(result["paymentKey"]),
        )
        return result

    @router.get("/v1/payments/orders/{order_id}")
    def get_by_order_id(
        order_id: str,
        svc: TossService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.get_by_order_id(order_id)

    @router.get("/v1/payments/{payment_key}")
    def get_by_payment_key(
        payment_key: str,
        svc: TossService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.get_by_payment_key(payment_key)

    @router.post("/v1/payments/{payment_key}/cancel")
    async def cancel_payment(
        payment_key: str,
        payload: TossCancelRequest,
        request: Request,
        svc: TossService = Depends(_get_service),
    ) -> dict[str, Any]:
        result = svc.cancel_payment(payment_key, payload)
        ev = (
            "payment.partial_canceled"
            if result.get("status") == "PARTIAL_CANCELED"
            else "payment.canceled"
        )
        await request.app.state.webhook_dispatcher.dispatch_auto_if_enabled(
            provider="toss",
            event=ev,
            payment_ref=payment_key,
        )
        return result

    @router.post("/v1/virtual-accounts")
    def create_virtual_account(
        payload: TossVirtualAccountRequest,
        svc: TossService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.create_virtual_account(payload)

    @router.post("/v1/billing/authorizations/issue")
    def issue_billing_key(
        payload: TossBillingIssueRequest,
        svc: TossService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.issue_billing_key(payload)

    @router.post("/v1/billing/{billing_key}")
    async def approve_billing(
        billing_key: str,
        payload: TossBillingApproveRequest,
        request: Request,
        svc: TossService = Depends(_get_service),
    ) -> dict[str, Any]:
        result = svc.approve_billing(billing_key, payload)
        await request.app.state.webhook_dispatcher.dispatch_auto_if_enabled(
            provider="toss",
            event="payment.done",
            payment_ref=str(result["paymentKey"]),
        )
        return result

    return router
