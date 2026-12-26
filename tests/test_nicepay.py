"""NicePayments REST API v1 integration tests."""

from __future__ import annotations

import base64
import hashlib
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


def _sign_data(*parts: str, secret_key: str = "test_nicepay_secret_localkpay") -> str:
    return hashlib.sha256("".join([*parts, secret_key]).encode("utf-8")).hexdigest()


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


async def test_nicepay_subscribe_regist_pay_cancel_and_expire(
    client: httpx.AsyncClient,
    sandbox_config: SandboxConfig,
) -> None:
    # 1. Register billing key via key-in /v1/subscribe/regist
    reg = await client.post(
        "/nicepay/v1/subscribe/regist",
        headers=_nicepay_auth(),
        json={
            "orderId": "np_reg_ord_1",
            "cardNo": "5361123456781234",
            "mallUserId": "user-1234",
            "buyerName": "홍길동",
        },
    )
    assert reg.status_code == 200
    reg_body = reg.json()
    assert reg_body["resultCode"] == "0000"
    assert reg_body["status"] == "issued"
    assert reg_body["mallUserId"] == "user-1234"
    bid = reg_body["bid"]
    assert bid.startswith("BID_")

    # 2. Charge billing key with Idempotency-Key + signData verification
    edi_date = "2026-12-26T10:30:00+09:00"
    good_sign = _sign_data(
        "np_sub_pay_1",
        bid,
        edi_date,
        secret_key=sandbox_config.nicepay_secret_key,
    )
    pay_headers = {**_nicepay_auth(), "Idempotency-Key": "nice-sub-idem-1"}
    pay_payload = {
        "orderId": "np_sub_pay_1",
        "amount": 9900,
        "goodsName": "월간 프로 구독",
        "cardQuota": 0,
        "useShopInterest": False,
        "buyerName": "홍길동",
        "mallReserved": "plan=pro",
        "ediDate": edi_date,
        "signData": good_sign,
    }
    pay = await client.post(
        f"/nicepay/v1/subscribe/{bid}/payments",
        headers=pay_headers,
        json=pay_payload,
    )
    assert pay.status_code == 200
    pay_body = pay.json()
    assert pay_body["resultCode"] == "0000"
    assert pay_body["status"] == "paid"
    assert pay_body["amount"] == 9900
    assert pay_body["card"]["cardNum"] == "536112******1234"
    assert pay_body["mallReserved"] == "plan=pro"
    assert pay_body["signature"] == sign_nicepay_signature(
        pay_body["tid"], 9900, edi_date, sandbox_config.nicepay_secret_key
    )

    # Idempotency replay & conflict
    replay = await client.post(
        f"/nicepay/v1/subscribe/{bid}/payments",
        headers=pay_headers,
        json=pay_payload,
    )
    assert replay.status_code == 200
    assert replay.headers.get("X-Idempotency-Replayed") == "true"

    conflict = await client.post(
        f"/nicepay/v1/subscribe/{bid}/payments",
        headers=pay_headers,
        json={**pay_payload, "amount": 10900},
    )
    assert conflict.status_code == 409

    # Duplicate orderId without idempotency key -> rejected (2201)
    dup = await client.post(
        f"/nicepay/v1/subscribe/{bid}/payments",
        headers=_nicepay_auth(),
        json={
            "orderId": "np_sub_pay_1",
            "amount": 9900,
            "goodsName": "월간 프로 구독",
        },
    )
    assert dup.status_code == 400
    assert dup.json()["resultCode"] == "2201"

    # Bad signData -> U312
    bad_sig = await client.post(
        f"/nicepay/v1/subscribe/{bid}/payments",
        headers=_nicepay_auth(),
        json={
            "orderId": "np_sub_pay_2",
            "amount": 9900,
            "goodsName": "월간 프로 구독",
            "ediDate": edi_date,
            "signData": "deadbeef",
        },
    )
    assert bad_sig.status_code == 400
    assert bad_sig.json()["resultCode"] == "U312"

    # Partial cancel of billing payment works seamlessly
    part_cancel = await client.post(
        f"/nicepay/v1/payments/{pay_body['tid']}/cancel",
        headers=_nicepay_auth(),
        json={"reason": "구독 일할 환불", "orderId": "np_sub_pay_1", "cancelAmt": 3300},
    )
    assert part_cancel.status_code == 200
    assert part_cancel.json()["status"] == "partialCancelled"
    assert part_cancel.json()["balanceAmt"] == 6600

    # 3. Expire billing key
    exp = await client.post(
        f"/nicepay/v1/subscribe/{bid}/expire",
        headers=_nicepay_auth(),
        json={"orderId": "np_exp_ord_1"},
    )
    assert exp.status_code == 200
    exp_body = exp.json()
    assert exp_body["resultCode"] == "0000"
    assert exp_body["bid"] == bid
    assert exp_body["orderId"] == "np_exp_ord_1"

    # Charging or expiring again after expiration -> 2302
    after_exp = await client.post(
        f"/nicepay/v1/subscribe/{bid}/payments",
        headers=_nicepay_auth(),
        json={"orderId": "np_sub_pay_3", "amount": 9900, "goodsName": "재결제"},
    )
    assert after_exp.status_code == 400
    assert after_exp.json()["resultCode"] == "2302"

    exp_again = await client.post(
        f"/nicepay/v1/subscribe/{bid}/expire",
        headers=_nicepay_auth(),
        json={"orderId": "np_exp_ord_2"},
    )
    assert exp_again.status_code == 400
    assert exp_again.json()["resultCode"] == "2302"

    # Unknown BID -> 404 / 2301
    unknown = await client.post(
        "/nicepay/v1/subscribe/BID_DOES_NOT_EXIST/payments",
        headers=_nicepay_auth(),
        json={"orderId": "np_sub_unknown", "amount": 1000, "goodsName": "테스트"},
    )
    assert unknown.status_code == 404
    assert unknown.json()["resultCode"] == "2301"


