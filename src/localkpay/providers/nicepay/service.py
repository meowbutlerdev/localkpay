"""NicePayments REST API v1 stateful service."""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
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
from localkpay.providers.nicepay.schemas import (
    VBANK_BANKS,
    NicePayApproveRequest,
    NicePayCancelRequest,
    NicePaySubscribeExpireRequest,
    NicePaySubscribeIssueRequest,
    NicePaySubscribePayRequest,
    NicePaySubscribeRegistRequest,
    format_nicepay_billing_expire,
    format_nicepay_billing_issue,
    format_nicepay_payment,
)


def _mask_card_number(card_no: str | None) -> str:
    digits = "".join(ch for ch in (card_no or "") if ch.isdigit())
    if len(digits) >= 10:
        return f"{digits[:6]}{'*' * max(len(digits) - 10, 4)}{digits[-4:]}"
    return "536112******1234"


def _default_vbank_exp_date() -> str:
    exp = (datetime.now(KST) + timedelta(days=1)).replace(
        hour=23, minute=59, second=59, microsecond=0
    )
    return exp.isoformat()


def build_nicepay_vbank_info(
    *,
    vbank_code: str | None = None,
    vbank_name: str | None = None,
    vbank_holder: str | None = None,
    vbank_exp_date: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic NicePayments v1 virtual account object."""
    code = (vbank_code or "088").strip() or "088"
    name = (vbank_name or VBANK_BANKS.get(code) or "신한은행").strip()
    number = f"110{uuid.uuid4().int % 10**11:011d}"
    return {
        "vbankCode": code,
        "vbankName": name,
        "vbankNumber": number,
        "vbankExpDate": vbank_exp_date or _default_vbank_exp_date(),
        "vbankHolder": vbank_holder or "테스트구매자",
    }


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

    def _verify_sign_data(
        self,
        *,
        parts: list[str],
        edi_date: str | None,
        sign_data: str | None,
    ) -> None:
        """Verify optional signData (`hex(sha256(... + ediDate + secretKey))`) when provided."""
        if sign_data is None:
            return
        if not edi_date:
            raise DomainError(
                code="U312",
                message="signData 검증을 위해 ediDate가 필요합니다.",
                status_code=400,
            )
        payload = "".join([*parts, edi_date, self._config.nicepay_secret_key]).encode("utf-8")
        expected = hashlib.sha256(payload).hexdigest()
        if not hmac.compare_digest(
            sign_data.strip().lower().encode("utf-8"),
            expected.lower().encode("utf-8"),
        ):
            raise DomainError(
                code="U312",
                message="SIGN DATA 검증에 실패하였습니다.",
                status_code=400,
            )

    def _find_billing_by_tid(
        self, tid: str, conn: sqlite3.Connection | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if conn is not None:
            raw_rows = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'nicepay' ORDER BY created_at ASC"
            ).fetchall()
            rows = [dict(r) for r in raw_rows]
        else:
            rows = self._db.fetchall(
                "SELECT * FROM billing_keys WHERE provider = 'nicepay' ORDER BY created_at ASC"
            )
        for row in rows:
            meta = loads_json(row.get("metadata_json"))
            if meta.get("tid") == tid:
                return row, meta
        return None

    def approve_payment(
        self, tid: str, req: NicePayApproveRequest
    ) -> dict[str, Any]:
        self._verify_sign_data(
            parts=[tid, str(req.amount)],
            edi_date=req.ediDate,
            sign_data=req.signData,
        )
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
                effective_method = (req.payMethod or str(ex.get("method") or "card")).lower()
                if effective_method == "vbank":
                    if "vbank" in meta and meta.get("vbank_issued"):
                        raise DomainError(
                            code="2201",
                            message="이미 가상계좌가 채번된 거래입니다.",
                            status_code=400,
                        )
                    meta["edi_date"] = edi_date
                    meta["vbank"] = meta.get("vbank") or build_nicepay_vbank_info(
                        vbank_code=req.vbankCode,
                        vbank_name=req.vbankName,
                        vbank_holder=req.vbankHolder,
                        vbank_exp_date=req.vbankExpDate,
                    )
                    meta["vbank_issued"] = True
                    conn.execute(
                        """
                        UPDATE payments
                        SET method = 'vbank', status = 'ready', updated_at = ?, metadata_json = ?
                        WHERE id = ?
                        """,
                        (now_ts, dumps_json(meta), ex["id"]),
                    )
                else:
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
            effective_method = (req.payMethod or "card").lower()
            new_meta: dict[str, Any] = {"edi_date": edi_date}
            if effective_method == "vbank":
                new_meta["vbank"] = build_nicepay_vbank_info(
                    vbank_code=req.vbankCode,
                    vbank_name=req.vbankName,
                    vbank_holder=req.vbankHolder,
                    vbank_exp_date=req.vbankExpDate,
                )
                new_meta["vbank_issued"] = True
                target_status = "ready"
                approved_at: str | None = None
            else:
                new_meta["approve_no"] = approve_no
                target_status = "paid"
                approved_at = now_ts

            created = insert_payment(
                conn,
                internal_id=internal_id,
                provider="nicepay",
                payment_key=tid,
                order_id=order_id,
                status=target_status,
                breakdown=breakdown,
                method=effective_method,
                item_name=req.goodsName,
                metadata=new_meta,
                created_at=now_ts,
                updated_at=now_ts,
                approved_at=approved_at,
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
        self._verify_sign_data(
            parts=[tid],
            edi_date=req.ediDate,
            sign_data=req.signData,
        )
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

            cancel_meta: dict[str, Any] = {"orderId": req.orderId}
            if req.refundAccount:
                cancel_meta["refundAccount"] = req.refundAccount
            if req.refundBankCode:
                cancel_meta["refundBankCode"] = req.refundBankCode
            if req.refundHolder:
                cancel_meta["refundHolder"] = req.refundHolder

            insert_cancel(
                conn,
                cancel_id=cancel_tid,
                payment_id=str(payment["id"]),
                provider="nicepay",
                transition=transition,
                cancel_reason=req.reason,
                canceled_at=now_ts,
                status="cancelled",
                metadata=cancel_meta,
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

    def regist_billing_key(self, req: NicePaySubscribeRegistRequest) -> dict[str, Any]:
        """Issue a NicePayments v1 billing key (BID) via key-in /v1/subscribe/regist."""
        self._verify_sign_data(
            parts=[req.orderId],
            edi_date=req.ediDate,
            sign_data=req.signData,
        )
        now_ts = now_kst_iso()
        bid = f"BID_{uuid.uuid4().hex[:20].upper()}"
        tid = f"NPBK{uuid.uuid4().hex[:20].upper()}"
        internal_id = f"bk_{uuid.uuid4().hex[:14]}"
        card_num = _mask_card_number(req.cardNo)
        meta: dict[str, Any] = {
            "tid": tid,
            "orderId": req.orderId,
            "authDate": now_ts,
            "cardCode": "06",
            "cardName": "신한",
            "issueStatus": "issued",
            "buyerName": req.buyerName,
            "buyerEmail": req.buyerEmail,
            "buyerTel": req.buyerTel,
        }

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO billing_keys (
                    id, provider, billing_key, customer_key, card_number,
                    status, metadata_json, created_at
                ) VALUES (?, 'nicepay', ?, ?, ?, 'ACTIVE', ?, ?)
                """,
                (
                    internal_id,
                    bid,
                    req.mallUserId,
                    card_num,
                    dumps_json(meta),
                    now_ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM billing_keys WHERE id = ?", (internal_id,)
            ).fetchone()
            assert row is not None
            return format_nicepay_billing_issue(dict(row), meta)

    def issue_billing_key(
        self, tid: str, req: NicePaySubscribeIssueRequest
    ) -> dict[str, Any]:
        """Confirm a 2TR billing auth TID and issue a BID via POST /v1/subscribe/{tid}/issue."""
        cleaned_tid = tid.strip()
        if not cleaned_tid:
            raise DomainError(
                code="U120",
                message="TID가 유효하지 않습니다.",
                status_code=400,
            )
        if req.amount != 0:
            raise DomainError(
                code="U502",
                message="요청 금액이 올바르지 않습니다. 빌키확정은 amount=0만 허용됩니다.",
                status_code=400,
            )
        self._verify_sign_data(
            parts=[cleaned_tid, str(req.amount)],
            edi_date=req.ediDate,
            sign_data=req.signData,
        )

        now_ts = now_kst_iso()
        bid = f"BID_{uuid.uuid4().hex[:20].upper()}"
        internal_id = f"bk_{uuid.uuid4().hex[:14]}"
        order_id = req.orderId or f"np_bill_{uuid.uuid4().hex[:10]}"
        meta = {
            "tid": cleaned_tid,
            "orderId": order_id,
            "authDate": now_ts,
            "cardCode": "06",
            "cardName": "신한",
            "issueStatus": "issued",
        }

        with self._db.transaction() as conn:
            # Idempotent: calling /v1/subscribe/{tid}/issue again returns the initial response.
            existing = self._find_billing_by_tid(cleaned_tid, conn=conn)
            if existing is not None:
                row, existing_meta = existing
                return format_nicepay_billing_issue(row, existing_meta)

            conn.execute(
                """
                INSERT INTO billing_keys (
                    id, provider, billing_key, customer_key, card_number,
                    status, metadata_json, created_at
                ) VALUES (?, 'nicepay', ?, ?, ?, 'ACTIVE', ?, ?)
                """,
                (
                    internal_id,
                    bid,
                    req.mallUserId,
                    "536112******1234",
                    dumps_json(meta),
                    now_ts,
                ),
            )
            created = conn.execute(
                "SELECT * FROM billing_keys WHERE id = ?", (internal_id,)
            ).fetchone()
            assert created is not None
            return format_nicepay_billing_issue(dict(created), meta)

    def get_billing_issue(self, tid: str) -> dict[str, Any]:
        """Inspect 2TR billing issue result without mutating state."""
        existing = self._find_billing_by_tid(tid.strip())
        if existing is None:
            raise DomainError(
                code="U162",
                message="빌키 발급을 요청하기 전입니다.",
                status_code=404,
            )
        row, meta = existing
        return format_nicepay_billing_issue(row, meta)

    def approve_billing(
        self, bid: str, req: NicePaySubscribePayRequest
    ) -> dict[str, Any]:
        """Charge a registered NicePayments v1 billing key (BID)."""
        self._verify_sign_data(
            parts=[req.orderId, bid],
            edi_date=req.ediDate,
            sign_data=req.signData,
        )
        breakdown = compute_amounts(req.amount, req.taxFreeAmt)
        now_ts = now_kst_iso()
        edi_date = req.ediDate or now_ts
        approve_no = f"{uuid.uuid4().int % 10**8:08d}"
        tid = f"NPBL{uuid.uuid4().hex[:20].upper()}"
        internal_id = f"pay_{uuid.uuid4().hex[:16]}"

        with self._db.transaction() as conn:
            bk_row = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'nicepay' AND billing_key = ?",
                (bid,),
            ).fetchone()
            if bk_row is None:
                raise DomainError(
                    code="2301",
                    message=f"등록되지 않은 빌키입니다: {bid}",
                    status_code=404,
                )
            bk = dict(bk_row)
            if str(bk["status"]).upper() != "ACTIVE":
                raise DomainError(
                    code="2302",
                    message="만료되거나 삭제된 빌키로는 결제할 수 없습니다.",
                    status_code=400,
                )

            dup_order = conn.execute(
                "SELECT id FROM payments WHERE provider = 'nicepay' AND order_id = ?",
                (req.orderId,),
            ).fetchone()
            if dup_order is not None:
                raise DomainError(
                    code="2201",
                    message="이미 결제된 orderId입니다.",
                    status_code=400,
                )

            bk_meta = loads_json(bk.get("metadata_json"))
            card_code = str(bk_meta.get("cardCode") or "06")
            card_name = str(bk_meta.get("cardName") or "신한")
            card_quota_int = int(req.cardQuota) if str(req.cardQuota).isdigit() else 0
            meta: dict[str, Any] = {
                "edi_date": edi_date,
                "approve_no": approve_no,
                "bid": bid,
                "buyerName": req.buyerName,
                "buyerTel": req.buyerTel,
                "buyerEmail": req.buyerEmail,
                "mallReserved": req.mallReserved,
                "mallUserId": bk.get("customer_key"),
                "card": {
                    "cardCode": card_code,
                    "cardName": card_name,
                    "cardNum": str(bk.get("card_number") or "536112******1234"),
                    "cardQuota": card_quota_int,
                    "isInterestFree": bool(req.useShopInterest),
                    "cardType": "credit",
                    "canPartCancel": True,
                    "acquCardCode": card_code,
                    "acquCardName": card_name,
                },
            }

            created = insert_payment(
                conn,
                internal_id=internal_id,
                provider="nicepay",
                payment_key=tid,
                order_id=req.orderId,
                status="paid",
                breakdown=breakdown,
                method="card",
                customer_key=bk.get("customer_key"),
                billing_key=bid,
                item_name=req.goodsName,
                metadata=meta,
                created_at=now_ts,
                updated_at=now_ts,
                approved_at=now_ts,
            )
            return self._load_formatted(created)

    def expire_billing_key(
        self, bid: str, req: NicePaySubscribeExpireRequest
    ) -> dict[str, Any]:
        """Expire (delete) a registered NicePayments v1 billing key (BID)."""
        self._verify_sign_data(
            parts=[req.orderId, bid],
            edi_date=req.ediDate,
            sign_data=req.signData,
        )
        now_ts = now_kst_iso()
        expire_tid = f"NPEX{uuid.uuid4().hex[:20].upper()}"

        with self._db.transaction() as conn:
            bk_row = conn.execute(
                "SELECT * FROM billing_keys WHERE provider = 'nicepay' AND billing_key = ?",
                (bid,),
            ).fetchone()
            if bk_row is None:
                raise DomainError(
                    code="2301",
                    message=f"등록되지 않은 빌키입니다: {bid}",
                    status_code=404,
                )
            bk = dict(bk_row)
            if str(bk["status"]).upper() != "ACTIVE":
                raise DomainError(
                    code="2302",
                    message="이미 만료(삭제)된 빌키입니다.",
                    status_code=400,
                )
            meta = loads_json(bk.get("metadata_json"))
            meta["expiredAt"] = now_ts
            meta["expireOrderId"] = req.orderId
            meta["expireTid"] = expire_tid
            conn.execute(
                "UPDATE billing_keys SET status = 'EXPIRED', metadata_json = ? WHERE id = ?",
                (dumps_json(meta), bk["id"]),
            )
            return format_nicepay_billing_expire(
                tid=expire_tid,
                order_id=req.orderId,
                bid=bid,
                auth_date=now_ts,
            )
