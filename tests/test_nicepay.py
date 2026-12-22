"""NicePayments REST API v1 integration tests."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING

import httpx

from localkpay.app import create_app
from localkpay.config import SandboxConfig
from localkpay.webhooks.signer import sign_nicepay_signature, verify_nicepay_webhook

if TYPE_CHECKING:
    from conftest import WebhookReceiverHandle


def _nicepay_auth(
    client_id: str = "S2_test_nicepay_client",
    secret_key: str = "test_nicepay_secret_localkpay",
) -> dict[str, str]:
    token = base64.b64encode(f"{client_id}:{secret_key}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


async def test_nicepay_auth_validation(client: httpx.AsyncClient) -> None:
    missing = await client.post(
        "/nicepay/v1/payments/NPTD_AUTH_1",
        json={"amount": 10000},
    )
    assert missing.status_code == 401
    assert missing.json()["resultCode"] == "4010"

    wrong = await client.post(
        "/nicepay/v1/payments/NPTD_AUTH_2",
        headers=_nicepay_auth(secret_key="wrong_secret"),
        json={"amount": 10000},
    )
    assert wrong.status_code == 401
    assert wrong.json()["resultCode"] == "4010"


async def test_nicepay_approve_idempotency_query_and_cancels(
    client: httpx.AsyncClient,
    sandbox_config: SandboxConfig,
) -> None:
    tid = "NPTD2026122000000001"
    idem_headers = {**_nicepay_auth(), "Idempotency-Key": "nice-idem-1"}

    # 1. Approve
    r1 = await client.post(
        f"/nicepay/v1/payments/{tid}",
        headers=idem_headers,
        json={"amount": 30000, "orderId": "nice_ord_1", "goodsName": "무선 마우스"},
    )
    assert r1.status_code == 200
    body = r1.json()
    assert body["resultCode"] == "0000"
    assert body["status"] == "paid"
    assert body["balanceAmt"] == 30000
    assert body["cancelledAmt"] == 0
    expected_sig = sign_nicepay_signature(
        tid, 30000, body["ediDate"], sandbox_config.nicepay_secret_key
    )
    assert body["signature"] == expected_sig

    # Same Idempotency-Key + same body -> replay
    r_replay = await client.post(
        f"/nicepay/v1/payments/{tid}",
        headers=idem_headers,
        json={"amount": 30000, "orderId": "nice_ord_1", "goodsName": "무선 마우스"},
    )
    assert r_replay.status_code == 200
    assert r_replay.headers.get("X-Idempotency-Replayed") == "true"

    # Same Idempotency-Key + different body -> 409 Conflict
    r_conflict = await client.post(
        f"/nicepay/v1/payments/{tid}",
        headers=idem_headers,
        json={"amount": 31000, "orderId": "nice_ord_1", "goodsName": "무선 마우스"},
    )
    assert r_conflict.status_code == 409

    # 2. Query by TID & by orderId
    q_tid = await client.get(f"/nicepay/v1/payments/{tid}", headers=_nicepay_auth())
    assert q_tid.status_code == 200
    assert q_tid.json()["orderId"] == "nice_ord_1"

    q_ord = await client.get(
        "/nicepay/v1/payments/find/nice_ord_1", headers=_nicepay_auth()
    )
    assert q_ord.status_code == 200
    assert q_ord.json()["tid"] == tid

    # 3. Partial cancel 10,000
    c1 = await client.post(
        f"/nicepay/v1/payments/{tid}/cancel",
        headers=_nicepay_auth(),
        json={"reason": "부분 환불", "orderId": "nice_ord_1", "cancelAmt": 10000},
    )
    assert c1.status_code == 200
    assert c1.json()["status"] == "partialCancelled"
    assert c1.json()["balanceAmt"] == 20000
    assert c1.json()["cancelledAmt"] == 10000

    # 4. Exceed cancel rejected (2013)
    c_bad = await client.post(
        f"/nicepay/v1/payments/{tid}/cancel",
        headers=_nicepay_auth(),
        json={"reason": "초과 취소", "orderId": "nice_ord_1", "cancelAmt": 25000},
    )
    assert c_bad.status_code == 400
    assert c_bad.json()["resultCode"] == "2013"

    # 5. Full remaining cancel -> cancelled
    c2 = await client.post(
        f"/nicepay/v1/payments/{tid}/cancel",
        headers=_nicepay_auth(),
        json={"reason": "잔여 전액 취소", "orderId": "nice_ord_1"},
    )
    assert c2.status_code == 200
    assert c2.json()["status"] == "cancelled"
    assert c2.json()["balanceAmt"] == 0
    assert c2.json()["cancelledAmt"] == 30000
    assert len(c2.json()["cancels"]) == 2


async def test_nicepay_seed_commit_then_fail_and_auto_webhook(
    webhook_receiver: WebhookReceiverHandle,
) -> None:
    cfg = SandboxConfig(
        host="127.0.0.1",
        port=8787,
        db_path=":memory:",
        webhook_url=webhook_receiver.url,
        auto_webhook=True,
    )
    app = create_app(cfg)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8787") as ac:
        # Seed nicepay payment in READY state
        seeded = await ac.post(
            "/_sandbox/seed",
            json={
                "provider": "nicepay",
                "amount": 18000,
                "order_id": "nice_seed_ord",
                "payment_key": "NPTD_SEED_1",
                "status": "READY",
            },
        )
        assert seeded.status_code == 200
        assert seeded.json()["status"] == "ready"

        # Inject commit_then_fail 504 on NicePay approve
        await ac.post(
            "/_sandbox/faults",
            json={
                "path": "/nicepay/v1/payments/*",
                "mode": "commit_then_fail",
                "status_code": 504,
                "times": 1,
            },
        )
        r_504 = await ac.post(
            "/nicepay/v1/payments/NPTD_SEED_1",
            headers=_nicepay_auth(),
            json={"amount": 18000, "orderId": "nice_seed_ord"},
        )
        assert r_504.status_code == 504
        assert r_504.json()["resultCode"] == "504"

        # Verify committed in DB and auto-webhook received with real SHA-256 signature
        q = await ac.get("/nicepay/v1/payments/NPTD_SEED_1", headers=_nicepay_auth())
        assert q.status_code == 200
        assert q.json()["status"] == "paid"

        assert len(webhook_receiver.received) == 1
        msg = webhook_receiver.received[0]
        vr = verify_nicepay_webhook(
            raw_body=msg.raw_body, secret_key=cfg.nicepay_secret_key
        )
        assert vr.valid


async def test_nicepay_webhook_trigger_updates_db_status_from_ready_to_paid(
    client: httpx.AsyncClient,
) -> None:
    s = await client.post(
        "/_sandbox/seed",
        json={
            "provider": "nicepay",
            "amount": 12000,
            "order_id": "np_wh_ord_1",
            "payment_key": "NPTD_WH_STATE_1",
            "status": "READY",
        },
    )
    assert s.status_code == 200
    assert s.json()["status"] == "ready"

    await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "nicepay",
            "event": "payment.paid",
            "id": "NPTD_WH_STATE_1",
            "url": "http://localhost:3000/hook",
        },
    )

    q = await client.get("/nicepay/v1/payments/NPTD_WH_STATE_1", headers=_nicepay_auth())
    assert q.status_code == 200
    assert q.json()["status"] == "paid"
    assert q.json()["paidAt"] is not None