async def test_nicepay_subscribe_2tr_issue_and_lookup(
    client: httpx.AsyncClient,
    sandbox_config: SandboxConfig,
) -> None:
    auth_tid = "NPTD_2TR_BILL_0001"
    edi_date = "2026-12-26T10:35:00+09:00"

    # Lookup before issue -> 404 / U162
    before = await client.get(
        f"/nicepay/v1/subscribe/{auth_tid}/issue",
        headers=_nicepay_auth(),
    )
    assert before.status_code == 404
    assert before.json()["resultCode"] == "U162"

    # Non-zero amount -> 400 / U502
    bad_amt = await client.post(
        f"/nicepay/v1/subscribe/{auth_tid}/issue",
        headers=_nicepay_auth(),
        json={"amount": 1000, "ediDate": edi_date},
    )
    assert bad_amt.status_code == 400
    assert bad_amt.json()["resultCode"] == "U502"

    # Issue with valid signData
    sig = _sign_data(
        auth_tid,
        "0",
        edi_date,
        secret_key=sandbox_config.nicepay_secret_key,
    )
    issued = await client.post(
        f"/nicepay/v1/subscribe/{auth_tid}/issue",
        headers=_nicepay_auth(),
        json={
            "amount": 0,
            "orderId": "np_2tr_ord_1",
            "mallUserId": "user-2tr",
            "ediDate": edi_date,
            "signData": sig,
        },
    )
    assert issued.status_code == 200
    body = issued.json()
    assert body["resultCode"] == "0000"
    assert body["tid"] == auth_tid
    assert body["status"] == "issued"
    bid = body["bid"]

    # Idempotent retry with same tid returns identical bid
    retry = await client.post(
        f"/nicepay/v1/subscribe/{auth_tid}/issue",
        headers=_nicepay_auth(),
        json={"amount": 0, "ediDate": edi_date, "signData": sig},
    )
    assert retry.status_code == 200
    assert retry.json()["bid"] == bid

    # GET lookup returns identical bid
    lookup = await client.get(
        f"/nicepay/v1/subscribe/{auth_tid}/issue",
        headers=_nicepay_auth(),
    )
    assert lookup.status_code == 200
    assert lookup.json()["bid"] == bid


