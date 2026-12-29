"""Control plane endpoints under /_sandbox/*."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from localkpay.chaos.engine import ChaosEngine
from localkpay.chaos.models import FaultRule, FaultRuleCreate
from localkpay.core.db import Database, loads_json, now_kst_iso, now_utc_iso
from localkpay.core.models import ProviderName, compute_amounts
from localkpay.core.repository import fetch_cancels_for_payment, insert_payment
from localkpay.providers.nicepay.service import build_nicepay_vbank_info
from localkpay.webhooks.signer import (
    verify_nicepay_webhook,
    verify_portone_webhook,
    verify_toss_webhook,
)

router = APIRouter(prefix="/_sandbox", tags=["sandbox-admin"])


class SeedRequest(BaseModel):
    """Request payload for POST /_sandbox/seed."""

    provider: ProviderName
    amount: int = Field(..., gt=0)
    tax_free_amount: int = Field(default=0, ge=0)
    order_id: str | None = None
    payment_key: str | None = None
    status: str = Field(default="READY")
    method: str = Field(default="CARD")
    customer_key: str | None = None
    item_name: str = Field(default="localkpay 테스트 상품")
    cid: str | None = None
    with_pg_token: bool = Field(default=False)


class WebhookTriggerRequest(BaseModel):
    """Request payload for POST /_sandbox/webhooks/trigger."""

    provider: Literal["toss", "portone", "nicepay"]
    event: str
    id: str
    url: str | None = None
    repeat: int = Field(default=1, ge=1, le=20)
    out_of_order: bool = Field(default=False)
    corrupt_signature: bool = Field(default=False)
    stale_timestamp_sec: int = Field(default=0, ge=0)
    rotate_secret: bool = Field(default=False)


class WebhookVerifyRequest(BaseModel):
    """Request payload for POST /_sandbox/webhooks/verify."""

    provider: Literal["toss", "portone", "nicepay"]
    headers: dict[str, str]
    body: str
    secret: str | None = None
    max_age_sec: int = Field(default=300, ge=0)


class WebhookReplayRequest(BaseModel):
    """Request payload for POST /_sandbox/webhooks/deliveries/{delivery_id}/replay."""

    url: str | None = None
    resign: bool = Field(default=True)


class WebhookConfigUpdate(BaseModel):
    """Request payload for PATCH /_sandbox/webhooks/config."""

    webhook_url: str | None = None
    auto_webhook: bool | None = None


def _get_db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


def _get_chaos(request: Request) -> ChaosEngine:
    chaos: ChaosEngine = request.app.state.chaos
    return chaos


@router.delete("/reset")
def reset_sandbox(request: Request) -> dict[str, Any]:
    """Reset all payments, cancels, idempotency records, faults, and webhook deliveries."""
    db = _get_db(request)
    db.reset()
    return {"ok": True, "message": "Sandbox state reset complete."}


@router.get("/state")
def get_state(request: Request, provider: str | None = None) -> dict[str, Any]:
    """Return current payments, active fault rules, billing keys, and webhook config."""
    db = _get_db(request)
    chaos = _get_chaos(request)
    config = request.app.state.config

    if provider:
        payments_rows = db.fetchall(
            "SELECT * FROM payments WHERE provider = ? ORDER BY rowid ASC",
            (provider,),
        )
    else:
        payments_rows = db.fetchall("SELECT * FROM payments ORDER BY rowid ASC")

    payments: list[dict[str, Any]] = []
    for row in payments_rows:
        cancels = fetch_cancels_for_payment(db, str(row["id"]))
        item = dict(row)
        item["metadata"] = loads_json(item.pop("metadata_json", "{}"))
        item["pg_token_used"] = bool(item.get("pg_token_used", 0))
        item["cancels"] = [
            {
                **{k: v for k, v in c.items() if k != "metadata_json"},
                "metadata": loads_json(c.get("metadata_json")),
            }
            for c in cancels
        ]
        payments.append(item)

    billing_keys = db.fetchall("SELECT * FROM billing_keys ORDER BY created_at ASC")
    deliveries_count_row = db.fetchone("SELECT COUNT(*) AS cnt FROM webhook_deliveries")
    deliveries_count = int(deliveries_count_row["cnt"]) if deliveries_count_row else 0
    requests_count_row = db.fetchone("SELECT COUNT(*) AS cnt FROM request_logs")
    requests_count = int(requests_count_row["cnt"]) if requests_count_row else 0
    idempotency_count_row = db.fetchone("SELECT COUNT(*) AS cnt FROM idempotency_records")
    idempotency_count = int(idempotency_count_row["cnt"]) if idempotency_count_row else 0

    return {
        "payments": payments,
        "billing_keys": billing_keys,
        "faults": [f.model_dump() for f in chaos.list_rules()],
        "webhook_config": {
            "webhook_url": config.webhook_url,
            "auto_webhook": config.auto_webhook,
            "deliveries_count": deliveries_count,
        },
        "requests_count": requests_count,
        "idempotency_count": idempotency_count,
    }


@router.post("/seed")
def seed_payment(payload: SeedRequest, request: Request) -> dict[str, Any]:
    """Create a payment directly in a specified state without browser checkout."""
    db = _get_db(request)
    breakdown = compute_amounts(payload.amount, payload.tax_free_amount)

    internal_id = f"pay_{uuid.uuid4().hex[:16]}"
    now_ts = now_kst_iso()
    secret = f"sec_{uuid.uuid4().hex[:24]}"

    order_id = payload.order_id or f"order_{uuid.uuid4().hex[:12]}"
    if payload.provider == "toss":
        payment_key = payload.payment_key or f"tgen_{uuid.uuid4().hex[:20]}"
        status = payload.status.upper()
        approved_at = now_ts if status in {"DONE", "PARTIAL_CANCELED", "CANCELED"} else None
        cid = None
        pg_token = None
    elif payload.provider == "portone":
        payment_key = payload.payment_key or order_id
        order_id = payment_key
        status_map = {"DONE": "PAID", "CANCELED": "CANCELLED"}
        status = status_map.get(payload.status.upper(), payload.status.upper())
        is_paid_portone = status in {"PAID", "PARTIAL_CANCELLED", "CANCELLED"}
        approved_at = now_utc_iso() if is_paid_portone else None
        cid = None
        pg_token = None
    elif payload.provider == "nicepay":
        payment_key = payload.payment_key or f"NPTD{uuid.uuid4().hex[:20].upper()}"
        nice_map = {
            "READY": "ready",
            "DONE": "paid",
            "PAID": "paid",
            "PARTIAL_CANCELED": "partialCancelled",
            "CANCELED": "cancelled",
            "CANCELLED": "cancelled",
        }
        status = nice_map.get(payload.status.upper(), payload.status.lower())
        approved_at = (
            now_ts if status in {"paid", "partialCancelled", "cancelled"} else None
        )
        cid = None
        pg_token = None
    elif payload.provider == "naverpay":
        payment_key = payload.payment_key or f"NPAY_{uuid.uuid4().hex[:16].upper()}"
        np_status_map = {"DONE": "ADMISSION", "PAID": "ADMISSION"}
        status = np_status_map.get(payload.status.upper(), payload.status.upper())
        approved_at = (
            now_ts if status in {"ADMISSION", "PARTIAL_CANCELED", "CANCELED"} else None
        )
        cid = None
        pg_token = payment_key if status == "READY" else None
    else:
        payment_key = payload.payment_key or f"T{uuid.uuid4().hex[:19].upper()}"
        kakao_status_map = {
            "DONE": "SUCCESS_PAYMENT",
            "PAID": "SUCCESS_PAYMENT",
            "CANCELED": "CANCEL_PAYMENT",
            "CANCELLED": "CANCEL_PAYMENT",
            "PARTIAL_CANCELED": "PART_CANCEL_PAYMENT",
        }
        status = kakao_status_map.get(payload.status.upper(), payload.status.upper())
        approved_at = (
            now_kst_iso()
            if status in {"SUCCESS_PAYMENT", "PART_CANCEL_PAYMENT", "CANCEL_PAYMENT"}
            else None
        )
        cid = payload.cid or "TC0ONETIME"
        pg_token = f"pgtok_{uuid.uuid4().hex[:16]}" if payload.with_pg_token else None

    metadata: dict[str, Any] = {
        "store_id": "store-localkpay",
        "transaction_id": f"tx_{uuid.uuid4().hex[:16]}",
    }
    if status == "WAITING_FOR_DEPOSIT":
        metadata["virtualAccount"] = {
            "accountType": "일반",
            "accountNumber": f"110{uuid.uuid4().int % 10**11:011d}",
            "bankCode": "88",
            "customerName": "테스트구매자",
            "dueDate": now_kst_iso(),
            "refundStatus": "NONE",
            "expired": False,
            "settlementStatus": "INCOMPLETED",
            "secret": secret,
        }
    if payload.provider == "nicepay" and payload.method.lower() == "vbank":
        metadata["vbank"] = build_nicepay_vbank_info()
        metadata["vbank_issued"] = True

    is_full_canceled_seed = status in {"CANCELED", "CANCELLED", "cancelled", "CANCEL_PAYMENT"}
    effective_balance = 0 if is_full_canceled_seed else breakdown.balance_amount

    with db.transaction() as conn:
        insert_payment(
            conn,
            internal_id=internal_id,
            provider=payload.provider,
            payment_key=payment_key,
            order_id=order_id,
            status=status,
            breakdown=breakdown,
            secret=secret,
            method=payload.method,
            customer_key=payload.customer_key,
            pg_token=pg_token,
            cid=cid,
            item_name=payload.item_name,
            metadata=metadata,
            created_at=now_ts,
            updated_at=now_ts,
            approved_at=approved_at,
        )
        if is_full_canceled_seed:
            conn.execute(
                """
                UPDATE payments
                SET balance_amount = 0, canceled_amount = ?, supplied_amount = 0,
                    vat = 0, tax_free_amount = 0
                WHERE id = ?
                """,
                (breakdown.total_amount, internal_id),
            )

    return {
        "ok": True,
        "id": internal_id,
        "provider": payload.provider,
        "payment_key": payment_key,
        "order_id": order_id,
        "status": status,
        "total_amount": breakdown.total_amount,
        "balance_amount": effective_balance,
        "secret": secret,
        "pg_token": pg_token,
        "cid": cid,
    }


@router.post("/faults", response_model=FaultRule)
def add_fault(payload: FaultRuleCreate, request: Request) -> FaultRule:
    """Register a chaos fault rule."""
    chaos = _get_chaos(request)
    return chaos.add_rule(payload)


@router.get("/faults", response_model=list[FaultRule])
def list_faults(request: Request) -> list[FaultRule]:
    """List all active chaos fault rules."""
    chaos = _get_chaos(request)
    return chaos.list_rules()


@router.delete("/faults")
def clear_faults(request: Request) -> dict[str, Any]:
    """Remove all active chaos fault rules."""
    chaos = _get_chaos(request)
    deleted = chaos.clear_rules()
    return {"ok": True, "deleted": deleted}


def _verify_delivery_signature(
    config: Any,
    *,
    provider: str,
    raw_body: str,
    headers: dict[str, str],
    created_at: Any,
) -> dict[str, Any]:
    delivery_epoch: float | None = None
    if isinstance(created_at, str) and created_at:
        try:
            dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            delivery_epoch = dt.timestamp()
        except ValueError:
            delivery_epoch = None
    if provider == "toss":
        vr = verify_toss_webhook(
            raw_body=raw_body,
            headers=headers,
            secret=config.webhook_secret,
            max_age_sec=300,
            now_epoch=delivery_epoch,
        )
    elif provider == "nicepay":
        vr = verify_nicepay_webhook(
            raw_body=raw_body,
            secret_key=config.nicepay_secret_key,
        )
    else:
        vr = verify_portone_webhook(
            raw_body=raw_body,
            headers=headers,
            secret=config.webhook_secret,
            max_age_sec=300,
            now_epoch=delivery_epoch,
        )
    return {
        "valid": vr.valid,
        "reason": vr.reason,
        "matched_signature": vr.matched_signature,
    }


@router.get("/webhooks/deliveries")
def list_webhook_deliveries(
    request: Request, provider: str | None = None
) -> list[dict[str, Any]]:
    """List recorded webhook delivery attempts with real HMAC-SHA256 verification status."""
    db = _get_db(request)
    config = request.app.state.config
    if provider:
        rows = db.fetchall(
            "SELECT * FROM webhook_deliveries WHERE provider = ? ORDER BY rowid ASC",
            (provider,),
        )
    else:
        rows = db.fetchall("SELECT * FROM webhook_deliveries ORDER BY rowid ASC")
    result: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        headers_raw = loads_json(item.pop("request_headers_json", "{}"))
        headers = {str(k): str(v) for k, v in headers_raw.items()}
        item["request_headers"] = headers
        item["success"] = bool(item.get("success", 0))
        item["signature_verification"] = _verify_delivery_signature(
            config,
            provider=str(item.get("provider") or ""),
            raw_body=str(item.get("request_body") or ""),
            headers=headers,
            created_at=item.get("created_at"),
        )
        result.append(item)
    return result


@router.post("/webhooks/deliveries/{delivery_id}/replay")
async def replay_webhook_delivery(
    delivery_id: str,
    request: Request,
    payload: WebhookReplayRequest | None = None,
) -> dict[str, Any]:
    """Replay a single recorded webhook delivery by its delivery ID."""
    dispatcher = getattr(request.app.state, "webhook_dispatcher", None)
    if dispatcher is None:
        raise HTTPException(status_code=501, detail="Webhook dispatcher not initialized.")
    req = payload or WebhookReplayRequest()
    delivery = await dispatcher.replay(
        delivery_id,
        target_url=req.url,
        resign=req.resign,
    )
    delivery["signature_verification"] = _verify_delivery_signature(
        request.app.state.config,
        provider=str(delivery.get("provider") or ""),
        raw_body=str(delivery.get("request_body") or ""),
        headers=delivery.get("request_headers") or {},
        created_at=delivery.get("created_at"),
    )
    return {
        "ok": True,
        "replayed_from": delivery_id,
        "resigned": req.resign,
        "delivery": delivery,
    }


@router.post("/webhooks/verify")
def verify_webhook_endpoint(
    payload: WebhookVerifyRequest, request: Request
) -> dict[str, Any]:
    """Verify a webhook's HMAC-SHA256 / SHA-256 signature using real byte operations."""
    if payload.provider == "toss":
        secret = payload.secret or request.app.state.config.webhook_secret
        vr = verify_toss_webhook(
            raw_body=payload.body,
            headers=payload.headers,
            secret=secret,
            max_age_sec=payload.max_age_sec,
        )
    elif payload.provider == "nicepay":
        secret = payload.secret or request.app.state.config.nicepay_secret_key
        vr = verify_nicepay_webhook(
            raw_body=payload.body,
            secret_key=secret,
        )
    else:
        secret = payload.secret or request.app.state.config.webhook_secret
        vr = verify_portone_webhook(
            raw_body=payload.body,
            headers=payload.headers,
            secret=secret,
            max_age_sec=payload.max_age_sec,
        )
    return {
        "provider": payload.provider,
        "valid": vr.valid,
        "reason": vr.reason,
        "matched_signature": vr.matched_signature,
    }


