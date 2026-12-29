"""NaverPay Payment REST API router + local Mock checkout page."""

from __future__ import annotations

import hmac
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import APIKeyHeader

from localkpay.core.errors import DomainError
from localkpay.http_utils import MAX_MOCK_CHECKOUT_BODY_BYTES, read_body_limited
from localkpay.providers.naverpay.schemas import (
    NaverPayApplyRequest,
    NaverPayCancelRequest,
    NaverPayHistoryRequest,
    NaverPayRecurrentExpireRequest,
    NaverPayRecurrentListRequest,
    NaverPayRecurrentPayApprovalRequest,
    NaverPayRecurrentPayReserveRequest,
    NaverPayRecurrentRegistApprovalRequest,
    NaverPayRecurrentRegistReserveRequest,
    NaverPayReserveRequest,
    render_naverpay_checkout_html,
)
from localkpay.providers.naverpay.service import NaverPayService

_naver_id_scheme = APIKeyHeader(
    name="X-Naver-Client-Id",
    scheme_name="NaverPayClientId",
    description="Default: `test_npay_client_id`",
    auto_error=False,
)
_naver_secret_scheme = APIKeyHeader(
    name="X-Naver-Client-Secret",
    scheme_name="NaverPayClientSecret",
    description="Default: `test_npay_client_secret`",
    auto_error=False,
)


def verify_naverpay_auth(
    request: Request,
    _client_id: str | None = Depends(_naver_id_scheme),
    _client_secret: str | None = Depends(_naver_secret_scheme),
) -> None:
    """Validate NaverPay `X-Naver-Client-Id` and `X-Naver-Client-Secret` headers."""
    client_id = (request.headers.get("X-Naver-Client-Id") or "").strip()
    client_secret = (request.headers.get("X-Naver-Client-Secret") or "").strip()
    expected_id: str = request.app.state.config.naverpay_client_id
    expected_secret: str = request.app.state.config.naverpay_client_secret

    if not client_id or not client_secret:
        raise DomainError(
            code="AuthenticationFailed",
            message=(
                "X-Naver-Client-Id 및 X-Naver-Client-Secret 헤더가 필요합니다."
            ),
            status_code=401,
        )
    if not (
        hmac.compare_digest(client_id.encode("utf-8"), expected_id.encode("utf-8"))
        and hmac.compare_digest(
            client_secret.encode("utf-8"), expected_secret.encode("utf-8")
        )
    ):
        raise DomainError(
            code="AuthenticationFailed",
            message="유효하지 않은 네이버페이 Client ID 또는 Client Secret입니다.",
            status_code=401,
        )


def _get_service(request: Request) -> NaverPayService:
    return NaverPayService(request.app.state.db)


