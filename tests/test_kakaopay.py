"""Milestone 4 tests: KakaoPay ready, mock checkout, pg_token, cancel, order, subscription."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx


def _kakao_auth(secret: str = "test_kakaopay_secret_localkpay") -> dict[str, str]:
    return {"Authorization": f"SECRET_KEY {secret}"}


async def test_kakaopay_legacy_kakaoak_warning_and_auth(client: httpx.AsyncClient) -> None:
    legacy = await client.post(
        "/online/v1/payment/order",
        headers={"Authorization": "KakaoAK legacy_admin_key"},
        json={"cid": "TC0ONETIME", "tid": "T1234567890123456789"},
    )
    assert legacy.status_code == 401
    msg = legacy.json()["error_message"]
    assert "KakaoAK" in msg
    assert "SECRET_KEY" in msg

    missing = await client.post(
        "/kakaopay/online/v1/payment/order",
        json={"cid": "TC0ONETIME", "tid": "T1234567890123456789"},
    )
    assert missing.status_code == 401


async def test_kakaopay_full_checkout_approve_one_time_token_and_cancel(
    client: httpx.AsyncClient,
) -> None:
    # 1. Ready
    ready_r = await client.post(
        "/online/v1/payment/ready",
        headers=_kakao_auth(),
        json={
            "cid": "TC0ONETIME",
            "partner_order_id": "kp_ord_1",
            "partner_user_id": "user_1",
            "item_name": "아메리카노",
            "quantity": 2,
            "total_amount": 9000,
            "tax_free_amount": 0,
            "approval_url": "http://localhost:8787/cb/approve",
            "cancel_url": "http://localhost:8787/cb/cancel",
            "fail_url": "http://localhost:8787/cb/fail",
        },
    )
    assert ready_r.status_code == 200
    ready_data = ready_r.json()
    tid = ready_data["tid"]
    assert len(tid) == 20
    assert f"/_mock/kakaopay/checkout/{tid}" in ready_data["next_redirect_pc_url"]

    # 2. Render mock checkout HTML
    page = await client.get(f"/_mock/kakaopay/checkout/{tid}")
    assert page.status_code == 200
    assert "결제 승인" in page.text

    # 3. Click approve -> 303 redirect with one-time pg_token
    redir = await client.post(
        f"/_mock/kakaopay/checkout/{tid}",
        data={"action": "approve"},
        follow_redirects=False,
    )
    assert redir.status_code == 303
    loc = redir.headers["location"]
    pg_token = parse_qs(urlparse(loc).query)["pg_token"][0]
    assert pg_token.startswith("pgtok_")

    # 4. Approve payment
    approve_r = await client.post(
        "/kakaopay/online/v1/payment/approve",
        headers=_kakao_auth(),
        json={
            "cid": "TC0ONETIME",
            "tid": tid,
            "partner_order_id": "kp_ord_1",
            "partner_user_id": "user_1",
            "pg_token": pg_token,
        },
    )
    assert approve_r.status_code == 200
    assert approve_r.json()["amount"]["total"] == 9000

    # 5. Reusing one-time pg_token must fail!
    reuse_r = await client.post(
        "/online/v1/payment/approve",
        headers=_kakao_auth(),
        json={
            "cid": "TC0ONETIME",
            "tid": tid,
            "partner_order_id": "kp_ord_1",
            "partner_user_id": "user_1",
            "pg_token": pg_token,
        },
    )
    assert reuse_r.status_code == 400
    assert reuse_r.json()["extras"]["method_result_code"] == "ALREADY_USED_PG_TOKEN"

    # 6. Partial cancel 4000
    c1 = await client.post(
        "/online/v1/payment/cancel",
        headers=_kakao_auth(),
        json={
            "cid": "TC0ONETIME",
            "tid": tid,
            "cancel_amount": 4000,
            "cancel_tax_free_amount": 0,
        },
    )
    assert c1.status_code == 200
    c1_data = c1.json()
    assert c1_data["status"] == "PART_CANCEL_PAYMENT"
    assert c1_data["approved_cancel_amount"]["total"] == 4000
    assert c1_data["canceled_amount"]["total"] == 4000
    assert c1_data["cancel_available_amount"]["total"] == 5000

    # Exceed remaining cancel rejected
    c_bad = await client.post(
        "/online/v1/payment/cancel",
        headers=_kakao_auth(),
        json={
            "cid": "TC0ONETIME",
            "tid": tid,
            "cancel_amount": 6000,
            "cancel_tax_free_amount": 0,
        },
    )
    assert c_bad.status_code == 400

    # 7. Remaining full cancel 5000
    c2 = await client.post(
        "/kakaopay/online/v1/payment/cancel",
        headers=_kakao_auth(),
        json={
            "cid": "TC0ONETIME",
            "tid": tid,
            "cancel_amount": 5000,
            "cancel_tax_free_amount": 0,
        },
    )
    assert c2.status_code == 200
    assert c2.json()["status"] == "CANCEL_PAYMENT"
    assert c2.json()["canceled_amount"]["total"] == 9000
    assert c2.json()["cancel_available_amount"]["total"] == 0

    # 8. Order inquiry
    ord_r = await client.post(
        "/online/v1/payment/order",
        headers=_kakao_auth(),
        json={"cid": "TC0ONETIME", "tid": tid},
    )
    assert ord_r.status_code == 200
    ord_data = ord_r.json()
    assert ord_data["status"] == "CANCEL_PAYMENT"
    assert len(ord_data["payment_action_details"]) == 3  # 1 PAYMENT + 2 CANCEL


async def test_kakaopay_subscription_sid_flow(client: httpx.AsyncClient) -> None:
    ready_r = await client.post(
        "/online/v1/payment/ready",
        headers=_kakao_auth(),
        json={
            "cid": "TCSUBSCRIP",
            "partner_order_id": "sub_init_1",
            "partner_user_id": "sub_user_1",
            "item_name": "월간 구독",
            "quantity": 1,
            "total_amount": 9900,
            "tax_free_amount": 0,
            "approval_url": "http://localhost:8787/cb/approve",
            "cancel_url": "http://localhost:8787/cb/cancel",
            "fail_url": "http://localhost:8787/cb/fail",
        },
    )
    tid = ready_r.json()["tid"]
    redir = await client.post(
        f"/_mock/kakaopay/checkout/{tid}",
        data={"action": "approve"},
        follow_redirects=False,
    )
    pg_token = parse_qs(urlparse(redir.headers["location"]).query)["pg_token"][0]

    approve_r = await client.post(
        "/online/v1/payment/approve",
        headers=_kakao_auth(),
        json={
            "cid": "TCSUBSCRIP",
            "tid": tid,
            "partner_order_id": "sub_init_1",
            "partner_user_id": "sub_user_1",
            "pg_token": pg_token,
        },
    )
    assert approve_r.status_code == 200
    sid = approve_r.json()["sid"]
    assert sid.startswith("S")

    # Recurring payment using SID
    sub_r = await client.post(
        "/online/v1/payment/subscription",
        headers=_kakao_auth(),
        json={
            "cid": "TCSUBSCRIP",
            "sid": sid,
            "partner_order_id": "sub_recur_2",
            "partner_user_id": "sub_user_1",
            "item_name": "월간 구독 2회차",
            "quantity": 1,
            "total_amount": 9900,
            "tax_free_amount": 0,
        },
    )
    assert sub_r.status_code == 200
    assert sub_r.json()["sid"] == sid
    assert sub_r.json()["amount"]["total"] == 9900


async def test_kakaopay_mock_checkout_blocks_invalid_redirect_and_non_ready_action(
    client: httpx.AsyncClient,
) -> None:
    bad_kp = await client.post(
        "/online/v1/payment/ready",
        headers=_kakao_auth(),
        json={
            "cid": "TC0ONETIME",
            "partner_order_id": "kp_xss_1",
            "partner_user_id": "u1",
            "item_name": "상품",
            "quantity": 1,
            "total_amount": 5000,
            "approval_url": "javascript:alert(1)",
            "cancel_url": "http://localhost:3000/cancel",
            "fail_url": "http://localhost:3000/fail",
        },
    )
    assert bad_kp.status_code == 400

    ready = await client.post(
        "/online/v1/payment/ready",
        headers=_kakao_auth(),
        json={
            "cid": "TC0ONETIME",
            "partner_order_id": "kp_guard_1",
            "partner_user_id": "u1",
            "item_name": "상품",
            "quantity": 1,
            "total_amount": 5000,
            "approval_url": "http://localhost:3000/approve",
            "cancel_url": "http://localhost:3000/cancel",
            "fail_url": "http://localhost:3000/fail",
        },
    )
    tid = ready.json()["tid"]
    chk = await client.post(
        f"/_mock/kakaopay/checkout/{tid}",
        data={"action": "approve"},
        follow_redirects=False,
    )
    assert chk.status_code == 303
    pg_token = parse_qs(urlparse(chk.headers["location"]).query)["pg_token"][0]

    ap = await client.post(
        "/online/v1/payment/approve",
        headers=_kakao_auth(),
        json={
            "cid": "TC0ONETIME",
            "tid": tid,
            "partner_order_id": "kp_guard_1",
            "partner_user_id": "u1",
            "pg_token": pg_token,
        },
    )
    assert ap.status_code == 200

    replay_chk = await client.post(
        f"/_mock/kakaopay/checkout/{tid}",
        data={"action": "cancel"},
        follow_redirects=False,
    )
    assert replay_chk.status_code == 400


async def test_kakaopay_subscription_status_inactive_and_guard(
    client: httpx.AsyncClient,
) -> None:
    # 1. Issue SID via TCSUBSCRIP ready -> checkout -> approve
    ready_r = await client.post(
        "/online/v1/payment/ready",
        headers=_kakao_auth(),
        json={
            "cid": "TCSUBSCRIP",
            "partner_order_id": "sub_mgr_1",
            "partner_user_id": "sub_mgr_user",
            "item_name": "음악정기결제",
            "quantity": 1,
            "total_amount": 9900,
            "tax_free_amount": 0,
            "approval_url": "http://localhost:8787/cb/approve",
            "cancel_url": "http://localhost:8787/cb/cancel",
            "fail_url": "http://localhost:8787/cb/fail",
        },
    )
    tid = ready_r.json()["tid"]
    redir = await client.post(
        f"/_mock/kakaopay/checkout/{tid}",
        data={"action": "approve"},
        follow_redirects=False,
    )
    pg_token = parse_qs(urlparse(redir.headers["location"]).query)["pg_token"][0]
    approve_r = await client.post(
        "/online/v1/payment/approve",
        headers=_kakao_auth(),
        json={
            "cid": "TCSUBSCRIP",
            "tid": tid,
            "partner_order_id": "sub_mgr_1",
            "partner_user_id": "sub_mgr_user",
            "pg_token": pg_token,
        },
    )
    assert approve_r.status_code == 200
    sid = approve_r.json()["sid"]

    # 2. Check active status
    st1 = await client.post(
        "/online/v1/payment/manage/subscription/status",
        headers=_kakao_auth(),
        json={"cid": "TCSUBSCRIP", "sid": sid},
    )
    assert st1.status_code == 200
    st1_body = st1.json()
    assert st1_body["available"] is True
    assert st1_body["status"] == "ACTIVE"
    assert st1_body["cid"] == "TCSUBSCRIP"
    assert st1_body["sid"] == sid
    assert st1_body["item_name"] == "음악정기결제"
    assert st1_body["inactivated_at"] is None
    assert st1_body["last_approved_at"] is not None

    # Mismatched CID rejected (INVALID_CID)
    bad_cid = await client.post(
        "/online/v1/payment/manage/subscription/status",
        headers=_kakao_auth(),
        json={"cid": "TC0ONETIME", "sid": sid},
    )
    assert bad_cid.status_code == 400
    assert bad_cid.json()["extras"]["method_result_code"] == "INVALID_CID"

    # 3. Deactivate SID via /kakaopay prefix alias
    inact = await client.post(
        "/kakaopay/online/v1/payment/manage/subscription/inactive",
        headers=_kakao_auth(),
        json={"cid": "TCSUBSCRIP", "sid": sid},
    )
    assert inact.status_code == 200
    inact_body = inact.json()
    assert inact_body["status"] == "INACTIVE"
    assert inact_body["sid"] == sid
    assert inact_body["inactivated_at"] is not None

    # 4. Re-checking status shows available=False & INACTIVE
    st2 = await client.post(
        "/kakaopay/online/v1/payment/manage/subscription/status",
        headers=_kakao_auth(),
        json={"cid": "TCSUBSCRIP", "sid": sid},
    )
    assert st2.status_code == 200
    assert st2.json()["available"] is False
    assert st2.json()["status"] == "INACTIVE"
    assert st2.json()["inactivated_at"] == inact_body["inactivated_at"]

    # 5. Subsequent subscription charge and re-deactivation are blocked
    blocked_pay = await client.post(
        "/online/v1/payment/subscription",
        headers=_kakao_auth(),
        json={
            "cid": "TCSUBSCRIP",
            "sid": sid,
            "partner_order_id": "sub_mgr_2",
            "partner_user_id": "sub_mgr_user",
            "item_name": "음악정기결제 2회차",
            "quantity": 1,
            "total_amount": 9900,
            "tax_free_amount": 0,
        },
    )
    assert blocked_pay.status_code == 400
    assert blocked_pay.json()["extras"]["method_result_code"] == "INACTIVE_SID"

    again_inact = await client.post(
        "/online/v1/payment/manage/subscription/inactive",
        headers=_kakao_auth(),
        json={"cid": "TCSUBSCRIP", "sid": sid},
    )
    assert again_inact.status_code == 400
    assert again_inact.json()["extras"]["method_result_code"] == "ALREADY_INACTIVE_SID"

    # Unknown SID -> 404 / INVALID_SID
    unknown = await client.post(
        "/online/v1/payment/manage/subscription/status",
        headers=_kakao_auth(),
        json={"cid": "TCSUBSCRIP", "sid": "S0000000000000000000"},
    )
    assert unknown.status_code == 404
    assert unknown.json()["extras"]["method_result_code"] == "INVALID_SID"
