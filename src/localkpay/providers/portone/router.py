"""PortOne V2 FastAPI router supporting both /payments/... and /portone/payments/... paths."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.security import APIKeyHeader

from localkpay.core.errors import DomainError
from localkpay.providers.portone.schemas import (
    PortOneBillingKeyPayRequest,
    PortOneCancelRequest,
    PortOnePreRegisterRequest,
)
from localkpay.providers.portone.service import PortOneService

_portone_auth_scheme = APIKeyHeader(
    name="Authorization",
    scheme_name="PortOneAuth",
    description="Format: `PortOne test_portone_secret_localkpay`",
    auto_error=False,
)


def verify_portone_auth(
    request: Request,
    _api_key: str | None = Depends(_portone_auth_scheme),
) -> None:
    """Validate PortOne V2 API secret header: `Authorization: PortOne {apiSecret}`."""
    auth = request.headers.get("Authorization")
    if not auth or not auth.startswith("PortOne "):
        raise DomainError(
            code="UNAUTHORIZED",
            message=(
                "인증 헤더가 누락되었거나 형식이 올바르지 않습니다. "
                "Authorization: PortOne {apiSecret} 형식을 사용하세요."
            ),
            status_code=401,
        )
    provided = auth[len("PortOne ") :].strip()
    expected: str = request.app.state.config.portone_api_secret
    if not hmac.compare_digest(provided, expected):
        raise DomainError(
            code="UNAUTHORIZED",
            message="유효하지 않은 PortOne API Secret입니다.",
            status_code=401,
        )


def _get_service(request: Request) -> PortOneService:
    return PortOneService(request.app.state.db)


def build_portone_router(prefix: str = "") -> APIRouter:
    """Build PortOne V2 router mountable at root or /portone."""
    router = APIRouter(
        prefix=prefix,
        tags=["portone-v2"],
        dependencies=[Depends(verify_portone_auth)],
    )

    @router.post("/payments/{payment_id}/pre-register")
    def pre_register(
        payment_id: str,
        payload: PortOnePreRegisterRequest,
        svc: PortOneService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.pre_register(payment_id, payload)

    @router.get("/payments/{payment_id}")
    def get_payment(
        payment_id: str,
        svc: PortOneService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.get_payment(payment_id)

    @router.post("/payments/{payment_id}/cancel")
    async def cancel_payment(
        payment_id: str,
        payload: PortOneCancelRequest,
        request: Request,
        svc: PortOneService = Depends(_get_service),
    ) -> dict[str, Any]:
        result = svc.cancel_payment(payment_id, payload)
        current = svc.get_payment(payment_id)
        ev = (
            "payment.partial_canceled"
            if current.get("status") == "PARTIAL_CANCELLED"
            else "payment.canceled"
        )
        await request.app.state.webhook_dispatcher.dispatch_auto_if_enabled(
            provider="portone",
            event=ev,
            payment_ref=payment_id,
        )
        return result

    @router.post("/payments/{payment_id}/billing-key")
    async def pay_with_billing_key(
        payment_id: str,
        payload: PortOneBillingKeyPayRequest,
        request: Request,
        svc: PortOneService = Depends(_get_service),
    ) -> dict[str, Any]:
        result = svc.pay_with_billing_key(payment_id, payload)
        await request.app.state.webhook_dispatcher.dispatch_auto_if_enabled(
            provider="portone",
            event="payment.paid",
            payment_ref=payment_id,
        )
        return result

    return router
