"""KakaoPay Online Payment v1 router + local mock checkout page."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import APIKeyHeader

from localkpay.core.errors import DomainError
from localkpay.providers.kakaopay.schemas import (
    KakaoApproveRequest,
    KakaoCancelRequest,
    KakaoOrderRequest,
    KakaoReadyRequest,
    KakaoSubscriptionManageRequest,
    KakaoSubscriptionRequest,
    render_checkout_html,
)
from localkpay.providers.kakaopay.service import KakaoPayService

_kakaopay_auth_scheme = APIKeyHeader(
    name="Authorization",
    scheme_name="KakaoPayAuth",
    description="Format: `SECRET_KEY test_kakaopay_secret_localkpay` (never KakaoAK)",
    auto_error=False,
)


def verify_kakaopay_auth(
    request: Request,
    _api_key: str | None = Depends(_kakaopay_auth_scheme),
) -> None:
    """Validate KakaoPay `Authorization: SECRET_KEY {key}` and warn on legacy KakaoAK."""
    auth = request.headers.get("Authorization")
    if not auth:
        raise DomainError(
            code="UNAUTHORIZED",
            message=(
                "Authorization 헤더가 필요합니다. "
                "Authorization: SECRET_KEY {SECRET_KEY} 형식을 사용하세요."
            ),
            status_code=401,
        )
    if auth.startswith("KakaoAK "):
        raise DomainError(
            code="DEPRECATED_KAKAOAK_AUTH",
            message=(
                "구 KakaoAK 인증은 중단되었습니다. "
                "Authorization: SECRET_KEY {SECRET_KEY} 형식을 사용하세요."
            ),
            status_code=401,
        )
    if not auth.startswith("SECRET_KEY "):
        raise DomainError(
            code="UNAUTHORIZED",
            message=(
                "인증 헤더 형식이 올바르지 않습니다. "
                "Authorization: SECRET_KEY {SECRET_KEY} 형식을 사용하세요."
            ),
            status_code=401,
        )
    provided = auth[len("SECRET_KEY ") :].strip()
    expected: str = request.app.state.config.kakaopay_secret_key
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise DomainError(
            code="UNAUTHORIZED",
            message="유효하지 않은 KakaoPay SECRET_KEY입니다.",
            status_code=401,
        )


def _get_service(request: Request) -> KakaoPayService:
    return KakaoPayService(request.app.state.db)


def build_kakaopay_router(prefix: str = "") -> APIRouter:
    """Build KakaoPay API router mountable at root or /kakaopay."""
    router = APIRouter(
        prefix=prefix,
        tags=["kakaopay-v1"],
        dependencies=[Depends(verify_kakaopay_auth)],
    )

    @router.post("/online/v1/payment/ready")
    def ready(
        payload: KakaoReadyRequest,
        request: Request,
        svc: KakaoPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        base_url = str(request.base_url).rstrip("/")
        return svc.ready(payload, base_url=base_url)

    @router.post("/online/v1/payment/approve")
    def approve(
        payload: KakaoApproveRequest,
        svc: KakaoPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.approve(payload)

    @router.post("/online/v1/payment/cancel")
    def cancel(
        payload: KakaoCancelRequest,
        svc: KakaoPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.cancel(payload)

    @router.post("/online/v1/payment/order")
    def order(
        payload: KakaoOrderRequest,
        svc: KakaoPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.order(payload)

    @router.post("/online/v1/payment/subscription")
    def subscription(
        payload: KakaoSubscriptionRequest,
        svc: KakaoPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.subscription(payload)

    @router.post("/online/v1/payment/manage/subscription/status")
    def subscription_status(
        payload: KakaoSubscriptionManageRequest,
        svc: KakaoPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.subscription_status(payload)

    @router.post("/online/v1/payment/manage/subscription/inactive")
    def subscription_inactive(
        payload: KakaoSubscriptionManageRequest,
        svc: KakaoPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.subscription_inactive(payload)

    return router


def build_kakaopay_mock_checkout_router() -> APIRouter:
    """Build unauthenticated mock browser checkout router at /_mock/kakaopay/checkout/{tid}."""
    router = APIRouter(tags=["kakaopay-mock-checkout"])

    @router.get("/_mock/kakaopay/checkout/{tid}", response_model=None)
    def mock_checkout(
        tid: str,
        action: str | None = None,
        svc: KakaoPayService = Depends(_get_service),
    ) -> Response:
        if action:
            redirect_url = svc.handle_checkout_action(tid, action)
            return RedirectResponse(url=redirect_url, status_code=302)
        payment = svc.get_checkout_info(tid)
        html = render_checkout_html(
            tid=tid,
            item_name=str(payment.get("item_name") or ""),
            total_amount=int(payment["total_amount"]),
        )
        return HTMLResponse(content=html, status_code=200)

    return router