async def test_nicepay_vbank_issue_deposit_cancel_and_expire(
    client: httpx.AsyncClient,
) -> None:
    tid = "NPTD_VBANK_0001"

    # 1. Approve with payMethod=vbank -> issues virtual account in 'ready' state
    r1 = await client.post(
        f"/nicepay/v1/payments/{tid}",
        headers=_nicepay_auth(),
        json={
            "amount": 25000,
            "orderId": "np_vbank_ord_1",
            "goodsName": "가상계좌 주문",
            "payMethod": "vbank",
            "vbankCode": "004",
            "vbankHolder": "김나이스",
        },
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["status"] == "ready"
    assert b1["payMethod"] == "vbank"
    assert b1["paidAt"] is None
    assert b1["vbank"]["vbankCode"] == "004"
    assert b1["vbank"]["vbankName"] == "KB국민은행"
    assert b1["vbank"]["vbankHolder"] == "김나이스"
    assert b1["vbank"]["vbankNumber"]

    # Duplicate vbank approve rejected (2201)
    dup = await client.post(
        f"/nicepay/v1/payments/{tid}",
        headers=_nicepay_auth(),
        json={"amount": 25000, "orderId": "np_vbank_ord_1", "payMethod": "vbank"},
    )
    assert dup.status_code == 400
    assert dup.json()["resultCode"] == "2201"

    # Cannot cancel before deposit (2011)
    early_cancel = await client.post(
        f"/nicepay/v1/payments/{tid}/cancel",
        headers=_nicepay_auth(),
        json={"reason": "입금 전 취소 시도", "orderId": "np_vbank_ord_1"},
    )
    assert early_cancel.status_code == 400
    assert early_cancel.json()["resultCode"] == "2011"

    # 2. Trigger deposit.done -> transitions ready -> paid
    await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "nicepay",
            "event": "deposit.done",
            "id": tid,
            "url": "http://localhost:3000/hook",
        },
    )
    q_paid = await client.get(f"/nicepay/v1/payments/{tid}", headers=_nicepay_auth())
    assert q_paid.status_code == 200
    assert q_paid.json()["status"] == "paid"
    assert q_paid.json()["paidAt"] is not None

    # 3. Cancel with refund account details after deposit
    refund = await client.post(
        f"/nicepay/v1/payments/{tid}/cancel",
        headers=_nicepay_auth(),
        json={
            "reason": "가상계좌 환불",
            "orderId": "np_vbank_ord_1",
            "refundAccount": "110123456789",
            "refundBankCode": "088",
            "refundHolder": "김나이스",
        },
    )
    assert refund.status_code == 200
    assert refund.json()["status"] == "cancelled"
    assert refund.json()["balanceAmt"] == 0

    # 4. Seeded vbank + deposit.expired -> transitions ready -> expired
    seeded = await client.post(
        "/_sandbox/seed",
        json={
            "provider": "nicepay",
            "amount": 15000,
            "order_id": "np_vbank_exp_ord",
            "payment_key": "NPTD_VBANK_EXP_1",
            "status": "READY",
            "method": "vbank",
        },
    )
    assert seeded.status_code == 200
    q_seed = await client.get(
        "/nicepay/v1/payments/NPTD_VBANK_EXP_1", headers=_nicepay_auth()
    )
    assert q_seed.status_code == 200
    assert q_seed.json()["vbank"] is not None

    await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "nicepay",
            "event": "deposit.expired",
            "id": "NPTD_VBANK_EXP_1",
            "url": "http://localhost:3000/hook",
        },
    )
    q_exp = await client.get(
        "/nicepay/v1/payments/NPTD_VBANK_EXP_1", headers=_nicepay_auth()
    )
    assert q_exp.status_code == 200
    assert q_exp.json()["status"] == "expired"


