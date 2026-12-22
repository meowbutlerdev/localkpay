---
name: webhook-and-chaos
description: >
  Adds or modifies webhook event payloads, real HMAC-SHA256 signing/verification, or chaos fault injection rules in localkpay.
  Use when editing src/localkpay/webhooks/, src/localkpay/chaos/, or fault/webhook endpoints in src/localkpay/admin/router.py.
  Do not use for standard PG CRUD endpoints that do not touch webhooks or fault injection.
---

# Modify Webhooks & Chaos Fault Injection

## Goal
Implement deterministic webhook delivery, raw-byte HMAC-SHA256 verification, or chaos fault modes (including `commit_then_fail` net-cancel) with real cryptographic tests.

## Prerequisites
- Read `src/localkpay/webhooks/signer.py` and `src/localkpay/webhooks/dispatcher.py`.
- Read `src/localkpay/chaos/engine.py`, `src/localkpay/chaos/models.py`, and `sandbox_middleware` in `src/localkpay/app.py`.
- Read `tests/test_webhook_chaos.py` and `tests/test_chaos_and_net_cancel.py` for real-byte signature and net-cancel test patterns.
- Confirm whether the change affects webhook signing headers, chaos fault modes, or CLI exit-code contracts.

## Workflow
1. **Preserve raw-byte signing (`src/localkpay/webhooks/signer.py`):** Compute and verify HMAC-SHA256 over exact raw UTF-8 bytes—never re-serialize JSON payloads before verification.
2. **Extend dispatch & chaos behavior (`dispatcher.py`, `chaos/engine.py`):** Support deterministic triggers (`--repeat`, `--out-of-order`, `--corrupt-signature`, `--stale-timestamp`) and record every delivery attempt in SQLite so `/_sandbox/webhooks/deliveries` and `localkpay inspect --deliveries --json` stay accurate.
3. **Guard idempotency interaction (`src/localkpay/app.py`):** Ensure `5xx`, `401`/`403`/`422`, and `commit_then_fail` fault responses are never cached by `IdempotencyStore`, while `commit_then_fail` still commits payment state before returning the fault status.
4. **Update CLI & tests:** Keep `localkpay trigger`, `fault`, and `verify-webhook` compliant with `--json` and exit codes (`0`=ok, `2`=usage, `3`=unreachable, `4`=invalid signature). Add tests in `tests/test_webhook_chaos.py` and `tests/test_chaos_and_net_cancel.py`.

## Constraints
- Never mock HMAC/SHA-256 signing or verification functions in tests or endpoints.
- Keep `CORSMiddleware` registered after `sandbox_middleware` in `src/localkpay/app.py` so early fault responses still carry CORS headers.

## Verification Checklist
- [ ] `uv run ruff check . && uv run mypy src` pass with 0 errors.
- [ ] `uv run pytest tests/test_webhook_chaos.py tests/test_chaos_and_net_cancel.py -v` passes.
- [ ] `uv run pytest -v` passes with no skipped or weakened assertions.
- [ ] CLI exit codes (`0/2/3/4`) and `--json` output verified in `tests/test_cli.py`.
