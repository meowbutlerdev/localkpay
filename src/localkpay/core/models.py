"""Common internal domain models and payment invariants."""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from localkpay.core.errors import DomainError

ProviderName = Literal["toss", "portone", "nicepay", "kakaopay", "naverpay"]

_DEFAULT_ALLOWED_WEBHOOK_HOSTS = frozenset({"localhost", "host.docker.internal"})


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def validate_redirect_url(url: str, *, field_name: str = "url") -> str:
    """Validate that a mock checkout redirect URL uses http(s) or a safe relative path."""
    cleaned = url.strip()
    if not cleaned:
        raise DomainError(
            code="INVALID_REDIRECT_URL",
            message=f"{field_name} 값이 비어 있습니다.",
            status_code=400,
        )
    if _has_control_chars(cleaned) or "\\" in cleaned:
        raise DomainError(
            code="INVALID_REDIRECT_URL",
            message=f"허용되지 않는 문자가 포함된 {field_name}입니다.",
            status_code=400,
        )
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise DomainError(
            code="INVALID_REDIRECT_URL",
            message=f"유효하지 않은 {field_name} 형식입니다.",
            status_code=400,
        ) from exc
    if parts.scheme in {"http", "https"} and parts.netloc:
        return cleaned
    if (
        not parts.scheme
        and not parts.netloc
        and cleaned.startswith("/")
        and not cleaned.startswith("//")
    ):
        return cleaned
    raise DomainError(
        code="INVALID_REDIRECT_URL",
        message=(
            f"허용되지 않는 {field_name} 형식입니다. "
            "http://, https:// URL 또는 '/'로 시작하는 상대 경로만 사용할 수 있습니다."
        ),
        status_code=400,
    )


def validate_webhook_url(
    url: str,
    *,
    allowed_hosts: Sequence[str] = (),
) -> str:
    """Validate outbound webhook target_url against SSRF and unsafe schemes/hosts."""
    cleaned = url.strip()
    if not cleaned or _has_control_chars(cleaned) or "\\" in cleaned:
        raise DomainError(
            code="INVALID_WEBHOOK_URL",
            message="유효하지 않은 웹훅 URL입니다.",
            status_code=400,
        )

    try:
        parts = urlsplit(cleaned)
        hostname = parts.hostname
    except ValueError as exc:
        raise DomainError(
            code="INVALID_WEBHOOK_URL",
            message="유효하지 않은 웹훅 URL입니다.",
            status_code=400,
        ) from exc
    if parts.scheme not in {"http", "https"} or not hostname:
        raise DomainError(
            code="INVALID_WEBHOOK_URL",
            message="웹훅 URL은 http:// 또는 https:// 형식의 유효한 호스트여야 합니다.",
            status_code=400,
        )
    if parts.username is not None or parts.password is not None:
        raise DomainError(
            code="INVALID_WEBHOOK_URL",
            message="웹훅 URL에는 사용자 인증 정보(user:pass@)를 포함할 수 없습니다.",
            status_code=400,
        )

    host = hostname.lower().rstrip(".")
    normalized_allowlist = {h.strip().lower().rstrip(".") for h in allowed_hosts if h.strip()}
    allow_wildcard = "*" in normalized_allowlist

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if ip.is_loopback:
            return cleaned
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
            raise DomainError(
                code="WEBHOOK_URL_BLOCKED",
                message=f"보안 정책상 허용되지 않는 웹훅 대상 IP입니다: {host}",
                status_code=400,
            )
        if allow_wildcard or host in normalized_allowlist:
            return cleaned
        raise DomainError(
            code="WEBHOOK_URL_BLOCKED",
            message=(
                f"로컬 루프백 외 웹훅 대상 호스트({host})는 기본 차단됩니다. "
                "필요 시 --webhook-allowed-hosts 옵션으로 명시적으로 허용하세요."
            ),
            status_code=400,
        )

    is_local_domain = (
        host in _DEFAULT_ALLOWED_WEBHOOK_HOSTS
        or host.endswith(".localhost")
        or host.endswith(".local")
    )
    if is_local_domain or allow_wildcard or host in normalized_allowlist:
        return cleaned

    raise DomainError(
        code="WEBHOOK_URL_BLOCKED",
        message=(
            f"로컬 외 웹훅 대상 호스트({host})는 기본 차단됩니다. "
            "필요 시 --webhook-allowed-hosts 옵션으로 명시적으로 허용하세요."
        ),
        status_code=400,
    )


@dataclass(frozen=True)
class AmountBreakdown:
    """Exact integer amount breakdown satisfying supplied + vat + tax_free == total."""

    total_amount: int
    balance_amount: int
    supplied_amount: int
    vat: int
    tax_free_amount: int


def compute_amounts(total_amount: int, tax_free_amount: int = 0) -> AmountBreakdown:
    """Compute supplied_amount and VAT using Korean 10% VAT-inclusive integer arithmetic."""
    if total_amount <= 0:
        raise DomainError(
            code="INVALID_AMOUNT",
            message="결제 금액은 0보다 커야 합니다.",
            status_code=400,
        )
    if tax_free_amount < 0 or tax_free_amount > total_amount:
        raise DomainError(
            code="INVALID_TAX_FREE_AMOUNT",
            message="면세 금액은 0 이상 총 결제 금액 이하여야 합니다.",
            status_code=400,
        )
    taxable = total_amount - tax_free_amount
    supplied = round(taxable * 10 / 11)
    vat = taxable - supplied
    return AmountBreakdown(
        total_amount=total_amount,
        balance_amount=total_amount,
        supplied_amount=supplied,
        vat=vat,
        tax_free_amount=tax_free_amount,
    )