async def test_nicepay_approve_cancel_sign_data_and_concurrent_2tr_issue(
    client: httpx.AsyncClient,
    sandbox_config: SandboxConfig,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from localkpay.core.db import Database
    from localkpay.providers.nicepay.schemas import NicePaySubscribeIssueRequest
    from localkpay.providers.nicepay.service import NicePayService

    tid = "NPTD_SIGN_CHECK_1"
    edi_date = "2026-12-26T12:00:00+09:00"

    # Approve with invalid signData -> 400 U312
    bad_approve = await client.post(
        f"/nicepay/v1/payments/{tid}",
        headers=_nicepay_auth(),
        json={
            "amount": 15000,
            "orderId": "np_sign_ord_1",
            "ediDate": edi_date,
            "signData": "invalid_hash",
        },
    )
    assert bad_approve.status_code == 400
    assert bad_approve.json()["resultCode"] == "U312"

    # Approve with non-ASCII signData -> 400 U312 (must not 500 via TypeError)
    non_ascii_approve = await client.post(
        f"/nicepay/v1/payments/{tid}",
        headers=_nicepay_auth(),
        json={
            "amount": 15000,
            "orderId": "np_sign_ord_1",
            "ediDate": edi_date,
            "signData": "한글서명데이터",
        },
    )
    assert non_ascii_approve.status_code == 400
    assert non_ascii_approve.json()["resultCode"] == "U312"

    # Non-ASCII Basic auth credentials -> 401 (must not 500 via TypeError)
    non_ascii_auth = await client.post(
        f"/nicepay/v1/payments/{tid}",
        headers=_nicepay_auth(client_id="한글키", secret_key="비밀키"),
        json={"amount": 15000},
    )
    assert non_ascii_auth.status_code == 401

    # Approve with valid signData -> 200
    good_approve_sig = _sign_data(
        tid, "15000", edi_date, secret_key=sandbox_config.nicepay_secret_key
    )
    ok_approve = await client.post(
        f"/nicepay/v1/payments/{tid}",
        headers=_nicepay_auth(),
        json={
            "amount": 15000,
            "orderId": "np_sign_ord_1",
            "ediDate": edi_date,
            "signData": good_approve_sig,
        },
    )
    assert ok_approve.status_code == 200
    assert ok_approve.json()["status"] == "paid"

    # Cancel with invalid signData -> 400 U312
    bad_cancel = await client.post(
        f"/nicepay/v1/payments/{tid}/cancel",
        headers=_nicepay_auth(),
        json={
            "reason": "서명 오류 테스트",
            "orderId": "np_sign_ord_1",
            "ediDate": edi_date,
            "signData": "invalid_hash",
        },
    )
    assert bad_cancel.status_code == 400
    assert bad_cancel.json()["resultCode"] == "U312"

    # Cancel with valid signData -> 200
    good_cancel_sig = _sign_data(
        tid, edi_date, secret_key=sandbox_config.nicepay_secret_key
    )
    ok_cancel = await client.post(
        f"/nicepay/v1/payments/{tid}/cancel",
        headers=_nicepay_auth(),
        json={
            "reason": "서명 정상 취소",
            "orderId": "np_sign_ord_1",
            "ediDate": edi_date,
            "signData": good_cancel_sig,
        },
    )
    assert ok_cancel.status_code == 200
    assert ok_cancel.json()["status"] == "cancelled"

    # Concurrent 2TR issue_billing_key for same tid produces a single idempotent BID
    db = Database(":memory:")
    try:
        svc = NicePayService(db, sandbox_config)
        req = NicePaySubscribeIssueRequest(amount=0, orderId="np_conc_ord_1")
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(svc.issue_billing_key, "NPTD_CONC_2TR_1", req)
                for _ in range(4)
            ]
            bids = [f.result()["bid"] for f in futs]
        assert len(set(bids)) == 1
        rows = db.fetchall("SELECT * FROM billing_keys WHERE provider = 'nicepay'")
        assert len(rows) == 1
    finally:
        db.close()
