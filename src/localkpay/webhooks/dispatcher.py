"""Asynchronous webhook dispatcher with chaos options and delivery logging."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

from localkpay.config import SandboxConfig
from localkpay.core.db import KST, Database, dumps_json, loads_json, now_kst_iso, now_utc_iso
from localkpay.core.errors import DomainError
from localkpay.core.models import validate_webhook_url
from localkpay.providers.nicepay.schemas import format_nicepay_payment
from localkpay.providers.toss.schemas import format_toss_payment
from localkpay.webhooks.signer import (
    corrupt_signature_value,
    sign_nicepay_signature,
    sign_portone_webhook,
    sign_toss_webhook,
)

logger = logging.getLogger(__name__)


class WebhookDispatcher:
    """Delivers signed webhooks asynchronously and records every attempt in SQLite."""

    def __init__(self, db: Database, config: SandboxConfig) -> None:
        self._db = db
        self._config = config
        self._attempt_lock = threading.Lock()
        self._allocated_attempts: dict[tuple[str, str], int] = {}
        self._in_flight_counts: dict[tuple[str, str], int] = {}
        self._db.register_reset_hook(self.clear_state)

    def clear_state(self) -> None:
        """Clear idle cached attempt counters while preserving in-flight reservations."""
        with self._attempt_lock:
            for key in list(self._allocated_attempts):
                if self._in_flight_counts.get(key, 0) <= 0:
                    del self._allocated_attempts[key]

    def _allocate_next_attempt(
        self,
        provider: str,
        event_id: str,
        base_attempt: int,
        *,
        track_in_flight: bool = False,
    ) -> int:
        key = (provider, event_id)
        with self._attempt_lock:
            max_row = self._db.fetchone(
                "SELECT MAX(attempt) AS max_attempt FROM webhook_deliveries "
                "WHERE provider = ? AND event_id = ?",
                (provider, event_id),
            )
            db_max = (
                int(max_row["max_attempt"])
                if max_row and max_row["max_attempt"] is not None
                else 0
            )
            prev_allocated = self._allocated_attempts.get(key, 0)
            next_attempt = max(base_attempt, db_max, prev_allocated) + 1
            self._allocated_attempts[key] = next_attempt
            if track_in_flight:
                self._in_flight_counts[key] = self._in_flight_counts.get(key, 0) + 1
            return next_attempt

    def _release_in_flight(self, provider: str, event_id: str) -> None:
        key = (provider, event_id)
        with self._attempt_lock:
            remaining = self._in_flight_counts.get(key, 1) - 1
            if remaining <= 0:
                self._in_flight_counts.pop(key, None)
            else:
                self._in_flight_counts[key] = remaining

    def _find_payment(self, provider: str, payment_ref: str) -> dict[str, Any]:
        row = self._db.fetchone(
            """
            SELECT * FROM payments
            WHERE provider = ? AND (payment_key = ? OR order_id = ? OR id = ?)
            """,
            (provider, payment_ref, payment_ref, payment_ref),
        )
        if row is None:
            raise DomainError(
                code="PAYMENT_NOT_FOUND",
                message=f"{provider} 결제를 찾을 수 없습니다: {payment_ref}",
                status_code=404,
            )
        return row

    def _update_payment_status_for_event(
        self, provider: str, payment: dict[str, Any], event: str
    ) -> dict[str, Any]:
        """Apply side-effect state transition on payment when triggering deposit/payment events."""
        event_lower = event.lower()
        now_ts = now_kst_iso() if provider in {"toss", "nicepay"} else now_utc_iso()
        new_status: str | None = None

        if provider == "toss":
            if event_lower in {"deposit.done", "payment.paid", "payment.done"} and (
                payment["status"] in {"READY", "WAITING_FOR_DEPOSIT"}
            ):
                new_status = "DONE"
            elif event_lower in {"deposit.canceled", "payment.canceled"} and (
                payment["status"] in {"WAITING_FOR_DEPOSIT", "READY"}
            ):
                new_status = "CANCELED"
        elif provider == "portone":
            if event_lower in {"payment.paid", "deposit.done"} and (
                payment["status"] in {"READY", "VIRTUAL_ACCOUNT_ISSUED"}
            ):
                new_status = "PAID"
            elif event_lower == "payment.failed" and payment["status"] == "READY":
                new_status = "FAILED"
        elif provider == "nicepay":
            if event_lower in {"payment.paid", "deposit.done", "payment.done"} and (
                str(payment["status"]).lower() == "ready"
            ):
                new_status = "paid"
            elif event_lower in {"payment.canceled", "deposit.canceled"} and (
                str(payment["status"]).lower() == "ready"
            ):
                new_status = "cancelled"
            elif event_lower in {"payment.expired", "deposit.expired"} and (
                str(payment["status"]).lower() == "ready"
            ):
                new_status = "expired"

        if new_status is None:
            return payment

        with self._db.transaction() as conn:
            meta = loads_json(payment.get("metadata_json"))
            if "virtualAccount" in meta and new_status == "DONE":
                meta["virtualAccount"]["settlementStatus"] = "COMPLETED"
            approved_at = (
                now_ts
                if new_status in {"DONE", "PAID", "paid"} and not payment.get("approved_at")
                else payment.get("approved_at")
            )
            conn.execute(
                """
                UPDATE payments
                SET status = ?, approved_at = ?, metadata_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, approved_at, dumps_json(meta), now_ts, payment["id"]),
            )
            refreshed = conn.execute(
                "SELECT * FROM payments WHERE id = ?", (payment["id"],)
            ).fetchone()
            assert refreshed is not None
            return dict(refreshed)

    def _build_toss_events(
        self, payment: dict[str, Any], event: str, out_of_order: bool
    ) -> list[tuple[str, dict[str, Any]]]:
        cancels = self._db.fetchall(
            "SELECT * FROM cancels WHERE payment_id = ? ORDER BY canceled_at ASC",
            (payment["id"],),
        )
        meta = loads_json(payment.get("metadata_json"))
        formatted = format_toss_payment(payment, cancels, meta)
        created_at = now_kst_iso()
        event_lower = event.lower()

        if out_of_order:
            canceled_data = {**formatted, "status": "CANCELED", "balanceAmount": 0}
            done_data = {**formatted, "status": "DONE"}
            return [
                (
                    "PAYMENT_STATUS_CHANGED",
                    {
                        "eventType": "PAYMENT_STATUS_CHANGED",
                        "eventId": f"evt_{uuid.uuid4().hex[:16]}",
                        "createdAt": created_at,
                        "data": canceled_data,
                    },
                ),
                (
                    "PAYMENT_STATUS_CHANGED",
                    {
                        "eventType": "PAYMENT_STATUS_CHANGED",
                        "eventId": f"evt_{uuid.uuid4().hex[:16]}",
                        "createdAt": created_at,
                        "data": done_data,
                    },
                ),
            ]

        if event_lower.startswith("deposit."):
            status_map = {
                "deposit.done": "DONE",
                "deposit.canceled": "CANCELED",
                "deposit.waiting": "WAITING_FOR_DEPOSIT",
            }
            va_status = status_map.get(event_lower, "DONE")
            return [
                (
                    "DEPOSIT_CALLBACK",
                    {
                        "eventType": "DEPOSIT_CALLBACK",
                        "eventId": f"evt_{uuid.uuid4().hex[:16]}",
                        "createdAt": created_at,
                        "secret": payment.get("secret") or "",
                        "status": va_status,
                        "transactionKey": meta.get("transaction_id", payment["id"]),
                        "orderId": payment["order_id"],
                    },
                )
            ]

        if event_lower == "payment.canceled":
            formatted = {**formatted, "status": "CANCELED"}
        elif event_lower == "payment.partial_canceled":
            formatted = {**formatted, "status": "PARTIAL_CANCELED"}
        elif event_lower in {"payment.paid", "payment.done"}:
            formatted = {**formatted, "status": "DONE"}

        return [
            (
                "PAYMENT_STATUS_CHANGED",
                {
                    "eventType": "PAYMENT_STATUS_CHANGED",
                    "eventId": f"evt_{uuid.uuid4().hex[:16]}",
                    "createdAt": created_at,
                    "data": formatted,
                },
            )
        ]

    def _build_portone_events(
        self, payment: dict[str, Any], event: str, out_of_order: bool
    ) -> list[tuple[str, dict[str, Any]]]:
        meta = loads_json(payment.get("metadata_json"))
        ts = now_utc_iso()
        base_data = {
            "storeId": meta.get("store_id", "store-localkpay"),
            "paymentId": payment["payment_key"],
            "transactionId": meta.get("transaction_id", payment["id"]),
        }
        if out_of_order:
            return [
                (
                    "Transaction.Cancelled",
                    {"type": "Transaction.Cancelled", "timestamp": ts, "data": base_data},
                ),
                (
                    "Transaction.Paid",
                    {"type": "Transaction.Paid", "timestamp": ts, "data": base_data},
                ),
            ]

        type_map = {
            "payment.paid": "Transaction.Paid",
            "deposit.done": "Transaction.Paid",
            "virtual_account.issued": "Transaction.VirtualAccountIssued",
            "payment.partial_canceled": "Transaction.PartialCancelled",
            "payment.canceled": "Transaction.Cancelled",
            "payment.failed": "Transaction.Failed",
        }
        ev_type = type_map.get(event.lower(), event)
        return [(ev_type, {"type": ev_type, "timestamp": ts, "data": base_data})]

    def _build_nicepay_events(
        self,
        payment: dict[str, Any],
        event: str,
        out_of_order: bool,
        corrupt_signature: bool,
    ) -> list[tuple[str, dict[str, Any]]]:
        cancels = self._db.fetchall(
            "SELECT * FROM cancels WHERE payment_id = ? ORDER BY canceled_at ASC",
            (payment["id"],),
        )
        meta = loads_json(payment.get("metadata_json"))
        formatted = format_nicepay_payment(
            payment, cancels, meta, secret_key=self._config.nicepay_secret_key
        )
        if corrupt_signature:
            formatted["signature"] = corrupt_signature_value(str(formatted["signature"]))
        if out_of_order:
            return [
                ("NICEPAY_CANCELLED", {**formatted, "status": "cancelled", "balanceAmt": 0}),
                ("NICEPAY_PAID", {**formatted, "status": "paid"}),
            ]
        event_lower = event.lower()
        if event_lower in {"payment.canceled", "deposit.canceled"}:
            formatted["status"] = "cancelled"
            ev_name = "NICEPAY_CANCELLED"
        elif event_lower == "payment.partial_canceled":
            formatted["status"] = "partialCancelled"
            ev_name = "NICEPAY_PARTIAL_CANCELLED"
        elif event_lower in {"payment.expired", "deposit.expired"}:
            formatted["status"] = "expired"
            ev_name = "NICEPAY_EXPIRED"
        else:
            formatted["status"] = "paid"
            ev_name = "NICEPAY_PAID"
        return [(ev_name, formatted)]

    AUTO_WEBHOOK_TIMEOUT_SEC: float = 3.0
    MANUAL_WEBHOOK_TIMEOUT_SEC: float = 10.0

    async def dispatch_auto_if_enabled(
        self,
        *,
        provider: Literal["toss", "portone", "nicepay"],
        event: str,
        payment_ref: str,
    ) -> list[dict[str, Any]]:
        """Automatically dispatch a webhook when auto_webhook=True and webhook_url is configured.

        Uses a shorter HTTP timeout so unreachable or slow local webhook receivers do not
        block payment API responses for long, while preserving deterministic delivery logging.
        """
        if not self._config.auto_webhook or not self._config.webhook_url:
            return []
        try:
            return await self.trigger(
                provider=provider,
                event=event,
                payment_ref=payment_ref,
                target_url=self._config.webhook_url,
                timeout_sec=self.AUTO_WEBHOOK_TIMEOUT_SEC,
            )
        except DomainError as exc:
            logger.warning(
                "Auto-webhook skipped for %s %s (%s): %s",
                provider,
                payment_ref,
                exc.code,
                exc.message,
            )
            return []

    async def trigger(
        self,
        *,
        provider: Literal["toss", "portone", "nicepay"],
        event: str,
        payment_ref: str,
        target_url: str | None = None,
        repeat: int = 1,
        out_of_order: bool = False,
        corrupt_signature: bool = False,
        stale_timestamp_sec: int = 0,
        rotate_secret: bool = False,
        timeout_sec: float | None = None,
    ) -> list[dict[str, Any]]:
        """Dispatch webhook(s) to target_url and persist delivery history."""
        raw_url = target_url or self._config.webhook_url
        if not raw_url:
            raise DomainError(
                code="WEBHOOK_URL_MISSING",
                message=(
                    "웹훅 수신 URL이 설정되지 않았습니다. "
                    "서버 시작 시 --webhook-url을 지정하거나 trigger 요청에 url을 전달하세요."
                ),
                status_code=400,
            )
        url = validate_webhook_url(
            raw_url, allowed_hosts=self._config.webhook_allowed_hosts
        )

        payment = self._find_payment(provider, payment_ref)
        if not out_of_order:
            payment = self._update_payment_status_for_event(provider, payment, event)

        if provider == "toss":
            events = self._build_toss_events(payment, event, out_of_order)
        elif provider == "nicepay":
            events = self._build_nicepay_events(payment, event, out_of_order, corrupt_signature)
        else:
            events = self._build_portone_events(payment, event, out_of_order)

        extra_secrets = [self._config.previous_webhook_secret] if rotate_secret else None
        results: list[dict[str, Any]] = []
        effective_timeout = (
            self.MANUAL_WEBHOOK_TIMEOUT_SEC if timeout_sec is None else timeout_sec
        )

        async with httpx.AsyncClient(
            timeout=effective_timeout, follow_redirects=False
        ) as http:
            for event_type, payload in events:
                raw_body = dumps_json(payload)
                stable_event_id = str(
                    payload.get("eventId") or payload.get("tid") or f"msg_{uuid.uuid4().hex[:18]}"
                )

                for attempt_idx in range(repeat):
                    headers = self._build_headers(
                        provider=provider,
                        raw_body=raw_body,
                        stable_event_id=stable_event_id,
                        retry_count=attempt_idx,
                        corrupt_signature=corrupt_signature,
                        stale_timestamp_sec=stale_timestamp_sec,
                        extra_secrets=extra_secrets,
                    )
                    delivery = await self._send_once(
                        http=http,
                        provider=provider,
                        event_type=event_type,
                        event_id=stable_event_id,
                        target_url=url,
                        headers=headers,
                        raw_body=raw_body,
                        attempt=attempt_idx + 1,
                        timeout_sec=effective_timeout,
                    )
                    results.append(delivery)

        return results

    async def replay(
        self,
        delivery_id: str,
        *,
        target_url: str | None = None,
        resign: bool = True,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        """Replay a recorded webhook delivery, optionally re-signing with a fresh timestamp."""
        row = self._db.fetchone(
            "SELECT * FROM webhook_deliveries WHERE id = ?",
            (delivery_id,),
        )
        if row is None:
            raise DomainError(
                code="DELIVERY_NOT_FOUND",
                message=f"웹훅 전달 이력을 찾을 수 없습니다: {delivery_id}",
                status_code=404,
            )

        provider_raw = str(row["provider"])
        if provider_raw not in {"toss", "portone", "nicepay"}:
            raise DomainError(
                code="UNSUPPORTED_WEBHOOK_PROVIDER",
                message=f"재전송을 지원하지 않는 provider입니다: {provider_raw}",
                status_code=400,
            )
        provider: Literal["toss", "portone", "nicepay"] = (
            "toss"
            if provider_raw == "toss"
            else "nicepay"
            if provider_raw == "nicepay"
            else "portone"
        )

        raw_url = (target_url or "").strip() or str(row["target_url"])
        if not raw_url:
            raise DomainError(
                code="WEBHOOK_URL_MISSING",
                message="재전송할 웹훅 수신 URL이 비어 있습니다.",
                status_code=400,
            )
        url = validate_webhook_url(
            raw_url, allowed_hosts=self._config.webhook_allowed_hosts
        )

        event_id = str(row["event_id"])
        event_type = str(row["event_type"])
        raw_body = str(row["request_body"] or "")
        orig_headers_raw = loads_json(row.get("request_headers_json"))
        headers: dict[str, str] = {str(k): str(v) for k, v in orig_headers_raw.items()}

        next_attempt = self._allocate_next_attempt(
            provider, event_id, int(row.get("attempt") or 1), track_in_flight=True
        )
        try:
            if resign:
                if provider == "nicepay":
                    try:
                        parsed = json.loads(raw_body)
                    except Exception:
                        parsed = None
                    if isinstance(parsed, dict):
                        tid = str(parsed.get("tid") or "")
                        edi_date = str(parsed.get("ediDate") or "")
                        amount_raw = parsed.get("amount")
                        if tid and edi_date and amount_raw is not None:
                            try:
                                parsed["signature"] = sign_nicepay_signature(
                                    tid,
                                    int(amount_raw),
                                    edi_date,
                                    self._config.nicepay_secret_key,
                                )
                                raw_body = dumps_json(parsed)
                            except (TypeError, ValueError):
                                pass
                headers = self._build_headers(
                    provider=provider,
                    raw_body=raw_body,
                    stable_event_id=event_id,
                    retry_count=next_attempt - 1,
                    corrupt_signature=False,
                    stale_timestamp_sec=0,
                    extra_secrets=None,
                )

            effective_timeout = (
                self.MANUAL_WEBHOOK_TIMEOUT_SEC if timeout_sec is None else timeout_sec
            )
            async with httpx.AsyncClient(
                timeout=effective_timeout, follow_redirects=False
            ) as http:
                return await self._send_once(
                    http=http,
                    provider=provider,
                    event_type=event_type,
                    event_id=event_id,
                    target_url=url,
                    headers=headers,
                    raw_body=raw_body,
                    attempt=next_attempt,
                    timeout_sec=effective_timeout,
                )
        finally:
            self._release_in_flight(provider, event_id)

    def _build_headers(
        self,
        *,
        provider: Literal["toss", "portone", "nicepay"],
        raw_body: str,
        stable_event_id: str,
        retry_count: int,
        corrupt_signature: bool,
        stale_timestamp_sec: int,
        extra_secrets: list[str] | None,
    ) -> dict[str, str]:
        if provider == "nicepay":
            return {
                "Content-Type": "application/json",
                "X-NicePay-Notification": "v1",
            }
        if provider == "toss":
            dt = datetime.now(KST).replace(microsecond=0) - timedelta(
                seconds=stale_timestamp_sec
            )
            trans_time = dt.isoformat()
            sig = sign_toss_webhook(
                raw_body,
                trans_time,
                self._config.webhook_secret,
                extra_secrets=extra_secrets,
            )
            if corrupt_signature:
                sig = corrupt_signature_value(sig)
            return {
                "Content-Type": "application/json",
                "tosspayments-webhook-transmission-time": trans_time,
                "tosspayments-webhook-transmission-id": str(uuid.uuid4()),
                "tosspayments-webhook-transmission-retried-count": str(retry_count),
                "tosspayments-webhook-signature": sig,
            }

        epoch_ts = str(int(datetime.now(UTC).timestamp()) - stale_timestamp_sec)
        sig = sign_portone_webhook(
            raw_body,
            stable_event_id,
            epoch_ts,
            self._config.webhook_secret,
            extra_secrets=extra_secrets,
        )
        if corrupt_signature:
            sig = corrupt_signature_value(sig)
        return {
            "Content-Type": "application/json",
            "webhook-id": stable_event_id,
            "webhook-timestamp": epoch_ts,
            "webhook-signature": sig,
        }

    async def _send_once(
        self,
        *,
        http: httpx.AsyncClient,
        provider: str,
        event_type: str,
        event_id: str,
        target_url: str,
        headers: dict[str, str],
        raw_body: str,
        attempt: int,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        delivery_id = f"whd_{uuid.uuid4().hex[:14]}"
        created_at = now_utc_iso()
        started = time.perf_counter()
        response_status: int | None = None
        response_body: str | None = None
        error_msg: str | None = None
        success = False
        cancelled = False

        try:
            post_coro = http.post(
                target_url, content=raw_body.encode("utf-8"), headers=headers
            )
            resp = (
                await asyncio.wait_for(post_coro, timeout=timeout_sec)
                if timeout_sec is not None
                else await post_coro
            )
            response_status = resp.status_code
            response_body = resp.text[:2000]
            success = 200 <= resp.status_code < 300
        except asyncio.CancelledError:
            cancelled = True
            error_msg = "Webhook delivery cancelled before response (server shutting down)"
        except TimeoutError:
            error_msg = f"Webhook delivery timed out after {timeout_sec:g}s"
        except Exception as exc:
            error_msg = str(exc)

        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO webhook_deliveries (
                    id, provider, event_type, event_id, target_url,
                    request_headers_json, request_body, response_status,
                    response_body, duration_ms, attempt, success, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    provider,
                    event_type,
                    event_id,
                    target_url,
                    dumps_json(headers),
                    raw_body,
                    response_status,
                    response_body,
                    duration_ms,
                    attempt,
                    1 if success else 0,
                    error_msg,
                    created_at,
                ),
            )

        if cancelled:
            raise asyncio.CancelledError

        return {
            "id": delivery_id,
            "provider": provider,
            "event_type": event_type,
            "event_id": event_id,
            "target_url": target_url,
            "request_headers": headers,
            "request_body": raw_body,
            "response_status": response_status,
            "response_body": response_body,
            "duration_ms": duration_ms,
            "attempt": attempt,
            "success": success,
            "error": error_msg,
            "created_at": created_at,
        }
