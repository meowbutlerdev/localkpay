---
name: add-pg-provider
description: >
  Adds a new Korean payment gateway (PG) provider or extends provider endpoints, schemas, and error formats in localkpay.
  Use when adding or modifying files under src/localkpay/providers/ or wiring new provider routes in src/localkpay/app.py.
  Do not use for webhook-only signature/chaos changes or release packaging tasks.
---

# Add or Extend a PG Provider

## Goal
Implement a deterministic PG provider package under `src/localkpay/providers/<name>/` that reuses shared SQLite persistence, enforces amount/status/idempotency invariants, and passes full integration tests.

## Prerequisites
- Read `src/localkpay/providers/toss/schemas.py`, `service.py`, and `router.py` as the reference provider layout.
- Read `src/localkpay/core/repository.py`, `src/localkpay/core/models.py`, and `src/localkpay/core/idempotency.py`.
- Read `src/localkpay/app.py` to check router mount order and `domain_error_handler` / `_build_idempotency_conflict_body` provider shapes.
- Confirm the target provider's route prefix and auth header contract do not collide with existing providers.

## Workflow
1. **Create provider modules (`src/localkpay/providers/<name>/`):** Add `__init__.py`, `schemas.py` (Pydantic v2 models), `service.py` (state transitions and auth checks), and `router.py` (prefixable `build_<name>_router(prefix: str)`).
2. **Reuse core persistence & invariants:** Persist payments and cancels via `insert_payment`, `insert_cancel`, and `fetch_cancels_for_payment` in `src/localkpay/core/repository.py`. Enforce `supplied_amount + vat + tax_free_amount == total_amount`, prevent cumulative partial cancels above `total_amount`, and auto-transition to full cancel when `balance_amount == 0`.
3. **Register provider in core & app:**
   - Add the provider to `ProviderName` in `src/localkpay/core/models.py`.
   - Update `infer_provider_and_endpoint` in `src/localkpay/core/idempotency.py`.
   - Add provider-specific error/conflict body formatting in `src/localkpay/app.py` and mount the router carefully (keep NaverPay mounted before PortOne; avoid `/v1/...` collisions like NicePay's `/nicepay` prefix).
   - Update `/_sandbox/seed` or CLI `--provider` options in `src/localkpay/admin/router.py` and `src/localkpay/cli/main.py` if applicable.
   - Register the provider's official API doc URL in `PG_SPEC_TARGETS` (`scripts/pg_spec_watch.py`) and refresh `.github/pg-watch-state.json` via `--update-state`.
4. **Add integration tests (`tests/test_<name>.py`):** Mirror `tests/test_toss_v2.py` covering auth failures, approval, single-use tokens, partial/full cancel, idempotency replay/`409`, and auto-webhook dispatch.

## Constraints
- Never bypass `DomainError` or amount/state-machine checks.
- Never allow re-approving already approved/expired payments or canceling unapproved payments.
- Keep `mypy --strict` and `ruff` clean with full type annotations.

## Verification Checklist
- [ ] `uv run ruff check .` passes with 0 errors.
- [ ] `uv run mypy src` passes with 0 errors.
- [ ] `uv run pytest tests/test_<name>.py -v && uv run pytest -v` passes.
- [ ] `README.md`, `examples/`, and `skills/localkpay/SKILL.md` updated if user-facing routes, CLI flags, or default credentials changed.
