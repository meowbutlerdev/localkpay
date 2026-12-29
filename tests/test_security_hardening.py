"""Security hardening regression tests covering audit findings F1-F5 and body caps."""

from __future__ import annotations

import base64
import json
from urllib.parse import urlsplit, urlunsplit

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
        docs_csp = docs.headers.get("content-security-policy") or ""
        script_directives = [
            d.strip().split() for d in docs_csp.split(";") if d.strip().startswith("script-src ")
        ]
        assert script_directives and any(
            urlsplit(tok).scheme == "https" and urlsplit(tok).hostname == "cdn.jsdelivr.net"
            for tok in script_directives[0]
        )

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


@pytest.mark.asyncio
async def test_chunked_and_idempotent_oversized_bodies_abort_before_full_buffering() -> None:
    app = create_app(SandboxConfig())
    toss_token = base64.b64encode(b"test_sk_localkpay:").decode("ascii")
    chunks_yielded = 0

    async def _chunked_stream() -> httpx.AsyncByteStream:  # type: ignore[misc]
        nonlocal chunks_yielded
        chunk = b"a" * (512 * 1024)
        for _ in range(10):
            chunks_yielded += 1
            yield chunk

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_url("http", "localhost:8787", "")
    ) as ac:
        # 1. Chunked request without Content-Length aborts mid-stream with 413
        resp = await ac.post(
            "/v1/payments/confirm",
            headers={
                "Authorization": f"Basic {toss_token}",
                "Content-Type": "application/json",
            },
            content=_chunked_stream(),  # type: ignore[arg-type]
        )
        assert resp.status_code == 413
        assert chunks_yielded < 10

        # 2. Seed valid idempotent response, then send oversized replay -> must return 413, not 200
        ok_resp = await ac.post(
            "/v1/payments/confirm",
            headers={
                "Authorization": f"Basic {toss_token}",
                "Idempotency-Key": "idem-size-cap-1",
            },
            json={"paymentKey": "pk_sz_1", "orderId": "ord_sz_1", "amount": 1000},
        )
        assert ok_resp.status_code == 200

        chunks_yielded = 0
        replay_big = await ac.post(
            "/v1/payments/confirm",
            headers={
                "Authorization": f"Basic {toss_token}",
                "Idempotency-Key": "idem-size-cap-1",
                "Content-Type": "application/json",
            },
            content=_chunked_stream(),  # type: ignore[arg-type]
        )
        assert replay_big.status_code == 413
        assert chunks_yielded < 10


@pytest.mark.asyncio
async def test_mock_checkout_post_rejects_oversized_body_with_413() -> None:
    from localkpay.http_utils import MAX_MOCK_CHECKOUT_BODY_BYTES

    app = create_app(SandboxConfig())
    oversized_form = b"action=approve&pad=" + b"x" * (MAX_MOCK_CHECKOUT_BODY_BYTES + 64)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_url("http", "localhost:8787", "")
    ) as ac:
        kp_resp = await ac.post(
            "/_mock/kakaopay/checkout/T_ANY",
            content=oversized_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert kp_resp.status_code == 413

        np_resp = await ac.post(
            "/_mock/naverpay/checkout/RSV_ANY",
            content=oversized_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert np_resp.status_code == 413


@pytest.mark.asyncio
async def test_startup_rejects_blocked_webhook_url_and_auto_webhook_never_breaks_commit() -> None:
    with pytest.raises(DomainError) as exc_info:
        create_app(
            SandboxConfig(
                webhook_url=_url("https", "remote-host.invalid"),
                auto_webhook=True,
            )
        )
    assert exc_info.value.code == "WEBHOOK_URL_BLOCKED"

    # Even if config.webhook_url is mutated to a blocked URL after startup,
    # a committed payment response must still succeed (200) rather than returning 400.
    cfg = SandboxConfig(auto_webhook=True)
    app = create_app(cfg)
    cfg.webhook_url = _url("https", "remote-host.invalid")
    toss_token = base64.b64encode(b"test_sk_localkpay:").decode("ascii")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_url("http", "localhost:8787", "")
    ) as ac:
        resp = await ac.post(
            "/v1/payments/confirm",
            headers={"Authorization": f"Basic {toss_token}"},
            json={"paymentKey": "pk_autowh_1", "orderId": "ord_autowh_1", "amount": 5000},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "DONE"


def test_malformed_ipv6_url_raises_domain_error_not_value_error() -> None:
    malformed = "http" + "://[::1"
    with pytest.raises(DomainError) as wh_exc:
        validate_webhook_url(malformed)
    assert wh_exc.value.code == "INVALID_WEBHOOK_URL"
    assert wh_exc.value.status_code == 400

    with pytest.raises(DomainError) as rd_exc:
        validate_redirect_url(malformed)
    assert rd_exc.value.code == "INVALID_REDIRECT_URL"
    assert rd_exc.value.status_code == 400


def test_db_reset_hook_does_not_fire_when_outer_transaction_rolls_back() -> None:
    from localkpay.core.db import Database

    db = Database(":memory:")
    hook_calls = 0

    def _hook() -> None:
        nonlocal hook_calls
        hook_calls += 1

    db.register_reset_hook(_hook)
    try:
        with pytest.raises(RuntimeError, match="abort"), db.transaction() as conn:
            db.reset(conn=conn)
            raise RuntimeError("abort")
        assert hook_calls == 0

        # Committed reset invokes the hook exactly once
        db.reset()
        assert hook_calls == 1
    finally:
        db.close()


@pytest.mark.asyncio
async def test_in_flight_replay_attempt_reservation_survives_reset() -> None:
    import asyncio
    from unittest.mock import patch

    from localkpay.core.db import Database, now_utc_iso
    from localkpay.webhooks.dispatcher import WebhookDispatcher

    db = Database(":memory:")
    cfg = SandboxConfig()
    dispatcher = WebhookDispatcher(db, cfg)
    try:
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO webhook_deliveries (
                    id, provider, event_type, event_id, target_url,
                    request_headers_json, request_body, response_status,
                    response_body, duration_ms, attempt, success, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "whd_orig_1",
                    "toss",
                    "PAYMENT_STATUS_CHANGED",
                    "evt_inflight_1",
                    _url("http", "127.0.0.1:9999"),
                    "{}",
                    "{}",
                    200,
                    "ok",
                    1.0,
                    1,
                    1,
                    None,
                    now_utc_iso(),
                ),
            )

        gate_a = asyncio.Event()
        gate_b = asyncio.Event()
        started_ab = asyncio.Event()
        started_count = 0

        async def _fake_post(self_http: object, url: str, **kwargs: object) -> httpx.Response:
            nonlocal started_count
            started_count += 1
            call_num = started_count
            if started_count >= 2:
                started_ab.set()
            if call_num == 1:
                await gate_a.wait()
            elif call_num == 2:
                await gate_b.wait()
            return httpx.Response(200, text="ok")

        with patch.object(httpx.AsyncClient, "post", new=_fake_post):
            task_a = asyncio.create_task(dispatcher.replay("whd_orig_1"))
            task_b = asyncio.create_task(dispatcher.replay("whd_orig_1"))
            await started_ab.wait()

            # Reset while A (attempt 2) and B (attempt 3) are in-flight
            db.reset()

            # Let A finish and persist attempt 2, then replay A while B is still in-flight
            gate_a.set()
            res_a = await task_a
            assert res_a["attempt"] == 2

            res_c = await dispatcher.replay(res_a["id"])
            assert res_c["attempt"] == 4

            gate_b.set()
            res_b = await task_b
            assert res_b["attempt"] == 3
    finally:
        db.close()
