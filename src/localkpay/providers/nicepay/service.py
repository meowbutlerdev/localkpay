"""NicePayments REST API v1 stateful service."""

from __future__ import annotations

import uuid
from typing import Any

from localkpay.config import SandboxConfig
from localkpay.core.db import Database, dumps_json, loads_json, now_kst_iso
from localkpay.core.errors import DomainError
from localkpay.core.models import compute_amounts, evaluate_cancel
from localkpay.core.repository import (
    fetch_cancels_for_payment,
    insert_cancel,
    insert_payment,
)
from localkpay.providers.nicepay.schemas import (
    NicePayApproveRequest,
    NicePayCancelRequest,
    format_nicepay_payment,
)


class NicePayService:
    """Stateful business logic for NicePayments REST API v1."""

    def __init__(self, db: Database, config: SandboxConfig) -> None:
        self._db = db
        self._config = config

    def _load_formatted(self, row: dict[str, Any]) -> dict[str, Any]:
        cancels = fetch_cancels_for_payment(self._db, str(row["id"]))
        metadata = loads_json(row.get("metadata_json"))
        return format_nicepay_payment(
            row, cancels, metadata, secret_key=self._config.nicepay_secret_key
        )

    def approve_payment(
        self, tid: str, req: NicePayApproveRequest
    ) -> dict[str, Any]:
        breakdown = compute_amounts(req.amount, req.taxFreeAmt)
        now_ts = now_kst_iso()
        edi_date = req.ediDate or now_ts
        approve_no = f"{uuid.uuid4().int % 10**8:08d}"

        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM payments WHERE provider = 'nicepay' AND payment_key = ?",
                (tid,),
            ).fetchone()

            if existing is not None:
                ex = dict(existing)
                status = str(ex["status"]).lower()
                if status in {"paid", "partialcancelled", "cancelled"}:
                    raise DomainError(
                        code="2201",
                        message="이미 승인 처리된 거래입니다.",
                        status_code=400,
                    )
                if status != "ready":
                    raise DomainError(
                        code="2202",
                        message=f"승인 가능한 상태가 아닙니다 (현재 상태: {ex['status']}).",
                        status_code=400,
                    )
                if int(ex["total_amount"]) != breakdown.total_amount:
                    raise DomainError(
                        code="2203",
                        message="사전 등록된 결제 금액과 승인 요청 금액이 일치하지 않습니다.",
                        status_code=400,
                    )
                meta = loads_json(ex.get("metadata_json"))
                meta["edi_date"] = edi_date
                meta["approve_no"] = approve_no
                conn.execute(
                    """
                    UPDATE payments
                    SET status = 'paid', approved_at = ?, updated_at = ?, metadata_json = ?
                    WHERE id = ?
                    """,
                    (now_ts, now_ts, dumps_json(meta), ex["id"]),
                )
                row = conn.execute(
                    "SELECT * FROM payments WHERE id = ?", (ex["id"],)
                ).fetchone()
                assert row is not None
                return self._load_formatted(dict(row))

            internal_id = f"pay_{uuid.uuid4().hex[:16]}"
            order_id = req.orderId or f"np_ord_{uuid.uuid4().hex[:10]}"
            meta = {"edi_date": edi_date, "approve_no": approve_no}
            created = insert_payment(
                conn,
                internal_id=internal_id,
                provider="nicepay",
                payment_key=tid,
                order_id=order_id,
                status="paid",
                breakdown=breakdown,
                method="card",
                item_name=req.goodsName,
                metadata=meta,
                created_at=now_ts,
                updated_at=now_ts,
                approved_at=now_ts,
            )
            return self._load_formatted(created)

    def get_by_tid(self, tid: str) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM payments WHERE provider = 'nicepay' AND payment_key = ?",
            (tid,),
        )
        if row is None:
            raise DomainError(
                code="2001",
                message=f"거래(TID)를 찾을 수 없습니다: {tid}",
                status_code=404,
            )
        return self._load_formatted(row)

    def get_by_order_id(self, order_id: str) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM payments WHERE provider = 'nicepay' AND order_id = ?",
            (order_id,),
        )
        if row is None:
            raise DomainError(
                code="2001",
                message=f"주문(orderId)을 찾을 수 없습니다: {order_id}",
                status_code=404,
            )
        return self._load_formatted(row)

    def cancel_payment(
        self, tid: str, req: NicePayCancelRequest
    ) -> dict[str, Any]:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'nicepay' AND payment_key = ?",
                (tid,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="2001",
                    message=f"거래(TID)를 찾을 수 없습니다: {tid}",
                    status_code=404,
                )
            payment = dict(row)
            status = str(payment["status"])
            if status == "cancelled":
                raise DomainError(
                    code="2012",
                    message="이미 전액 취소된 거래입니다.",
                    status_code=400,
                )
            if status not in {"paid", "partialCancelled"}:
                raise DomainError(
                    code="2011",
                    message=f"승인되지 않은 거래는 취소할 수 없습니다 (현재 상태: {status}).",
                    status_code=400,
                )

            transition = evaluate_cancel(
                total_amount=int(payment["total_amount"]),
                balance_amount=int(payment["balance_amount"]),
                canceled_amount=int(payment["canceled_amount"]),
                remaining_tax_free_amount=int(payment["tax_free_amount"]),
                requested_cancel_amount=req.cancelAmt,
                requested_tax_free_amount=req.taxFreeAmt,
                exceed_code="2013",
                invalid_amount_code="2014",
                already_canceled_code="2012",
            )

            new_status = "cancelled" if transition.is_full_cancel else "partialCancelled"
            now_ts = now_kst_iso()
            cancel_tid = f"NPCL{uuid.uuid4().hex[:20].upper()}"
            meta = loads_json(payment.get("metadata_json"))
            meta["edi_date"] = req.ediDate or now_ts

            insert_cancel(
                conn,
                cancel_id=cancel_tid,
                payment_id=str(payment["id"]),
                provider="nicepay",
                transition=transition,
                cancel_reason=req.reason,
                canceled_at=now_ts,
                status="cancelled",
                metadata={"orderId": req.orderId},
            )
            conn.execute(
                """
                UPDATE payments
                SET status = ?, balance_amount = ?, canceled_amount = ?,
                    supplied_amount = ?, vat = ?, tax_free_amount = ?,
                    metadata_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_status,
                    transition.new_balance_amount,
                    transition.new_canceled_amount,
                    transition.new_supplied_amount,
                    transition.new_vat,
                    transition.new_tax_free_amount,
                    dumps_json(meta),
                    now_ts,
                    payment["id"],
                ),
            )
            updated = conn.execute(
                "SELECT * FROM payments WHERE id = ?", (payment["id"],)
            ).fetchone()
            assert updated is not None
            return self._load_formatted(dict(updated))
