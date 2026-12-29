"""Milestone 5 tests: Real local HTTP webhook receiver E2E + webhook chaos options."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx

from localkpay.config import SandboxConfig
from localkpay.core.db import dumps_json
from localkpay.webhooks.signer import (
    corrupt_signature_value,
    sign_toss_webhook,
    verify_nicepay_webhook,
    verify_portone_webhook,
    verify_toss_webhook,
)

if TYPE_CHECKING:
    from conftest import WebhookReceiverHandle


def _toss_auth(secret: str = "test_sk_localkpay") -> dict[str, str]:
    token = base64.b64encode(f"{secret}:".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


async def test_toss_deposit_callback_and_webhook_chaos(
    client: httpx.AsyncClient,
    webhook_receiver: WebhookReceiverHandle,
    sandbox_config: SandboxConfig,
) -> None:
    # 1. Issue virtual account
    va = await client.post(
        "/v1/virtual-accounts",
        headers=_toss_auth(),
        json={
            "amount": 50000,
            "orderId": "ord_wh_va",
            "orderName": "가상계좌 웹훅 테스트",
            "customerName": "김철수",
        },
    )
    assert va.status_code == 200
    va_secret = va.json()["secret"]
    payment_key = va.json()["paymentKey"]

    # 2. Trigger deposit.done with repeat=3 to real local HTTP receiver
    trig = await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "toss",
            "event": "deposit.done",
            "id": "ord_wh_va",
            "url": webhook_receiver.url,
            "repeat": 3,
        },
    )
    assert trig.status_code == 200
    assert len(webhook_receiver.received) == 3

    # Verify DB transitioned to DONE
    q = await client.get(f"/v1/payments/{payment_key}", headers=_toss_auth())
    assert q.json()["status"] == "DONE"

    # Verify repeat semantics: same eventId, different transmission-id, retried-count 0,1,2
    event_ids = {
        m.json_body["eventId"] for m in webhook_receiver.received if m.json_body is not None
    }
    trans_ids = {
        m.headers["tosspayments-webhook-transmission-id"] for m in webhook_receiver.received
    }
    retry_counts = [
        m.headers["tosspayments-webhook-transmission-retried-count"]
        for m in webhook_receiver.received
    ]
    assert len(event_ids) == 1
    assert len(trans_ids) == 3
    assert retry_counts == ["0", "1", "2"]

    for msg in webhook_receiver.received:
        assert msg.json_body is not None
        assert msg.json_body["eventType"] == "DEPOSIT_CALLBACK"
        assert msg.json_body["secret"] == va_secret
        assert msg.json_body["status"] == "DONE"
        v = verify_toss_webhook(
            raw_body=msg.raw_body,
            headers=msg.headers,
            secret=sandbox_config.webhook_secret,
        )
        assert v.valid

    # 3. Corrupt signature -> verifier must reject
    webhook_receiver.clear()
    await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "toss",
            "event": "payment.paid",
            "id": "ord_wh_va",
            "url": webhook_receiver.url,
            "corrupt_signature": True,
        },
    )
    assert len(webhook_receiver.received) == 1
    bad_sig = verify_toss_webhook(
        raw_body=webhook_receiver.received[0].raw_body,
        headers=webhook_receiver.received[0].headers,
        secret=sandbox_config.webhook_secret,
    )
    assert not bad_sig.valid

    # 4. Stale timestamp (600s) -> verifier rejects replay
    webhook_receiver.clear()
    await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "toss",
            "event": "payment.paid",
            "id": "ord_wh_va",
            "url": webhook_receiver.url,
            "stale_timestamp_sec": 600,
        },
    )
    stale_v = verify_toss_webhook(
        raw_body=webhook_receiver.received[0].raw_body,
        headers=webhook_receiver.received[0].headers,
        secret=sandbox_config.webhook_secret,
        max_age_sec=300,
    )
    assert not stale_v.valid
    assert "Stale" in stale_v.reason

    # 5. Secret rotation -> valid with both new and previous secret
    webhook_receiver.clear()
    await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "toss",
            "event": "payment.paid",
            "id": "ord_wh_va",
            "url": webhook_receiver.url,
            "rotate_secret": True,
        },
    )
    rot_msg = webhook_receiver.received[0]
    assert verify_toss_webhook(
        raw_body=rot_msg.raw_body,
        headers=rot_msg.headers,
        secret=sandbox_config.webhook_secret,
    ).valid
    assert verify_toss_webhook(
        raw_body=rot_msg.raw_body,
        headers=rot_msg.headers,
        secret=sandbox_config.previous_webhook_secret,
    ).valid

    # 6. Out-of-order -> CANCELED arrives before DONE
    webhook_receiver.clear()
    await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "toss",
            "event": "payment.paid",
            "id": "ord_wh_va",
            "url": webhook_receiver.url,
            "out_of_order": True,
        },
    )
    assert len(webhook_receiver.received) == 2
    statuses = [
        m.json_body["data"]["status"]
        for m in webhook_receiver.received
        if m.json_body is not None
    ]
    assert statuses == ["CANCELED", "DONE"]

    # 7. Deliveries recorded in /_sandbox/webhooks/deliveries
    deliveries = (await client.get("/_sandbox/webhooks/deliveries")).json()
    assert len(deliveries) == 8
    assert all(d["response_status"] == 200 and d["success"] for d in deliveries)


async def test_portone_webhook_chaos_e2e(
    client: httpx.AsyncClient,
    webhook_receiver: WebhookReceiverHandle,
    sandbox_config: SandboxConfig,
) -> None:
    await client.post(
        "/_sandbox/seed",
        json={
            "provider": "portone",
            "amount": 18000,
            "order_id": "po_wh_1",
            "status": "READY",
        },
    )

    # Repeat=2 + rotate_secret
    r = await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "portone",
            "event": "payment.paid",
            "id": "po_wh_1",
            "url": webhook_receiver.url,
            "repeat": 2,
            "rotate_secret": True,
        },
    )
    assert r.status_code == 200
    assert len(webhook_receiver.received) == 2
    assert (
        webhook_receiver.received[0].headers["webhook-id"]
        == webhook_receiver.received[1].headers["webhook-id"]
    )
    for msg in webhook_receiver.received:
        assert msg.json_body is not None
        assert msg.json_body["type"] == "Transaction.Paid"
        assert verify_portone_webhook(
            raw_body=msg.raw_body,
            headers=msg.headers,
            secret=sandbox_config.webhook_secret,
        ).valid
        assert verify_portone_webhook(
            raw_body=msg.raw_body,
            headers=msg.headers,
            secret=sandbox_config.previous_webhook_secret,
        ).valid

    # Out-of-order: Transaction.Cancelled before Transaction.Paid
    webhook_receiver.clear()
    await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "portone",
            "event": "payment.paid",
            "id": "po_wh_1",
            "url": webhook_receiver.url,
            "out_of_order": True,
        },
    )
    types = [
        m.json_body["type"] for m in webhook_receiver.received if m.json_body is not None
    ]
    assert types == ["Transaction.Cancelled", "Transaction.Paid"]

    # Corrupt signature + stale timestamp
    webhook_receiver.clear()
    await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "portone",
            "event": "payment.paid",
            "id": "po_wh_1",
            "url": webhook_receiver.url,
            "corrupt_signature": True,
            "stale_timestamp_sec": 600,
        },
    )
    v = verify_portone_webhook(
        raw_body=webhook_receiver.received[0].raw_body,
        headers=webhook_receiver.received[0].headers,
        secret=sandbox_config.webhook_secret,
        max_age_sec=300,
    )
    assert not v.valid

    # Verify /_sandbox/webhooks/deliveries includes real HMAC verification status
    deliveries = (await client.get("/_sandbox/webhooks/deliveries")).json()
    assert any(d["signature_verification"]["valid"] for d in deliveries)
    assert any(not d["signature_verification"]["valid"] for d in deliveries)

    # Verify /_sandbox/webhooks/verify endpoint directly
    vr_res = await client.post(
        "/_sandbox/webhooks/verify",
        json={
            "provider": "portone",
            "headers": webhook_receiver.received[0].headers,
            "body": webhook_receiver.received[0].raw_body,
        },
    )
    assert vr_res.status_code == 200
    assert vr_res.json()["valid"] is False


async def test_auto_webhook_toss_portone_and_commit_then_fail(
    webhook_receiver: WebhookReceiverHandle,
) -> None:
    from localkpay.app import create_app

    cfg = SandboxConfig(
        host="127.0.0.1",
        port=8787,
        db_path=":memory:",
        webhook_url=webhook_receiver.url,
        auto_webhook=True,
    )
    auto_app = create_app(cfg)
    transport = httpx.ASGITransport(app=auto_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8787") as ac:
        # 1. Toss confirm -> auto PAYMENT_STATUS_CHANGED (DONE)
        r_confirm = await ac.post(
            "/v1/payments/confirm",
            headers=_toss_auth(),
            json={"paymentKey": "tauto_1", "orderId": "ord_auto_1", "amount": 10000},
        )
        assert r_confirm.status_code == 200
        assert len(webhook_receiver.received) == 1
        m1 = webhook_receiver.received[0]
        assert m1.json_body is not None
        assert m1.json_body["eventType"] == "PAYMENT_STATUS_CHANGED"
        assert m1.json_body["data"]["status"] == "DONE"
        assert verify_toss_webhook(
            raw_body=m1.raw_body, headers=m1.headers, secret=cfg.webhook_secret
        ).valid

        # 2. Toss partial cancel -> PARTIAL_CANCELED, then full cancel -> CANCELED
        webhook_receiver.clear()
        r_part = await ac.post(
            "/v1/payments/tauto_1/cancel",
            headers=_toss_auth(),
            json={"cancelReason": "부분취소", "cancelAmount": 3000},
        )
        assert r_part.status_code == 200
        r_full = await ac.post(
            "/v1/payments/tauto_1/cancel",
            headers=_toss_auth(),
            json={"cancelReason": "잔여취소"},
        )
        assert r_full.status_code == 200
        assert len(webhook_receiver.received) == 2
        statuses = [
            m.json_body["data"]["status"]
            for m in webhook_receiver.received
            if m.json_body is not None
        ]
        assert statuses == ["PARTIAL_CANCELED", "CANCELED"]

        # 3. PortOne billing-key -> Transaction.Paid, partial & full cancel
        webhook_receiver.clear()
        po_auth = {"Authorization": f"PortOne {cfg.portone_api_secret}"}
        r_po = await ac.post(
            "/payments/po_auto_1/billing-key",
            headers=po_auth,
            json={
                "billingKey": "bk_auto_ok",
                "orderName": "자동웹훅 구독",
                "amount": {"total": 20000, "taxFree": 0},
            },
        )
        assert r_po.status_code == 200
        r_po_part = await ac.post(
            "/payments/po_auto_1/cancel",
            headers=po_auth,
            json={"reason": "부분취소", "amount": 5000},
        )
        assert r_po_part.status_code == 200
        r_po_full = await ac.post(
            "/payments/po_auto_1/cancel",
            headers=po_auth,
            json={"reason": "전액취소"},
        )
        assert r_po_full.status_code == 200
        assert len(webhook_receiver.received) == 3
        ev_types = [
            m.json_body["type"] for m in webhook_receiver.received if m.json_body is not None
        ]
        assert ev_types == [
            "Transaction.Paid",
            "Transaction.PartialCancelled",
            "Transaction.Cancelled",
        ]
        for msg in webhook_receiver.received:
            assert verify_portone_webhook(
                raw_body=msg.raw_body, headers=msg.headers, secret=cfg.webhook_secret
            ).valid

        # 4. commit_then_fail: client gets 504, DB committed DONE, auto webhook still fires cleanly
        webhook_receiver.clear()
        await ac.post(
            "/_sandbox/faults",
            json={
                "path": "/v1/payments/confirm",
                "mode": "commit_then_fail",
                "status_code": 504,
                "times": 1,
            },
        )
        r_504 = await ac.post(
            "/v1/payments/confirm",
            headers=_toss_auth(),
            json={"paymentKey": "tauto_504", "orderId": "ord_auto_504", "amount": 15000},
        )
        assert r_504.status_code == 504
        assert r_504.headers.get("X-Localkpay-Fault") == "commit_then_fail"
        q_504 = await ac.get("/v1/payments/tauto_504", headers=_toss_auth())
        assert q_504.status_code == 200
        assert q_504.json()["status"] == "DONE"
        assert len(webhook_receiver.received) == 1
        assert webhook_receiver.received[0].json_body is not None
        assert webhook_receiver.received[0].json_body["data"]["status"] == "DONE"


async def test_historical_webhook_delivery_verified_against_created_at() -> None:
    from localkpay.app import create_app

    cfg = SandboxConfig()
    app = create_app(cfg)
    old_dt = (datetime.now(UTC) - timedelta(hours=2)).replace(microsecond=0)
    old_iso = old_dt.isoformat().replace("+00:00", "Z")
    stale_iso = (old_dt - timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
    body = dumps_json({"eventType": "PAYMENT_STATUS_CHANGED", "data": {"status": "DONE"}})

    valid_headers = {
        "tosspayments-webhook-transmission-time": old_iso,
        "tosspayments-webhook-signature": sign_toss_webhook(body, old_iso, cfg.webhook_secret),
    }
    stale_headers = {
        "tosspayments-webhook-transmission-time": stale_iso,
        "tosspayments-webhook-signature": sign_toss_webhook(body, stale_iso, cfg.webhook_secret),
    }

    with app.state.db.transaction() as conn:
        for wh_id, hdrs in [("whd_old_ok", valid_headers), ("whd_old_stale", stale_headers)]:
            conn.execute(
                """
                INSERT INTO webhook_deliveries (
                    id, provider, event_type, event_id, target_url,
                    request_headers_json, request_body, response_status,
                    response_body, duration_ms, attempt, success, error, created_at
                ) VALUES (?, 'toss', 'PAYMENT_STATUS_CHANGED', ?, 'http://localhost:3000/wh',
                    ?, ?, 200, 'ok', 10.0, 1, 1, NULL, ?)
                """,
                (wh_id, wh_id, dumps_json(hdrs), body, old_iso),
            )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8787"
    ) as ac:
        deliveries = (await ac.get("/_sandbox/webhooks/deliveries")).json()
        by_id = {d["id"]: d for d in deliveries}
        assert by_id["whd_old_ok"]["signature_verification"]["valid"] is True
        assert by_id["whd_old_stale"]["signature_verification"]["valid"] is False
        assert "Stale" in by_id["whd_old_stale"]["signature_verification"]["reason"]


async def test_portone_verify_malformed_whsec_secret_returns_invalid(
    client: httpx.AsyncClient,
) -> None:
    now_ts = str(int(datetime.now(UTC).timestamp()))
    headers = {
        "webhook-id": "msg_bad_sec",
        "webhook-timestamp": now_ts,
        "webhook-signature": "v1,dummy",
    }
    direct = verify_portone_webhook(
        raw_body="{}",
        headers=headers,
        secret="whsec_bad",
    )
    assert direct.valid is False
    assert "base64" in direct.reason.lower()

    resp = await client.post(
        "/_sandbox/webhooks/verify",
        json={
            "provider": "portone",
            "secret": "whsec_bad",
            "headers": headers,
            "body": "{}",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["valid"] is False

    # Non-ASCII webhook signature must return valid=False, not TypeError / HTTP 500
    non_ascii_resp = await client.post(
        "/_sandbox/webhooks/verify",
        json={
            "provider": "toss",
            "headers": {
                "tosspayments-webhook-transmission-time": datetime.now(UTC)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
                "tosspayments-webhook-signature": "v1:한글서명",
            },
            "body": "{}",
        },
    )
    assert non_ascii_resp.status_code == 200
    assert non_ascii_resp.json()["valid"] is False


def test_corrupt_signature_value_invalidates_case_insensitive_hex() -> None:
    for suffix in ("a", "A", "0", "1", "f", "F", "="):
        orig = "deadbeef" * 7 + "1234567" + suffix
        corrupted = corrupt_signature_value(orig)
        assert corrupted != orig
        assert corrupted.lower() != orig.lower()


async def test_webhook_delivery_replay_not_found_and_dashboard_ui(
    client: httpx.AsyncClient,
) -> None:
    missing = await client.post("/_sandbox/webhooks/deliveries/whd_missing/replay")
    assert missing.status_code == 404
    assert missing.json()["code"] == "DELIVERY_NOT_FOUND"

    dash = await client.get("/")
    assert dash.status_code == 200
    assert "replayDelivery" in dash.text
    assert "재전송" in dash.text


async def test_webhook_delivery_replay_e2e_toss_portone_nicepay(
    client: httpx.AsyncClient,
    webhook_receiver: WebhookReceiverHandle,
    sandbox_config: SandboxConfig,
) -> None:
    # 1. Toss: trigger with stale timestamp -> replay verbatim (resign=False) vs re-signed (default)
    await client.post(
        "/_sandbox/seed",
        json={
            "provider": "toss",
            "amount": 15000,
            "order_id": "ord_replay_toss",
            "status": "DONE",
        },
    )
    trig = await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "toss",
            "event": "payment.paid",
            "id": "ord_replay_toss",
            "url": webhook_receiver.url,
            "stale_timestamp_sec": 600,
        },
    )
    assert trig.status_code == 200
    orig_delivery = trig.json()["deliveries"][0]
    orig_id = orig_delivery["id"]
    orig_ts = orig_delivery["request_headers"]["tosspayments-webhook-transmission-time"]
    assert orig_delivery["attempt"] == 1

    # Replay verbatim (resign=False): preserves stale timestamp and fails verification
    webhook_receiver.clear()
    r_verbatim = await client.post(
        f"/_sandbox/webhooks/deliveries/{orig_id}/replay",
        json={"resign": False},
    )
    assert r_verbatim.status_code == 200
    vb = r_verbatim.json()
    assert vb["ok"] is True
    assert vb["replayed_from"] == orig_id
    assert vb["resigned"] is False
    assert vb["delivery"]["id"] != orig_id
    assert vb["delivery"]["attempt"] == 2
    assert vb["delivery"]["signature_verification"]["valid"] is False
    assert len(webhook_receiver.received) == 1
    assert (
        webhook_receiver.received[0].headers["tosspayments-webhook-transmission-time"] == orig_ts
    )

    # Replay with default resign=True (empty body): fresh timestamp & valid HMAC-SHA256
    webhook_receiver.clear()
    r_resign = await client.post(f"/_sandbox/webhooks/deliveries/{orig_id}/replay")
    assert r_resign.status_code == 200
    rs = r_resign.json()
    assert rs["ok"] is True
    assert rs["resigned"] is True
    assert rs["delivery"]["attempt"] == 3
    assert rs["delivery"]["success"] is True
    assert rs["delivery"]["signature_verification"]["valid"] is True
    assert len(webhook_receiver.received) == 1
    replayed_msg = webhook_receiver.received[0]
    assert replayed_msg.headers["tosspayments-webhook-transmission-retried-count"] == "2"
    assert verify_toss_webhook(
        raw_body=replayed_msg.raw_body,
        headers=replayed_msg.headers,
        secret=sandbox_config.webhook_secret,
    ).valid

    # Concurrent replays for the same event must receive distinct attempt numbers
    webhook_receiver.clear()
    c1, c2 = await asyncio.gather(
        client.post(f"/_sandbox/webhooks/deliveries/{orig_id}/replay"),
        client.post(f"/_sandbox/webhooks/deliveries/{orig_id}/replay"),
    )
    assert c1.status_code == 200 and c2.status_code == 200
    assert sorted([c1.json()["delivery"]["attempt"], c2.json()["delivery"]["attempt"]]) == [4, 5]

    # 2. PortOne: failed delivery (unreachable URL) -> replay with url override succeeds
    await client.post(
        "/_sandbox/seed",
        json={
            "provider": "portone",
            "amount": 22000,
            "order_id": "po_replay_1",
            "status": "PAID",
        },
    )
    po_fail = await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "portone",
            "event": "payment.paid",
            "id": "po_replay_1",
            "url": "http://localhost:19999/unreachable",
        },
    )
    assert po_fail.status_code == 200
    po_orig = po_fail.json()["deliveries"][0]
    assert po_orig["success"] is False

    webhook_receiver.clear()
    po_replay = await client.post(
        f"/_sandbox/webhooks/deliveries/{po_orig['id']}/replay",
        json={"url": webhook_receiver.url, "resign": True},
    )
    assert po_replay.status_code == 200
    po_rep_data = po_replay.json()["delivery"]
    assert po_rep_data["success"] is True
    assert po_rep_data["attempt"] == 2
    assert po_rep_data["event_id"] == po_orig["event_id"]
    assert len(webhook_receiver.received) == 1
    assert verify_portone_webhook(
        raw_body=webhook_receiver.received[0].raw_body,
        headers=webhook_receiver.received[0].headers,
        secret=sandbox_config.webhook_secret,
    ).valid

    # 3. NicePay: corrupted SHA-256 signature -> replay with resign=True restores valid signature
    await client.post(
        "/_sandbox/seed",
        json={
            "provider": "nicepay",
            "amount": 18000,
            "order_id": "np_replay_1",
            "status": "paid",
        },
    )
    webhook_receiver.clear()
    np_bad = await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "nicepay",
            "event": "payment.paid",
            "id": "np_replay_1",
            "url": webhook_receiver.url,
            "corrupt_signature": True,
        },
    )
    assert np_bad.status_code == 200
    np_orig_id = np_bad.json()["deliveries"][0]["id"]
    assert not verify_nicepay_webhook(
        raw_body=webhook_receiver.received[0].raw_body,
        secret_key=sandbox_config.nicepay_secret_key,
    ).valid

    webhook_receiver.clear()
    np_replay = await client.post(
        f"/_sandbox/webhooks/deliveries/{np_orig_id}/replay",
        json={"resign": True},
    )
    assert np_replay.status_code == 200
    assert np_replay.json()["delivery"]["signature_verification"]["valid"] is True
    assert verify_nicepay_webhook(
        raw_body=webhook_receiver.received[0].raw_body,
        secret_key=sandbox_config.nicepay_secret_key,
    ).valid


async def test_webhook_replay_attempt_counter_resets_after_sandbox_reset(
    client: httpx.AsyncClient,
    webhook_receiver: WebhookReceiverHandle,
) -> None:
    seed_body = {
        "provider": "nicepay",
        "amount": 12000,
        "order_id": "np_reset_ord",
        "payment_key": "NPTD_RESET_FIXED_TID",
        "status": "paid",
    }
    await client.post("/_sandbox/seed", json=seed_body)
    t1 = await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "nicepay",
            "event": "payment.paid",
            "id": "NPTD_RESET_FIXED_TID",
            "url": webhook_receiver.url,
        },
    )
    first_id = t1.json()["deliveries"][0]["id"]
    r1 = await client.post(f"/_sandbox/webhooks/deliveries/{first_id}/replay")
    assert r1.json()["delivery"]["attempt"] == 2
    r2 = await client.post(f"/_sandbox/webhooks/deliveries/{first_id}/replay")
    assert r2.json()["delivery"]["attempt"] == 3

    # Reset sandbox and re-seed the exact same NicePay TID: attempt must restart at 2
    reset_res = await client.delete("/_sandbox/reset")
    assert reset_res.status_code == 200

    await client.post("/_sandbox/seed", json=seed_body)
    t2 = await client.post(
        "/_sandbox/webhooks/trigger",
        json={
            "provider": "nicepay",
            "event": "payment.paid",
            "id": "NPTD_RESET_FIXED_TID",
            "url": webhook_receiver.url,
        },
    )
    second_id = t2.json()["deliveries"][0]["id"]
    r_after_reset = await client.post(f"/_sandbox/webhooks/deliveries/{second_id}/replay")
    assert r_after_reset.status_code == 200
    assert r_after_reset.json()["delivery"]["attempt"] == 2
