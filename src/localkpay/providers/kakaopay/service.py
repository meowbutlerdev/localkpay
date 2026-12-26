"""KakaoPay Online Payment v1 stateful service."""

from __future__ import annotations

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
from localkpay.providers.kakaopay.schemas import (
    KakaoApproveRequest,
    KakaoCancelRequest,
    KakaoOrderRequest,
    KakaoReadyRequest,
    KakaoSubscriptionManageRequest,
    KakaoSubscriptionRequest,
    amount_obj,
    append_query_param,
    build_action_details,
)


class KakaoPayService:
    """Stateful business logic for KakaoPay Online Payment v1."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def ready(self, req: KakaoReadyRequest, base_url: str) -> dict[str, Any]:
        approval_url = validate_redirect_url(req.approval_url, field_name="approval_url")
        cancel_url = validate_redirect_url(req.cancel_url, field_name="cancel_url")
        fail_url = validate_redirect_url(req.fail_url, field_name="fail_url")
        breakdown = compute_amounts(req.total_amount, req.tax_free_amount)
        internal_id = f"pay_{uuid.uuid4().hex[:16]}"
        tid = f"T{uuid.uuid4().hex[:19].upper()}"
        now_ts = now_kst_iso()

        metadata = {
            "partner_user_id": req.partner_user_id,
            "quantity": req.quantity,
            "approval_url": approval_url,
            "cancel_url": cancel_url,
            "fail_url": fail_url,
            "original_tax_free": breakdown.tax_free_amount,
            "original_vat": breakdown.vat,
        }

        with self._db.transaction() as conn:
            insert_payment(
                conn,
                internal_id=internal_id,
                provider="kakaopay",
                payment_key=tid,
                order_id=req.partner_order_id,
                status="READY",
                breakdown=breakdown,
                method="MONEY",
                customer_key=req.partner_user_id,
                cid=req.cid,
                item_name=req.item_name,
                metadata=metadata,
                created_at=now_ts,
                updated_at=now_ts,
            )

        checkout_url = f"{base_url.rstrip('/')}/_mock/kakaopay/checkout/{tid}"
        return {
            "tid": tid,
            "next_redirect_app_url": checkout_url,
            "next_redirect_mobile_url": checkout_url,
            "next_redirect_pc_url": checkout_url,
            "android_app_scheme": f"kakaotalk://kakaopay/pg?url={checkout_url}",
            "ios_app_scheme": f"kakaotalk://kakaopay/pg?url={checkout_url}",
            "created_at": now_ts,
        }

    def get_checkout_info(self, tid: str) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM payments WHERE provider = 'kakaopay' AND payment_key = ?",
            (tid,),
        )
        if row is None:
            raise DomainError(
                code="TID_NOT_FOUND",
                message=f"결제 TID를 찾을 수 없습니다: {tid}",
                status_code=404,
            )
        return row

    def handle_checkout_action(self, tid: str, action: str) -> str:
        """Process mock checkout button click and return redirect target URL."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'kakaopay' AND payment_key = ?",
                (tid,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="TID_NOT_FOUND",
                    message=f"결제 TID를 찾을 수 없습니다: {tid}",
                    status_code=404,
                )
            payment = dict(row)
            if payment["status"] != "READY":
                raise DomainError(
                    code="INVALID_PAYMENT_STATUS",
                    message=(
                        "결제 대기(READY) 상태에서만 결제창 액션을 처리할 수 있습니다 "
                        f"(현재 상태: {payment['status']})."
                    ),
                    status_code=400,
                )
            meta = loads_json(payment.get("metadata_json"))
            stored_tid = str(payment["payment_key"])
            now_ts = now_kst_iso()

            if action == "approve":
                pg_token = f"pgtok_{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    UPDATE payments
                    SET pg_token = ?, pg_token_used = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (pg_token, now_ts, payment["id"]),
                )
                approval_url = validate_redirect_url(
                    str(meta.get("approval_url", "/approved")).replace("{tid}", stored_tid),
                    field_name="approval_url",
                )
                return append_query_param(approval_url, "pg_token", pg_token)

            if action == "cancel":
                conn.execute(
                    "UPDATE payments SET status = 'QUIT_PAYMENT', updated_at = ? WHERE id = ?",
                    (now_ts, payment["id"]),
                )
                return validate_redirect_url(
                    str(meta.get("cancel_url", "/canceled")).replace("{tid}", stored_tid),
                    field_name="cancel_url",
                )

            if action == "fail":
                conn.execute(
                    "UPDATE payments SET status = 'FAIL_PAYMENT', updated_at = ? WHERE id = ?",
                    (now_ts, payment["id"]),
                )
                return validate_redirect_url(
                    str(meta.get("fail_url", "/failed")).replace("{tid}", stored_tid),
                    field_name="fail_url",
                )

            raise DomainError(
                code="INVALID_ACTION",
                message=f"지원하지 않는 action입니다: {action}",
                status_code=400,
            )

    def approve(self, req: KakaoApproveRequest) -> dict[str, Any]:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'kakaopay' AND payment_key = ?",
                (req.tid,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="TID_NOT_FOUND",
                    message=f"결제 TID를 찾을 수 없습니다: {req.tid}",
                    status_code=404,
                )
            payment = dict(row)
            meta = loads_json(payment.get("metadata_json"))

            if payment["cid"] != req.cid:
                raise DomainError(
                    code="INVALID_CID",
                    message="요청한 cid가 결제 준비 시점의 cid와 일치하지 않습니다.",
                    status_code=400,
                )
            if payment["order_id"] != req.partner_order_id:
                raise DomainError(
                    code="INVALID_PARTNER_ORDER_ID",
                    message="partner_order_id가 일치하지 않습니다.",
                    status_code=400,
                )
            if payment.get("customer_key") and payment["customer_key"] != req.partner_user_id:
                raise DomainError(
                    code="INVALID_PARTNER_USER_ID",
                    message="partner_user_id가 일치하지 않습니다.",
                    status_code=400,
                )

            if int(payment.get("pg_token_used") or 0) == 1:
                raise DomainError(
                    code="ALREADY_USED_PG_TOKEN",
                    message="이미 사용된 1회용 pg_token입니다.",
                    status_code=400,
                )
            if payment["status"] != "READY":
                raise DomainError(
                    code="INVALID_PAYMENT_STATUS",
                    message=f"승인 가능한 상태가 아닙니다 (현재 상태: {payment['status']}).",
                    status_code=400,
                )
            if not payment.get("pg_token") or payment["pg_token"] != req.pg_token:
                raise DomainError(
                    code="INVALID_PG_TOKEN",
                    message="유효하지 않은 pg_token입니다.",
                    status_code=400,
                )

            now_ts = now_kst_iso()
            aid = f"A{uuid.uuid4().hex[:19].upper()}"
            sid: str | None = None
            if req.cid in {"TCSUBSCRIP", "TCSEQUENCE"}:
                sid = f"S{uuid.uuid4().hex[:19].upper()}"
                sid_meta = {
                    "cid": req.cid,
                    "tid": req.tid,
                    "item_name": payment.get("item_name") or "",
                    "payment_method_type": str(payment.get("method") or "MONEY"),
                    "last_approved_at": now_ts,
                    "inactivated_at": None,
                    "use_point_status": "INACTIVE",
                }
                conn.execute(
                    """
                    INSERT INTO billing_keys (
                        id, provider, billing_key, customer_key, card_number,
                        status, metadata_json, created_at
                    ) VALUES (?, 'kakaopay', ?, ?, NULL, 'ACTIVE', ?, ?)
                    """,
                    (
                        f"ksid_{uuid.uuid4().hex[:14]}",
                        sid,
                        req.partner_user_id,
                        dumps_json(sid_meta),
                        now_ts,
                    ),
                )

            meta["approve_aid"] = aid
            conn.execute(
                """
                UPDATE payments
                SET status = 'SUCCESS_PAYMENT', pg_token_used = 1,
                    sid = ?, metadata_json = ?, approved_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (sid, dumps_json(meta), now_ts, now_ts, payment["id"]),
            )

        res: dict[str, Any] = {
            "aid": aid,
            "tid": req.tid,
            "cid": req.cid,
            "partner_order_id": req.partner_order_id,
            "partner_user_id": req.partner_user_id,
            "payment_method_type": str(payment.get("method") or "MONEY"),
            "amount": amount_obj(
                int(payment["total_amount"]),
                int(payment["tax_free_amount"]),
                int(payment["vat"]),
            ),
            "item_name": payment.get("item_name") or "",
            "quantity": int(meta.get("quantity", 1)),
            "created_at": payment["created_at"],
            "approved_at": now_ts,
        }
        if sid is not None:
            res["sid"] = sid
        return res

    def cancel(self, req: KakaoCancelRequest) -> dict[str, Any]:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE provider = 'kakaopay' AND payment_key = ?",
                (req.tid,),
            ).fetchone()
            if row is None:
                raise DomainError(
                    code="TID_NOT_FOUND",
                    message=f"결제 TID를 찾을 수 없습니다: {req.tid}",
                    status_code=404,
                )
            payment = dict(row)
            meta = loads_json(payment.get("metadata_json"))
            status = str(payment["status"])
            if status == "CANCEL_PAYMENT":
                raise DomainError(
                    code="ALREADY_CANCELED_PAYMENT",
                    message="이미 전액 취소된 결제입니다.",
                    status_code=400,
                )
            if status not in {"SUCCESS_PAYMENT", "PART_CANCEL_PAYMENT"}:
                raise DomainError(
                    code="NOT_CANCELABLE_PAYMENT",
                    message=f"승인되지 않은 결제는 취소할 수 없습니다 (현재 상태: {status}).",
                    status_code=400,
                )

            transition = evaluate_cancel(
                total_amount=int(payment["total_amount"]),
                balance_amount=int(payment["balance_amount"]),
                canceled_amount=int(payment["canceled_amount"]),
                remaining_tax_free_amount=int(payment["tax_free_amount"]),
                requested_cancel_amount=req.cancel_amount,
                requested_tax_free_amount=req.cancel_tax_free_amount,
                exceed_code="EXCEED_CANCEL_AMOUNT",
                invalid_amount_code="INVALID_CANCEL_AMOUNT",
                already_canceled_code="ALREADY_CANCELED_PAYMENT",
            )

            new_status = "CANCEL_PAYMENT" if transition.is_full_cancel else "PART_CANCEL_PAYMENT"
            now_ts = now_kst_iso()
            aid = f"A{uuid.uuid4().hex[:19].upper()}"

            insert_cancel(
                conn,
                cancel_id=aid,
                payment_id=str(payment["id"]),
                provider="kakaopay",
                transition=transition,
                cancel_reason=req.payload or "사용자 취소",
                canceled_at=now_ts,
                status="DONE",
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
            cancels = conn.execute(
                "SELECT * FROM cancels WHERE payment_id = ? ORDER BY canceled_at ASC",
                (payment["id"],),
            ).fetchall()
            canceled_tf_sum = sum(int(c["tax_free_amount"]) for c in cancels)
            canceled_vat_sum = sum(int(c["vat_amount"]) for c in cancels)

        orig_tf = int(meta.get("original_tax_free", payment["tax_free_amount"]))
        orig_vat = int(meta.get("original_vat", payment["vat"]))
        return {
            "aid": aid,
            "tid": req.tid,
            "cid": req.cid,
            "status": new_status,
            "partner_order_id": payment["order_id"],
            "partner_user_id": payment.get("customer_key") or meta.get("partner_user_id", ""),
            "payment_method_type": str(payment.get("method") or "MONEY"),
            "amount": amount_obj(int(payment["total_amount"]), orig_tf, orig_vat),
            "approved_cancel_amount": amount_obj(
                transition.cancel_amount,
                transition.cancel_tax_free_amount,
                transition.cancel_vat_amount,
            ),
            "canceled_amount": amount_obj(
                transition.new_canceled_amount,
                canceled_tf_sum,
                canceled_vat_sum,
            ),
            "cancel_available_amount": amount_obj(
                transition.new_balance_amount,
                transition.new_tax_free_amount,
                transition.new_vat,
            ),
            "item_name": payment.get("item_name") or "",
            "quantity": int(meta.get("quantity", 1)),
            "created_at": payment["created_at"],
            "approved_at": payment["approved_at"],
            "canceled_at": now_ts,
        }

    def order(self, req: KakaoOrderRequest) -> dict[str, Any]:
        row = self._db.fetchone(
            "SELECT * FROM payments WHERE provider = 'kakaopay' AND payment_key = ?",
            (req.tid,),
        )
        if row is None:
            raise DomainError(
                code="TID_NOT_FOUND",
                message=f"결제 TID를 찾을 수 없습니다: {req.tid}",
                status_code=404,
            )
        cancels = fetch_cancels_for_payment(self._db, str(row["id"]))
        meta = loads_json(row.get("metadata_json"))
        orig_tf = int(meta.get("original_tax_free", row["tax_free_amount"]))
        orig_vat = int(meta.get("original_vat", row["vat"]))
        canceled_tf_sum = sum(int(c["tax_free_amount"]) for c in cancels)
        canceled_vat_sum = sum(int(c["vat_amount"]) for c in cancels)

        return {
            "tid": row["payment_key"],
            "cid": row["cid"],
            "status": row["status"],
            "partner_order_id": row["order_id"],
            "partner_user_id": row.get("customer_key") or meta.get("partner_user_id", ""),
            "payment_method_type": str(row.get("method") or "MONEY"),
            "item_name": row.get("item_name") or "",
            "quantity": int(meta.get("quantity", 1)),
            "amount": amount_obj(int(row["total_amount"]), orig_tf, orig_vat),
            "canceled_amount": amount_obj(
                int(row["canceled_amount"]), canceled_tf_sum, canceled_vat_sum
            ),
            "cancel_available_amount": amount_obj(
                int(row["balance_amount"]), int(row["tax_free_amount"]), int(row["vat"])
            ),
            "created_at": row["created_at"],
            "approved_at": row["approved_at"],
            "canceled_at": cancels[-1]["canceled_at"] if cancels else None,
            "payment_action_details": build_action_details(row, cancels, meta),
        }

    def subscription(self, req: KakaoSubscriptionRequest) -> dict[str, Any]:
        breakdown = compute_amounts(req.total_amount, req.tax_free_amount)
        internal_id = f"pay_{uuid.uuid4().hex[:16]}"
        tid = f"T{uuid.uuid4().hex[:19].upper()}"
        aid = f"A{uuid.uuid4().hex[:19].upper()}"
        now_ts = now_kst_iso()
        meta = {
            "partner_user_id": req.partner_user_id,
            "quantity": req.quantity,
            "approve_aid": aid,
            "original_tax_free": breakdown.tax_free_amount,
            "original_vat": breakdown.vat,
        }

        with self._db.transaction() as conn:
            bk_row = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'kakaopay' AND billing_key = ?",
                (req.sid,),
            ).fetchone()
            if bk_row is None:
                raise DomainError(
                    code="INVALID_SID",
                    message=f"등록되지 않은 정기결제 SID입니다: {req.sid}",
                    status_code=404,
                )
            bk = dict(bk_row)
            bk_meta = loads_json(bk.get("metadata_json"))
            if bk_meta.get("cid") and bk_meta["cid"] != req.cid:
                raise DomainError(
                    code="INVALID_CID",
                    message="요청한 cid가 SID 발급 시점의 cid와 일치하지 않습니다.",
                    status_code=400,
                )
            if str(bk["status"]).upper() != "ACTIVE":
                raise DomainError(
                    code="INACTIVE_SID",
                    message="비활성화된 정기결제 SID로는 결제할 수 없습니다.",
                    status_code=400,
                )
            if bk.get("customer_key") and bk["customer_key"] != req.partner_user_id:
                raise DomainError(
                    code="INVALID_PARTNER_USER_ID",
                    message="SID 소유자(partner_user_id)가 일치하지 않습니다.",
                    status_code=400,
                )

            insert_payment(
                conn,
                internal_id=internal_id,
                provider="kakaopay",
                payment_key=tid,
                order_id=req.partner_order_id,
                status="SUCCESS_PAYMENT",
                breakdown=breakdown,
                method="CARD",
                customer_key=req.partner_user_id,
                billing_key=req.sid,
                pg_token_used=True,
                cid=req.cid,
                sid=req.sid,
                item_name=req.item_name,
                metadata=meta,
                created_at=now_ts,
                updated_at=now_ts,
                approved_at=now_ts,
            )
            bk_meta["last_approved_at"] = now_ts
            bk_meta["item_name"] = req.item_name
            bk_meta["payment_method_type"] = "CARD"
            conn.execute(
                "UPDATE billing_keys SET metadata_json = ? WHERE id = ?",
                (dumps_json(bk_meta), bk["id"]),
            )

        return {
            "aid": aid,
            "tid": tid,
            "cid": req.cid,
            "sid": req.sid,
            "partner_order_id": req.partner_order_id,
            "partner_user_id": req.partner_user_id,
            "payment_method_type": "CARD",
            "amount": amount_obj(
                breakdown.total_amount, breakdown.tax_free_amount, breakdown.vat
            ),
            "item_name": req.item_name,
            "quantity": req.quantity,
            "created_at": now_ts,
            "approved_at": now_ts,
        }

    def subscription_status(self, req: KakaoSubscriptionManageRequest) -> dict[str, Any]:
        """Query KakaoPay subscription SID status without mutating state."""
        bk = self._db.fetchone(
            "SELECT * FROM billing_keys WHERE provider = 'kakaopay' AND billing_key = ?",
            (req.sid,),
        )
        if bk is None:
            raise DomainError(
                code="INVALID_SID",
                message=f"등록되지 않은 정기결제 SID입니다: {req.sid}",
                status_code=404,
            )
        meta = loads_json(bk.get("metadata_json"))
        if meta.get("cid") and meta["cid"] != req.cid:
            raise DomainError(
                code="INVALID_CID",
                message="요청한 cid가 SID 발급 시점의 cid와 일치하지 않습니다.",
                status_code=400,
            )
        status = str(bk["status"]).upper()
        return {
            "available": status == "ACTIVE",
            "cid": str(meta.get("cid") or req.cid),
            "sid": str(bk["billing_key"]),
            "status": status,
            "payment_method_type": str(meta.get("payment_method_type") or "MONEY"),
            "item_name": str(meta.get("item_name") or ""),
            "created_at": bk["created_at"],
            "last_approved_at": meta.get("last_approved_at"),
            "inactivated_at": meta.get("inactivated_at"),
            "use_point_status": str(meta.get("use_point_status") or "INACTIVE"),
        }

    def subscription_inactive(self, req: KakaoSubscriptionManageRequest) -> dict[str, Any]:
        """Deactivate a KakaoPay subscription SID so future charges are rejected."""
        now_ts = now_kst_iso()
        with self._db.transaction() as conn:
            bk_row = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'kakaopay' AND billing_key = ?",
                (req.sid,),
            ).fetchone()
            if bk_row is None:
                raise DomainError(
                    code="INVALID_SID",
                    message=f"등록되지 않은 정기결제 SID입니다: {req.sid}",
                    status_code=404,
                )
            bk = dict(bk_row)
            meta = loads_json(bk.get("metadata_json"))
            if meta.get("cid") and meta["cid"] != req.cid:
                raise DomainError(
                    code="INVALID_CID",
                    message="요청한 cid가 SID 발급 시점의 cid와 일치하지 않습니다.",
                    status_code=400,
                )
            if str(bk["status"]).upper() != "ACTIVE":
                raise DomainError(
                    code="ALREADY_INACTIVE_SID",
                    message="이미 비활성화된 정기결제 SID입니다.",
                    status_code=400,
                )
            meta["inactivated_at"] = now_ts
            conn.execute(
                "UPDATE billing_keys SET status = 'INACTIVE', metadata_json = ? WHERE id = ?",
                (dumps_json(meta), bk["id"]),
            )
        return {
            "cid": str(meta.get("cid") or req.cid),
            "sid": str(bk["billing_key"]),
            "status": "INACTIVE",
            "created_at": bk["created_at"],
            "last_approved_at": meta.get("last_approved_at"),
            "inactivated_at": now_ts,
        }
