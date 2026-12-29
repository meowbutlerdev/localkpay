"""Control plane endpoints under /_sandbox/*."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from localkpay.chaos.engine import ChaosEngine
from localkpay.chaos.models import FaultRule, FaultRuleCreate
from localkpay.core.db import Database, loads_json
from localkpay.core.models import validate_webhook_url
from localkpay.core.repository import fetch_all_cancels_grouped
from localkpay.scenarios import (
    MAX_STALE_TIMESTAMP_SEC,
    ScenarioDefinition,
    SeedRequest,
    apply_scenario,
    get_builtin_preset,
    list_builtin_presets,
    seed_payment_record,
)
from localkpay.webhooks.signer import (
    verify_nicepay_webhook,
    verify_portone_webhook,
    verify_toss_webhook,
)

router = APIRouter(prefix="/_sandbox", tags=["sandbox-admin"])


class WebhookTriggerRequest(BaseModel):
    """Request payload for POST /_sandbox/webhooks/trigger."""

    provider: Literal["toss", "portone", "nicepay"]
    event: str
    id: str
    url: str | None = None
    repeat: int = Field(default=1, ge=1, le=20)
    out_of_order: bool = Field(default=False)
    corrupt_signature: bool = Field(default=False)
    stale_timestamp_sec: int = Field(default=0, ge=0, le=MAX_STALE_TIMESTAMP_SEC)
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

    cancels_by_payment = fetch_all_cancels_grouped(db, provider=provider)
    payments: list[dict[str, Any]] = []
    for row in payments_rows:
        cancels = cancels_by_payment.get(str(row["id"]), [])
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
    return seed_payment_record(_get_db(request), payload)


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
        cfg.webhook_url = (
            validate_webhook_url(cleaned, allowed_hosts=cfg.webhook_allowed_hosts)
            if cleaned
            else None
        )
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
    response: Response,
    provider: str | None = None,
    idempotency_key: str | None = None,
    q: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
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
    if q:
        like = f"%{q.lower()}%"
        clauses.append(
            "(LOWER(path) LIKE ? OR LOWER(COALESCE(idempotency_key, '')) LIKE ? "
            "OR LOWER(method) LIKE ?)"
        )
        params.extend([like, like, like])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    count_row = db.fetchone(
        f"SELECT COUNT(*) AS cnt FROM request_logs {where_sql}",
        tuple(params),
    )
    total_count = int(count_row["cnt"]) if count_row else 0
    response.headers["X-Total-Count"] = str(total_count)
    rows = db.fetchall(
        f"SELECT * FROM request_logs {where_sql} ORDER BY rowid DESC LIMIT ? OFFSET ?",
        tuple([*params, limit, offset]),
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
    response: Response,
    provider: str | None = None,
    idempotency_key: str | None = None,
    q: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, Any]]:
    """List recorded Idempotency-Key history with request headers, replay, and conflict counts."""
    store = request.app.state.idempotency
    total_count = store.count_records(
        provider=provider,
        idempotency_key=idempotency_key,
        q=q,
    )
    response.headers["X-Total-Count"] = str(total_count)
    records: list[dict[str, Any]] = store.list_records(
        provider=provider,
        idempotency_key=idempotency_key,
        q=q,
        limit=limit,
        offset=offset,
    )
    return records


@router.get("/scenarios/presets")
def get_scenario_presets() -> list[dict[str, Any]]:
    """List built-in declarative scenario presets."""
    return list_builtin_presets()


@router.post("/scenarios/apply")
async def apply_scenario_endpoint(
    payload: ScenarioDefinition, request: Request
) -> dict[str, Any]:
    """Apply a declarative scenario (reset, webhook_config, seeds, faults, webhooks)."""
    dispatcher = getattr(request.app.state, "webhook_dispatcher", None)
    if dispatcher is None:
        raise HTTPException(status_code=501, detail="Webhook dispatcher not initialized.")
    return await apply_scenario(
        db=_get_db(request),
        chaos=_get_chaos(request),
        config=request.app.state.config,
        dispatcher=dispatcher,
        scenario=payload,
    )


@router.post("/scenarios/presets/{preset_name}/apply")
async def apply_builtin_preset_endpoint(
    preset_name: str, request: Request
) -> dict[str, Any]:
    """Apply a built-in scenario preset by name."""
    dispatcher = getattr(request.app.state, "webhook_dispatcher", None)
    if dispatcher is None:
        raise HTTPException(status_code=501, detail="Webhook dispatcher not initialized.")
    preset = get_builtin_preset(preset_name)
    return await apply_scenario(
        db=_get_db(request),
        chaos=_get_chaos(request),
        config=request.app.state.config,
        dispatcher=dispatcher,
        scenario=preset,
    )
