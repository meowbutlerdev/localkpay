"""Net-cancel (504 commit_then_fail) recovery + HMAC-SHA256 webhook verification example.

Demonstrates the two core edge cases that are impossible to reproduce reliably
on real PG test servers:
1. PG commits payment as DONE, then returns HTTP 504 Gateway Timeout -> app checks
   status via GET and executes net-cancel (망취소).
2. Signed Toss v2 webhook delivery -> raw-byte HMAC-SHA256 verification.

Run:
    uv run localkpay serve --port 8787
    uv run python examples/python_net_cancel_and_webhook.py
"""

from __future__ import annotations

import base64
import os
import uuid

import httpx

BASE_URL = os.getenv("LOCALKPAY_URL", "http://localhost:8787")
TOSS_SECRET = os.getenv("TOSS_SECRET_KEY", "test_sk_localkpay")


def toss_headers() -> dict[str, str]:
    token = base64.b64encode(f"{TOSS_SECRET}:".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def main() -> None:
    order_id = f"net_{uuid.uuid4().hex[:8]}"
    payment_key = f"tnet_{uuid.uuid4().hex[:12]}"

    with httpx.Client(base_url=BASE_URL, timeout=10.0) as client:
        # 1. Inject 1-shot commit_then_fail (504) on Toss confirm
        client.post(
            "/_sandbox/faults",
            json={
                "path": "/v1/payments/confirm",
                "mode": "commit_then_fail",
                "status_code": 504,
                "times": 1,
            },
        ).raise_for_status()

        # 2. Attempt confirm -> receives 504 even though PG committed DONE
        confirm = client.post(
            "/v1/payments/confirm",
            headers=toss_headers(),
            json={"paymentKey": payment_key, "orderId": order_id, "amount": 25000},
        )
        print(
            f"1. 승인 요청 응답: HTTP {confirm.status_code} "
            f"(fault={confirm.headers.get('X-Localkpay-Fault')})"
        )
        assert confirm.status_code == 504

        # 3. Query PG state to detect phantom commit
        lookup = client.get(f"/v1/payments/{payment_key}", headers=toss_headers())
        lookup.raise_for_status()
        print(f"2. PG 실제 상태 조회: status={lookup.json()['status']}")
        assert lookup.json()["status"] == "DONE"

        # 4. Execute net-cancel (망취소)
        canceled = client.post(
            f"/v1/payments/{payment_key}/cancel",
            headers=toss_headers(),
            json={"cancelReason": "504 타임아웃 망취소"},
        )
        canceled.raise_for_status()
        print(
            f"3. 망취소 완료: status={canceled.json()['status']} "
            f"balance={canceled.json()['balanceAmount']}"
        )

        # 5. Trigger signed webhook to built-in echo endpoint & verify HMAC-SHA256
        trig = client.post(
            "/_sandbox/webhooks/trigger",
            json={
                "provider": "toss",
                "event": "payment.canceled",
                "id": order_id,
                "url": f"{BASE_URL}/_sandbox/echo-webhook",
            },
        )
        trig.raise_for_status()
        delivery = trig.json()["deliveries"][0]
        verify = client.post(
            "/_sandbox/webhooks/verify",
            json={
                "provider": "toss",
                "headers": delivery["request_headers"],
                "body": delivery["request_body"],
            },
        )
        verify.raise_for_status()
        print(f"4. 웹훅 서명 검증: valid={verify.json()['valid']} ({verify.json()['reason']})")


if __name__ == "__main__":
    main()
