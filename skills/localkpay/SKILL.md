---
name: localkpay
description: >
  Integration and usage cheatsheet for localkpay (v1.0+).
  Use when installing, starting, seeding, or running `localkpay` commands against the local Korean PG sandbox (Toss Payments v2, PortOne V2, NicePayments v1, KakaoPay v1, NaverPay),
  or debugging payment lifecycles, 504 net-cancel (`commit_then_fail`), idempotency `409 Conflict`, or HMAC-SHA256 webhook verification issues.
  Do not use for modifying localkpay's own FastAPI/SQLite source code or real production PG integrations.
---

# localkpay Cheatsheet (v1.0+)

## Install & Prerequisites
- **Runtime:** Python 3.12+ (or Docker via `ghcr.io/meowbutlerdev/localkpay:latest`).
- **Install:** `pip install localkpay` (or zero-install via `uvx localkpay serve`).
- **Required Env / Config:** Point your app's PG `BASE_URL` to `http://localhost:8787` (NicePay uses `/nicepay`; optional aliases: `/toss`, `/portone`, `/kakaopay`, `/naverpay`). Server env vars: `LOCALKPAY_PORT` (`8787`), `LOCALKPAY_DB_PATH` (`memory`), `LOCALKPAY_WEBHOOK_URL`, `LOCALKPAY_AUTO_WEBHOOK`, `LOCALKPAY_CORS_ORIGINS`, `LOCALKPAY_WEBHOOK_ALLOWED_HOSTS`.

## Quick Start (Golden Path)
Use this minimal canonical pattern as the default starting point:

```bash
# Start local sandbox with auto-webhook dispatch
localkpay serve --port 8787 --webhook-url http://localhost:3000/webhooks --auto-webhook &

# Reset state and seed a payment before a test case
localkpay reset --json
localkpay seed --provider toss --amount 10000 --order-id ord-1 --status READY --json
```

## Core API / Command Reference
Focus on the 80% most-used entry points:

| Symbol / Command | Purpose | Key Options / Notes |
| :--- | :--- | :--- |
| `localkpay serve` | Starts FastAPI PG & webhook sandbox server | `--port 8787`, `--db ./sandbox.db`, `--webhook-url <URL>`, `--auto-webhook`, `--cors-origins <URLS>`, `--webhook-allowed-hosts <HOSTS>`, `--config <scenario.yaml>` |
| `localkpay seed` | Pre-seeds a payment record | `--provider <toss\|portone\|nicepay\|kakaopay\|naverpay>`, `--amount`, `--order-id`, `--status`, `--json` |
| `localkpay reset` | Clears payments, faults, and webhook deliveries | `--json`; run before each isolated test scenario |
| `localkpay fault add` | Injects deterministic network/PG faults | `--path "/v1/payments/confirm"`, `--mode <delay\|http_error\|timeout\|commit_then_fail>`, `--status 504`, `--times 1`, `--json` |
| `localkpay trigger` | Dispatches signed or chaos webhooks | `--provider <toss\|portone\|nicepay>`, `--event`, `--id`, `--repeat`, `--out-of-order`, `--corrupt-signature`, `--stale-timestamp`, `--json` |
| `localkpay replay` | Replays a single recorded webhook delivery | `--id <whd_...>`, `--url <URL>`, `--resign/--no-resign`, `--json` |
| `localkpay scenario` | Lists or applies YAML/JSON scenario presets | `scenario list --json`, `scenario apply --file <path> \| --preset <name> [--reset \| --no-reset] [--timeout <sec>] --json` (built-in presets default to `reset: true`, wiping existing state; pass `--no-reset` to preserve it) |
| `localkpay inspect` | Queries payments, webhook deliveries, request logs, or Idempotency-Key history | `--provider <name>`, `--deliveries`, `--requests`, `--idempotency`, `--idempotency-key <key>` (with `--requests` or `--idempotency`), `--json` |
| `localkpay verify-webhook` | Verifies raw-byte HMAC/SHA-256 webhook signatures | `--provider`, `--secret <SECRET>`, `--headers '<JSON>'`, `--body '<RAW>'`, `--json` |

## Common Recipes
- **Default Auth Credentials:**
  - Toss v2: `Authorization: Basic base64("test_sk_localkpay:")`
  - PortOne V2 (`/payments/...`, `/billing-keys/...`, `/payment-schedules/...`, `/portone/...`): `Authorization: PortOne test_portone_secret_localkpay`
  - NicePayments v1 (`/nicepay/v1/payments/...`, `/nicepay/v1/subscribe/...`): `Authorization: Basic base64("S2_test_nicepay_client:test_nicepay_secret_localkpay")`
  - KakaoPay v1 (`/online/v1/payment/...`, `/kakaopay/...`): `Authorization: SECRET_KEY test_kakaopay_secret_localkpay`
  - NaverPay (`/payments/v2/...`, `/payments/v1/cancel`, `/payments/v2.2/list/history`, `/payments/recurrent/...`, `/naverpay/...`): `X-Naver-Client-Id: test_npay_client_id`, `X-Naver-Client-Secret: test_npay_client_secret`
  - Webhook HMAC secret: `whsec_dGVzdF93ZWJob29rX3NlY3JldF9sb2NhbGtwYXk=`
- **504 Net-Cancel (망취소) Simulation:** Run `localkpay fault add --path "/v1/payments/confirm" --mode commit_then_fail --status 504 --times 1 --json`, confirm your app queries `GET /v1/payments/{key}` and calls `/cancel`, then check `localkpay inspect --provider toss --json`.
- **Error Handling & Exit Codes:** Always pass `--json` in scripts/CI and inspect exit codes: `0` (ok), `2` (usage/request error), `3` (sandbox unreachable), `4` (invalid webhook signature or stale timestamp).

## Pitfalls & Anti-Patterns (Read Before Writing Code)
- **Do NOT** re-serialize webhook JSON before HMAC verification — **Use** the exact raw UTF-8 request bytes when verifying signatures.
- **Do NOT** send `Authorization: KakaoAK ...` for KakaoPay v1 — **Use** `Authorization: SECRET_KEY test_kakaopay_secret_localkpay`.
- **Do NOT** reuse a KakaoPay `pg_token` or NaverPay `paymentId` after approval (returns `400`), or reuse an `Idempotency-Key` with a different payload (returns `409 Conflict`) — **Use** a fresh token/key per distinct request.
- **Do NOT** trigger mock checkout state transitions via `GET /_mock/...?...` — **Use** `POST` with form field `action=approve|cancel|fail` (`303 See Other`).
- **Gotcha:** Outbound webhook targets default to loopback (`localhost`, `127.0.0.1`, `::1`), `host.docker.internal`, and `*.localhost`/`*.local`; pass `--webhook-allowed-hosts` (`LOCALKPAY_WEBHOOK_ALLOWED_HOSTS`) for Docker Compose service names or other hosts. NicePayments v1 is mounted only under `/nicepay/v1/...` (not root `/v1/...`), and the default DB is in-memory (`:memory:`) unless `--db` is set.

## Verify Integration
Run this to confirm installation and configuration work:

```bash
localkpay --version && curl -sf http://localhost:8787/health
```
