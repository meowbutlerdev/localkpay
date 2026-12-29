"""Security hardening regression tests covering audit findings F1-F5 and body caps."""

from __future__ import annotations

import base64
import json
from urllib.parse import urlunsplit

import httpx
import pytest

from localkpay.app import MAX_REQUEST_BODY_BYTES, _sanitize_body_text, create_app
from localkpay.config import SandboxConfig
from localkpay.core.errors import DomainError
from localkpay.core.models import validate_redirect_url, validate_webhook_url


def _url(scheme: str, netloc: str, path: str = "/hook") -> str:
    return urlunsplit((scheme, netloc, path, "", ""))


def test_validate_webhook_url_blocks_ssrf_targets_and_allows_local_or_allowlisted() -> None:
    # Default local targets allowed
    for target in (
        _url("http", "127.0.0.1:8080"),
        _url("http", "localhost:3000"),
        _url("http", "[::1]:3000"),
        _url("http", "host.docker.internal:8000", "/wh"),
        _url("http", "app.local", "/wh"),
    ):
        assert validate_webhook_url(target) == target

    # Non-HTTP schemes, userinfo, control chars, link-local, unspecified, and external hosts blocked
    blocked_urls = [
        _url("ftp", "127.0.0.1", "/data"),
        _url("http", "user:pass@localhost:8080"),
        _url("http", "169.254.1.1"),
        _url("http", "[fe80::1]"),
        _url("http", "0.0.0.0:8080"),
        _url("https", "remote-host.invalid", "/webhook"),
        _url("http", "10.0.0.5", "/internal"),
        _url("http", "localhost:8080", "/hook\r\nX-Injected: 1"),
    ]
    for bad in blocked_urls:
        with pytest.raises(DomainError) as exc_info:
            validate_webhook_url(bad)
        assert exc_info.value.status_code == 400

    # Explicit allowlist permits named external host, but still blocks link-local
    allowed_target = _url("https", "webhook.internal.invalid", "/cb")
    assert (
        validate_webhook_url(allowed_target, allowed_hosts=["webhook.internal.invalid"])
        == allowed_target
    )
    with pytest.raises(DomainError):
        validate_webhook_url(_url("http", "169.254.1.1"), allowed_hosts=["*"])


@pytest.mark.asyncio
async def test_webhook_config_and_trigger_reject_blocked_targets() -> None:
    app = create_app(SandboxConfig())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_url("http", "localhost:8787", "")
    ) as ac:
        r_cfg = await ac.patch(
            "/_sandbox/webhooks/config",
            json={"webhook_url": _url("https", "remote-host.invalid"), "auto_webhook": True},
        )
        assert r_cfg.status_code == 400
        assert r_cfg.json()["code"] == "WEBHOOK_URL_BLOCKED"

        seed_r = await ac.post(
            "/_sandbox/seed",
            json={"provider": "toss", "amount": 10000, "order_id": "ord_ssrf_1", "status": "READY"},
        )
        assert seed_r.status_code == 200

        r_trig = await ac.post(
            "/_sandbox/webhooks/trigger",
            json={
                "provider": "toss",
                "event": "payment.paid",
                "id": "ord_ssrf_1",
                "url": _url("http", "169.254.1.1"),
            },
        )
        assert r_trig.status_code == 400
        assert r_trig.json()["code"] == "WEBHOOK_URL_BLOCKED"


def test_validate_redirect_url_blocks_backslashes_and_control_chars() -> None:
    assert validate_redirect_url("/checkout/done?ok=1") == "/checkout/done?ok=1"
    valid_https = _url("https", "localhost:3000", "/done")
    assert validate_redirect_url(valid_https) == valid_https

    for bad in ("/\\evil.invalid", "/path\\to", "/ok\r\nSet-Cookie: a=b", _url("http", "a\\b", "")):
        with pytest.raises(DomainError) as exc_info:
            validate_redirect_url(bad)
        assert exc_info.value.code == "INVALID_REDIRECT_URL"


