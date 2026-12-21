"""Minimal Toss Payments v2 quickstart against localkpay.

Swap BASE_URL between localkpay (local/CI) and Toss's real API endpoint.

Run:
    uv run localkpay serve --port 8787
    uv run python examples/python_toss_quickstart.py
"""

from __future__ import annotations

import base64
import os
import uuid

import httpx

# 운영/실제 샌드박스 전환 시 이 1줄만 교체하세요:
# BASE_URL = "https://api.tosspayments.com"
BASE_URL = os.getenv("TOSS_BASE_URL", "http://localhost:8787")
SECRET_KEY = os.getenv("TOSS_SECRET_KEY", "test_sk_localkpay")


def auth_headers(idempotency_key: str | None = None) -> dict[str, str]:
    token = base64.b64encode(f"{SECRET_KEY}:".encode()).decode("ascii")
    headers = {"Authorization": f"Basic {token}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def main() -> None:
    order_id = f"ord_{uuid.uuid4().hex[:8]}"
    payment_key = f"tgen_{uuid.uuid4().hex[:12]}"

    with httpx.Client(base_url=BASE_URL, timeout=10.0) as client:
        # 1. 결제 승인 (confirm)
        confirm = client.post(
            "/v1/payments/confirm",
            headers=auth_headers(idempotency_key=f"confirm-{order_id}"),
            json={"paymentKey": payment_key, "orderId": order_id, "amount": 10000},
        )
        confirm.raise_for_status()
        print("1. 승인 완료:", confirm.json()["status"], confirm.json()["balanceAmount"])

        # 2. 부분 취소 (3,000원)
        cancel = client.post(
            f"/v1/payments/{payment_key}/cancel",
            headers=auth_headers(idempotency_key=f"cancel-{order_id}"),
            json={"cancelReason": "고객 부분 환불", "cancelAmount": 3000},
        )
        cancel.raise_for_status()
        print("2. 부분 취소:", cancel.json()["status"], cancel.json()["balanceAmount"])

        # 3. 결제 상태 조회
        lookup = client.get(f"/v1/payments/{payment_key}", headers=auth_headers())
        lookup.raise_for_status()
        data = lookup.json()
        print(
            f"3. 최종 조회: status={data['status']} "
            f"total={data['totalAmount']} balance={data['balanceAmount']}"
        )


if __name__ == "__main__":
    main()
