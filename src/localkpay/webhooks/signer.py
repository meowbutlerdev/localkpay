"""HMAC-SHA256 webhook signers and verifiers for Toss Payments v2 and PortOne V2."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class VerifyResult:
    """Result of verifying a webhook signature and timestamp."""

    valid: bool
    reason: str
    matched_signature: str | None = None


def sign_toss_webhook(
    raw_body: str,
    transmission_time: str,
    secret: str,
    *,
    extra_secrets: list[str] | None = None,
) -> str:
    """Generate Toss Payments v2 `tosspayments-webhook-signature` header value.

    Format: `v1:{base64(HMAC_SHA256(secret, f"{raw_body}:{transmission_time}"))}`
    Multiple signatures for secret rotation are comma-separated.
    """
    secrets = [secret]
    if extra_secrets:
        secrets.extend(extra_secrets)

    payload = f"{raw_body}:{transmission_time}".encode()
    signatures: list[str] = []
    for sec in secrets:
        digest = hmac.new(sec.encode("utf-8"), payload, hashlib.sha256).digest()
        b64 = base64.b64encode(digest).decode("ascii")
        signatures.append(f"v1:{b64}")
    return ",".join(signatures)


def verify_toss_webhook(
    *,
    raw_body: str,
    headers: dict[str, str],
    secret: str,
    max_age_sec: int = 300,
    now_epoch: float | None = None,
) -> VerifyResult:
    """Verify Toss Payments v2 webhook HMAC-SHA256 signature and timestamp."""
    norm = {k.lower(): v for k, v in headers.items()}
    sig_header = norm.get("tosspayments-webhook-signature", "").strip()
    trans_time = norm.get("tosspayments-webhook-transmission-time", "").strip()

    if not sig_header:
        return VerifyResult(False, "Missing tosspayments-webhook-signature header.")
    if not trans_time:
        return VerifyResult(False, "Missing tosspayments-webhook-transmission-time header.")

    try:
        parsed_dt = datetime.fromisoformat(trans_time.replace("Z", "+00:00"))
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=UTC)
        ts_epoch = parsed_dt.timestamp()
    except ValueError:
        return VerifyResult(
            False, f"Invalid ISO 8601 transmission time: {trans_time!r}"
        )

    current = time.time() if now_epoch is None else now_epoch
    if max_age_sec > 0 and abs(current - ts_epoch) > max_age_sec:
        return VerifyResult(
            False,
            f"Stale webhook timestamp: delta={abs(current - ts_epoch):.1f}s > {max_age_sec}s",
        )

    expected = sign_toss_webhook(raw_body, trans_time, secret)
    candidates = [part.strip() for part in sig_header.split(",") if part.strip()]
    expected_bytes = expected.encode("utf-8")
    for cand in candidates:
        if hmac.compare_digest(cand.encode("utf-8"), expected_bytes):
            return VerifyResult(True, "Valid Toss v2 webhook signature.", matched_signature=cand)

    return VerifyResult(False, "Toss v2 HMAC-SHA256 signature mismatch.")


def decode_portone_secret(secret: str) -> bytes:
    """Decode Standard Webhooks `whsec_` base64 secret or fallback to UTF-8 bytes."""
    if secret.startswith("whsec_"):
        raw_b64 = secret[len("whsec_") :]
        return base64.b64decode(raw_b64)
    return secret.encode("utf-8")


def sign_portone_webhook(
    raw_body: str,
    webhook_id: str,
    webhook_timestamp: str,
    secret: str,
    *,
    extra_secrets: list[str] | None = None,
) -> str:
    """Generate PortOne V2 (Standard Webhooks) `webhook-signature` header value.

    Format: `v1,{base64(HMAC_SHA256(secret_bytes, f"{webhook_id}.{webhook_timestamp}.{raw_body}"))}`
    Multiple signatures for secret rotation are space-separated per Standard Webhooks spec.
    """
    secrets = [secret]
    if extra_secrets:
        secrets.extend(extra_secrets)

    payload = f"{webhook_id}.{webhook_timestamp}.{raw_body}".encode()
    signatures: list[str] = []
    for sec in secrets:
        key_bytes = decode_portone_secret(sec)
        digest = hmac.new(key_bytes, payload, hashlib.sha256).digest()
        b64 = base64.b64encode(digest).decode("ascii")
        signatures.append(f"v1,{b64}")
    return " ".join(signatures)


def verify_portone_webhook(
    *,
    raw_body: str,
    headers: dict[str, str],
    secret: str,
    max_age_sec: int = 300,
    now_epoch: float | None = None,
) -> VerifyResult:
    """Verify PortOne V2 (Standard Webhooks) HMAC-SHA256 signature and timestamp."""
    norm = {k.lower(): v for k, v in headers.items()}
    webhook_id = norm.get("webhook-id", "").strip()
    webhook_ts = norm.get("webhook-timestamp", "").strip()
    sig_header = norm.get("webhook-signature", "").strip()

    if not webhook_id:
        return VerifyResult(False, "Missing webhook-id header.")
    if not webhook_ts:
        return VerifyResult(False, "Missing webhook-timestamp header.")
    if not sig_header:
        return VerifyResult(False, "Missing webhook-signature header.")

    try:
        ts_int = int(webhook_ts)
    except ValueError:
        return VerifyResult(False, f"Invalid Unix epoch webhook-timestamp: {webhook_ts!r}")

    current = time.time() if now_epoch is None else now_epoch
    if max_age_sec > 0 and abs(current - ts_int) > max_age_sec:
        return VerifyResult(
            False,
            f"Stale webhook timestamp: delta={abs(current - ts_int):.1f}s > {max_age_sec}s",
        )

    try:
        expected = sign_portone_webhook(raw_body, webhook_id, webhook_ts, secret)
    except (binascii.Error, ValueError):
        return VerifyResult(False, "Invalid base64 encoding in whsec_ webhook secret.")
    candidates = [part.strip() for part in sig_header.split() if part.strip()]
    expected_bytes = expected.encode("utf-8")
    for cand in candidates:
        if hmac.compare_digest(cand.encode("utf-8"), expected_bytes):
            return VerifyResult(
                True, "Valid PortOne V2 Standard Webhooks signature.", matched_signature=cand
            )

    return VerifyResult(False, "PortOne V2 HMAC-SHA256 signature mismatch.")


def corrupt_signature_value(sig_header: str) -> str:
    """Flip the last character of a signature value to simulate tampering.

    Uses '0'/'1' so the mutated value differs both case-sensitively (Base64)
    and case-insensitively (hex SHA-256 such as NicePayments).
    """
    if not sig_header:
        return "v1:corrupted"
    last = sig_header[-1]
    flipped = "0" if last != "0" else "1"
    return sig_header[:-1] + flipped


def sign_nicepay_signature(tid: str, amount: int, edi_date: str, secret_key: str) -> str:
    """Compute NicePayments v1 SHA-256 signature: hex(sha256(tid+amount+ediDate+secretKey))."""
    payload = f"{tid}{amount}{edi_date}{secret_key}".encode()
    return hashlib.sha256(payload).hexdigest()


def verify_nicepay_webhook(
    *,
    raw_body: str,
    secret_key: str,
) -> VerifyResult:
    """Verify NicePayments v1 payment notification SHA-256 signature from raw JSON body."""
    import json

    try:
        data = json.loads(raw_body)
    except Exception:
        return VerifyResult(False, "Invalid JSON payload in NicePayments webhook.")
    if not isinstance(data, dict):
        return VerifyResult(False, "NicePayments webhook body must be a JSON object.")

    tid = str(data.get("tid") or "")
    edi_date = str(data.get("ediDate") or "")
    provided_sig = str(data.get("signature") or "")
    amount_raw = data.get("amount")
    if not tid or not edi_date or not provided_sig or amount_raw is None:
        return VerifyResult(
            False,
            "Missing required NicePayments signature fields (tid, amount, ediDate, signature).",
        )
    try:
        amount = int(amount_raw)
    except (TypeError, ValueError):
        return VerifyResult(False, f"Invalid amount field: {amount_raw!r}")

    expected = sign_nicepay_signature(tid, amount, edi_date, secret_key)
    if hmac.compare_digest(
        provided_sig.lower().encode("utf-8"),
        expected.lower().encode("utf-8"),
    ):
        return VerifyResult(
            True, "Valid NicePayments v1 SHA-256 signature.", matched_signature=provided_sig
        )
    return VerifyResult(False, "NicePayments v1 SHA-256 signature mismatch.")
