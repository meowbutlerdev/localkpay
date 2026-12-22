"""Tests for pre-release hardening: escaping, URL encoding, CORS, CLI version, 409 format."""

from __future__ import annotations

import base64

import httpx
import pytest
from typer.testing import CliRunner

from localkpay import __version__
from localkpay.admin.dashboard import render_dashboard_html
from localkpay.app import create_app
from localkpay.cli.main import app as cli_app
from localkpay.config import SandboxConfig
from localkpay.providers.kakaopay.schemas import append_query_param, render_checkout_html
from localkpay.providers.naverpay.schemas import (
    append_query_params,
    render_naverpay_checkout_html,
)


def test_mock_checkout_html_escapes_special_characters() -> None:
    kp_html = render_checkout_html(
        tid='T<script>alert(1)</script>',
        item_name='커피 & "케이크" <img src=x>',
        total_amount=5000,
    )
    assert "<script>alert(1)</script>" not in kp_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in kp_html
    assert "&amp; &quot;케이크&quot;" in kp_html

    np_html = render_naverpay_checkout_html(
        reserve_id="RSV<1>",
        product_name='상품 "특수" <tag>',
        total_pay_amount=12000,
    )
    assert "<tag>" not in np_html
    assert "&lt;tag&gt;" in np_html


def test_dashboard_html_escapes_custom_secrets_safely() -> None:
    cfg = SandboxConfig(
        toss_secret_key='sk_</script><img src=x>"\'',
        webhook_url='http://localhost:3000/hook?a=1&b="2"',
        auto_webhook=True,
    )
    html_out = render_dashboard_html(cfg)
    assert "</script><img" not in html_out
    assert "<\\/script>" in html_out
    assert "AUTO-WEBHOOK ON" in html_out


def test_url_query_param_helpers_encode_and_preserve_fragments() -> None:
    kp_url = append_query_param(
        "http://localhost:3000/cb?existing=1#done",
        "pg_token",
        "tok a&b=c",
    )
    assert kp_url == "http://localhost:3000/cb?existing=1&pg_token=tok+a%26b%3Dc#done"

    np_url = append_query_params(
        "http://localhost:3000/return?foo=bar#sec",
        {"resultCode": "Success", "paymentId": "NP 123&4"},
    )
    assert np_url == "http://localhost:3000/return?foo=bar&resultCode=Success&paymentId=NP+123%264#sec"


def test_cli_version_flag() -> None:
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--version"])
    assert res.exit_code == 0
    assert __version__ in res.stdout


@pytest.mark.asyncio
async def test_cors_middleware_enabled_only_when_configured() -> None:
    cfg = SandboxConfig(cors_origins=["http://localhost:3000"])
    app = create_app(cfg)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8787") as ac:
        resp = await ac.options(
            "/health",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"
        assert resp.headers.get("access-control-allow-credentials") == "true"

    wildcard_app = create_app(SandboxConfig(cors_origins=["*"]))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wildcard_app), base_url="http://localhost:8787"
    ) as ac:
        resp_wild = await ac.options(
            "/health",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp_wild.status_code == 200
        assert resp_wild.headers.get("access-control-allow-origin") == "*"
        assert resp_wild.headers.get("access-control-allow-credentials") is None


@pytest.mark.asyncio
async def test_toss_billing_approve_triggers_auto_webhook() -> None:
    cfg = SandboxConfig(
        webhook_url="http://localhost:3000/hook",
        auto_webhook=True,
    )
    app = create_app(cfg)
    toss_token = base64.b64encode(b"test_sk_localkpay:").decode("ascii")
    headers = {"Authorization": f"Basic {toss_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8787"
    ) as ac:
        issued = await ac.post(
            "/v1/billing/authorizations/issue",
            headers=headers,
            json={"authKey": "auth_1", "customerKey": "cust_1"},
        )
        assert issued.status_code == 200
        billing_key = issued.json()["billingKey"]

        approved = await ac.post(
            f"/v1/billing/{billing_key}",
            headers=headers,
            json={
                "customerKey": "cust_1",
                "amount": 9900,
                "orderId": "ord_bill_wh_1",
                "orderName": "월간 구독",
            },
        )
        assert approved.status_code == 200

        deliveries = (await ac.get("/_sandbox/webhooks/deliveries")).json()
        assert len(deliveries) == 1
        assert deliveries[0]["provider"] == "toss"
        assert deliveries[0]["event_type"] == "PAYMENT_STATUS_CHANGED"
        assert deliveries[0]["signature_verification"]["valid"] is True


@pytest.mark.asyncio
async def test_runtime_webhook_config_update() -> None:
    app = create_app(SandboxConfig())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8787"
    ) as ac:
        updated = await ac.patch(
            "/_sandbox/webhooks/config",
            json={"webhook_url": "http://localhost:3000/hook", "auto_webhook": True},
        )
        assert updated.status_code == 200
        assert updated.json() == {
            "ok": True,
            "webhook_url": "http://localhost:3000/hook",
            "auto_webhook": True,
        }

        state = (await ac.get("/_sandbox/state")).json()
        assert state["webhook_config"]["webhook_url"] == "http://localhost:3000/hook"
        assert state["webhook_config"]["auto_webhook"] is True

        cleared = await ac.patch(
            "/_sandbox/webhooks/config",
            json={"webhook_url": "   ", "auto_webhook": False},
        )
        assert cleared.status_code == 200
        assert cleared.json()["webhook_url"] is None
        assert cleared.json()["auto_webhook"] is False


