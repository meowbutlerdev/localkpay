"""Milestone 1 tests: SQLite DB, amount/cancel invariants, idempotency, control plane."""

from __future__ import annotations

import base64

import httpx
import pytest

from localkpay.core.db import Database
from localkpay.core.errors import DomainError
from localkpay.core.idempotency import IdempotencyStore, hash_request_body
from localkpay.core.models import compute_amounts, evaluate_cancel


def test_amount_breakdown_invariants() -> None:
    b1 = compute_amounts(10000, 0)
    assert b1.supplied_amount + b1.vat + b1.tax_free_amount == 10000
    assert b1.supplied_amount == 9091
    assert b1.vat == 909

    b2 = compute_amounts(11000, 0)
    assert b2.supplied_amount == 10000
    assert b2.vat == 1000

    b3 = compute_amounts(10000, 10000)
    assert b3.supplied_amount == 0
    assert b3.vat == 0
    assert b3.tax_free_amount == 10000

    with pytest.raises(DomainError):
        compute_amounts(0)
    with pytest.raises(DomainError):
        compute_amounts(1000, 2000)


def test_cancel_invariants() -> None:
    # Partial cancel 1
    t1 = evaluate_cancel(
        total_amount=10000,
        balance_amount=10000,
        canceled_amount=0,
        remaining_tax_free_amount=0,
        requested_cancel_amount=3000,
    )
    assert t1.new_balance_amount == 7000
    assert t1.new_canceled_amount == 3000
    assert not t1.is_full_cancel

    # Exceed balance rejected
    with pytest.raises(DomainError) as exc_info:
        evaluate_cancel(
            total_amount=10000,
            balance_amount=7000,
            canceled_amount=3000,
            remaining_tax_free_amount=0,
            requested_cancel_amount=8000,
        )
    assert exc_info.value.code == "EXCEED_CANCEL_AMOUNT"

    # Zero/negative rejected
    with pytest.raises(DomainError):
        evaluate_cancel(
            total_amount=10000,
            balance_amount=7000,
            canceled_amount=3000,
            remaining_tax_free_amount=0,
            requested_cancel_amount=0,
        )

    # Final cancel transitions to full cancel
    t2 = evaluate_cancel(
        total_amount=10000,
        balance_amount=7000,
        canceled_amount=3000,
        remaining_tax_free_amount=0,
        requested_cancel_amount=7000,
    )
    assert t2.new_balance_amount == 0
    assert t2.new_canceled_amount == 10000
    assert t2.is_full_cancel

    # Already canceled rejected
    with pytest.raises(DomainError):
        evaluate_cancel(
            total_amount=10000,
            balance_amount=0,
            canceled_amount=10000,
            remaining_tax_free_amount=0,
            requested_cancel_amount=1000,
        )


def test_idempotency_store_replay_and_conflict() -> None:
    db = Database(":memory:")
    store = IdempotencyStore(db)
    h1 = hash_request_body(b'{"a":1,"b":2}')
    h1_reordered = hash_request_body(b'{"b": 2, "a": 1}')
    h2 = hash_request_body(b'{"a":1,"b":3}')
    assert h1 == h1_reordered
    assert h1 != h2

    assert store.check(
        provider="toss", endpoint="/v1/payments/confirm", idempotency_key="k1", request_hash=h1
    ).outcome == "miss"

    store.save(
        provider="toss",
        endpoint="/v1/payments/confirm",
        idempotency_key="k1",
        request_hash=h1,
        status_code=200,
        response_body='{"status":"DONE"}',
    )

    replay = store.check(
        provider="toss",
        endpoint="/v1/payments/confirm",
        idempotency_key="k1",
        request_hash=h1_reordered,
    )
    assert replay.outcome == "replay"
    assert replay.status_code == 200
    assert replay.response_body == '{"status":"DONE"}'

    conflict = store.check(
        provider="toss",
        endpoint="/v1/payments/confirm",
        idempotency_key="k1",
        request_hash=h2,
    )
    assert conflict.outcome == "conflict"
    db.close()


