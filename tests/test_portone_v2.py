"""Milestone 3 tests: PortOne V2 lifecycle, auth, billing key, cancel, Standard Webhooks HMAC."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

import httpx

from localkpay.webhooks.signer import sign_portone_webhook, verify_portone_webhook


def _portone_auth(secret: str = "test_portone_secret_localkpay") -> dict[str, str]:
    return {"Authorization": f"PortOne {secret}"}


async def test_portone_auth_validation(client: httpx.AsyncClient) -> None:
    r1 = await client.get("/payments/pay-unauth")
    assert r1.status_code == 401
    assert r1.json()["type"] == "UNAUTHORIZED"

    r2 = await client.get("/portone/payments/pay-unauth", headers=_portone_auth("bad"))
    assert r2.status_code == 401
    assert r2.json()["type"] == "UNAUTHORIZED"


async def test_portone_pre_register_billing_and_cancel_lifecycle(
    client: httpx.AsyncClient,
) -> None:
    # 1. Pre-register payment
    pre = await client.post(
        "/payments/po-order-1/pre-register",
        headers=_portone_auth(),
        json={"totalAmount": 20000, "taxFreeAmount": 2000, "currency": "KRW"},
    )
    assert pre.status_code == 200
    assert pre.json()["status"] == "READY"

    # Attempt cancel before PAID -> rejected
    bad_cancel = await client.post(
        "/payments/po-order-1/cancel",
        headers=_portone_auth(),
        json={"reason": "미결제 취소"},
    )
    assert bad_cancel.status_code == 400
    assert bad_cancel.json()["type"] == "PAYMENT_NOT_PAID"

    # 2. Pay with billing key (amount mismatch rejected)
    mismatch = await client.post(
        "/portone/payments/po-order-1/billing-key",
        headers=_portone_auth(),
        json={
            "billingKey": "bk_valid_1",
            "orderName": "정기결제 테스트",
            "amount": {"total": 19000, "taxFree": 0},
        },
    )
    assert mismatch.status_code == 400

    # 3. Valid billing key payment
    paid = await client.post(
        "/portone/payments/po-order-1/billing-key",
        headers=_portone_auth(),
        json={
            "billingKey": "bk_valid_1",
            "orderName": "정기결제 테스트",
            "amount": {"total": 20000, "taxFree": 2000},
        },
    )
    assert paid.status_code == 200
    assert paid.json()["payment"]["paidAt"]

    # Query via GET /payments/{id}
    info = (await client.get("/payments/po-order-1", headers=_portone_auth())).json()
    assert info["status"] == "PAID"
    assert info["amount"]["total"] == 20000
    assert info["amount"]["paid"] == 20000
    assert info["amount"]["cancelled"] == 0
    assert info["amount"]["cancellable"] == 20000

    # 4. Partial cancel 5000 with Idempotency-Key
    c1 = await client.post(
        "/payments/po-order-1/cancel",
        headers={**_portone_auth(), "Idempotency-Key": "po-idem-1"},
        json={"amount": 5000, "reason": "부분 환불"},
    )
    assert c1.status_code == 200
    assert c1.json()["cancellation"]["totalAmount"] == 5000

    # Replay same Idempotency-Key
    c1_replay = await client.post(
        "/portone/payments/po-order-1/cancel",
        headers={**_portone_auth(), "Idempotency-Key": "po-idem-1"},
        json={"amount": 5000, "reason": "부분 환불"},
    )
    assert c1_replay.status_code == 200
    assert c1_replay.headers.get("x-idempotency-replayed") == "true"

    info_mid = (await client.get("/portone/payments/po-order-1", headers=_portone_auth())).json()
    assert info_mid["status"] == "PARTIAL_CANCELLED"
    assert info_mid["amount"]["cancelled"] == 5000
    assert info_mid["amount"]["cancellable"] == 15000
    assert len(info_mid["cancellations"]) == 1

    # Exceed remaining cancellable rejected
    exceed = await client.post(
        "/payments/po-order-1/cancel",
        headers=_portone_auth(),
        json={"amount": 16000, "reason": "초과 환불"},
    )
    assert exceed.status_code == 400
    assert exceed.json()["type"] == "CANCEL_AMOUNT_EXCEEDS_CANCELLABLE_AMOUNT"

    # Full remaining cancel (amount omitted)
    c2 = await client.post(
        "/payments/po-order-1/cancel",
        headers=_portone_auth(),
        json={"reason": "전액 환불"},
    )
    assert c2.status_code == 200
    assert c2.json()["cancellation"]["totalAmount"] == 15000

    info_end = (await client.get("/payments/po-order-1", headers=_portone_auth())).json()
    assert info_end["status"] == "CANCELLED"
    assert info_end["amount"]["cancelled"] == 20000
    assert info_end["amount"]["cancellable"] == 0
    assert len(info_end["cancellations"]) == 2

    # Already cancelled rejected
    c3 = await client.post(
        "/payments/po-order-1/cancel",
        headers=_portone_auth(),
        json={"amount": 1000, "reason": "추가 환불"},
    )
    assert c3.status_code == 409
    assert c3.json()["type"] == "PAYMENT_ALREADY_CANCELLED"


def test_portone_standard_webhooks_hmac_real_bytes() -> None:
    raw_secret_bytes = b"portone_real_webhook_key_12345"
    whsec_secret = "whsec_" + base64.b64encode(raw_secret_bytes).decode("ascii")
    old_secret = "whsec_" + base64.b64encode(b"old_portone_key").decode("ascii")

    webhook_id = "msg_01JABC12345"
    webhook_ts = str(int(time.time()))
    raw_body = '{"type":"Transaction.Paid","data":{"paymentId":"po-1"}}'

    sig_header = sign_portone_webhook(
        raw_body, webhook_id, webhook_ts, whsec_secret, extra_secrets=[old_secret]
    )

    # Independent Standard Webhooks HMAC-SHA256 verification
    expected_digest = base64.b64encode(
        hmac.new(
            raw_secret_bytes,
            f"{webhook_id}.{webhook_ts}.{raw_body}".encode(),
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    assert sig_header.startswith(f"v1,{expected_digest} v1,")

    headers = {
        "webhook-id": webhook_id,
        "webhook-timestamp": webhook_ts,
        "webhook-signature": sig_header,
    }
    assert verify_portone_webhook(raw_body=raw_body, headers=headers, secret=whsec_secret).valid
    assert verify_portone_webhook(raw_body=raw_body, headers=headers, secret=old_secret).valid
    assert not verify_portone_webhook(
        raw_body=raw_body, headers=headers, secret="whsec_" + base64.b64encode(b"wrong").decode()
    ).valid