@pytest.mark.asyncio
async def test_provider_specific_idempotency_conflict_format() -> None:
    app = create_app(SandboxConfig())
    transport = httpx.ASGITransport(app=app)
    toss_token = base64.b64encode(b"test_sk_localkpay:").decode("ascii")
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8787") as ac:
        r1 = await ac.post(
            "/v1/payments/confirm",
            headers={"Authorization": f"Basic {toss_token}", "Idempotency-Key": "idem-fmt-1"},
            json={"paymentKey": "pk_1", "orderId": "ord_1", "amount": 1000},
        )
        assert r1.status_code == 200

        r2 = await ac.post(
            "/v1/payments/confirm",
            headers={"Authorization": f"Basic {toss_token}", "Idempotency-Key": "idem-fmt-1"},
            json={"paymentKey": "pk_1", "orderId": "ord_1", "amount": 2000},
        )
        assert r2.status_code == 409
        body = r2.json()
        assert body["code"] == "IDEMPOTENCY_KEY_CONFLICT"
        assert "type" not in body
        assert "resultCode" not in body


@pytest.mark.asyncio
async def test_duplicate_payment_returns_409_instead_of_500() -> None:
    app = create_app(SandboxConfig())
    transport = httpx.ASGITransport(app=app)
    nice_token = base64.b64encode(
        b"S2_test_nicepay_client:test_nicepay_secret_localkpay"
    ).decode("ascii")
    nice_headers = {"Authorization": f"Basic {nice_token}"}
    naver_headers = {
        "X-Naver-Client-Id": "test_npay_client_id",
        "X-Naver-Client-Secret": "test_npay_client_secret",
    }

    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8787") as ac:
        # 1. Duplicate seed with same order_id -> 409
        s1 = await ac.post(
            "/_sandbox/seed",
            json={"provider": "toss", "amount": 10000, "order_id": "dup_ord_1"},
        )
        assert s1.status_code == 200
        s2 = await ac.post(
            "/_sandbox/seed",
            json={"provider": "toss", "amount": 10000, "order_id": "dup_ord_1"},
        )
        assert s2.status_code == 409
        assert s2.json()["code"] == "DUPLICATED_PAYMENT"

        # 2. NicePay duplicate orderId across different TIDs -> 409
        n1 = await ac.post(
            "/nicepay/v1/payments/NPTD_DUP_1",
            headers=nice_headers,
            json={"amount": 5000, "orderId": "nice_dup_ord_1"},
        )
        assert n1.status_code == 200
        n2 = await ac.post(
            "/nicepay/v1/payments/NPTD_DUP_2",
            headers=nice_headers,
            json={"amount": 5000, "orderId": "nice_dup_ord_1"},
        )
        assert n2.status_code == 409
        assert n2.json()["resultCode"] == "DUPLICATED_PAYMENT"

        # 3. NaverPay duplicate merchantPayKey -> 409
        nv_payload = {
            "merchantPayKey": "naver_dup_ord_1",
            "productName": "테스트 상품",
            "totalPayAmount": 12000,
            "returnUrl": "http://localhost:3000/return",
        }
        r1 = await ac.post("/payments/v2/reserve", headers=naver_headers, json=nv_payload)
        assert r1.status_code == 200
        r2 = await ac.post("/payments/v2/reserve", headers=naver_headers, json=nv_payload)
        assert r2.status_code == 409
        assert r2.json()["code"] == "DUPLICATED_PAYMENT"


@pytest.mark.asyncio
async def test_cors_outermost_headers_on_chaos_and_options_does_not_consume_fault() -> None:
    cfg = SandboxConfig(cors_origins=["http://localhost:3000"])
    app = create_app(cfg)
    toss_token = base64.b64encode(b"test_sk_localkpay:").decode("ascii")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8787"
    ) as ac:
        r_fault = await ac.post(
            "/_sandbox/faults",
            json={
                "path": "/v1/payments/confirm",
                "mode": "http_error",
                "status_code": 503,
                "times": 1,
            },
        )
        assert r_fault.status_code == 200

        preflight = await ac.options(
            "/v1/payments/confirm",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization,Content-Type",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers.get("access-control-allow-origin") == "http://localhost:3000"

        faults_after_options = (await ac.get("/_sandbox/faults")).json()
        assert len(faults_after_options) == 1
        assert faults_after_options[0]["hit_count"] == 0

        post_resp = await ac.post(
            "/v1/payments/confirm",
            headers={"Authorization": f"Basic {toss_token}", "Origin": "http://localhost:3000"},
            json={"paymentKey": "pk_cors_1", "orderId": "ord_cors_1", "amount": 5000},
        )
        assert post_resp.status_code == 503
        assert post_resp.headers.get("X-Localkpay-Fault") == "http_error"
        assert post_resp.headers.get("access-control-allow-origin") == "http://localhost:3000"