async def test_control_plane_seed_state_reset(client: httpx.AsyncClient) -> None:
    r = await client.post(
        "/_sandbox/seed",
        json={"provider": "toss", "amount": 15000, "order_id": "ord-m1", "status": "READY"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["order_id"] == "ord-m1"
    assert data["total_amount"] == 15000

    state = (await client.get("/_sandbox/state")).json()
    assert len(state["payments"]) == 1
    assert state["payments"][0]["order_id"] == "ord-m1"

    reset_r = await client.delete("/_sandbox/reset")
    assert reset_r.status_code == 200

    state_after = (await client.get("/_sandbox/state")).json()
    assert state_after["payments"] == []
    assert state_after["faults"] == []


async def test_dashboard_echo_webhook_and_clean_openapi(client: httpx.AsyncClient) -> None:
    dash = await client.get("/")
    assert dash.status_code == 200
    assert "localkpay" in dash.text
    assert "자동 갱신" in dash.text
    assert "나이스페이먼츠 v1" in dash.text
    assert "webhook-drawer" in dash.text
    assert "addFaultFromForm" in dash.text
    assert "copyQuickCurl" in dash.text
    assert "fault-path-list" in dash.text
    assert "saveWebhookConfig" in dash.text

    fav = await client.get("/favicon.ico")
    assert fav.status_code == 204

    echo = await client.post("/_sandbox/echo-webhook", content=b'{"ok":true}')
    assert echo.status_code == 200
    assert echo.json()["received"] is True

    spec = (await client.get("/openapi.json")).json()
    paths = spec["paths"]
    assert "/v1/payments/confirm" in paths
    assert "/nicepay/v1/payments/{tid}" in paths
    assert "/toss/v1/payments/confirm" not in paths
    assert "/portone/payments/{payment_id}" not in paths
    assert "/kakaopay/online/v1/payment/ready" not in paths
    assert "/naverpay/payments/v2/reserve" not in paths

    tag_names = [t["name"] for t in spec.get("tags", [])]
    assert tag_names == [
        "sandbox-admin",
        "toss-v2",
        "portone-v2",
        "nicepay-v1",
        "kakaopay-v1",
        "naverpay",
    ]
    sec_schemes = spec.get("components", {}).get("securitySchemes", {})
    assert "TossBasicAuth" in sec_schemes
    assert "PortOneAuth" in sec_schemes
    assert "NicePayBasicAuth" in sec_schemes
    assert "KakaoPayAuth" in sec_schemes
    assert "NaverPayClientId" in sec_schemes
    assert "NaverPayClientSecret" in sec_schemes

    for methods in paths.values():
        for op in methods.values():
            assert "default" not in op.get("tags", [])

    # Verify insertion order is preserved across KST (toss/nicepay) and UTC (portone) providers
    await client.post(
        "/_sandbox/seed",
        json={"provider": "toss", "amount": 1000, "order_id": "ord-1", "status": "DONE"},
    )
    await client.post(
        "/payments/po-ord-2/billing-key",
        headers={"Authorization": "PortOne test_portone_secret_localkpay"},
        json={"billingKey": "bk_1", "orderName": "sub", "amount": {"total": 2000, "taxFree": 0}},
    )
    await client.post(
        "/_sandbox/seed",
        json={"provider": "nicepay", "amount": 3000, "order_id": "ord-3", "status": "PAID"},
    )
    state_order = [p["order_id"] for p in (await client.get("/_sandbox/state")).json()["payments"]]
    assert state_order == ["ord-1", "po-ord-2", "ord-3"]


async def test_idempotency_does_not_cache_401_or_422(client: httpx.AsyncClient) -> None:
    wrong_tok = base64.b64encode(b"wrong_key:").decode("ascii")
    ok_tok = base64.b64encode(b"test_sk_localkpay:").decode("ascii")
    payload = {"paymentKey": "pk_auth_retry_1", "orderId": "ord_auth_retry_1", "amount": 7000}

    r_unauth = await client.post(
        "/v1/payments/confirm",
        headers={"Authorization": f"Basic {wrong_tok}", "Idempotency-Key": "idem-auth-1"},
        json=payload,
    )
    assert r_unauth.status_code == 401

    r_ok = await client.post(
        "/v1/payments/confirm",
        headers={"Authorization": f"Basic {ok_tok}", "Idempotency-Key": "idem-auth-1"},
        json=payload,
    )
    assert r_ok.status_code == 200
    assert r_ok.headers.get("X-Idempotency-Replayed") is None
    assert r_ok.json()["status"] == "DONE"

    r_422 = await client.post(
        "/v1/payments/confirm",
        headers={"Authorization": f"Basic {ok_tok}", "Idempotency-Key": "idem-422-1"},
        json={"paymentKey": "pk_only"},
    )
    assert r_422.status_code == 422

    r_ok2 = await client.post(
        "/v1/payments/confirm",
        headers={"Authorization": f"Basic {ok_tok}", "Idempotency-Key": "idem-422-1"},
        json={"paymentKey": "pk_422_fixed", "orderId": "ord_422_fixed", "amount": 3000},
    )
    assert r_ok2.status_code == 200
    assert r_ok2.json()["status"] == "DONE"


async def test_seed_kakaopay_status_mapping_and_canceled_balance_invariant(
    client: httpx.AsyncClient,
) -> None:
    kakao_headers = {"Authorization": "SECRET_KEY test_kakaopay_secret_localkpay"}

    s_kp = await client.post(
        "/_sandbox/seed",
        json={
            "provider": "kakaopay",
            "amount": 10000,
            "order_id": "kp_done_1",
            "status": "DONE",
        },
    )
    assert s_kp.status_code == 200
    assert s_kp.json()["status"] == "SUCCESS_PAYMENT"
    tid = s_kp.json()["payment_key"]

    c_kp = await client.post(
        "/online/v1/payment/cancel",
        headers=kakao_headers,
        json={"cid": "TC0ONETIME", "tid": tid, "cancel_amount": 4000},
    )
    assert c_kp.status_code == 200
    assert c_kp.json()["status"] == "PART_CANCEL_PAYMENT"

    s_canceled = await client.post(
        "/_sandbox/seed",
        json={
            "provider": "toss",
            "amount": 15000,
            "order_id": "toss_can_1",
            "status": "CANCELED",
        },
    )
    assert s_canceled.status_code == 200
    assert s_canceled.json()["balance_amount"] == 0

    state = (await client.get("/_sandbox/state", params={"provider": "toss"})).json()
    p = state["payments"][0]
    assert p["balance_amount"] == 0
    assert p["canceled_amount"] == 15000
    assert p["supplied_amount"] == 0
    assert p["vat"] == 0
    assert p["tax_free_amount"] == 0


async def test_cancel_tax_free_invariant_and_kakaopay_tax_free_full_cancel(
    client: httpx.AsyncClient,
) -> None:
    # Mixed tax payment: total=10000, tax_free=8000 -> remaining taxable=2000
    # Canceling 5000 with tax_free=0 would cancel 5000 taxable (> 2000) -> must reject
    with pytest.raises(DomainError) as exc_info:
        evaluate_cancel(
            total_amount=10000,
            balance_amount=10000,
            canceled_amount=0,
            remaining_tax_free_amount=8000,
            requested_cancel_amount=5000,
            requested_tax_free_amount=0,
        )
    assert exc_info.value.code == "INVALID_TAX_FREE_AMOUNT"

    # Full tax-free KakaoPay payment: omitting cancel_tax_free_amount auto-allocates
    kakao_headers = {"Authorization": "SECRET_KEY test_kakaopay_secret_localkpay"}
    seeded = await client.post(
        "/_sandbox/seed",
        json={
            "provider": "kakaopay",
            "amount": 10000,
            "tax_free_amount": 10000,
            "order_id": "kp_tf_1",
            "status": "DONE",
        },
    )
    assert seeded.status_code == 200
    tid = seeded.json()["payment_key"]

    # Explicit cancel_tax_free_amount=0 on 100% tax-free payment -> rejected (400)
    bad = await client.post(
        "/online/v1/payment/cancel",
        headers=kakao_headers,
        json={
            "cid": "TC0ONETIME",
            "tid": tid,
            "cancel_amount": 10000,
            "cancel_tax_free_amount": 0,
        },
    )
    assert bad.status_code == 400

    # Omitting cancel_tax_free_amount -> succeeds and maintains balance == tax_free == 0
    ok = await client.post(
        "/online/v1/payment/cancel",
        headers=kakao_headers,
        json={"cid": "TC0ONETIME", "tid": tid, "cancel_amount": 10000},
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["status"] == "CANCEL_PAYMENT"
    assert body["cancel_available_amount"]["total"] == 0
    assert body["cancel_available_amount"]["tax_free"] == 0
    assert body["approved_cancel_amount"]["tax_free"] == 10000
