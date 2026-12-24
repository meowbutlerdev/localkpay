"""PortOne V2 stateful service and state machine."""

from __future__ import annotations

import uuid
from datetime import datetime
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
    PortOneCreatePaymentScheduleRequest,
    PortOneIssueBillingKeyRequest,
    PortOnePreRegisterRequest,
    PortOneRevokePaymentSchedulesRequest,
    format_portone_billing_key,
    format_portone_cancellation,
    format_portone_payment,
    format_portone_payment_schedule,
)


def _mask_card_number(raw: str | None) -> str:
    if not raw:
        return "433012******1234"
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) >= 10:
        return f"{digits[:6]}{'*' * (len(digits) - 10)}{digits[-4:]}"
    return raw


class PortOneService:
    """Stateful business logic for PortOne V2."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def _assert_billing_key_usable(self, conn: Any, billing_key: str) -> None:
        if "fail" in billing_key.lower():
            raise DomainError(
                code="PG_PROVIDER_ERROR",
                message="빌링키 결제가 카드사에 의해 거절되었습니다.",
                status_code=400,
            )
        bk_row = conn.execute(
            "SELECT status FROM billing_keys WHERE provider = 'portone' AND billing_key = ?",
            (billing_key,),
        ).fetchone()
        if bk_row is not None and str(bk_row["status"]) == "DELETED":
            raise DomainError(
                code="BILLING_KEY_ALREADY_DELETED",
                message=f"이미 삭제된 빌링키입니다: {billing_key}",
                status_code=400,
            )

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
            self._assert_billing_key_usable(conn, req.billingKey)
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

    def issue_billing_key(
        self, req: PortOneIssueBillingKeyRequest
    ) -> dict[str, Any]:
        card_info = req.method.get("card") if isinstance(req.method, dict) else None
        credential = card_info.get("credential") if isinstance(card_info, dict) else None
        raw_card_number = (
            str(credential.get("number"))
            if isinstance(credential, dict) and credential.get("number")
            else None
        )
        if (raw_card_number and "fail" in raw_card_number.lower()) or (
            req.channelKey and "fail" in req.channelKey.lower()
        ):
            raise DomainError(
                code="PG_PROVIDER_ERROR",
                message="빌링키 발급이 PG사에 의해 거절되었습니다.",
                status_code=400,
            )

        bk_id = f"bki_{uuid.uuid4().hex[:14]}"
        billing_key = f"billing-key-{uuid.uuid4().hex[:20]}"
        masked_card = _mask_card_number(raw_card_number)
        now_ts = now_utc_iso()
        channel_key = req.channelKey or "channel-key-localkpay"
        customer_id = (
            str(req.customer["id"])
            if isinstance(req.customer, dict) and req.customer.get("id")
            else None
        )
        metadata: dict[str, Any] = {
            "store_id": req.storeId or "store-localkpay",
            "channel_key": channel_key,
        }
        if req.customer:
            metadata["customer"] = req.customer
        if req.customData is not None:
            metadata["custom_data"] = req.customData

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO billing_keys (
                    id, provider, billing_key, customer_key, card_number,
                    status, metadata_json, created_at
                ) VALUES (?, 'portone', ?, ?, ?, 'ISSUED', ?, ?)
                """,
                (
                    bk_id,
                    billing_key,
                    customer_id,
                    masked_card,
                    dumps_json(metadata),
                    now_ts,
                ),
            )

        return {
            "billingKeyInfo": {
                "billingKey": billing_key,
                "channels": [
                    {
                        "type": "TEST",
                        "id": "channel-localkpay",
                        "key": channel_key,
                    }
                ],
                "issuedAt": now_ts,
            }
        }

    def get_billing_key(self, billing_key: str) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM billing_keys WHERE provider = 'portone' AND billing_key = ?",
            (billing_key,),
        )
        if row is None:
            raise DomainError(
                code="BILLING_KEY_NOT_FOUND",
                message=f"빌링키를 찾을 수 없습니다: {billing_key}",
                status_code=404,
            )
        metadata = loads_json(row.get("metadata_json"))
        return format_portone_billing_key(row, metadata)

    def delete_billing_key(self, billing_key: str) -> dict[str, Any]:
        now_ts = now_utc_iso()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'portone' AND billing_key = ?",
                (billing_key,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="BILLING_KEY_NOT_FOUND",
                    message=f"빌링키를 찾을 수 없습니다: {billing_key}",
                    status_code=404,
                )
            record = dict(row)
            if str(record["status"]) == "DELETED":
                raise DomainError(
                    code="BILLING_KEY_ALREADY_DELETED",
                    message=f"이미 삭제된 빌링키입니다: {billing_key}",
                    status_code=409,
                )
            metadata = loads_json(record.get("metadata_json"))
            metadata["deleted_at"] = now_ts
            conn.execute(
                "UPDATE billing_keys SET status = 'DELETED', metadata_json = ? WHERE id = ?",
                (dumps_json(metadata), record["id"]),
            )
        return {"deletedAt": now_ts}

    def create_payment_schedule(
        self, payment_id: str, req: PortOneCreatePaymentScheduleRequest
    ) -> dict[str, Any]:
        try:
            datetime.fromisoformat(req.timeToPay.replace("Z", "+00:00"))
        except ValueError as exc:
            raise DomainError(
                code="INVALID_REQUEST",
                message=(
                    f"timeToPay는 유효한 ISO-8601 날짜/시각 문자열이어야 합니다: {req.timeToPay}"
                ),
                status_code=400,
            ) from exc
        p = req.payment
        breakdown = compute_amounts(p.amount.total, p.amount.taxFree)
        now_ts = now_utc_iso()
        internal_id = f"pay_{uuid.uuid4().hex[:16]}"
        schedule_id = f"sched_{uuid.uuid4().hex[:20]}"
        metadata: dict[str, Any] = {
            "store_id": p.storeId or "store-localkpay",
            "channel_key": p.channelKey or "channel-key-localkpay",
            "schedule_id": schedule_id,
            "time_to_pay": req.timeToPay,
            "is_cultural_expense": p.isCulturalExpense,
            "is_escrow": p.isEscrow,
            "custom_data": "" if p.customData is None else p.customData,
        }
        if p.customer:
            metadata["customer"] = p.customer
        customer_id = (
            str(p.customer["id"])
            if isinstance(p.customer, dict) and p.customer.get("id")
            else None
        )

        with self._db.transaction() as conn:
            self._assert_billing_key_usable(conn, p.billingKey)
            existing = conn.execute(
                "SELECT status FROM payments WHERE provider = 'portone' AND payment_key = ?",
                (payment_id,),
            ).fetchone()
            if existing is not None:
                ex_status = str(existing["status"])
                if ex_status == "SCHEDULED":
                    raise DomainError(
                        code="PAYMENT_SCHEDULE_ALREADY_EXISTS",
                        message=f"이미 결제 예약이 존재합니다: {payment_id}",
                        status_code=409,
                    )
                raise DomainError(
                    code="ALREADY_PAID_OR_WAITING",
                    message=f"이미 결제되었거나 대기 중인 결제입니다 (현재 상태: {ex_status}).",
                    status_code=409,
                )
            insert_payment(
                conn,
                internal_id=internal_id,
                provider="portone",
                payment_key=payment_id,
                order_id=payment_id,
                status="SCHEDULED",
                currency=p.currency,
                breakdown=breakdown,
                method="BILLING",
                customer_key=customer_id,
                billing_key=p.billingKey,
                item_name=p.orderName,
                metadata=metadata,
                created_at=now_ts,
                updated_at=now_ts,
            )

        return {"schedule": {"id": schedule_id}}

    def get_payment_schedule(self, payment_schedule_id: str) -> dict[str, Any]:
        row = self._db.fetchone(
            """
            SELECT * FROM payments
            WHERE provider = 'portone'
              AND json_extract(metadata_json, '$.schedule_id') = ?
            """,
            (payment_schedule_id,),
        )
        if row is None:
            raise DomainError(
                code="PAYMENT_SCHEDULE_NOT_FOUND",
                message=f"결제 예약을 찾을 수 없습니다: {payment_schedule_id}",
                status_code=404,
            )
        metadata = loads_json(row.get("metadata_json"))
        return format_portone_payment_schedule(row, metadata)

    def revoke_payment_schedules(
        self, req: PortOneRevokePaymentSchedulesRequest
    ) -> dict[str, Any]:
        if req.scheduleIds is not None:
            if any(not sid.strip() for sid in req.scheduleIds):
                raise DomainError(
                    code="INVALID_REQUEST",
                    message="scheduleIds에 빈 예약 ID를 포함할 수 없습니다.",
                    status_code=400,
                )
            schedule_ids = list(dict.fromkeys(sid.strip() for sid in req.scheduleIds))
        else:
            schedule_ids = []

        if not req.billingKey and not schedule_ids:
            raise DomainError(
                code="INVALID_REQUEST",
                message="billingKey 또는 scheduleIds 중 하나 이상을 입력해야 합니다.",
                status_code=400,
            )

        now_ts = now_utc_iso()
        revoked_ids: list[str] = []

        with self._db.transaction() as conn:
            if req.billingKey:
                bk_row = conn.execute(
                    """
                    SELECT status FROM billing_keys
                    WHERE provider = 'portone' AND billing_key = ?
                    """,
                    (req.billingKey,),
                ).fetchone()
                if bk_row is not None and str(bk_row["status"]) == "DELETED":
                    raise DomainError(
                        code="BILLING_KEY_ALREADY_DELETED",
                        message=f"이미 삭제된 빌링키입니다: {req.billingKey}",
                        status_code=400,
                    )

            targets: list[dict[str, Any]] = []
            if schedule_ids:
                for sid in schedule_ids:
                    row = conn.execute(
                        """
                        SELECT * FROM payments
                        WHERE provider = 'portone'
                          AND json_extract(metadata_json, '$.schedule_id') = ?
                        """,
                        (sid,),
                    ).fetchone()
                    if row is None:
                        raise DomainError(
                            code="PAYMENT_SCHEDULE_NOT_FOUND",
                            message=f"결제 예약을 찾을 수 없습니다: {sid}",
                            status_code=404,
                        )
                    rec = dict(row)
                    rec_meta = loads_json(rec.get("metadata_json"))
                    if req.storeId and rec_meta.get("store_id") != req.storeId:
                        raise DomainError(
                            code="PAYMENT_SCHEDULE_NOT_FOUND",
                            message=(
                                f"지정한 상점({req.storeId})에서 "
                                f"결제 예약을 찾을 수 없습니다: {sid}"
                            ),
                            status_code=404,
                        )
                    if req.billingKey and rec.get("billing_key") != req.billingKey:
                        raise DomainError(
                            code="INVALID_REQUEST",
                            message=f"결제 예약({sid})의 빌링키가 일치하지 않습니다.",
                            status_code=400,
                        )
                    st = str(rec["status"])
                    if st == "REVOKED":
                        raise DomainError(
                            code="PAYMENT_SCHEDULE_ALREADY_REVOKED",
                            message=f"이미 취소된 결제 예약입니다: {sid}",
                            status_code=409,
                        )
                    if st != "SCHEDULED":
                        raise DomainError(
                            code="PAYMENT_SCHEDULE_ALREADY_PROCESSED",
                            message=f"이미 처리된 결제 예약입니다: {sid} ({st})",
                            status_code=409,
                        )
                    targets.append(rec)
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM payments
                    WHERE provider = 'portone'
                      AND billing_key = ?
                      AND status = 'SCHEDULED'
                    """,
                    (req.billingKey,),
                ).fetchall()
                targets = [dict(r) for r in rows]
                if req.storeId:
                    targets = [
                        r
                        for r in targets
                        if loads_json(r.get("metadata_json")).get("store_id") == req.storeId
                    ]

            for rec in targets:
                metadata = loads_json(rec.get("metadata_json"))
                metadata["revoked_at"] = now_ts
                sid = str(metadata.get("schedule_id", rec["id"]))
                conn.execute(
                    """
                    UPDATE payments
                    SET status = 'REVOKED', metadata_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (dumps_json(metadata), now_ts, rec["id"]),
                )
                revoked_ids.append(sid)

        return {
            "revokedScheduleIds": revoked_ids,
            "revokedAt": now_ts,
        }
