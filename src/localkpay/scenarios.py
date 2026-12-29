"""Declarative YAML/JSON scenario presets for seeding, faults, and webhook triggers."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from localkpay.chaos.engine import ChaosEngine
from localkpay.chaos.models import FaultRuleCreate
from localkpay.config import SandboxConfig
from localkpay.core.db import Database, now_kst_iso, now_utc_iso
from localkpay.core.errors import DomainError
from localkpay.core.models import ProviderName, compute_amounts, validate_webhook_url
from localkpay.core.repository import insert_payment
from localkpay.providers.nicepay.service import build_nicepay_vbank_info
from localkpay.webhooks.dispatcher import WebhookDispatcher

MAX_STALE_TIMESTAMP_SEC: int = 315_360_000  # 10 years; prevents datetime/timedelta OverflowError


class SeedRequest(BaseModel):
    """Request payload for POST /_sandbox/seed and declarative scenario seeds."""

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


class ScenarioWebhookConfig(BaseModel):
    """Optional webhook runtime configuration inside a scenario."""

    webhook_url: str | None = None
    auto_webhook: bool | None = None


class ScenarioWebhookTrigger(BaseModel):
    """Webhook trigger entry inside a declarative scenario."""

    provider: Literal["toss", "portone", "nicepay"]
    event: str
    id: str
    url: str | None = None
    repeat: int = Field(default=1, ge=1, le=20)
    out_of_order: bool = Field(default=False)
    corrupt_signature: bool = Field(default=False)
    stale_timestamp_sec: int = Field(default=0, ge=0, le=MAX_STALE_TIMESTAMP_SEC)
    rotate_secret: bool = Field(default=False)


class ScenarioDefinition(BaseModel):
    """Declarative YAML/JSON scenario for reset, webhook config, seeds, faults, and webhooks."""

    name: str | None = None
    description: str | None = None
    reset: bool = Field(default=False)
    webhook_config: ScenarioWebhookConfig | None = None
    seeds: list[SeedRequest] = Field(default_factory=list)
    faults: list[FaultRuleCreate] = Field(default_factory=list)
    webhooks: list[ScenarioWebhookTrigger] = Field(default_factory=list)


BUILTIN_SCENARIOS: dict[str, ScenarioDefinition] = {
    "net-cancel-504": ScenarioDefinition(
        name="net-cancel-504",
        description="토스 v2 결제 승인 시 커밋 후 504 응답(commit_then_fail) 망취소 복구 시나리오",
        reset=True,
        seeds=[
            SeedRequest(
                provider="toss",
                amount=15000,
                order_id="ord_net_cancel_1",
                payment_key="tgen_net_cancel_1",
                status="READY",
                item_name="504 망취소 테스트 상품",
            )
        ],
        faults=[
            FaultRuleCreate(
                path="/v1/payments/confirm",
                mode="commit_then_fail",
                status_code=504,
                times=1,
            )
        ],
    ),
    "webhook-duplicate": ScenarioDefinition(
        name="webhook-duplicate",
        description="토스 v2 가상계좌 입금 웹훅 3회 중복 수신(repeat=3) 멱등성 검증 시나리오",
        reset=True,
        seeds=[
            SeedRequest(
                provider="toss",
                amount=30000,
                order_id="ord_wh_dup_1",
                payment_key="tgen_wh_dup_1",
                status="WAITING_FOR_DEPOSIT",
                method="VIRTUAL_ACCOUNT",
                item_name="중복 웹훅 테스트 상품",
            )
        ],
        webhooks=[
            ScenarioWebhookTrigger(
                provider="toss",
                event="deposit.done",
                id="ord_wh_dup_1",
                repeat=3,
            )
        ],
    ),
    "webhook-out-of-order": ScenarioDefinition(
        name="webhook-out-of-order",
        description="포트원 V2 웹훅 역순 수신(Cancelled → Paid) 상태 머신 방어 시나리오",
        reset=True,
        seeds=[
            SeedRequest(
                provider="portone",
                amount=20000,
                order_id="po_ooo_1",
                status="READY",
                item_name="역순 웹훅 테스트 상품",
            )
        ],
        webhooks=[
            ScenarioWebhookTrigger(
                provider="portone",
                event="payment.paid",
                id="po_ooo_1",
                out_of_order=True,
            )
        ],
    ),
    "multi-pg-smoke": ScenarioDefinition(
        name="multi-pg-smoke",
        description="한국 5대 PG(토스·포트원·나이스·카카오·네이버) 기본 결제 시드 일괄 구성",
        reset=True,
        seeds=[
            SeedRequest(
                provider="toss",
                amount=10000,
                order_id="smoke_toss_1",
                status="DONE",
                item_name="토스 스모크 상품",
            ),
            SeedRequest(
                provider="portone",
                amount=12000,
                order_id="smoke_portone_1",
                status="PAID",
                item_name="포트원 스모크 상품",
            ),
            SeedRequest(
                provider="nicepay",
                amount=18000,
                order_id="smoke_nicepay_1",
                status="paid",
                item_name="나이스페이 스모크 상품",
            ),
            SeedRequest(
                provider="kakaopay",
                amount=15000,
                order_id="smoke_kakaopay_1",
                status="SUCCESS_PAYMENT",
                item_name="카카오페이 스모크 상품",
            ),
            SeedRequest(
                provider="naverpay",
                amount=14000,
                order_id="smoke_naverpay_1",
                status="ADMISSION",
                item_name="네이버페이 스모크 상품",
            ),
        ],
    ),
}


def list_builtin_presets() -> list[dict[str, Any]]:
    """Return metadata summaries for all built-in scenario presets."""
    items: list[dict[str, Any]] = []
    for key, preset in BUILTIN_SCENARIOS.items():
        items.append(
            {
                "name": key,
                "description": preset.description or "",
                "reset": preset.reset,
                "seeds_count": len(preset.seeds),
                "faults_count": len(preset.faults),
                "webhooks_count": len(preset.webhooks),
            }
        )
    return items


def get_builtin_preset(name: str) -> ScenarioDefinition:
    """Look up a built-in scenario preset by name or raise DomainError (404)."""
    preset = BUILTIN_SCENARIOS.get(name)
    if preset is None:
        available = ", ".join(sorted(BUILTIN_SCENARIOS))
        raise DomainError(
            code="PRESET_NOT_FOUND",
            message=f"내장 시나리오 프리셋을 찾을 수 없습니다: {name!r} (사용 가능: {available})",
            status_code=404,
        )
    return preset.model_copy(deep=True)


def load_scenario_file(path: str | Path) -> ScenarioDefinition:
    """Load and validate a YAML or JSON scenario file into ScenarioDefinition."""
    file_path = Path(path)
    if not file_path.exists() or not file_path.is_file():
        raise ValueError(f"시나리오 파일을 찾을 수 없습니다: {file_path}")

    raw_text = file_path.read_text(encoding="utf-8")
    suffix = file_path.suffix.lower()
    parsed = json.loads(raw_text) if suffix == ".json" else yaml.safe_load(raw_text)

    if not isinstance(parsed, dict):
        raise ValueError("시나리오 파일의 최상위 구조는 YAML/JSON 객체(매핑)여야 합니다.")

    scenario = ScenarioDefinition.model_validate(parsed)
    if not scenario.name:
        scenario.name = file_path.stem
    return scenario


def seed_payment_record(
    db: Database,
    payload: SeedRequest,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Create a payment directly in a specified state without browser checkout."""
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

    def _write(c: sqlite3.Connection) -> None:
        insert_payment(
            c,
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
            c.execute(
                """
                UPDATE payments
                SET balance_amount = 0, canceled_amount = ?, supplied_amount = 0,
                    vat = 0, tax_free_amount = 0
                WHERE id = ?
                """,
                (breakdown.total_amount, internal_id),
            )

    if conn is not None:
        _write(conn)
    else:
        with db.transaction() as tx_conn:
            _write(tx_conn)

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


def apply_scenario_sync_parts(
    *,
    db: Database,
    chaos: ChaosEngine,
    config: SandboxConfig,
    scenario: ScenarioDefinition,
    validate_webhooks: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply reset, webhook_config, seeds, and fault rules atomically."""
    effective_webhook_url = config.webhook_url
    effective_auto_webhook = config.auto_webhook
    if scenario.webhook_config is not None:
        if "webhook_url" in scenario.webhook_config.model_fields_set:
            cleaned = (scenario.webhook_config.webhook_url or "").strip()
            effective_webhook_url = (
                validate_webhook_url(cleaned, allowed_hosts=config.webhook_allowed_hosts)
                if cleaned
                else None
            )
        if scenario.webhook_config.auto_webhook is not None:
            effective_auto_webhook = scenario.webhook_config.auto_webhook

    if validate_webhooks and scenario.webhooks:
        for wh in scenario.webhooks:
            target = wh.url or effective_webhook_url
            if not target:
                raise DomainError(
                    code="WEBHOOK_URL_MISSING",
                    message=(
                        "웹훅 수신 URL이 설정되지 않았습니다. "
                        "서버 시작 시 --webhook-url을 지정하거나 시나리오에 "
                        "webhook_config.webhook_url 또는 항목별 url을 전달하세요."
                    ),
                    status_code=400,
                )
            validate_webhook_url(target, allowed_hosts=config.webhook_allowed_hosts)

    seeded_items: list[dict[str, Any]] = []
    added_faults: list[dict[str, Any]] = []
    with db.transaction() as conn:
        if scenario.reset:
            db.reset(conn=conn)

        for seed_item in scenario.seeds:
            seeded_items.append(seed_payment_record(db, seed_item, conn=conn))

        for fault_item in scenario.faults:
            rule = chaos.add_rule(fault_item, conn=conn)
            added_faults.append(rule.model_dump())

        if validate_webhooks and scenario.webhooks:
            for wh in scenario.webhooks:
                exists = conn.execute(
                    """
                    SELECT 1 FROM payments
                    WHERE provider = ? AND (payment_key = ? OR order_id = ? OR id = ?)
                    """,
                    (wh.provider, wh.id, wh.id, wh.id),
                ).fetchone()
                if exists is None:
                    raise DomainError(
                        code="PAYMENT_NOT_FOUND",
                        message=f"{wh.provider} 결제를 찾을 수 없습니다: {wh.id}",
                        status_code=404,
                    )

    config.webhook_url = effective_webhook_url
    config.auto_webhook = effective_auto_webhook
    return seeded_items, added_faults


async def apply_scenario(
    *,
    db: Database,
    chaos: ChaosEngine,
    config: SandboxConfig,
    dispatcher: WebhookDispatcher,
    scenario: ScenarioDefinition,
    dispatch_webhooks: bool = True,
) -> dict[str, Any]:
    """Apply a complete declarative scenario (reset -> config -> seeds -> faults -> webhooks)."""
    seeded_items, added_faults = apply_scenario_sync_parts(
        db=db,
        chaos=chaos,
        config=config,
        scenario=scenario,
        validate_webhooks=dispatch_webhooks,
    )
    # Capture webhook config snapshot synchronously before any await so concurrent
    # config updates cannot redirect or invalidate in-flight scenario deliveries.
    snapshot_webhook_url = config.webhook_url
    snapshot_auto_webhook = config.auto_webhook

    deliveries: list[dict[str, Any]] = []
    if dispatch_webhooks:
        for wh in scenario.webhooks:
            batch = await dispatcher.trigger(
                provider=wh.provider,
                event=wh.event,
                payment_ref=wh.id,
                target_url=wh.url or snapshot_webhook_url,
                repeat=wh.repeat,
                out_of_order=wh.out_of_order,
                corrupt_signature=wh.corrupt_signature,
                stale_timestamp_sec=wh.stale_timestamp_sec,
                rotate_secret=wh.rotate_secret,
            )
            deliveries.extend(batch)

    return {
        "ok": True,
        "name": scenario.name,
        "description": scenario.description,
        "reset": scenario.reset,
        "webhook_config": {
            "webhook_url": snapshot_webhook_url,
            "auto_webhook": snapshot_auto_webhook,
        },
        "seeds": seeded_items,
        "faults": added_faults,
        "deliveries": deliveries,
        "summary": {
            "seeds_count": len(seeded_items),
            "faults_count": len(added_faults),
            "deliveries_count": len(deliveries),
        },
    }