@router.patch("/webhooks/config")
def update_webhook_config(
    payload: WebhookConfigUpdate, request: Request
) -> dict[str, Any]:
    """Update default webhook_url and auto_webhook settings at runtime."""
    cfg = request.app.state.config
    if "webhook_url" in payload.model_fields_set:
        cleaned = (payload.webhook_url or "").strip()
        cfg.webhook_url = cleaned or None
    if payload.auto_webhook is not None:
        cfg.auto_webhook = payload.auto_webhook
    return {
        "ok": True,
        "webhook_url": cfg.webhook_url,
        "auto_webhook": cfg.auto_webhook,
    }


@router.post("/echo-webhook", include_in_schema=False)
async def echo_webhook(request: Request) -> dict[str, Any]:
    """Built-in local webhook receiver for quick local webhook testing."""
    raw = await request.body()
    return {"ok": True, "received": True, "bytes": len(raw)}


@router.post("/webhooks/trigger")
async def trigger_webhook(
    payload: WebhookTriggerRequest, request: Request
) -> dict[str, Any]:
    """Trigger one or more webhook deliveries with optional chaos options."""
    dispatcher = getattr(request.app.state, "webhook_dispatcher", None)
    if dispatcher is None:
        raise HTTPException(status_code=501, detail="Webhook dispatcher not initialized.")
    deliveries = await dispatcher.trigger(
        provider=payload.provider,
        event=payload.event,
        payment_ref=payload.id,
        target_url=payload.url,
        repeat=payload.repeat,
        out_of_order=payload.out_of_order,
        corrupt_signature=payload.corrupt_signature,
        stale_timestamp_sec=payload.stale_timestamp_sec,
        rotate_secret=payload.rotate_secret,
    )
    return {"ok": True, "deliveries": deliveries}


