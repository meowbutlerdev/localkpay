---
name: localkpay
description: Use localkpay to deterministically test Toss Payments v2, PortOne V2, NicePayments v1, KakaoPay, and NaverPay payment lifecycles, partial cancels, net-cancel timeouts, and HMAC/SHA-256 webhook edge cases locally without real PG accounts.
---

# localkpay Agent Skill

`localkpay` is a stateful local PG & webhook mock sandbox (`http://localhost:8787`). Point your app's PG `BASE_URL` to `http://localhost:8787` (or `/toss`, `/portone`, `/nicepay`, `/kakaopay`, `/naverpay`) and run tests deterministically.

## 1. Start & Reset Sandbox

```bash
# Start with auto-webhook enabled on confirm/cancel
uv run localkpay serve --port 8787 --webhook-url http://localhost:3000/webhooks --auto-webhook &

# Reset state before each test scenario
uv run localkpay reset --json
```

Default auth credentials:
- Toss v2: `Authorization: Basic base64("test_sk_localkpay:")`
- PortOne V2: `Authorization: PortOne test_portone_secret_localkpay`
- NicePayments v1: `Authorization: Basic base64("S2_test_nicepay_client:test_nicepay_secret_localkpay")` (base URL `/nicepay`)
- KakaoPay v1: `Authorization: SECRET_KEY test_kakaopay_secret_localkpay` (never `KakaoAK`)
- NaverPay: `X-Naver-Client-Id: test_npay_client_id`, `X-Naver-Client-Secret: test_npay_client_secret`
- Webhook secret: `whsec_dGVzdF93ZWJob29rX3NlY3JldF9sb2NhbGtwYXk=`

## 2. Core Test Flows

### Seed & Partial/Full Cancel
```bash
uv run localkpay seed --provider toss --amount 10000 --order-id ord-1 --status READY --json
uv run localkpay seed --provider naverpay --amount 12000 --order-id np-1 --status ADMISSION --json
uv run localkpay inspect --provider toss --json
```

### Net-Cancel (망취소) via `commit_then_fail`
```bash
uv run localkpay fault add --path "/v1/payments/confirm" --mode commit_then_fail --status 504 --times 1 --json
# Verify your app queries GET /v1/payments/{key} and calls /cancel
uv run localkpay inspect --provider toss --json
```

### Webhook Chaos & Verification
```bash
uv run localkpay trigger --provider toss --event deposit.done --id ord-1 --repeat 3 --json
uv run localkpay trigger --provider portone --event payment.paid --id pay-1 --out-of-order --json
uv run localkpay trigger --provider toss --event payment.paid --id ord-1 --corrupt-signature --json
uv run localkpay trigger --provider portone --event payment.paid --id pay-1 --stale-timestamp 600 --json
uv run localkpay inspect --deliveries --json
uv run localkpay verify-webhook --provider toss --secret <SECRET> --headers '<JSON>' --body '<RAW>' --json
```

## 3. Anti-Patterns to Avoid

- Never re-serialize webhook JSON before HMAC verification; verify exact raw bytes.
- Never reuse KakaoPay `pg_token` or NaverPay `paymentId` after approval (returns `400`).
- Never reuse `Idempotency-Key` with a different payload (returns `409 Conflict`).
- Always pass `--json` in scripts; check exit codes (`0`=ok, `2`=usage, `3`=unreachable, `4`=invalid signature).
