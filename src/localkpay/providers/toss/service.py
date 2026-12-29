"""Toss Payments v2 stateful service and state machine."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from localkpay.config import SandboxConfig
from localkpay.core.db import KST, Database, dumps_json, loads_json, now_kst_iso
from localkpay.core.errors import DomainError
from localkpay.core.models import compute_amounts, evaluate_cancel
from localkpay.core.repository import (
    fetch_cancels_for_payment,
    insert_cancel,
    insert_payment,
)
from localkpay.providers.toss.schemas import (
    TossBillingApproveRequest,
    TossBillingIssueRequest,
    TossCancelRequest,
    TossConfirmRequest,
    TossVirtualAccountRequest,
    format_toss_payment,
)

BANK_CODE_MAP: dict[str, str] = {
    "신한": "88",
    "국민": "06",
    "우리": "20",
    "하나": "81",
    "농협": "11",
    "기업": "03",
    "카카오뱅크": "90",
    "토스뱅크": "92",
}


class TossService:
    """Stateful business logic for Toss Payments v2."""

    def __init__(self, db: Database, config: SandboxConfig) -> None:
        self._db = db
        self._config = config

    def _load_formatted(self, payment_row: dict[str, Any]) -> dict[str, Any]:
        cancels = fetch_cancels_for_payment(self._db, str(payment_row["id"]))
        metadata = loads_json(payment_row.get("metadata_json"))
        return format_toss_payment(payment_row, cancels, metadata)

    def confirm_payment(self, req: TossConfirmRequest) -> dict[str, Any]:
        if req.amount <= 0:
            raise DomainError(
                code="INVALID_REQUEST",
                message="결제 금액은 0보다 커야 합니다.",
                status_code=400,
            )

        with self._db.transaction() as conn:
            row_by_key = conn.execute(
                "SELECT * FROM payments WHERE provider = 'toss' AND payment_key = ?",
                (req.paymentKey,),
            ).fetchone()
            row_by_order = conn.execute(
                "SELECT * FROM payments WHERE provider = 'toss' AND order_id = ?",
                (req.orderId,),
            ).fetchone()

            existing = dict(row_by_key) if row_by_key else (
                dict(row_by_order) if row_by_order else None
            )

            if existing is not None:
                status = str(existing["status"])
                if status in {"DONE", "PARTIAL_CANCELED", "CANCELED"}:
                    raise DomainError(
                        code="ALREADY_PROCESSED_PAYMENT",
                        message="이미 처리된 결제입니다.",
                        status_code=400,
                    )
                if status == "EXPIRED":
                    raise DomainError(
                        code="EXPIRED_PAYMENT",
                        message="만료된 결제 건은 승인할 수 없습니다.",
                        status_code=400,
                    )
                if status not in {"READY", "IN_PROGRESS"}:
                    raise DomainError(
                        code="INVALID_REQUEST",
                        message=f"현재 상태({status})에서는 결제를 승인할 수 없습니다.",
                        status_code=400,
                    )
                if (
                    row_by_key is not None
                    and row_by_order is not None
                    and row_by_key["id"] != row_by_order["id"]
                ):
                    raise DomainError(
                        code="DUPLICATED_PAYMENT_KEY",
                        message="이미 사용 중인 paymentKey입니다.",
                        status_code=400,
                    )
                if (
                    existing["order_id"] != req.orderId
                    or int(existing["total_amount"]) != req.amount
                ):
                    raise DomainError(
                        code="INVALID_REQUEST",
                        message=(
                            "시드된 결제 정보(orderId/amount)와 승인 요청 값이 일치하지 않습니다."
                        ),
                        status_code=400,
                    )
                now_ts = now_kst_iso()
                secret = existing.get("secret") or f"ps_{uuid.uuid4().hex[:24]}"
                conn.execute(
                    """
                    UPDATE payments
                    SET payment_key = ?, status = 'DONE', secret = ?,
                        approved_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (req.paymentKey, secret, now_ts, now_ts, existing["id"]),
                )
                updated = conn.execute(
                    "SELECT * FROM payments WHERE id = ?", (existing["id"],)
                ).fetchone()
                assert updated is not None
                result_row = dict(updated)
            else:
                if not self._config.allow_unseeded_toss_confirm:
                    raise DomainError(
                        code="NOT_FOUND_PAYMENT",
                        message="존재하지 않는 결제 정보입니다.",
                        status_code=404,
                    )
                breakdown = compute_amounts(req.amount, 0)
                internal_id = f"pay_{uuid.uuid4().hex[:16]}"
                now_ts = now_kst_iso()
                secret = f"ps_{uuid.uuid4().hex[:24]}"
                metadata = {"transaction_id": f"tx_{uuid.uuid4().hex[:16]}"}
                result_row = insert_payment(
                    conn,
                    internal_id=internal_id,
                    provider="toss",
                    payment_key=req.paymentKey,
                    order_id=req.orderId,
                    status="DONE",
                    breakdown=breakdown,
                    secret=secret,
                    method="CARD",
                    item_name=f"주문 {req.orderId}",
                    metadata=metadata,
                    created_at=now_ts,
                    updated_at=now_ts,
                    approved_at=now_ts,
                )

        return self._load_formatted(result_row)

    def get_by_payment_key(self, payment_key: str) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM payments WHERE provider = 'toss' AND payment_key = ?",
            (payment_key,),
        )
        if row is None:
            raise DomainError(
                code="NOT_FOUND_PAYMENT",
                message=f"결제를 찾을 수 없습니다: {payment_key}",
                status_code=404,
            )
        return self._load_formatted(row)

    def get_by_order_id(self, order_id: str) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM payments WHERE provider = 'toss' AND order_id = ?",
            (order_id,),
        )
        if row is None:
            raise DomainError(
                code="NOT_FOUND_PAYMENT",
                message=f"주문을 찾을 수 없습니다: {order_id}",
                status_code=404,
            )
        return self._load_formatted(row)

    def cancel_payment(self, payment_key: str, req: TossCancelRequest) -> dict[str, Any]:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'toss' AND payment_key = ?",
                (payment_key,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="NOT_FOUND_PAYMENT",
                    message=f"결제를 찾을 수 없습니다: {payment_key}",
                    status_code=404,
                )
            payment = dict(row)
            status = str(payment["status"])
            if status == "CANCELED":
                raise DomainError(
                    code="ALREADY_CANCELED_PAYMENT",
                    message="이미 취소된 결제입니다.",
                    status_code=400,
                )
            if status not in {"DONE", "PARTIAL_CANCELED"}:
                raise DomainError(
                    code="NOT_CANCELABLE_PAYMENT",
                    message=f"승인되지 않은 결제({status})는 취소할 수 없습니다.",
                    status_code=400,
                )

            transition = evaluate_cancel(
                total_amount=int(payment["total_amount"]),
                balance_amount=int(payment["balance_amount"]),
                canceled_amount=int(payment["canceled_amount"]),
                remaining_tax_free_amount=int(payment["tax_free_amount"]),
                requested_cancel_amount=req.cancelAmount,
                requested_tax_free_amount=req.taxFreeAmount,
                exceed_code="EXCEED_CANCEL_AMOUNT",
                invalid_amount_code="INVALID_CANCEL_AMOUNT",
                already_canceled_code="ALREADY_CANCELED_PAYMENT",
            )

            new_status = "CANCELED" if transition.is_full_cancel else "PARTIAL_CANCELED"
            now_ts = now_kst_iso()
            cancel_tx_key = f"cncl_{uuid.uuid4().hex[:20]}"
            cancel_meta: dict[str, Any] = {}
            if req.refundReceiveAccount is not None:
                cancel_meta["refundReceiveAccount"] = req.refundReceiveAccount.model_dump()

            insert_cancel(
                conn,
                cancel_id=cancel_tx_key,
                payment_id=str(payment["id"]),
                provider="toss",
                transition=transition,
                cancel_reason=req.cancelReason,
                canceled_at=now_ts,
                status="DONE",
                metadata=cancel_meta,
            )
            conn.execute(
                """
                UPDATE payments
                SET status = ?, balance_amount = ?, canceled_amount = ?,
                    supplied_amount = ?, vat = ?, tax_free_amount = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_status,
                    transition.new_balance_amount,
                    transition.new_canceled_amount,
                    transition.new_supplied_amount,
                    transition.new_vat,
                    transition.new_tax_free_amount,
                    now_ts,
                    payment["id"],
                ),
            )
            updated = conn.execute(
                "SELECT * FROM payments WHERE id = ?", (payment["id"],)
            ).fetchone()
            assert updated is not None
            updated_row = dict(updated)

        return self._load_formatted(updated_row)

    def create_virtual_account(self, req: TossVirtualAccountRequest) -> dict[str, Any]:
        breakdown = compute_amounts(req.amount, req.taxFreeAmount)
        now_dt = datetime.now(KST).replace(microsecond=0)
        due_dt = now_dt + timedelta(hours=req.validHours)

        internal_id = f"pay_{uuid.uuid4().hex[:16]}"
        payment_key = f"tva_{uuid.uuid4().hex[:20]}"
        secret = f"va_sec_{uuid.uuid4().hex[:20]}"
        bank_code = BANK_CODE_MAP.get(req.bank, req.bank if req.bank.isdigit() else "88")
        account_number = f"110{uuid.uuid4().int % 10**11:011d}"

        metadata = {
            "transaction_id": f"tx_{uuid.uuid4().hex[:16]}",
            "virtualAccount": {
                "accountType": "일반",
                "accountNumber": account_number,
                "bankCode": bank_code,
                "customerName": req.customerName,
                "dueDate": due_dt.isoformat(),
                "refundStatus": "NONE",
                "expired": False,
                "settlementStatus": "INCOMPLETED",
                "secret": secret,
            },
        }

        with self._db.transaction() as conn:
            dup = conn.execute(
                "SELECT id FROM payments WHERE provider = 'toss' AND order_id = ?",
                (req.orderId,),
            ).fetchone()
            if dup is not None:
                raise DomainError(
                    code="DUPLICATED_ORDER_ID",
                    message="이미 존재하는 orderId입니다.",
                    status_code=400,
                )
            created_row = insert_payment(
                conn,
                internal_id=internal_id,
                provider="toss",
                payment_key=payment_key,
                order_id=req.orderId,
                status="WAITING_FOR_DEPOSIT",
                breakdown=breakdown,
                secret=secret,
                method="VIRTUAL_ACCOUNT",
                customer_key=req.customerKey,
                item_name=req.orderName,
                metadata=metadata,
                created_at=now_dt.isoformat(),
                updated_at=now_dt.isoformat(),
            )

        return self._load_formatted(created_row)

    def issue_billing_key(self, req: TossBillingIssueRequest) -> dict[str, Any]:
        bk_id = f"bki_{uuid.uuid4().hex[:14]}"
        billing_key = f"tbk_{uuid.uuid4().hex[:24]}"
        card_number = req.cardNumber or "433012******1234"
        now_ts = now_kst_iso()

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO billing_keys (
                    id, provider, billing_key, customer_key, card_number,
                    status, metadata_json, created_at
                ) VALUES (?, 'toss', ?, ?, ?, 'ACTIVE', ?, ?)
                """,
                (
                    bk_id,
                    billing_key,
                    req.customerKey,
                    card_number,
                    dumps_json({"authKey": req.authKey}),
                    now_ts,
                ),
            )

        return {
            "mId": "tvivarepublica",
            "customerKey": req.customerKey,
            "authenticatedAt": now_ts,
            "method": "카드",
            "billingKey": billing_key,
            "card": {
                "issuerCode": "61",
                "acquirerCode": "61",
                "number": card_number,
                "cardType": "신용",
                "ownerType": "개인",
            },
        }

    def approve_billing(
        self, billing_key: str, req: TossBillingApproveRequest
    ) -> dict[str, Any]:
        bk_row = self._db.fetchone(
            "SELECT * FROM billing_keys WHERE provider = 'toss' AND billing_key = ?",
            (billing_key,),
        )
        if bk_row is None:
            raise DomainError(
                code="NOT_FOUND_BILLING",
                message="등록되지 않은 billingKey입니다.",
                status_code=404,
            )
        if bk_row["customer_key"] != req.customerKey:
            raise DomainError(
                code="INVALID_BILLING_KEY",
                message="billingKey와 customerKey가 일치하지 않습니다.",
                status_code=400,
            )

        card_num = str(bk_row.get("card_number") or "")
        if "fail_limit" in req.customerKey or card_num.endswith("0000"):
            raise DomainError(
                code="REJECT_CARD_COMPANY",
                message="한도 초과로 카드사 승인이 거절되었습니다.",
                status_code=400,
            )
        if "fail_installment" in req.customerKey or (req.cardInstallmentPlan or 0) > 12:
            raise DomainError(
                code="EXCEED_MAX_CARD_INSTALLMENT_PLAN",
                message="설정한 최대 할부 개월 수를 초과했습니다.",
                status_code=400,
            )

        breakdown = compute_amounts(req.amount, req.taxFreeAmount)
        internal_id = f"pay_{uuid.uuid4().hex[:16]}"
        payment_key = f"tbill_{uuid.uuid4().hex[:20]}"
        secret = f"ps_{uuid.uuid4().hex[:24]}"
        now_ts = now_kst_iso()
        metadata = {"transaction_id": f"tx_{uuid.uuid4().hex[:16]}"}

        with self._db.transaction() as conn:
            dup = conn.execute(
                "SELECT id FROM payments WHERE provider = 'toss' AND order_id = ?",
                (req.orderId,),
            ).fetchone()
            if dup is not None:
                raise DomainError(
                    code="DUPLICATED_ORDER_ID",
                    message="이미 존재하는 orderId입니다.",
                    status_code=400,
                )
            created_row = insert_payment(
                conn,
                internal_id=internal_id,
                provider="toss",
                payment_key=payment_key,
                order_id=req.orderId,
                status="DONE",
                breakdown=breakdown,
                secret=secret,
                method="BILLING",
                customer_key=req.customerKey,
                billing_key=billing_key,
                item_name=req.orderName,
                metadata=metadata,
                created_at=now_ts,
                updated_at=now_ts,
                approved_at=now_ts,
            )

        return self._load_formatted(created_row)
