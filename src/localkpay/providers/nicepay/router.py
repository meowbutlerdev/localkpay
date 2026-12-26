"""NicePayments REST API v1 FastAPI router mounted at /nicepay/v1/..."""

from __future__ import annotations

import base64
import hmac
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from localkpay.core.errors import DomainError
from localkpay.providers.nicepay.schemas import (
    NicePayApproveRequest,
    NicePayCancelRequest,
    NicePaySubscribeExpireRequest,
    NicePaySubscribeIssueRequest,
    NicePaySubscribePayRequest,
    NicePaySubscribeRegistRequest,
)
from localkpay.providers.nicepay.service import NicePayService

_nicepay_basic_scheme = HTTPBasic(
    scheme_name="NicePayBasicAuth",
    description=(
        "NicePayments Basic Auth (`clientKey:secretKey`). "
        "Default: username=`S2_test_nicepay_client`, password=`test_nicepay_secret_localkpay`."
    ),
    auto_error=False,
)


def verify_nicepay_auth(
    request: Request,
    _credentials: HTTPBasicCredentials | None = Depends(_nicepay_basic_scheme),
) -> None:
    """Validate NicePayments Basic Auth header: `Basic base64(clientKey + ':' + secretKey)`."""
    auth = request.headers.get("Authorization")
    if not auth or not auth.startswith("Basic "):
        raise DomainError(
            code="4010",
            message=(
                "Authorization 헤더가 필요합니다. "
                "Authorization: Basic {base64(clientKey + ':' + secretKey)} 형식을 사용하세요."
            ),
            status_code=401,
        )
    token = auth[len("Basic ") :].strip()
    try:
        decoded = base64.b64decode(token).decode("utf-8")
    except Exception as exc:
        raise DomainError(
            code="4010",
            message="Basic 인증 헤더의 Base64 디코딩에 실패했습니다.",
            status_code=401,
        ) from exc

    cfg = request.app.state.config
    expected = f"{cfg.nicepay_client_id}:{cfg.nicepay_secret_key}"
    if not hmac.compare_digest(decoded.encode("utf-8"), expected.encode("utf-8")):
        raise DomainError(
            code="4010",
            message="유효하지 않은 나이스페이먼츠 Client Key 또는 Secret Key입니다.",
            status_code=401,
        )


def _get_service(request: Request) -> NicePayService:
    return NicePayService(request.app.state.db, request.app.state.config)


def build_nicepay_router(prefix: str = "/nicepay") -> APIRouter:
    """Build NicePayments REST API v1 router mounted at /nicepay/v1/..."""
    router = APIRouter(
        prefix=prefix,
        tags=["nicepay-v1"],
        dependencies=[Depends(verify_nicepay_auth)],
    )

    @router.post("/v1/payments/{tid}")
    async def approve_payment(
        tid: str,
        payload: NicePayApproveRequest,
        request: Request,
        svc: NicePayService = Depends(_get_service),
    ) -> dict[str, Any]:
        result = svc.approve_payment(tid, payload)
        if result.get("status") == "paid":
            await request.app.state.webhook_dispatcher.dispatch_auto_if_enabled(
                provider="nicepay",
                event="payment.paid",
                payment_ref=tid,
            )
        return result

    @router.post("/v1/payments/{tid}/cancel")
    async def cancel_payment(
        tid: str,
        payload: NicePayCancelRequest,
        request: Request,
        svc: NicePayService = Depends(_get_service),
    ) -> dict[str, Any]:
        result = svc.cancel_payment(tid, payload)
        ev = (
            "payment.partial_canceled"
            if result.get("status") == "partialCancelled"
            else "payment.canceled"
        )
        await request.app.state.webhook_dispatcher.dispatch_auto_if_enabled(
            provider="nicepay",
            event=ev,
            payment_ref=tid,
        )
        return result

    @router.get("/v1/payments/find/{order_id}")
    def get_by_order_id(
        order_id: str,
        svc: NicePayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.get_by_order_id(order_id)

    @router.get("/v1/payments/{tid}")
    def get_by_tid(
        tid: str,
        svc: NicePayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.get_by_tid(tid)

    @router.post("/v1/subscribe/regist")
    def regist_billing_key(
        payload: NicePaySubscribeRegistRequest,
        svc: NicePayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.regist_billing_key(payload)

    @router.post("/v1/subscribe/{tid}/issue")
    def issue_billing_key(
        tid: str,
        payload: NicePaySubscribeIssueRequest,
        svc: NicePayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.issue_billing_key(tid, payload)

    @router.get("/v1/subscribe/{tid}/issue")
    def get_billing_issue(
        tid: str,
        svc: NicePayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.get_billing_issue(tid)

    @router.post("/v1/subscribe/{bid}/payments")
    async def approve_billing(
        bid: str,
        payload: NicePaySubscribePayRequest,
        request: Request,
        svc: NicePayService = Depends(_get_service),
    ) -> dict[str, Any]:
        result = svc.approve_billing(bid, payload)
        await request.app.state.webhook_dispatcher.dispatch_auto_if_enabled(
            provider="nicepay",
            event="payment.paid",
            payment_ref=str(result["tid"]),
        )
        return result

    @router.post("/v1/subscribe/{bid}/expire")
    def expire_billing_key(
        bid: str,
        payload: NicePaySubscribeExpireRequest,
        svc: NicePayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.expire_billing_key(bid, payload)

    return router
