"""NaverPay Payment REST API stateful service."""

from __future__ import annotations

import sqlite3
import uuid
from typing import Any

from localkpay.core.db import Database, dumps_json, loads_json, now_kst_iso
from localkpay.core.errors import DomainError
from localkpay.core.models import compute_amounts, evaluate_cancel, validate_redirect_url
from localkpay.core.repository import (
    fetch_cancels_for_payment,
    insert_cancel,
    insert_payment,
)
from localkpay.providers.naverpay.schemas import (
    NaverPayApplyRequest,
    NaverPayCancelRequest,
    NaverPayHistoryRequest,
    NaverPayRecurrentExpireRequest,
    NaverPayRecurrentListRequest,
    NaverPayRecurrentPayApprovalRequest,
    NaverPayRecurrentPayReserveRequest,
    NaverPayRecurrentRegistApprovalRequest,
    NaverPayRecurrentRegistReserveRequest,
    NaverPayReserveRequest,
    append_query_params,
    build_naverpay_history_items,
)


class NaverPayService:
    """Stateful business logic for NaverPay Payment REST API."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def reserve(
        self,
        req: NaverPayReserveRequest,
        *,
        base_url: str,
        chain_id: str | None = None,
    ) -> dict[str, Any]:
        return_url = validate_redirect_url(req.returnUrl, field_name="returnUrl")
        if req.totalPayAmount <= 0:
            raise DomainError(
                code="InvalidAmount",
                message="totalPayAmount는 0보다 커야 합니다.",
                status_code=400,
            )
        if req.taxScopeAmount == 0 and req.taxExScopeAmount == 0:
            tax_scope = req.totalPayAmount
            tax_ex_scope = 0
        else:
            tax_scope = req.taxScopeAmount
            tax_ex_scope = req.taxExScopeAmount
            if tax_scope + tax_ex_scope != req.totalPayAmount:
                raise DomainError(
                    code="InvalidTaxAmount",
                    message=(
                        "taxScopeAmount와 taxExScopeAmount의 합은 "
                        "totalPayAmount와 일치해야 합니다."
                    ),
                    status_code=400,
                )

        breakdown = compute_amounts(req.totalPayAmount, tax_ex_scope)
        internal_id = f"pay_{uuid.uuid4().hex[:16]}"
        reserve_id = f"RSV_{uuid.uuid4().hex[:16].upper()}"
        now_ts = now_kst_iso()

        metadata: dict[str, Any] = {
            "reserve_id": reserve_id,
            "return_url": return_url,
            "product_count": req.productCount,
            "original_tax_free": breakdown.tax_free_amount,
            "original_tax_scope": tax_scope,
            "original_vat": breakdown.vat,
        }
        if chain_id:
            metadata["chain_id"] = chain_id

        with self._db.transaction() as conn:
            insert_payment(
                conn,
                internal_id=internal_id,
                provider="naverpay",
                payment_key=reserve_id,
                order_id=req.merchantPayKey,
                status="READY",
                breakdown=breakdown,
                method="NPAY",
                customer_key=req.merchantUserKey,
                sid=reserve_id,
                item_name=req.productName,
                metadata=metadata,
                created_at=now_ts,
                updated_at=now_ts,
            )

        checkout_url = f"{base_url.rstrip('/')}/_mock/naverpay/checkout/{reserve_id}"
        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "reserveId": reserve_id,
                "checkoutUrl": checkout_url,
            },
        }

    def get_checkout_info(self, reserve_id: str) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM payments WHERE provider = 'naverpay' AND sid = ?",
            (reserve_id,),
        )
        if row is None:
            raise DomainError(
                code="ReserveNotFound",
                message=f"결제 예약 ID를 찾을 수 없습니다: {reserve_id}",
                status_code=404,
            )
        return row

    def handle_checkout_action(self, reserve_id: str, action: str) -> str:
        """Process NaverPay Mock checkout action and return redirect URL."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'naverpay' AND sid = ?",
                (reserve_id,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="ReserveNotFound",
                    message=f"결제 예약 ID를 찾을 수 없습니다: {reserve_id}",
                    status_code=404,
                )
            payment = dict(row)
            if payment["status"] != "READY":
                raise DomainError(
                    code="InvalidPaymentStatus",
                    message=(
                        "결제 대기(READY) 상태에서만 결제창 액션을 처리할 수 있습니다 "
                        f"(현재 상태: {payment['status']})."
                    ),
                    status_code=400,
                )
            meta = loads_json(payment.get("metadata_json"))
            return_url = validate_redirect_url(
                str(meta.get("return_url", "/")),
                field_name="returnUrl",
            )
            now_ts = now_kst_iso()

            if action == "approve":
                payment_id = f"NPAY_{uuid.uuid4().hex[:16].upper()}"
                conn.execute(
                    """
                    UPDATE payments
                    SET payment_key = ?, pg_token = ?, pg_token_used = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (payment_id, payment_id, now_ts, payment["id"]),
                )
                return append_query_params(
                    return_url,
                    {"resultCode": "Success", "paymentId": payment_id},
                )

            if action == "cancel":
                conn.execute(
                    "UPDATE payments SET status = 'CANCELED', updated_at = ? WHERE id = ?",
                    (now_ts, payment["id"]),
                )
                return append_query_params(
                    return_url,
                    {"resultCode": "Fail", "resultMessage": "userCancel"},
                )

            if action == "fail":
                conn.execute(
                    "UPDATE payments SET status = 'FAILED', updated_at = ? WHERE id = ?",
                    (now_ts, payment["id"]),
                )
                return append_query_params(
                    return_url,
                    {"resultCode": "Fail", "resultMessage": "paymentFailed"},
                )

            raise DomainError(
                code="InvalidAction",
                message=f"지원하지 않는 action입니다: {action}",
                status_code=400,
            )

    def apply_payment(self, req: NaverPayApplyRequest) -> dict[str, Any]:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'naverpay' AND payment_key = ?",
                (req.paymentId,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="PaymentNotFound",
                    message=f"결제 ID를 찾을 수 없습니다: {req.paymentId}",
                    status_code=404,
                )
            payment = dict(row)
            meta = loads_json(payment.get("metadata_json"))

            if int(payment.get("pg_token_used") or 0) == 1 or payment["status"] == "ADMISSION":
                raise DomainError(
                    code="AlreadyApproved",
                    message="이미 승인 처리된 paymentId입니다.",
                    status_code=400,
                )
            if payment["status"] != "READY":
                raise DomainError(
                    code="InvalidPaymentStatus",
                    message=f"승인 가능한 상태가 아닙니다 (현재 상태: {payment['status']}).",
                    status_code=400,
                )
            if payment.get("pg_token") and payment["pg_token"] != req.paymentId:
                raise DomainError(
                    code="InvalidPaymentId",
                    message="유효하지 않은 paymentId입니다.",
                    status_code=400,
                )

            now_ts = now_kst_iso()
            hist_id = f"NH_{uuid.uuid4().hex[:16].upper()}"
            meta["approve_hist_id"] = hist_id

            conn.execute(
                """
                UPDATE payments
                SET status = 'ADMISSION', pg_token_used = 1,
                    metadata_json = ?, approved_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (dumps_json(meta), now_ts, now_ts, payment["id"]),
            )

        total_amount = int(payment["total_amount"])
        tax_ex = int(payment["tax_free_amount"])
        tax_scope = total_amount - tax_ex
        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "paymentId": req.paymentId,
                "detail": {
                    "paymentId": req.paymentId,
                    "payHistId": hist_id,
                    "merchantPayKey": payment["order_id"],
                    "admissionState": "SUCCESS",
                    "status": "ADMISSION",
                    "totalPayAmount": total_amount,
                    "taxScopeAmount": tax_scope,
                    "taxExScopeAmount": tax_ex,
                    "productName": payment.get("item_name") or "",
                    "admissionYmdt": now_ts,
                },
            },
        }

    def cancel_payment(self, req: NaverPayCancelRequest) -> dict[str, Any]:
        if (
            req.taxScopeAmount is not None
            and req.taxExScopeAmount is not None
            and req.taxScopeAmount + req.taxExScopeAmount != req.cancelAmount
        ):
            raise DomainError(
                    code="InvalidTaxAmount",
                    message=(
                        "취소 taxScopeAmount와 taxExScopeAmount의 합은 "
                        "cancelAmount와 일치해야 합니다."
                    ),
                    status_code=400,
                )

        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'naverpay' AND payment_key = ?",
                (req.paymentId,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="PaymentNotFound",
                    message=f"결제 ID를 찾을 수 없습니다: {req.paymentId}",
                    status_code=404,
                )
            payment = dict(row)
            status = str(payment["status"])
            if status == "CANCELED":
                raise DomainError(
                    code="AlreadyCanceled",
                    message="이미 전액 취소된 결제입니다.",
                    status_code=400,
                )
            if status not in {"ADMISSION", "PARTIAL_CANCELED"}:
                raise DomainError(
                    code="NotCancelable",
                    message=f"승인되지 않은 결제는 취소할 수 없습니다 (현재 상태: {status}).",
                    status_code=400,
                )

            transition = evaluate_cancel(
                total_amount=int(payment["total_amount"]),
                balance_amount=int(payment["balance_amount"]),
                canceled_amount=int(payment["canceled_amount"]),
                remaining_tax_free_amount=int(payment["tax_free_amount"]),
                requested_cancel_amount=req.cancelAmount,
                requested_tax_free_amount=req.taxExScopeAmount,
                exceed_code="CancelAmountExceeded",
                invalid_amount_code="InvalidCancelAmount",
                already_canceled_code="AlreadyCanceled",
            )

            new_status = "CANCELED" if transition.is_full_cancel else "PARTIAL_CANCELED"
            now_ts = now_kst_iso()
            cancel_hist_id = f"NC_{uuid.uuid4().hex[:16].upper()}"

            insert_cancel(
                conn,
                cancel_id=cancel_hist_id,
                payment_id=str(payment["id"]),
                provider="naverpay",
                transition=transition,
                cancel_reason=req.cancelReason,
                canceled_at=now_ts,
                status="DONE",
                metadata={"cancelRequester": req.cancelRequester},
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

        rest_tax_ex = transition.new_tax_free_amount
        rest_tax_scope = transition.new_balance_amount - rest_tax_ex
        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "paymentId": req.paymentId,
                "payHistId": cancel_hist_id,
                "status": new_status,
                "cancelAmount": transition.cancel_amount,
                "cancelRequester": req.cancelRequester,
                "totalRestAmount": transition.new_balance_amount,
                "taxScopeRestAmount": rest_tax_scope,
                "taxExScopeRestAmount": rest_tax_ex,
                "canceledAt": now_ts,
            },
        }

    def list_history(self, req: NaverPayHistoryRequest) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM payments WHERE provider = 'naverpay' AND payment_key = ?",
            (req.paymentId,),
        )
        if row is None:
            raise DomainError(
                code="PaymentNotFound",
                message=f"결제 ID를 찾을 수 없습니다: {req.paymentId}",
                status_code=404,
            )
        cancels = fetch_cancels_for_payment(self._db, str(row["id"]))
        meta = loads_json(row.get("metadata_json"))
        items = build_naverpay_history_items(row, cancels, meta)
        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "paymentId": row["payment_key"],
                "status": row["status"],
                "totalPayAmount": int(row["total_amount"]),
                "canceledAmount": int(row["canceled_amount"]),
                "balanceAmount": int(row["balance_amount"]),
                "totalCount": len(items),
                "list": items,
            },
        }

    def recurrent_regist_reserve(
        self,
        req: NaverPayRecurrentRegistReserveRequest,
        *,
        base_url: str,
        chain_id: str | None = None,
    ) -> dict[str, Any]:
        """Reserve a NaverPay recurrent (auto-billing) registration."""
        return_url = validate_redirect_url(req.returnUrl, field_name="returnUrl")
        reserve_id = f"RCRSV_{uuid.uuid4().hex[:16].upper()}"
        internal_id = f"nprec_{uuid.uuid4().hex[:14]}"
        now_ts = now_kst_iso()
        meta: dict[str, Any] = {
            "reserve_id": reserve_id,
            "return_url": return_url,
            "action_type": req.actionType,
            "product_code": req.productCode,
            "product_name": req.productName,
            "total_pay_amount": req.totalPayAmount,
            "merchant_pay_id": req.merchantPayId,
        }
        if chain_id:
            meta["chain_id"] = chain_id

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO billing_keys (
                    id, provider, billing_key, customer_key, card_number,
                    status, metadata_json, created_at
                ) VALUES (?, 'naverpay', ?, ?, NULL, 'PENDING', ?, ?)
                """,
                (
                    internal_id,
                    reserve_id,
                    req.merchantUserId,
                    dumps_json(meta),
                    now_ts,
                ),
            )

        checkout_url = f"{base_url.rstrip('/')}/_mock/naverpay/recurrent/{reserve_id}"
        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "reserveId": reserve_id,
                "checkoutUrl": checkout_url,
            },
        }

    def _find_recurrent_by_reserve_id(
        self, reserve_id: str, conn: sqlite3.Connection | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if conn is not None:
            raw_rows = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'naverpay' ORDER BY created_at ASC"
            ).fetchall()
            rows = [dict(r) for r in raw_rows]
        else:
            rows = self._db.fetchall(
                "SELECT * FROM billing_keys WHERE provider = 'naverpay' ORDER BY created_at ASC"
            )
        for row in rows:
            meta = loads_json(row.get("metadata_json"))
            if meta.get("reserve_id") == reserve_id:
                return row, meta
        return None

    def get_recurrent_checkout_info(self, reserve_id: str) -> dict[str, Any]:
        found = self._find_recurrent_by_reserve_id(reserve_id)
        if found is None:
            raise DomainError(
                code="ReserveNotFound",
                message=f"정기결제 등록 예약 ID를 찾을 수 없습니다: {reserve_id}",
                status_code=404,
            )
        row, meta = found
        return {
            "reserve_id": reserve_id,
            "product_name": str(meta.get("product_name") or ""),
            "total_pay_amount": int(meta.get("total_pay_amount") or 0),
            "status": row["status"],
        }

    def handle_recurrent_checkout_action(self, reserve_id: str, action: str) -> str:
        """Process NaverPay recurrent registration mock checkout action."""
        if action not in {"approve", "cancel", "fail"}:
            raise DomainError(
                code="InvalidAction",
                message=f"지원하지 않는 action입니다: {action}",
                status_code=400,
            )
        now_ts = now_kst_iso()

        with self._db.transaction() as conn:
            found = self._find_recurrent_by_reserve_id(reserve_id, conn=conn)
            if found is None:
                raise DomainError(
                    code="ReserveNotFound",
                    message=f"정기결제 등록 예약 ID를 찾을 수 없습니다: {reserve_id}",
                    status_code=404,
                )
            row, meta = found
            if str(row["status"]).upper() != "PENDING":
                raise DomainError(
                    code="InvalidRecurrentStatus",
                    message=(
                        "등록 대기(PENDING) 상태에서만 처리할 수 있습니다 "
                        f"(현재 상태: {row['status']})."
                    ),
                    status_code=400,
                )
            return_url = validate_redirect_url(
                str(meta.get("return_url", "/")),
                field_name="returnUrl",
            )

            if action == "approve":
                recurrent_id = f"RE_{uuid.uuid4().hex[:18].upper()}"
                meta["recurrent_id"] = recurrent_id
                meta["approved_at"] = now_ts
                conn.execute(
                    """
                    UPDATE billing_keys
                    SET billing_key = ?, status = 'ACTIVE', metadata_json = ?
                    WHERE id = ?
                    """,
                    (recurrent_id, dumps_json(meta), row["id"]),
                )
                return append_query_params(
                    return_url,
                    {
                        "resultCode": "Success",
                        "reserveId": reserve_id,
                        "recurrentId": recurrent_id,
                    },
                )
            if action == "cancel":
                meta["canceled_at"] = now_ts
                conn.execute(
                    "UPDATE billing_keys SET status = 'CANCELED', metadata_json = ? WHERE id = ?",
                    (dumps_json(meta), row["id"]),
                )
                return append_query_params(
                    return_url,
                    {"resultCode": "Fail", "resultMessage": "userCancel"},
                )
            meta["failed_at"] = now_ts
            conn.execute(
                "UPDATE billing_keys SET status = 'FAILED', metadata_json = ? WHERE id = ?",
                (dumps_json(meta), row["id"]),
            )
            return append_query_params(
                return_url,
                {"resultCode": "Fail", "resultMessage": "registFailed"},
            )

    def recurrent_regist_approval(
        self, req: NaverPayRecurrentRegistApprovalRequest
    ) -> dict[str, Any]:
        """Confirm a recurrent registration reserveId and issue/return recurrentId."""
        now_ts = now_kst_iso()
        with self._db.transaction() as conn:
            found = self._find_recurrent_by_reserve_id(req.reserveId, conn=conn)
            if found is None:
                raise DomainError(
                    code="ReserveNotFound",
                    message=f"정기결제 등록 예약 ID를 찾을 수 없습니다: {req.reserveId}",
                    status_code=404,
                )
            row, meta = found
            status = str(row["status"]).upper()
            if status == "ACTIVE":
                return {
                    "code": "Success",
                    "message": "성공",
                    "body": {
                        "recurrentId": str(row["billing_key"]),
                        "state": "ACTIVE",
                        "productCode": str(meta.get("product_code") or ""),
                        "productName": str(meta.get("product_name") or ""),
                        "admissionYmdt": meta.get("approved_at") or row["created_at"],
                    },
                }
            if status != "PENDING":
                raise DomainError(
                    code="InvalidRecurrentStatus",
                    message=f"승인 가능한 상태가 아닙니다 (현재 상태: {status}).",
                    status_code=400,
                )

            recurrent_id = f"RE_{uuid.uuid4().hex[:18].upper()}"
            meta["recurrent_id"] = recurrent_id
            meta["approved_at"] = now_ts
            if req.tempReceiptId:
                meta["temp_receipt_id"] = req.tempReceiptId
            conn.execute(
                """
                UPDATE billing_keys
                SET billing_key = ?, status = 'ACTIVE', metadata_json = ?
                WHERE id = ?
                """,
                (recurrent_id, dumps_json(meta), row["id"]),
            )
        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "recurrentId": recurrent_id,
                "state": "ACTIVE",
                "productCode": str(meta.get("product_code") or ""),
                "productName": str(meta.get("product_name") or ""),
                "admissionYmdt": now_ts,
            },
        }

    def recurrent_pay_reserve(
        self,
        req: NaverPayRecurrentPayReserveRequest,
        *,
        chain_id: str | None = None,
    ) -> dict[str, Any]:
        """Reserve a recurring payment against an ACTIVE recurrentId."""
        if req.totalPayAmount <= 0:
            raise DomainError(
                code="InvalidAmount",
                message="totalPayAmount는 0보다 커야 합니다.",
                status_code=400,
            )
        if req.taxScopeAmount == 0 and req.taxExScopeAmount == 0:
            tax_scope = req.totalPayAmount
            tax_ex_scope = 0
        else:
            tax_scope = req.taxScopeAmount
            tax_ex_scope = req.taxExScopeAmount
            if tax_scope + tax_ex_scope != req.totalPayAmount:
                raise DomainError(
                    code="InvalidTaxAmount",
                    message=(
                        "taxScopeAmount와 taxExScopeAmount의 합은 "
                        "totalPayAmount와 일치해야 합니다."
                    ),
                    status_code=400,
                )

        breakdown = compute_amounts(req.totalPayAmount, tax_ex_scope)
        internal_id = f"pay_{uuid.uuid4().hex[:16]}"
        payment_id = f"NPAY_{uuid.uuid4().hex[:16].upper()}"
        now_ts = now_kst_iso()
        meta: dict[str, Any] = {
            "recurrent_id": req.recurrentId,
            "product_count": req.productCount,
            "original_tax_free": breakdown.tax_free_amount,
            "original_tax_scope": tax_scope,
            "original_vat": breakdown.vat,
        }
        if chain_id:
            meta["chain_id"] = chain_id

        with self._db.transaction() as conn:
            bk_row = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'naverpay' AND billing_key = ?",
                (req.recurrentId,),
            ).fetchone()
            if bk_row is None:
                raise DomainError(
                    code="RecurrentNotFound",
                    message=f"등록되지 않은 recurrentId입니다: {req.recurrentId}",
                    status_code=404,
                )
            bk = dict(bk_row)
            if str(bk["status"]).upper() != "ACTIVE":
                raise DomainError(
                    code="RecurrentExpired",
                    message=f"활성 상태가 아닌 recurrentId입니다 (현재 상태: {bk['status']}).",
                    status_code=400,
                )

            insert_payment(
                conn,
                internal_id=internal_id,
                provider="naverpay",
                payment_key=payment_id,
                order_id=req.merchantPayId,
                status="READY",
                breakdown=breakdown,
                method="NPAY",
                customer_key=req.merchantUserId or bk.get("customer_key"),
                billing_key=req.recurrentId,
                pg_token=payment_id,
                pg_token_used=False,
                item_name=req.productName,
                metadata=meta,
                created_at=now_ts,
                updated_at=now_ts,
            )

        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "recurrentId": req.recurrentId,
                "paymentId": payment_id,
            },
        }

    def recurrent_pay_approval(
        self, req: NaverPayRecurrentPayApprovalRequest
    ) -> dict[str, Any]:
        """Approve a reserved recurring payment."""
        with self._db.transaction() as conn:
            bk_row = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'naverpay' AND billing_key = ?",
                (req.recurrentId,),
            ).fetchone()
            if bk_row is None:
                raise DomainError(
                    code="RecurrentNotFound",
                    message=f"등록되지 않은 recurrentId입니다: {req.recurrentId}",
                    status_code=404,
                )
            if str(bk_row["status"]).upper() != "ACTIVE":
                raise DomainError(
                    code="RecurrentExpired",
                    message="해지되거나 만료된 recurrentId로는 승인할 수 없습니다.",
                    status_code=400,
                )

            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'naverpay' AND payment_key = ?",
                (req.paymentId,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="PaymentNotFound",
                    message=f"결제 ID를 찾을 수 없습니다: {req.paymentId}",
                    status_code=404,
                )
            payment = dict(row)
            if payment.get("billing_key") != req.recurrentId:
                raise DomainError(
                    code="InvalidRecurrentId",
                    message="paymentId에 연결된 recurrentId와 일치하지 않습니다.",
                    status_code=400,
                )
            if int(payment.get("pg_token_used") or 0) == 1 or payment["status"] == "ADMISSION":
                raise DomainError(
                    code="AlreadyApproved",
                    message="이미 승인 처리된 paymentId입니다.",
                    status_code=400,
                )
            if payment["status"] != "READY":
                raise DomainError(
                    code="InvalidPaymentStatus",
                    message=f"승인 가능한 상태가 아닙니다 (현재 상태: {payment['status']}).",
                    status_code=400,
                )

            now_ts = now_kst_iso()
            hist_id = f"NH_{uuid.uuid4().hex[:16].upper()}"
            meta = loads_json(payment.get("metadata_json"))
            meta["approve_hist_id"] = hist_id
            conn.execute(
                """
                UPDATE payments
                SET status = 'ADMISSION', pg_token_used = 1,
                    metadata_json = ?, approved_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (dumps_json(meta), now_ts, now_ts, payment["id"]),
            )

        total_amount = int(payment["total_amount"])
        tax_ex = int(payment["tax_free_amount"])
        tax_scope = total_amount - tax_ex
        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "recurrentId": req.recurrentId,
                "paymentId": req.paymentId,
                "detail": {
                    "paymentId": req.paymentId,
                    "payHistId": hist_id,
                    "merchantPayKey": payment["order_id"],
                    "admissionState": "SUCCESS",
                    "status": "ADMISSION",
                    "totalPayAmount": total_amount,
                    "taxScopeAmount": tax_scope,
                    "taxExScopeAmount": tax_ex,
                    "productName": payment.get("item_name") or "",
                    "admissionYmdt": now_ts,
                },
            },
        }

    def recurrent_list(self, req: NaverPayRecurrentListRequest) -> dict[str, Any]:
        """List registered NaverPay recurrent billing keys."""
        rows = self._db.fetchall(
            "SELECT * FROM billing_keys WHERE provider = 'naverpay' ORDER BY created_at ASC"
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            status = str(row["status"]).upper()
            if req.recurrentId is None and status == "PENDING":
                continue
            if req.recurrentId is not None and row["billing_key"] != req.recurrentId:
                continue
            if req.state is not None and status != req.state.upper():
                continue
            meta = loads_json(row.get("metadata_json"))
            items.append(
                {
                    "recurrentId": str(row["billing_key"]),
                    "state": status,
                    "productCode": str(meta.get("product_code") or ""),
                    "productName": str(meta.get("product_name") or ""),
                    "merchantUserId": row.get("customer_key"),
                    "createdAt": row["created_at"],
                    "expiredAt": meta.get("expired_at"),
                }
            )
        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "totalCount": len(items),
                "list": items,
            },
        }

    def recurrent_expire(self, req: NaverPayRecurrentExpireRequest) -> dict[str, Any]:
        """Expire (terminate) a registered NaverPay recurrentId."""
        now_ts = now_kst_iso()
        with self._db.transaction() as conn:
            bk_row = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'naverpay' AND billing_key = ?",
                (req.recurrentId,),
            ).fetchone()
            if bk_row is None:
                raise DomainError(
                    code="RecurrentNotFound",
                    message=f"등록되지 않은 recurrentId입니다: {req.recurrentId}",
                    status_code=404,
                )
            bk = dict(bk_row)
            if str(bk["status"]).upper() != "ACTIVE":
                raise DomainError(
                    code="AlreadyExpired",
                    message=(
                        "이미 해지되거나 활성 상태가 아닌 recurrentId입니다 "
                        f"(현재 상태: {bk['status']})."
                    ),
                    status_code=400,
                )
            meta = loads_json(bk.get("metadata_json"))
            meta["expired_at"] = now_ts
            meta["expire_requester"] = req.expireRequester
            meta["expire_reason"] = req.expireReason
            conn.execute(
                "UPDATE billing_keys SET status = 'EXPIRED', metadata_json = ? WHERE id = ?",
                (dumps_json(meta), bk["id"]),
            )

        return {
            "code": "Success",
            "message": "성공",
            "body": {
                "recurrentId": req.recurrentId,
                "state": "EXPIRED",
                "expireRequester": req.expireRequester,
                "expireReason": req.expireReason,
                "expiredAt": now_ts,
            },
        }
