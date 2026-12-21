"""Milestone 5 tests: Chaos fault injection (delay, http_error, timeout, commit_then_fail)."""

from __future__ import annotations

import base64
import time

import httpx


def _toss_auth(secret: str = "test_sk_localkpay") -> dict[str, str]:
    token = base64.b64encode(f"{secret}:".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _portone_auth(secret: str = "test_portone_secret_localkpay") -> dict[str, str]:
    return {"Authorization": f"PortOne {secret}"}


async def test_fault_delay_http_error_and_timeout(client: httpx.AsyncClient) -> None:
    # 1. Delay fault
    await client.post(
        "/_sandbox/faults",
        json={"path": "/v1/payments/confirm", "mode": "delay", "delay_ms": 80, "times": 1},
    )
    t0 = time.perf_counter()
    r_ok = await client.post(
        "/v1/payments/confirm",
        headers=_toss_auth(),
        json={"paymentKey": "pk_delay", "orderId": "ord_delay", "amount": 5000},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert r_ok.status_code == 200
    assert elapsed_ms >= 70.0

    # Fault auto-cleared after times=1
    assert (await client.get("/_sandbox/faults")).json() == []

    # 2. http_error fault (times=1 -> fails once, then succeeds)
    await client.post(
        "/_sandbox/faults",
        json={
            "path": "/v1/payments/confirm",
            "mode": "http_error",
            "status_code": 503,
            "times": 1,
        },
    )
    r_err = await client.post(
        "/v1/payments/confirm",
        headers=_toss_auth(),
        json={"paymentKey": "pk_503", "orderId": "ord_503", "amount": 5000},
    )
    assert r_err.status_code == 503
    assert r_err.headers.get("x-localkpay-fault") == "http_error"
    assert r_err.json()["code"] == "PROVIDER_ERROR"

    # Next request succeeds because times=1 auto-cleared
    r_retry = await client.post(
        "/v1/payments/confirm",
        headers=_toss_auth(),
        json={"paymentKey": "pk_503", "orderId": "ord_503", "amount": 5000},
    )
    assert r_retry.status_code == 200
    assert r_retry.json()["status"] == "DONE"

    # 3. timeout fault
    await client.post(
        "/_sandbox/faults",
        json={
            "path": "/v1/payments/confirm",
            "mode": "timeout",
            "status_code": 504,
            "delay_ms": 50,
            "times": 1,
        },
    )
    r_to = await client.post(
        "/v1/payments/confirm",
        headers=_toss_auth(),
        json={"paymentKey": "pk_to", "orderId": "ord_to", "amount": 5000},
    )
    assert r_to.status_code == 504
    assert r_to.headers.get("x-localkpay-fault") == "timeout"
    # Verify NOT committed on timeout mode
    q_to = await client.get("/v1/payments/pk_to", headers=_toss_auth())
    assert q_to.status_code == 404


async def test_toss_commit_then_fail_and_net_cancel(client: httpx.AsyncClient) -> None:
    """Verify full net-cancel flow: 504 on confirm -> GET shows DONE -> cancel succeeds."""
    await client.post(
        "/_sandbox/faults",
        json={
            "path": "/v1/payments/confirm",
            "mode": "commit_then_fail",
            "status_code": 504,
            "times": 1,
        },
    )

    # 1. Client receives 504 Gateway Timeout on confirm
    confirm_res = await client.post(
        "/v1/payments/confirm",
        headers=_toss_auth(),
        json={"paymentKey": "pk_net_cancel", "orderId": "ord_net_cancel", "amount": 30000},
    )
    assert confirm_res.status_code == 504
    assert confirm_res.headers.get("x-localkpay-fault") == "commit_then_fail"

    # 2. Client queries PG to check actual state -> committed as DONE!
    query_res = await client.get("/v1/payments/pk_net_cancel", headers=_toss_auth())
    assert query_res.status_code == 200
    q_data = query_res.json()
    assert q_data["status"] == "DONE"
    assert q_data["balanceAmount"] == 30000

    # 3. Client executes net-cancel (망취소) -> succeeds and transitions to CANCELED
    cancel_res = await client.post(
        "/v1/payments/pk_net_cancel/cancel",
        headers=_toss_auth(),
        json={"cancelReason": "승인 타임아웃 망취소"},
    )
    assert cancel_res.status_code == 200
    c_data = cancel_res.json()
    assert c_data["status"] == "CANCELED"
    assert c_data["balanceAmount"] == 0


async def test_portone_commit_then_fail_and_net_cancel(client: httpx.AsyncClient) -> None:
    """Verify PortOne V2 commit_then_fail -> GET shows PAID -> cancel succeeds."""
    await client.post(
        "/_sandbox/faults",
        json={
            "path": "/payments/*/billing-key",
            "mode": "commit_then_fail",
            "status_code": 504,
            "times": 1,
        },
    )

    pay_res = await client.post(
        "/payments/po-net-cancel/billing-key",
        headers=_portone_auth(),
        json={
            "billingKey": "bk_net_1",
            "orderName": "망취소 테스트",
            "amount": {"total": 15000, "taxFree": 0},
        },
    )
    assert pay_res.status_code == 504
    assert pay_res.headers.get("x-localkpay-fault") == "commit_then_fail"

    # GET confirms PAID
    q_res = await client.get("/payments/po-net-cancel", headers=_portone_auth())
    assert q_res.status_code == 200
    assert q_res.json()["status"] == "PAID"
    assert q_res.json()["amount"]["cancellable"] == 15000

    # Net-cancel succeeds
    c_res = await client.post(
        "/payments/po-net-cancel/cancel",
        headers=_portone_auth(),
        json={"reason": "승인 타임아웃 망취소"},
    )
    assert c_res.status_code == 200
    q_after = await client.get("/payments/po-net-cancel", headers=_portone_auth())
    assert q_after.json()["status"] == "CANCELLED"
    assert q_after.json()["amount"]["cancellable"] == 0