def compute_cancel_vat(cancel_amount: int, tax_free_amount: int = 0) -> int:
    """Compute VAT portion of a cancel amount."""
    taxable = max(0, cancel_amount - tax_free_amount)
    supplied = round(taxable * 10 / 11)
    return taxable - supplied


@dataclass(frozen=True)
class CancelTransition:
    """Result of applying a validated cancellation to a payment."""

    cancel_amount: int
    cancel_tax_free_amount: int
    cancel_vat_amount: int
    new_balance_amount: int
    new_canceled_amount: int
    new_supplied_amount: int
    new_vat: int
    new_tax_free_amount: int
    is_full_cancel: bool


def evaluate_cancel(
    *,
    total_amount: int,
    balance_amount: int,
    canceled_amount: int,
    remaining_tax_free_amount: int,
    requested_cancel_amount: int | None,
    requested_tax_free_amount: int | None = None,
    exceed_code: str = "EXCEED_CANCEL_AMOUNT",
    invalid_amount_code: str = "INVALID_CANCEL_AMOUNT",
    already_canceled_code: str = "ALREADY_CANCELED_PAYMENT",
) -> CancelTransition:
    """Validate and calculate balances for a full or partial cancellation."""
    if balance_amount <= 0:
        raise DomainError(
            code=already_canceled_code,
            message="이미 전액 취소된 결제입니다.",
            status_code=400,
        )

    amount = balance_amount if requested_cancel_amount is None else requested_cancel_amount
    if amount <= 0:
        raise DomainError(
            code=invalid_amount_code,
            message="취소 금액은 0보다 커야 합니다.",
            status_code=400,
        )
    if amount > balance_amount:
        raise DomainError(
            code=exceed_code,
            message=f"취소 요청 금액({amount})이 취소 가능 잔액({balance_amount})을 초과합니다.",
            status_code=400,
        )

    if requested_tax_free_amount is None:
        cancel_tax_free = min(remaining_tax_free_amount, amount)
    else:
        if requested_tax_free_amount < 0 or requested_tax_free_amount > amount:
            raise DomainError(
                code="INVALID_TAX_FREE_AMOUNT",
                message="취소 면세 금액이 유효하지 않습니다.",
                status_code=400,
            )
        if requested_tax_free_amount > remaining_tax_free_amount:
            raise DomainError(
                code="EXCEED_TAX_FREE_AMOUNT",
                message="취소 면세 금액이 남은 면세 금액을 초과합니다.",
                status_code=400,
            )
        cancel_tax_free = requested_tax_free_amount

    remaining_taxable_before = balance_amount - remaining_tax_free_amount
    if amount - cancel_tax_free > remaining_taxable_before:
        raise DomainError(
            code="INVALID_TAX_FREE_AMOUNT",
            message=(
                "과세 취소 금액이 남은 과세 가능 잔액을 초과합니다 "
                "(면세 취소 금액을 함께 지정하세요)."
            ),
            status_code=400,
        )

    new_balance = balance_amount - amount
    new_canceled = canceled_amount + amount
    if new_canceled > total_amount:
        raise DomainError(
            code=exceed_code,
            message="누적 취소 금액이 총 결제 금액을 초과할 수 없습니다.",
            status_code=400,
        )

    new_tax_free = remaining_tax_free_amount - cancel_tax_free
    cancel_vat = compute_cancel_vat(amount, cancel_tax_free)
    remaining_taxable = new_balance - new_tax_free
    new_supplied = round(remaining_taxable * 10 / 11) if remaining_taxable > 0 else 0
    new_vat = remaining_taxable - new_supplied if remaining_taxable > 0 else 0

    return CancelTransition(
        cancel_amount=amount,
        cancel_tax_free_amount=cancel_tax_free,
        cancel_vat_amount=cancel_vat,
        new_balance_amount=new_balance,
        new_canceled_amount=new_canceled,
        new_supplied_amount=new_supplied,
        new_vat=new_vat,
        new_tax_free_amount=new_tax_free,
        is_full_cancel=(new_balance == 0),
    )


class CancelRecord(BaseModel):
    """Internal representation of a payment cancellation."""

    id: str
    payment_id: str
    provider: ProviderName
    cancel_amount: int
    tax_free_amount: int = 0
    vat_amount: int = 0
    cancel_reason: str
    refundable_amount: int
    status: str = "DONE"
    metadata: dict[str, Any] = Field(default_factory=dict)
    canceled_at: str


class PaymentRecord(BaseModel):
    """Internal representation of a payment across all providers."""

    id: str
    provider: ProviderName
    payment_key: str | None = None
    order_id: str | None = None
    status: str
    currency: str = "KRW"
    total_amount: int
    balance_amount: int
    supplied_amount: int
    vat: int
    tax_free_amount: int = 0
    canceled_amount: int = 0
    secret: str | None = None
    method: str | None = None
    customer_key: str | None = None
    billing_key: str | None = None
    pg_token: str | None = None
    pg_token_used: bool = False
    cid: str | None = None
    sid: str | None = None
    item_name: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str
    approved_at: str | None = None
    cancels: list[CancelRecord] = Field(default_factory=list)


class BillingKeyRecord(BaseModel):
    """Internal representation of an issued billing key."""

    id: str
    provider: ProviderName
    billing_key: str
    customer_key: str | None = None
    card_number: str | None = None
    status: str = "ACTIVE"
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class WebhookDeliveryRecord(BaseModel):
    """Recorded webhook delivery attempt."""

    id: str
    provider: ProviderName
    event_type: str
    event_id: str
    target_url: str
    request_headers: dict[str, str]
    request_body: str
    response_status: int | None = None
    response_body: str | None = None
    duration_ms: float | None = None
    attempt: int = 1
    success: bool = False
    error: str | None = None
    created_at: str