@router.get("/requests")
def list_request_logs(
    request: Request,
    provider: str | None = None,
    idempotency_key: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[dict[str, Any]]:
    """List recorded PG API requests with headers, payloads, chaos mode, and idempotency status."""
    db = _get_db(request)
    clauses: list[str] = []
    params: list[Any] = []
    if provider:
        clauses.append("provider = ?")
        params.append(provider)
    if idempotency_key:
        clauses.append("idempotency_key = ?")
        params.append(idempotency_key)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    rows = db.fetchall(
        f"SELECT * FROM request_logs {where_sql} ORDER BY rowid DESC LIMIT ?",
        tuple(params),
    )
    result: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        req_hdrs = loads_json(item.pop("request_headers_json", "{}"))
        resp_hdrs = loads_json(item.pop("response_headers_json", "{}"))
        item["request_headers"] = {str(k): str(v) for k, v in req_hdrs.items()}
        item["response_headers"] = {str(k): str(v) for k, v in resp_hdrs.items()}
        result.append(item)
    return result


@router.get("/idempotency")
def list_idempotency_records(
    request: Request,
    provider: str | None = None,
    idempotency_key: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[dict[str, Any]]:
    """List recorded Idempotency-Key history with request headers, replay, and conflict counts."""
    store = request.app.state.idempotency
    records: list[dict[str, Any]] = store.list_records(
        provider=provider,
        idempotency_key=idempotency_key,
        limit=limit,
    )
    return records