def build_naverpay_router(prefix: str = "") -> APIRouter:
    """Build NaverPay API router mountable at root or /naverpay."""
    router = APIRouter(
        prefix=prefix,
        tags=["naverpay"],
        dependencies=[Depends(verify_naverpay_auth)],
    )

    @router.post("/payments/v2/reserve")
    def reserve(
        payload: NaverPayReserveRequest,
        request: Request,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        base_url = str(request.base_url).rstrip("/")
        chain_id = request.headers.get("X-NaverPay-Chain-Id")
        return svc.reserve(payload, base_url=base_url, chain_id=chain_id)

    @router.post("/payments/v2/apply/payment")
    def apply_payment(
        payload: NaverPayApplyRequest,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.apply_payment(payload)

    @router.post("/payments/v1/cancel")
    def cancel_payment(
        payload: NaverPayCancelRequest,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.cancel_payment(payload)

    @router.post("/payments/v2.2/list/history")
    def list_history(
        payload: NaverPayHistoryRequest,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.list_history(payload)

    @router.post("/payments/recurrent/regist/v1/reserve")
    def recurrent_regist_reserve(
        payload: NaverPayRecurrentRegistReserveRequest,
        request: Request,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        base_url = str(request.base_url).rstrip("/")
        chain_id = request.headers.get("X-NaverPay-Chain-Id")
        return svc.recurrent_regist_reserve(payload, base_url=base_url, chain_id=chain_id)

    @router.post("/payments/recurrent/regist/v1/approval")
    def recurrent_regist_approval(
        payload: NaverPayRecurrentRegistApprovalRequest,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.recurrent_regist_approval(payload)

    @router.post("/payments/recurrent/pay/v3/reserve")
    def recurrent_pay_reserve(
        payload: NaverPayRecurrentPayReserveRequest,
        request: Request,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        chain_id = request.headers.get("X-NaverPay-Chain-Id")
        return svc.recurrent_pay_reserve(payload, chain_id=chain_id)

    @router.post("/payments/recurrent/pay/v3/approval")
    def recurrent_pay_approval(
        payload: NaverPayRecurrentPayApprovalRequest,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.recurrent_pay_approval(payload)

    @router.post("/payments/recurrent/v1/list")
    def recurrent_list(
        payload: NaverPayRecurrentListRequest,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.recurrent_list(payload)

    @router.post("/payments/recurrent/expire/v1/request")
    def recurrent_expire(
        payload: NaverPayRecurrentExpireRequest,
        svc: NaverPayService = Depends(_get_service),
    ) -> dict[str, Any]:
        return svc.recurrent_expire(payload)

    return router


async def _extract_checkout_action(request: Request) -> str:
    raw_bytes = await read_body_limited(request, MAX_MOCK_CHECKOUT_BODY_BYTES)
    raw = raw_bytes.decode("utf-8", errors="replace")
    form = parse_qs(raw, keep_blank_values=False)
    action_vals = form.get("action")
    action = action_vals[0] if action_vals else request.query_params.get("action", "")
    if not action:
        raise DomainError(
            code="InvalidAction",
            message="action 파라미터가 필요합니다 (approve | cancel | fail).",
            status_code=400,
        )
    return action


def build_naverpay_mock_checkout_router() -> APIRouter:
    """Build unauthenticated mock checkout router for NaverPay one-time and recurrent flows."""
    router = APIRouter(tags=["naverpay-mock-checkout"])

    @router.get("/_mock/naverpay/checkout/{reserve_id}", response_model=None)
    def mock_checkout(
        reserve_id: str,
        svc: NaverPayService = Depends(_get_service),
    ) -> Response:
        payment = svc.get_checkout_info(reserve_id)
        html = render_naverpay_checkout_html(
            reserve_id=reserve_id,
            product_name=str(payment.get("item_name") or ""),
            total_pay_amount=int(payment["total_amount"]),
        )
        return HTMLResponse(content=html, status_code=200)

    @router.post("/_mock/naverpay/checkout/{reserve_id}", response_model=None)
    async def mock_checkout_action(
        reserve_id: str,
        request: Request,
        svc: NaverPayService = Depends(_get_service),
    ) -> Response:
        action = await _extract_checkout_action(request)
        redirect_url = svc.handle_checkout_action(reserve_id, action)
        return RedirectResponse(url=redirect_url, status_code=303)

    @router.get("/_mock/naverpay/recurrent/{reserve_id}", response_model=None)
    def mock_recurrent_checkout(
        reserve_id: str,
        svc: NaverPayService = Depends(_get_service),
    ) -> Response:
        info = svc.get_recurrent_checkout_info(reserve_id)
        html = render_naverpay_checkout_html(
            reserve_id=reserve_id,
            product_name=str(info["product_name"]),
            total_pay_amount=int(info["total_pay_amount"]),
        )
        return HTMLResponse(content=html, status_code=200)

    @router.post("/_mock/naverpay/recurrent/{reserve_id}", response_model=None)
    async def mock_recurrent_checkout_action(
        reserve_id: str,
        request: Request,
        svc: NaverPayService = Depends(_get_service),
    ) -> Response:
        action = await _extract_checkout_action(request)
        redirect_url = svc.handle_recurrent_checkout_action(reserve_id, action)
        return RedirectResponse(url=redirect_url, status_code=303)

    return router
