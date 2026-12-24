"""Milestone 3 tests: PortOne V2 lifecycle, auth, billing key, cancel, Standard Webhooks HMAC."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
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


async def test_portone_billing_key_issue_get_delete_and_guard(
    client: httpx.AsyncClient,
) -> None:
    # 1. Issue billing key with Idempotency-Key
    issue_payload = {
        "storeId": "store-test-1",
        "channelKey": "channel-key-test",
        "customer": {"id": "cust-101"},
        "method": {
            "card": {
                "credential": {
                    "number": "4330123456781234",
                    "expiryYear": "29",
                    "expiryMonth": "12",
                }
            }
        },
    }
    issued = await client.post(
        "/billing-keys",
        headers={**_portone_auth(), "Idempotency-Key": "po-bk-issue-1"},
        json=issue_payload,
    )
    assert issued.status_code == 200
    bk_info = issued.json()["billingKeyInfo"]
    billing_key = bk_info["billingKey"]
    assert billing_key.startswith("billing-key-")
    assert bk_info["issuedAt"]
    assert bk_info["channels"][0]["pgProvider"] == "TOSSPAYMENTS"
    assert bk_info["channels"][0]["pgMerchantId"] == "pg-merchant-localkpay"

    # Idempotency replay returns identical billing key
    replayed = await client.post(
        "/portone/billing-keys",
        headers={**_portone_auth(), "Idempotency-Key": "po-bk-issue-1"},
        json=issue_payload,
    )
    assert replayed.status_code == 200
    assert replayed.headers.get("x-idempotency-replayed") == "true"
    assert replayed.json()["billingKeyInfo"]["billingKey"] == billing_key

    # Idempotency conflict returns PortOne error shape
    conflict = await client.post(
        "/billing-keys",
        headers={**_portone_auth(), "Idempotency-Key": "po-bk-issue-1"},
        json={**issue_payload, "storeId": "store-other"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["type"] == "IDEMPOTENCY_KEY_CONFLICT"

    # 2. Get billing key (includes SDK-required channels field)
    fetched = await client.get(f"/billing-keys/{billing_key}", headers=_portone_auth())
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "ISSUED"
    assert fetched.json()["channels"][0]["key"] == "channel-key-test"
    assert fetched.json()["channels"][0]["pgProvider"] == "TOSSPAYMENTS"
    assert fetched.json()["channels"][0]["pgMerchantId"] == "pg-merchant-localkpay"
    assert fetched.json()["methods"][0]["card"]["number"] == "433012******1234"
    assert fetched.json()["customer"]["id"] == "cust-101"

    # 3. Pay with issued billing key succeeds
    paid = await client.post(
        "/payments/po-bk-pay-1/billing-key",
        headers=_portone_auth(),
        json={
            "billingKey": billing_key,
            "orderName": "월간 구독",
            "amount": {"total": 9900, "taxFree": 0},
        },
    )
    assert paid.status_code == 200

    # 4. Delete billing key
    deleted = await client.delete(f"/billing-keys/{billing_key}", headers=_portone_auth())
    assert deleted.status_code == 200
    assert deleted.json()["deletedAt"]

    # Get shows DELETED with deletedAt
    fetched_deleted = await client.get(
        f"/portone/billing-keys/{billing_key}", headers=_portone_auth()
    )
    assert fetched_deleted.status_code == 200
    assert fetched_deleted.json()["status"] == "DELETED"
    assert fetched_deleted.json()["deletedAt"]

    # Duplicate delete -> 409 BILLING_KEY_ALREADY_DELETED
    dup_del = await client.delete(f"/billing-keys/{billing_key}", headers=_portone_auth())
    assert dup_del.status_code == 409
    assert dup_del.json()["type"] == "BILLING_KEY_ALREADY_DELETED"

    # Paying with deleted billing key -> 400 BILLING_KEY_ALREADY_DELETED
    pay_deleted = await client.post(
        "/payments/po-bk-pay-2/billing-key",
        headers=_portone_auth(),
        json={
            "billingKey": billing_key,
            "orderName": "삭제된 키 결제 시도",
            "amount": {"total": 9900, "taxFree": 0},
        },
    )
    assert pay_deleted.status_code == 400
    assert pay_deleted.json()["type"] == "BILLING_KEY_ALREADY_DELETED"

    # Unknown billing key -> 404 BILLING_KEY_NOT_FOUND
    missing = await client.get("/billing-keys/billing-key-missing", headers=_portone_auth())
    assert missing.status_code == 404
    assert missing.json()["type"] == "BILLING_KEY_NOT_FOUND"


async def test_portone_payment_schedule_create_get_and_revoke(
    client: httpx.AsyncClient,
) -> None:
    # Issue a billing key first
    issued = await client.post(
        "/billing-keys",
        headers=_portone_auth(),
        json={"customer": {"id": "cust-sched"}},
    )
    assert issued.status_code == 200
    bk = issued.json()["billingKeyInfo"]["billingKey"]

    # 1. Create two payment schedules
    s1 = await client.post(
        "/payments/po-sched-1/schedule",
        headers={**_portone_auth(), "Idempotency-Key": "po-sched-idem-1"},
        json={
            "payment": {
                "billingKey": bk,
                "orderName": "정기결제 1회차",
                "amount": {"total": 15000, "taxFree": 1000},
                "currency": "KRW",
                "customer": {"id": "cust-sched"},
            },
            "timeToPay": "2027-01-15T09:00:00Z",
        },
    )
    assert s1.status_code == 200
    sched_id_1 = s1.json()["schedule"]["id"]

    # Duplicate schedule for same paymentId -> 409 PAYMENT_SCHEDULE_ALREADY_EXISTS
    dup = await client.post(
        "/payments/po-sched-1/schedule",
        headers=_portone_auth(),
        json={
            "payment": {
                "billingKey": bk,
                "orderName": "중복 예약",
                "amount": {"total": 15000, "taxFree": 0},
            },
            "timeToPay": "2027-01-16T09:00:00Z",
        },
    )
    assert dup.status_code == 409
    assert dup.json()["type"] == "PAYMENT_SCHEDULE_ALREADY_EXISTS"

    s2 = await client.post(
        "/portone/payments/po-sched-2/schedule",
        headers=_portone_auth(),
        json={
            "payment": {
                "billingKey": bk,
                "orderName": "정기결제 2회차",
                "amount": {"total": 15000, "taxFree": 0},
            },
            "timeToPay": "2027-02-15T09:00:00Z",
        },
    )
    assert s2.status_code == 200
    sched_id_2 = s2.json()["schedule"]["id"]

    # 2. Get payment schedule
    got = await client.get(f"/payment-schedules/{sched_id_1}", headers=_portone_auth())
    assert got.status_code == 200
    assert got.json()["status"] == "SCHEDULED"
    assert got.json()["paymentId"] == "po-sched-1"
    assert got.json()["billingKey"] == bk
    assert got.json()["totalAmount"] == 15000
    assert got.json()["taxFreeAmount"] == 1000
    assert got.json()["timeToPay"] == "2027-01-15T09:00:00Z"

    # 3. Revoke with mismatched billingKey -> 400 atomic failure (s1 stays SCHEDULED)
    bad_revoke = await client.request(
        "DELETE",
        "/payment-schedules",
        headers=_portone_auth(),
        json={"billingKey": "billing-key-other", "scheduleIds": [sched_id_1]},
    )
    assert bad_revoke.status_code == 400
    assert bad_revoke.json()["type"] == "INVALID_REQUEST"
    still_scheduled = await client.get(
        f"/payment-schedules/{sched_id_1}", headers=_portone_auth()
    )
    assert still_scheduled.json()["status"] == "SCHEDULED"

    # 4. Revoke s1 by scheduleIds (duplicates deduplicated cleanly)
    rev1 = await client.request(
        "DELETE",
        "/payment-schedules",
        headers=_portone_auth(),
        json={"scheduleIds": [sched_id_1, sched_id_1]},
    )
    assert rev1.status_code == 200
    assert rev1.json()["revokedScheduleIds"] == [sched_id_1]
    assert rev1.json()["revokedAt"]

    # Invalid timeToPay format -> 400 INVALID_REQUEST
    bad_time = await client.post(
        "/payments/po-sched-bad-time/schedule",
        headers=_portone_auth(),
        json={
            "payment": {
                "billingKey": bk,
                "orderName": "잘못된 시각",
                "amount": {"total": 10000, "taxFree": 0},
            },
            "timeToPay": "not-a-timestamp",
        },
    )
    assert bad_time.status_code == 400
    assert bad_time.json()["type"] == "INVALID_REQUEST"

    got_revoked = await client.get(
        f"/payment-schedules/{sched_id_1}", headers=_portone_auth()
    )
    assert got_revoked.json()["status"] == "REVOKED"
    assert got_revoked.json()["revokedAt"]

    # Double revoke -> 409 PAYMENT_SCHEDULE_ALREADY_REVOKED
    dup_rev = await client.request(
        "DELETE",
        "/payment-schedules",
        headers=_portone_auth(),
        json={"scheduleIds": [sched_id_1]},
    )
    assert dup_rev.status_code == 409
    assert dup_rev.json()["type"] == "PAYMENT_SCHEDULE_ALREADY_REVOKED"

    # 5. Revoke all remaining schedules by billingKey (revokes s2)
    rev_all = await client.request(
        "DELETE",
        "/portone/payment-schedules",
        headers=_portone_auth(),
        json={"billingKey": bk},
    )
    assert rev_all.status_code == 200
    assert rev_all.json()["revokedScheduleIds"] == [sched_id_2]
    got2 = await client.get(f"/payment-schedules/{sched_id_2}", headers=_portone_auth())
    assert got2.json()["status"] == "REVOKED"
    assert got2.json()["isCulturalExpense"] is False
    assert got2.json()["isEscrow"] is False
    assert isinstance(got2.json()["customer"], dict)
    assert got2.json()["customData"] == ""


async def test_portone_sdk_requestbody_blank_ids_store_scope_and_concurrent_idempotency(
    client: httpx.AsyncClient,
) -> None:
    # 1. Concurrent POST /billing-keys with same Idempotency-Key -> serialized, single key
    bk_payload = {"storeId": "store-A", "channelKey": "ch-A", "customer": {"id": "c-1"}}
    r1, r2 = await asyncio.gather(
        client.post(
            "/billing-keys",
            headers={**_portone_auth(), "Idempotency-Key": "po-concurrent-bk"},
            json=bk_payload,
        ),
        client.post(
            "/billing-keys",
            headers={**_portone_auth(), "Idempotency-Key": "po-concurrent-bk"},
            json=bk_payload,
        ),
    )
    assert r1.status_code == 200 and r2.status_code == 200
    bk = r1.json()["billingKeyInfo"]["billingKey"]
    assert r2.json()["billingKeyInfo"]["billingKey"] == bk

    # 2. Concurrent POST /payments/{id}/schedule with same Idempotency-Key -> no 409 overwrite
    sched_payload = {
        "payment": {
            "storeId": "store-A",
            "billingKey": bk,
            "orderName": "동시 예약 테스트",
            "amount": {"total": 12000, "taxFree": 0},
            "customData": "plan=pro",
        },
        "timeToPay": "2027-03-01T00:00:00Z",
    }
    s1, s2 = await asyncio.gather(
        client.post(
            "/payments/po-conc-sched-1/schedule",
            headers={**_portone_auth(), "Idempotency-Key": "po-concurrent-sched"},
            json=sched_payload,
        ),
        client.post(
            "/payments/po-conc-sched-1/schedule",
            headers={**_portone_auth(), "Idempotency-Key": "po-concurrent-sched"},
            json=sched_payload,
        ),
    )
    assert s1.status_code == 200 and s2.status_code == 200
    sched_id = s1.json()["schedule"]["id"]
    assert s2.json()["schedule"]["id"] == sched_id

    # Verify PaymentSchedule SDK-required fields
    got = await client.get(f"/payment-schedules/{sched_id}", headers=_portone_auth())
    assert got.status_code == 200
    body = got.json()
    assert body["isCulturalExpense"] is False
    assert body["isEscrow"] is False
    assert body["customer"] == {}
    assert body["customData"] == "plan=pro"

    # 3. Blank scheduleIds must be rejected (must NOT fall back to billingKey mass-revoke)
    blank1 = await client.request(
        "DELETE",
        "/payment-schedules",
        headers=_portone_auth(),
        json={"billingKey": bk, "scheduleIds": [""]},
    )
    assert blank1.status_code == 400
    assert blank1.json()["type"] == "INVALID_REQUEST"

    blank2 = await client.request(
        "DELETE",
        "/payment-schedules",
        headers=_portone_auth(),
        json={"scheduleIds": [sched_id, "   "]},
    )
    assert blank2.status_code == 400
    assert blank2.json()["type"] == "INVALID_REQUEST"

    # Schedule must still be SCHEDULED
    assert (
        await client.get(f"/payment-schedules/{sched_id}", headers=_portone_auth())
    ).json()["status"] == "SCHEDULED"

    # 4. storeId mismatch must NOT revoke store-A's schedule
    wrong_store_id = await client.request(
        "DELETE",
        "/payment-schedules",
        headers=_portone_auth(),
        json={"storeId": "store-B", "scheduleIds": [sched_id]},
    )
    assert wrong_store_id.status_code == 404

    wrong_store_bk = await client.request(
        "DELETE",
        "/payment-schedules",
        headers=_portone_auth(),
        json={"storeId": "store-B", "billingKey": bk},
    )
    assert wrong_store_bk.status_code == 200
    assert wrong_store_bk.json()["revokedScheduleIds"] == []

    # 5. Official SDK requestBody query parameter format
    bad_json_q = await client.delete(
        "/payment-schedules",
        headers=_portone_auth(),
        params={"requestBody": "{invalid-json"},
    )
    assert bad_json_q.status_code == 400
    assert bad_json_q.json()["type"] == "INVALID_REQUEST"

    sdk_revoke = await client.delete(
        "/payment-schedules",
        headers=_portone_auth(),
        params={
            "requestBody": json.dumps({"storeId": "store-A", "scheduleIds": [sched_id]})
        },
    )
    assert sdk_revoke.status_code == 200
    assert sdk_revoke.json()["revokedScheduleIds"] == [sched_id]
