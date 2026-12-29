"""Milestone C tests: NaverPay Payment REST API provider + Mock checkout."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx


def _naver_headers(
    client_id: str = "test_npay_client_id",
    client_secret: str = "test_npay_client_secret",
    chain_id: str | None = "chain_demo_1",
) -> dict[str, str]:
    headers = {
        "X-Naver-Client-Id": client_id,
        "X-Naver-Client-Secret": client_secret,
    }
    if chain_id is not None:
        headers["X-NaverPay-Chain-Id"] = chain_id
    return headers


async def test_naverpay_auth_validation(client: httpx.AsyncClient) -> None:
    missing = await client.post(
        "/payments/v2/reserve",
        json={
            "merchantPayKey": "np_auth_1",
            "productName": "인증 테스트",
            "totalPayAmount": 10000,
            "taxScopeAmount": 10000,
            "taxExScopeAmount": 0,
            "returnUrl": "http://localhost:8787/cb/naver",
        },
    )
    assert missing.status_code == 401
    assert missing.json()["code"] == "AuthenticationFailed"

    wrong = await client.post(
        "/naverpay/payments/v2/reserve",
        headers=_naver_headers(client_secret="wrong_secret"),
        json={
            "merchantPayKey": "np_auth_2",
            "productName": "인증 테스트",
            "totalPayAmount": 10000,
            "taxScopeAmount": 10000,
            "taxExScopeAmount": 0,
            "returnUrl": "http://localhost:8787/cb/naver",
        },
    )
    assert wrong.status_code == 401
    assert wrong.json()["code"] == "AuthenticationFailed"


async def test_naverpay_full_lifecycle_reserve_checkout_apply_cancel_and_history(
    client: httpx.AsyncClient,
) -> None:
    # 1. Reserve
    res_r = await client.post(
        "/payments/v2/reserve",
        headers=_naver_headers(),
        json={
            "merchantPayKey": "np_ord_100",
            "productName": "기계식 키보드",
            "totalPayAmount": 50000,
            "taxScopeAmount": 50000,
            "taxExScopeAmount": 0,
            "returnUrl": "http://localhost:8787/cb/naver",
        },
    )
    assert res_r.status_code == 200
    res_body = res_r.json()["body"]
    reserve_id = res_body["reserveId"]
    assert reserve_id.startswith("RSV_")
    assert f"/_mock/naverpay/checkout/{reserve_id}" in res_body["checkoutUrl"]

    # 2. Mock checkout HTML
    page = await client.get(f"/_mock/naverpay/checkout/{reserve_id}")
    assert page.status_code == 200
    assert "Mock 결제창" in page.text
    assert "결제 승인" in page.text

    # 3. Approve on Mock checkout -> 303 redirect with one-time paymentId
    redir = await client.post(
        f"/_mock/naverpay/checkout/{reserve_id}",
        data={"action": "approve"},
        follow_redirects=False,
    )
    assert redir.status_code == 303
    qs = parse_qs(urlparse(redir.headers["location"]).query)
    assert qs["resultCode"] == ["Success"]
    payment_id = qs["paymentId"][0]
    assert payment_id.startswith("NPAY_")

    # 4. Apply payment with Idempotency-Key
    idem_headers = {**_naver_headers(), "Idempotency-Key": "np-apply-key-1"}
    apply_r = await client.post(
        "/payments/v2/apply/payment",
        headers=idem_headers,
        json={"paymentId": payment_id},
    )
    assert apply_r.status_code == 200
    apply_data = apply_r.json()
    assert apply_data["code"] == "Success"
    assert apply_data["body"]["detail"]["status"] == "ADMISSION"
    assert apply_data["body"]["detail"]["totalPayAmount"] == 50000

    # Same Idempotency-Key + same body -> replay
    replay_r = await client.post(
        "/naverpay/payments/v2/apply/payment",
        headers=idem_headers,
        json={"paymentId": payment_id},
    )
    assert replay_r.status_code == 200
    assert replay_r.headers.get("X-Idempotency-Replayed") == "true"

    # Same Idempotency-Key + different body -> 409 Conflict
    conflict_r = await client.post(
        "/payments/v2/apply/payment",
        headers=idem_headers,
        json={"paymentId": "NPAY_DIFFERENT"},
    )
    assert conflict_r.status_code == 409

    # Re-applying without Idempotency-Key -> rejected (already approved)
    dup_apply = await client.post(
        "/payments/v2/apply/payment",
        headers=_naver_headers(),
        json={"paymentId": payment_id},
    )
    assert dup_apply.status_code == 400
    assert dup_apply.json()["code"] == "AlreadyApproved"

    # 5. Partial cancel 20,000
    c1 = await client.post(
        "/payments/v1/cancel",
        headers=_naver_headers(),
        json={
            "paymentId": payment_id,
            "cancelAmount": 20000,
            "cancelReason": "일부 옵션 취소",
            "cancelRequester": "2",
            "taxScopeAmount": 20000,
            "taxExScopeAmount": 0,
        },
    )
    assert c1.status_code == 200
    c1_body = c1.json()["body"]
    assert c1_body["status"] == "PARTIAL_CANCELED"
    assert c1_body["totalRestAmount"] == 30000

    # 6. Exceed remaining cancel -> CancelAmountExceeded
    c_exceed = await client.post(
        "/naverpay/payments/v1/cancel",
        headers=_naver_headers(),
        json={
            "paymentId": payment_id,
            "cancelAmount": 35000,
            "cancelReason": "초과 취소 시도",
            "cancelRequester": "2",
        },
    )
    assert c_exceed.status_code == 400
    assert c_exceed.json()["code"] == "CancelAmountExceeded"

    # 7. Remaining full cancel 30,000 -> CANCELED
    c2 = await client.post(
        "/naverpay/payments/v1/cancel",
        headers=_naver_headers(),
        json={
            "paymentId": payment_id,
            "cancelAmount": 30000,
            "cancelReason": "잔여 전액 취소",
            "cancelRequester": "2",
        },
    )
    assert c2.status_code == 200
    c2_body = c2.json()["body"]
    assert c2_body["status"] == "CANCELED"
    assert c2_body["totalRestAmount"] == 0

    # 8. History inquiry
    hist_r = await client.post(
        "/payments/v2.2/list/history",
        headers=_naver_headers(),
        json={"paymentId": payment_id},
    )
    assert hist_r.status_code == 200
    hist_body = hist_r.json()["body"]
    assert hist_body["status"] == "CANCELED"
    assert hist_body["totalPayAmount"] == 50000
    assert hist_body["canceledAmount"] == 50000
    assert hist_body["balanceAmount"] == 0
    assert hist_body["totalCount"] == 3  # 1 PAYMENT + 2 CANCEL


async def test_naverpay_seed_checkout_cancel_and_openapi_dedup(
    client: httpx.AsyncClient,
) -> None:
    # Seed naverpay payment
    seeded = await client.post(
        "/_sandbox/seed",
        json={
            "provider": "naverpay",
            "amount": 15000,
            "order_id": "np_seed_1",
            "status": "ADMISSION",
        },
    )
    assert seeded.status_code == 200
    assert seeded.json()["provider"] == "naverpay"
    assert seeded.json()["status"] == "ADMISSION"

    state = (await client.get("/_sandbox/state", params={"provider": "naverpay"})).json()
    assert len(state["payments"]) == 1
    assert state["payments"][0]["order_id"] == "np_seed_1"

    # Mock checkout cancel action
    res = await client.post(
        "/payments/v2/reserve",
        headers=_naver_headers(chain_id=None),
        json={
            "merchantPayKey": "np_cancel_flow",
            "productName": "취소 테스트",
            "totalPayAmount": 8000,
            "taxScopeAmount": 8000,
            "taxExScopeAmount": 0,
            "returnUrl": "http://localhost:8787/cb/naver",
        },
    )
    reserve_id = res.json()["body"]["reserveId"]
    cancel_redir = await client.post(
        f"/_mock/naverpay/checkout/{reserve_id}",
        data={"action": "cancel"},
        follow_redirects=False,
    )
    assert cancel_redir.status_code == 303
    qs = parse_qs(urlparse(cancel_redir.headers["location"]).query)
    assert qs["resultCode"] == ["Fail"]
    assert qs["resultMessage"] == ["userCancel"]

    # OpenAPI exposes primary paths only, not /naverpay duplicate prefix
    spec = (await client.get("/openapi.json")).json()
    paths = spec["paths"]
    assert "/payments/v2/reserve" in paths
    assert "/payments/v2/apply/payment" in paths
    assert "/payments/v1/cancel" in paths
    assert "/payments/v2.2/list/history" in paths
    assert "/naverpay/payments/v2/reserve" not in paths


async def test_naverpay_mock_checkout_blocks_invalid_redirect_and_non_ready_action(
    client: httpx.AsyncClient,
) -> None:
    bad_np = await client.post(
        "/payments/v2/reserve",
        headers=_naver_headers(),
        json={
            "merchantPayKey": "np_xss_1",
            "productName": "상품",
            "totalPayAmount": 5000,
            "returnUrl": "//localhost/cb",
        },
    )
    assert bad_np.status_code == 400

    rsv = await client.post(
        "/payments/v2/reserve",
        headers=_naver_headers(),
        json={
            "merchantPayKey": "np_guard_1",
            "productName": "상품",
            "totalPayAmount": 5000,
            "returnUrl": "http://localhost:3000/return",
        },
    )
    rsv_id = rsv.json()["body"]["reserveId"]
    c_chk = await client.post(
        f"/_mock/naverpay/checkout/{rsv_id}",
        data={"action": "cancel"},
        follow_redirects=False,
    )
    assert c_chk.status_code == 303

    after_cancel = await client.post(
        f"/_mock/naverpay/checkout/{rsv_id}",
        data={"action": "approve"},
        follow_redirects=False,
    )
    assert after_cancel.status_code == 400


async def test_naverpay_recurrent_regist_pay_list_cancel_and_expire(
    client: httpx.AsyncClient,
) -> None:
    # 1. Reserve recurrent registration
    reg_r = await client.post(
        "/payments/recurrent/regist/v1/reserve",
        headers=_naver_headers(),
        json={
            "actionType": "NEW",
            "productCode": "SUB_PRO",
            "productName": "네이버페이 월간 구독",
            "totalPayAmount": 12000,
            "returnUrl": "http://localhost:8787/cb/naver-rec",
            "merchantUserId": "np_user_1",
        },
    )
    assert reg_r.status_code == 200
    reg_body = reg_r.json()["body"]
    reserve_id = reg_body["reserveId"]
    assert reserve_id.startswith("RCRSV_")
    assert f"/_mock/naverpay/recurrent/{reserve_id}" in reg_body["checkoutUrl"]

    # 2. Render recurrent mock checkout HTML & approve
    page = await client.get(f"/_mock/naverpay/recurrent/{reserve_id}")
    assert page.status_code == 200
    assert "네이버페이 월간 구독" in page.text

    redir = await client.post(
        f"/_mock/naverpay/recurrent/{reserve_id}",
        data={"action": "approve"},
        follow_redirects=False,
    )
    assert redir.status_code == 303
    qs = parse_qs(urlparse(redir.headers["location"]).query)
    assert qs["resultCode"] == ["Success"]
    recurrent_id = qs["recurrentId"][0]
    assert recurrent_id.startswith("RE_")

    # Idempotent approval endpoint returns same recurrentId
    confirm_r = await client.post(
        "/payments/recurrent/regist/v1/approval",
        headers=_naver_headers(),
        json={"reserveId": reserve_id},
    )
    assert confirm_r.status_code == 200
    assert confirm_r.json()["body"]["recurrentId"] == recurrent_id
    assert confirm_r.json()["body"]["state"] == "ACTIVE"

    # Direct server-side registration (without browser checkout) also works
    reg2 = await client.post(
        "/naverpay/payments/recurrent/regist/v1/reserve",
        headers=_naver_headers(),
        json={
            "productCode": "SUB_LITE",
            "productName": "라이트 구독",
            "returnUrl": "http://localhost:8787/cb/naver-rec2",
            "merchantUserId": "np_user_2",
        },
    )
    rsv2 = reg2.json()["body"]["reserveId"]
    app2 = await client.post(
        "/naverpay/payments/recurrent/regist/v1/approval",
        headers=_naver_headers(),
        json={"reserveId": rsv2, "tempReceiptId": "TMP_1"},
    )
    assert app2.status_code == 200
    recurrent_id_2 = app2.json()["body"]["recurrentId"]
    assert recurrent_id_2.startswith("RE_")

    # 3. Reserve recurring payment -> approve with Idempotency-Key
    pay_rsv = await client.post(
        "/payments/recurrent/pay/v3/reserve",
        headers=_naver_headers(),
        json={
            "recurrentId": recurrent_id,
            "totalPayAmount": 12000,
            "taxScopeAmount": 12000,
            "taxExScopeAmount": 0,
            "productName": "네이버페이 월간 구독 1회차",
            "merchantPayId": "np_rec_ord_1",
            "merchantUserId": "np_user_1",
        },
    )
    assert pay_rsv.status_code == 200
    payment_id = pay_rsv.json()["body"]["paymentId"]
    assert payment_id.startswith("NPAY_")

    idem_headers = {**_naver_headers(), "Idempotency-Key": "np-rec-approve-1"}
    pay_app = await client.post(
        "/payments/recurrent/pay/v3/approval",
        headers=idem_headers,
        json={"recurrentId": recurrent_id, "paymentId": payment_id},
    )
    assert pay_app.status_code == 200
    assert pay_app.json()["body"]["detail"]["status"] == "ADMISSION"
    assert pay_app.json()["body"]["detail"]["totalPayAmount"] == 12000

    # Idempotency replay & 409 conflict
    replay = await client.post(
        "/naverpay/payments/recurrent/pay/v3/approval",
        headers=idem_headers,
        json={"recurrentId": recurrent_id, "paymentId": payment_id},
    )
    assert replay.status_code == 200
    assert replay.headers.get("X-Idempotency-Replayed") == "true"

    conflict = await client.post(
        "/payments/recurrent/pay/v3/approval",
        headers=idem_headers,
        json={"recurrentId": recurrent_id, "paymentId": "NPAY_OTHER"},
    )
    assert conflict.status_code == 409

    # Cancel and query history of recurrent payment seamlessly
    cancel_r = await client.post(
        "/payments/v1/cancel",
        headers=_naver_headers(),
        json={
            "paymentId": payment_id,
            "cancelAmount": 4000,
            "cancelReason": "정기결제 부분 환불",
        },
    )
    assert cancel_r.status_code == 200
    assert cancel_r.json()["body"]["status"] == "PARTIAL_CANCELED"
    assert cancel_r.json()["body"]["totalRestAmount"] == 8000

    # 4. List recurrent registrations
    lst = await client.post(
        "/payments/recurrent/v1/list",
        headers=_naver_headers(),
        json={"state": "ACTIVE"},
    )
    assert lst.status_code == 200
    assert lst.json()["body"]["totalCount"] == 2

    # 5. Expire recurrentId -> blocks future pay reserve & re-expire
    exp = await client.post(
        "/payments/recurrent/expire/v1/request",
        headers=_naver_headers(),
        json={
            "recurrentId": recurrent_id,
            "expireRequester": "1",
            "expireReason": "고객 구독 해지",
        },
    )
    assert exp.status_code == 200
    assert exp.json()["body"]["state"] == "EXPIRED"

    blocked = await client.post(
        "/payments/recurrent/pay/v3/reserve",
        headers=_naver_headers(),
        json={
            "recurrentId": recurrent_id,
            "totalPayAmount": 12000,
            "productName": "해지 후 결제 시도",
            "merchantPayId": "np_rec_ord_2",
        },
    )
    assert blocked.status_code == 400
    assert blocked.json()["code"] == "RecurrentExpired"

    exp_again = await client.post(
        "/payments/recurrent/expire/v1/request",
        headers=_naver_headers(),
        json={"recurrentId": recurrent_id},
    )
    assert exp_again.status_code == 400
    assert exp_again.json()["code"] == "AlreadyExpired"

    unknown = await client.post(
        "/payments/recurrent/expire/v1/request",
        headers=_naver_headers(),
        json={"recurrentId": "RE_NOT_FOUND"},
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "RecurrentNotFound"


def test_naverpay_recurrent_approval_concurrent_idempotency() -> None:
    from concurrent.futures import ThreadPoolExecutor

    from localkpay.core.db import Database
    from localkpay.providers.naverpay.schemas import (
        NaverPayRecurrentRegistApprovalRequest,
        NaverPayRecurrentRegistReserveRequest,
    )
    from localkpay.providers.naverpay.service import NaverPayService

    db = Database(":memory:")
    try:
        svc = NaverPayService(db)
        reserved = svc.recurrent_regist_reserve(
            NaverPayRecurrentRegistReserveRequest(
                productName="동시성 테스트 구독",
                returnUrl="http://localhost:8787/cb",
                merchantUserId="u_conc",
            ),
            base_url="http://localhost:8787",
        )
        reserve_id = reserved["body"]["reserveId"]
        req = NaverPayRecurrentRegistApprovalRequest(reserveId=reserve_id)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(svc.recurrent_regist_approval, req) for _ in range(4)]
            rec_ids = [f.result()["body"]["recurrentId"] for f in futs]
        assert len(set(rec_ids)) == 1
        rows = db.fetchall("SELECT * FROM billing_keys WHERE provider = 'naverpay'")
        assert len(rows) == 1
        assert rows[0]["billing_key"] == rec_ids[0]
        assert rows[0]["status"] == "ACTIVE"
    finally:
        db.close()
