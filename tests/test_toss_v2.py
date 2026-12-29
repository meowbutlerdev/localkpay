"""Milestone 2 tests: Toss Payments v2 lifecycle, auth, idempotency, VA, billing, HMAC."""

from __future__ import annotations

import base64
import hashlib
import hmac

import httpx

from localkpay.core.db import now_kst_iso
from localkpay.webhooks.signer import sign_toss_webhook, verify_toss_webhook


def _toss_auth(secret: str = "test_sk_localkpay") -> dict[str, str]:
    token = base64.b64encode(f"{secret}:".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


async def test_toss_auth_required_and_validated(client: httpx.AsyncClient) -> None:
    r1 = await client.post(
        "/v1/payments/confirm",
        json={"paymentKey": "pk_unauth", "orderId": "ord_unauth", "amount": 10000},
    )
    assert r1.status_code == 401
    assert r1.json()["code"] == "UNAUTHORIZED_KEY"

    r2 = await client.post(
        "/toss/v1/payments/confirm",
        headers=_toss_auth("wrong_secret"),
        json={"paymentKey": "pk_unauth", "orderId": "ord_unauth", "amount": 10000},
    )
    assert r2.status_code == 401
    assert r2.json()["code"] == "UNAUTHORIZED_KEY"


async def test_toss_confirm_query_partial_and_full_cancel(client: httpx.AsyncClient) -> None:
    # Seed READY payment and verify mismatch is rejected
    seed_r = await client.post(
        "/_sandbox/seed",
        json={
            "provider": "toss",
            "amount": 10000,
            "order_id": "ord_toss_1",
            "payment_key": "pk_toss_1",
            "status": "READY",
        },
    )
    assert seed_r.status_code == 200

    # Amount mismatch rejected
    bad = await client.post(
        "/v1/payments/confirm",
        headers=_toss_auth(),
        json={"paymentKey": "pk_toss_1", "orderId": "ord_toss_1", "amount": 9999},
    )
    assert bad.status_code == 400
    assert bad.json()["code"] == "INVALID_REQUEST"

    # Valid confirm via /toss prefix
    ok = await client.post(
        "/toss/v1/payments/confirm",
        headers=_toss_auth(),
        json={"paymentKey": "pk_toss_1", "orderId": "ord_toss_1", "amount": 10000},
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["status"] == "DONE"
    assert body["totalAmount"] == 10000
    assert body["balanceAmount"] == 10000
    assert body["suppliedAmount"] + body["vat"] + body["taxFreeAmount"] == 10000
    assert body["secret"]

    # Re-confirm already DONE payment rejected
    reconfirm = await client.post(
        "/v1/payments/confirm",
        headers=_toss_auth(),
        json={"paymentKey": "pk_toss_1", "orderId": "ord_toss_1", "amount": 10000},
    )
    assert reconfirm.status_code == 400
    assert reconfirm.json()["code"] == "ALREADY_PROCESSED_PAYMENT"

    # Query by paymentKey and orderId
    q1 = await client.get("/v1/payments/pk_toss_1", headers=_toss_auth())
    q2 = await client.get("/toss/v1/payments/orders/ord_toss_1", headers=_toss_auth())
    assert q1.status_code == 200 and q2.status_code == 200
    assert q1.json()["orderId"] == "ord_toss_1"
    assert q2.json()["paymentKey"] == "pk_toss_1"

    # Partial cancel 3000 with Idempotency-Key
    c1 = await client.post(
        "/v1/payments/pk_toss_1/cancel",
        headers={**_toss_auth(), "Idempotency-Key": "idem-cancel-1"},
        json={"cancelReason": "부분 변심", "cancelAmount": 3000},
    )
    assert c1.status_code == 200
    c1_data = c1.json()
    assert c1_data["status"] == "PARTIAL_CANCELED"
    assert c1_data["balanceAmount"] == 7000
    assert len(c1_data["cancels"]) == 1

    # Replay same Idempotency-Key -> no double cancel!
    c1_replay = await client.post(
        "/toss/v1/payments/pk_toss_1/cancel",
        headers={**_toss_auth(), "Idempotency-Key": "idem-cancel-1"},
        json={"cancelReason": "부분 변심", "cancelAmount": 3000},
    )
    assert c1_replay.status_code == 200
    assert c1_replay.headers.get("x-idempotency-replayed") == "true"
    assert c1_replay.json()["balanceAmount"] == 7000
    assert len(c1_replay.json()["cancels"]) == 1

    # Same Idempotency-Key with different payload -> 409 Conflict
    c1_conflict = await client.post(
        "/v1/payments/pk_toss_1/cancel",
        headers={**_toss_auth(), "Idempotency-Key": "idem-cancel-1"},
        json={"cancelReason": "다른 금액", "cancelAmount": 4000},
    )
    assert c1_conflict.status_code == 409

    # Exceed remaining balance -> EXCEED_CANCEL_AMOUNT, state unchanged
    c_exceed = await client.post(
        "/v1/payments/pk_toss_1/cancel",
        headers=_toss_auth(),
        json={"cancelReason": "초과 취소", "cancelAmount": 8000},
    )
    assert c_exceed.status_code == 400
    assert c_exceed.json()["code"] == "EXCEED_CANCEL_AMOUNT"

    # Remaining full cancel (omitting cancelAmount cancels full remaining balance)
    c2 = await client.post(
        "/v1/payments/pk_toss_1/cancel",
        headers=_toss_auth(),
        json={"cancelReason": "잔여 전액 취소"},
    )
    assert c2.status_code == 200
    assert c2.json()["status"] == "CANCELED"
    assert c2.json()["balanceAmount"] == 0
    assert len(c2.json()["cancels"]) == 2

    # Additional cancel after CANCELED rejected
    c3 = await client.post(
        "/v1/payments/pk_toss_1/cancel",
        headers=_toss_auth(),
        json={"cancelReason": "중복 취소", "cancelAmount": 100},
    )
    assert c3.status_code == 400
    assert c3.json()["code"] == "ALREADY_CANCELED_PAYMENT"


async def test_toss_state_machine_strictness(client: httpx.AsyncClient) -> None:
    # Seed READY payment and attempt cancel before confirm
    await client.post(
        "/_sandbox/seed",
        json={
            "provider": "toss",
            "amount": 5000,
            "order_id": "ord_ready",
            "payment_key": "pk_ready",
            "status": "READY",
        },
    )
    r_cancel = await client.post(
        "/v1/payments/pk_ready/cancel",
        headers=_toss_auth(),
        json={"cancelReason": "미승인 취소"},
    )
    assert r_cancel.status_code == 400
    assert r_cancel.json()["code"] == "NOT_CANCELABLE_PAYMENT"

    # Seed EXPIRED payment and attempt confirm
    await client.post(
        "/_sandbox/seed",
        json={
            "provider": "toss",
            "amount": 5000,
            "order_id": "ord_exp",
            "payment_key": "pk_exp",
            "status": "EXPIRED",
        },
    )
    r_exp = await client.post(
        "/v1/payments/confirm",
        headers=_toss_auth(),
        json={"paymentKey": "pk_exp", "orderId": "ord_exp", "amount": 5000},
    )
    assert r_exp.status_code == 400
    assert r_exp.json()["code"] == "EXPIRED_PAYMENT"


async def test_toss_virtual_account_and_billing(client: httpx.AsyncClient) -> None:
    # Virtual account creation
    va = await client.post(
        "/v1/virtual-accounts",
        headers=_toss_auth(),
        json={
            "amount": 25000,
            "orderId": "ord_va_1",
            "orderName": "가상계좌 주문",
            "customerName": "홍길동",
            "bank": "신한",
        },
    )
    assert va.status_code == 200
    va_body = va.json()
    assert va_body["status"] == "WAITING_FOR_DEPOSIT"
    assert va_body["secret"]
    assert va_body["virtualAccount"]["bankCode"] == "88"
    assert va_body["virtualAccount"]["secret"] == va_body["secret"]

    # Billing key issue & approve
    bk_res = await client.post(
        "/v1/billing/authorizations/issue",
        headers=_toss_auth(),
        json={"authKey": "auth_123", "customerKey": "cust_ok"},
    )
    assert bk_res.status_code == 200
    billing_key = bk_res.json()["billingKey"]

    pay_res = await client.post(
        f"/v1/billing/{billing_key}",
        headers=_toss_auth(),
        json={
            "customerKey": "cust_ok",
            "amount": 12000,
            "orderId": "ord_bill_1",
            "orderName": "정기구독 1회차",
        },
    )
    assert pay_res.status_code == 200
    assert pay_res.json()["status"] == "DONE"
    assert pay_res.json()["billingKey"] == billing_key

    # Simulated card limit rejection
    bk_fail = await client.post(
        "/v1/billing/authorizations/issue",
        headers=_toss_auth(),
        json={"authKey": "auth_fail", "customerKey": "cust_fail_limit"},
    )
    fail_key = bk_fail.json()["billingKey"]
    fail_pay = await client.post(
        f"/v1/billing/{fail_key}",
        headers=_toss_auth(),
        json={
            "customerKey": "cust_fail_limit",
            "amount": 50000,
            "orderId": "ord_bill_fail",
            "orderName": "한도초과 테스트",
        },
    )
    assert fail_pay.status_code == 400
    assert fail_pay.json()["code"] == "REJECT_CARD_COMPANY"


def test_toss_webhook_hmac_signature_real_bytes() -> None:
    secret = "test_toss_webhook_secret"
    old_secret = "old_toss_webhook_secret"
    raw_body = '{"eventType":"PAYMENT_STATUS_CHANGED","data":{"status":"DONE"}}'
    trans_time = now_kst_iso()

    sig = sign_toss_webhook(raw_body, trans_time, secret, extra_secrets=[old_secret])
    # Independently compute expected HMAC-SHA256 bytes without mocking
    expected_digest = base64.b64encode(
        hmac.new(
            secret.encode("utf-8"),
            f"{raw_body}:{trans_time}".encode(),
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    assert sig.startswith(f"v1:{expected_digest},v1:")

    headers = {
        "tosspayments-webhook-signature": sig,
        "tosspayments-webhook-transmission-time": trans_time,
    }
    assert verify_toss_webhook(raw_body=raw_body, headers=headers, secret=secret).valid
    assert verify_toss_webhook(raw_body=raw_body, headers=headers, secret=old_secret).valid
    assert not verify_toss_webhook(
        raw_body=raw_body, headers=headers, secret="wrong_secret"
    ).valid


async def test_toss_confirm_rejects_cross_payment_key_collision(
    client: httpx.AsyncClient,
) -> None:
    await client.post(
        "/_sandbox/seed",
        json={
            "provider": "toss",
            "amount": 10000,
            "order_id": "ord_collision_a",
            "payment_key": "pk_collision_a",
            "status": "READY",
        },
    )
    await client.post(
        "/_sandbox/seed",
        json={
            "provider": "toss",
            "amount": 10000,
            "order_id": "ord_collision_b",
            "payment_key": "pk_collision_b",
            "status": "READY",
        },
    )
    res = await client.post(
        "/v1/payments/confirm",
        headers=_toss_auth(),
        json={
            "paymentKey": "pk_collision_a",
            "orderId": "ord_collision_b",
            "amount": 10000,
        },
    )
    assert res.status_code == 400
    assert res.json()["code"] == "DUPLICATED_PAYMENT_KEY"
