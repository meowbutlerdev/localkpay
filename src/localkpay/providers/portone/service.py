"""PortOne V2 stateful service and state machine."""

from __future__ import annotations

import uuid
from typing import Any

from localkpay.core.db import Database, dumps_json, loads_json, now_utc_iso
from localkpay.core.errors import DomainError
from localkpay.core.models import compute_amounts, evaluate_cancel
from localkpay.core.repository import (
    fetch_cancels_for_payment,
    insert_cancel,
    insert_payment,
)
from localkpay.providers.portone.schemas import (
    PortOneBillingKeyPayRequest,
    PortOneCancelRequest,
    PortOnePreRegisterRequest,
    format_portone_cancellation,
    format_portone_payment,
)


class PortOneService:
    """Stateful business logic for PortOne V2."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def _load_formatted(self, payment_row: dict[str, Any]) -> dict[str, Any]:
        cancels = fetch_cancels_for_payment(self._db, str(payment_row["id"]))
        metadata = loads_json(payment_row.get("metadata_json"))
        return format_portone_payment(payment_row, cancels, metadata)

    def pre_register(
        self, payment_id: str, req: PortOnePreRegisterRequest
    ) -> dict[str, Any]:
        breakdown = compute_amounts(req.totalAmount, req.taxFreeAmount)
        now_ts = now_utc_iso()
        internal_id = f"pay_{uuid.uuid4().hex[:16]}"
        metadata = {
            "store_id": req.storeId or "store-localkpay",
            "transaction_id": f"tx_{uuid.uuid4().hex[:16]}",
        }

        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM payments WHERE provider = 'portone' AND payment_key = ?",
                (payment_id,),
            ).fetchone()
            if existing is not None:
                raise DomainError(
                    code="PAYMENT_ALREADY_EXISTS",
                    message=f"이미 등록된 paymentId입니다: {payment_id}",
                    status_code=409,
                )
            insert_payment(
                conn,
                internal_id=internal_id,
                provider="portone",
                payment_key=payment_id,
                order_id=payment_id,
                status="READY",
                currency=req.currency,
                breakdown=breakdown,
                method="CARD",
                item_name=req.orderName or f"주문 {payment_id}",
                metadata=metadata,
                created_at=now_ts,
                updated_at=now_ts,
            )

        return {
            "paymentId": payment_id,
            "totalAmount": breakdown.total_amount,
            "taxFreeAmount": breakdown.tax_free_amount,
            "currency": req.currency,
            "status": "READY",
        }

    def get_payment(self, payment_id: str) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM payments WHERE provider = 'portone' AND payment_key = ?",
            (payment_id,),
        )
        if row is None:
            raise DomainError(
                code="PAYMENT_NOT_FOUND",
                message=f"결제를 찾을 수 없습니다: {payment_id}",
                status_code=404,
            )
        return self._load_formatted(row)

    def cancel_payment(
        self, payment_id: str, req: PortOneCancelRequest
    ) -> dict[str, Any]:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'portone' AND payment_key = ?",
                (payment_id,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="PAYMENT_NOT_FOUND",
                    message=f"결제를 찾을 수 없습니다: {payment_id}",
                    status_code=404,
                )
            payment = dict(row)
            status = str(payment["status"])
            if status == "CANCELLED":
                raise DomainError(
                    code="PAYMENT_ALREADY_CANCELLED",
                    message="이미 전액 취소된 결제입니다.",
                    status_code=409,
                )
            if status not in {"PAID", "PARTIAL_CANCELLED"}:
                raise DomainError(
                    code="PAYMENT_NOT_PAID",
                    message=f"결제 완료 상태가 아니어서 취소할 수 없습니다 (현재: {status}).",
                    status_code=400,
                )

            transition = evaluate_cancel(
                total_amount=int(payment["total_amount"]),
                balance_amount=int(payment["balance_amount"]),
                canceled_amount=int(payment["canceled_amount"]),
                remaining_tax_free_amount=int(payment["tax_free_amount"]),
                requested_cancel_amount=req.amount,
                requested_tax_free_amount=req.taxFreeAmount,
                exceed_code="CANCEL_AMOUNT_EXCEEDS_CANCELLABLE_AMOUNT",
                invalid_amount_code="INVALID_REQUEST",
                already_canceled_code="PAYMENT_ALREADY_CANCELLED",
            )

            new_status = "CANCELLED" if transition.is_full_cancel else "PARTIAL_CANCELLED"
            now_ts = now_utc_iso()
            cancel_id = f"cncl_{uuid.uuid4().hex[:20]}"

            cancel_row = insert_cancel(
                conn,
                cancel_id=cancel_id,
                payment_id=str(payment["id"]),
                provider="portone",
                transition=transition,
                cancel_reason=req.reason,
                canceled_at=now_ts,
                status="SUCCEEDED",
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
            formatted_cancel = format_portone_cancellation(cancel_row)

        return {"cancellation": formatted_cancel}

    def pay_with_billing_key(
        self, payment_id: str, req: PortOneBillingKeyPayRequest
    ) -> dict[str, Any]:
        if "fail" in req.billingKey.lower():
            raise DomainError(
                code="PG_PROVIDER_ERROR",
                message="빌링키 결제가 카드사에 의해 거절되었습니다.",
                status_code=400,
            )

        breakdown = compute_amounts(req.amount.total, req.amount.taxFree)
        now_ts = now_utc_iso()
        pg_tx_id = f"pgtx_{uuid.uuid4().hex[:18]}"
        tx_id = f"tx_{uuid.uuid4().hex[:16]}"
        metadata: dict[str, Any] = {
            "store_id": req.storeId or "store-localkpay",
            "transaction_id": tx_id,
            "pg_tx_id": pg_tx_id,
        }
        if req.customer:
            metadata["customer"] = req.customer

        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM payments WHERE provider = 'portone' AND payment_key = ?",
                (payment_id,),
            ).fetchone()
            if existing is not None:
                ex = dict(existing)
                if ex["status"] != "READY":
                    raise DomainError(
                        code="ALREADY_PAID",
                        message=f"이미 처리된 결제입니다 (현재 상태: {ex['status']}).",
                        status_code=409,
                    )
                if int(ex["total_amount"]) != breakdown.total_amount:
                    raise DomainError(
                        code="INVALID_REQUEST",
                        message="사전 등록된 금액과 빌링키 결제 요청 금액이 일치하지 않습니다.",
                        status_code=400,
                    )
                conn.execute(
                    """
                    UPDATE payments
                    SET status = 'PAID', billing_key = ?, method = 'BILLING',
                        item_name = ?, metadata_json = ?, approved_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        req.billingKey,
                        req.orderName,
                        dumps_json(metadata),
                        now_ts,
                        now_ts,
                        ex["id"],
                    ),
                )
            else:
                internal_id = f"pay_{uuid.uuid4().hex[:16]}"
                insert_payment(
                    conn,
                    internal_id=internal_id,
                    provider="portone",
                    payment_key=payment_id,
                    order_id=payment_id,
                    status="PAID",
                    currency=req.currency,
                    breakdown=breakdown,
                    method="BILLING",
                    billing_key=req.billingKey,
                    item_name=req.orderName,
                    metadata=metadata,
                    created_at=now_ts,
                    updated_at=now_ts,
                    approved_at=now_ts,
                )

        return {
            "payment": {
                "paidAt": now_ts,
                "pgTxId": pg_tx_id,
            }
        }