@pytest.mark.asyncio
async def test_request_logs_redact_extended_sensitive_fields_and_form_bodies() -> None:
    app = create_app(SandboxConfig())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_url("http", "localhost:8787", "")
    ) as ac:
        res = await ac.post(
            "/billing-keys",
            headers={
                "Authorization": "PortOne test_portone_secret_localkpay",
                "Idempotency-Key": "idem-sec-f2",
            },
            json={
                "channelKey": "ch_1",
                "method": {
                    "card": {
                        "credential": {
                            "number": "4111222233334444",
                            "expiryYear": "29",
                            "expYear": "29",
                            "expMonth": "12",
                        }
                    }
                },
                "authKey": "secret_auth_key",
                "accountNumber": "110-123-456789",
            },
        )
        assert res.status_code == 200

        logs = (
            await ac.get("/_sandbox/requests", params={"idempotency_key": "idem-sec-f2"})
        ).json()
        assert len(logs) == 1
        logged = json.loads(logs[0]["request_body"])
        cred = logged["method"]["card"]["credential"]
        assert cred["number"] == "[REDACTED]"
        assert cred["expYear"] == "[REDACTED]"
        assert cred["expMonth"] == "[REDACTED]"
        assert logged["authKey"] == "[REDACTED]"
        assert logged["accountNumber"] == "[REDACTED]"

    # Non-JSON form-urlencoded body redaction
    form_redacted = _sanitize_body_text(
        b"orderId=ord1&cardNo=4111222233334444&cid_secret=topsecret"
    )
    assert "4111222233334444" not in form_redacted
    assert "topsecret" not in form_redacted
    assert "orderId=ord1" in form_redacted


@pytest.mark.asyncio
async def test_security_headers_present_on_html_and_api_routes() -> None:
    app = create_app(SandboxConfig())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_url("http", "localhost:8787", "")
    ) as ac:
        dash = await ac.get("/")
        assert dash.status_code == 200
        assert dash.headers.get("x-content-type-options") == "nosniff"
        assert dash.headers.get("x-frame-options") == "DENY"
        assert dash.headers.get("referrer-policy") == "no-referrer"
        assert "frame-ancestors 'none'" in (dash.headers.get("content-security-policy") or "")

        docs = await ac.get("/docs")
        assert docs.status_code == 200
        assert "cdn.jsdelivr.net" in (docs.headers.get("content-security-policy") or "")

        health = await ac.get("/health")
        assert health.status_code == 200
        assert health.headers.get("x-content-type-options") == "nosniff"
        assert health.headers.get("x-frame-options") == "DENY"


@pytest.mark.asyncio
async def test_mock_checkout_get_does_not_mutate_state() -> None:
    app = create_app(SandboxConfig())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_url("http", "localhost:8787", "")
    ) as ac:
        ready = await ac.post(
            "/online/v1/payment/ready",
            headers={"Authorization": "SECRET_KEY test_kakaopay_secret_localkpay"},
            json={
                "cid": "TC0ONETIME",
                "partner_order_id": "kp_csrf_1",
                "partner_user_id": "u1",
                "item_name": "테스트",
                "quantity": 1,
                "total_amount": 5000,
                "approval_url": "/cb/approve",
                "cancel_url": "/cb/cancel",
                "fail_url": "/cb/fail",
            },
        )
        tid = ready.json()["tid"]

        # GET with ?action=cancel must only render HTML without mutating payment status
        get_resp = await ac.get(
            f"/_mock/kakaopay/checkout/{tid}?action=cancel", follow_redirects=False
        )
        assert get_resp.status_code == 200
        assert '<form method="post">' in get_resp.text

        state = (await ac.get("/_sandbox/state", params={"provider": "kakaopay"})).json()
        assert state["payments"][0]["status"] == "READY"


@pytest.mark.asyncio
async def test_oversized_request_body_rejected_with_413() -> None:
    app = create_app(SandboxConfig())
    toss_token = base64.b64encode(b"test_sk_localkpay:").decode("ascii")
    oversized = b"{" + b"a" * (MAX_REQUEST_BODY_BYTES + 16) + b"}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_url("http", "localhost:8787", "")
    ) as ac:
        resp = await ac.post(
            "/v1/payments/confirm",
            headers={
                "Authorization": f"Basic {toss_token}",
                "Content-Type": "application/json",
            },
            content=oversized,
        )
        assert resp.status_code == 413
        assert resp.json()["code"] == "PAYLOAD_TOO_LARGE"
