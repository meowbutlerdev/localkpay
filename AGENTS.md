# AGENTS.md

## Project Overview
- **Purpose:** Stateful local PG and webhook mock sandbox CLI/server for Korean payment gateways (Toss Payments v2, PortOne V2, NicePayments v1, KakaoPay v1, NaverPay) with deterministic fault injection and real HMAC-SHA256 webhook verification.
- **Tech Stack:** Python 3.12+ (CI tests 3.12 & 3.13), FastAPI, Pydantic v2, Typer, SQLite, `uv`, `hatchling`, Ruff, Mypy (`strict = true`), Pytest (`pytest-asyncio`).
- **Entry Points:**
  - `src/localkpay/app.py` — FastAPI app factory, idempotency/chaos middleware, and PG router mounting.
  - `src/localkpay/cli/main.py` — Typer CLI (`serve`, `seed`, `reset`, `inspect`, `fault`, `trigger`, `verify-webhook`).
  - `src/localkpay/admin/router.py` — `/_sandbox/*` control plane API.

## Commands
Run these commands to verify changes before finishing any task:
- **Install:** `uv sync`
- **Dev:** `uv run localkpay serve` (default port `8787`, supports `--auto-webhook`)
- **Test:** `uv run pytest -v` (single file: `uv run pytest tests/test_core.py -v`)
- **Lint & Format:** `uv run ruff check .`
- **Typecheck / Build:** `uv run mypy src && uv build`

## Architecture & Conventions
- **Layering:** `src/localkpay/core/` (SQLite `db.py`, shared CRUD `repository.py`, invariants `models.py`, `idempotency.py`, `errors.py`) ← `providers/{toss,portone,nicepay,kakaopay,naverpay}/` (each with `schemas.py`, `service.py`, `router.py`), `chaos/`, `webhooks/`, `admin/`, and `cli/`.
- **Router Mount Order (`src/localkpay/app.py`):** Providers mount at both root and `/<provider>` (NicePay uses `/nicepay/v1/...` to avoid colliding with Toss `/v1/...`). Always mount NaverPay before PortOne so static `/payments/v1/cancel` resolves to NaverPay. Register `CORSMiddleware` after `sandbox_middleware` so CORS runs outermost.
- **Payment & Idempotency Invariants:** Maintain `supplied_amount + vat + tax_free_amount == total_amount`; cumulative partial cancels cannot exceed `total_amount` and auto-transition to full cancel at `balance_amount == 0`. Reject canceling unapproved payments or re-approving approved/expired ones; invalidate KakaoPay `pg_token` and NaverPay `paymentId` after single use. `POST` + `Idempotency-Key` replays identical payloads and returns `409 Conflict` on mismatch; never cache `401`/`403`/`422`, `5xx`, or `commit_then_fail` responses.
- **Webhook Integrity & CLI Contract:** Never mock HMAC/SHA-256 signing in webhook tests or verification endpoints; verify exact raw bytes. All CLI commands must support `--json` and exit codes `0` (ok), `2` (usage), `3` (unreachable), `4` (invalid signature).
- **Branching & Releases:** `main` is the single long-lived branch (both latest development and release branch) and is protected. Always cut a short-lived branch from `main` (e.g., `feat/...`, `fix/...`) and merge via Pull Request after all required CI checks (`verify`) pass.
- **Commits & Versioning:** Follow Conventional Commits (`feat:`, `fix:`, `perf:`, `deprecated:`, `removed:`, `security:`, etc.). Versions (`pyproject.toml`, `uv.lock`) and `CHANGELOG.md` are automated by Release Please (`.github/workflows/release-please.yml`) on `main`. Update `README.md` and `examples/` when APIs, CLI flags, or providers change.
- **Docs Links:** For links to files, sections, or images within this repository in public markdown docs, use absolute GitHub URLs (`https://github.com/meowbutlerdev/localkpay/...`) instead of relative paths so they do not break on PyPI or external registries. External third-party URLs (e.g., PyPI, Docker/GHCR, official PG docs) should keep their own direct URLs.

## Boundaries
- **Always:**
  - Create a dedicated branch from up-to-date `main` before making edits; keep `main` always releasable.
  - Run `uv run ruff check .`, `uv run mypy src`, and `uv run pytest -v` before concluding.
  - Keep changes scoped to the requested task; reuse `src/localkpay/core/repository.py` for payment/cancel persistence.
  - Read existing sibling provider or test modules before introducing new patterns.
  - Keep `README.md`, all localized README variants (`README.*.md`, if present), and `skills/localkpay/SKILL.md` in sync whenever public APIs, CLI flags, default credentials, or PG routes change.
- **Ask First:**
  - Adding new runtime dependencies in `pyproject.toml` or changing the package manager.
  - Modifying SQLite schema in `src/localkpay/core/db.py`, public `/_sandbox/*` contracts, or `.github/workflows/`.
  - Deleting files or changing release/Docker/security defaults.
- **Never:**
  - Push or commit directly to `main` (branch protection is enabled; all changes must go through a PR).
  - Manually edit version numbers (`pyproject.toml`, `uv.lock`, `.release-please-manifest.json`) or `CHANGELOG.md` (managed automatically by Release Please).
  - Commit secrets, `.env` files, `.venv/`, or build artifacts under `dist/`.
  - Skip failing tests (`@pytest.mark.skip`), weaken assertions, or suppress Ruff/Mypy errors without fixing root causes.
  - Mock HMAC/SHA-256 signature computation in webhook verification tests.

## Skills & Further Context
Load internal development skills under `.agents/skills/` only when performing their specific workflow:
- `add-pg-provider` — Adding a new Korean PG provider or extending provider endpoints and error formats.
- `webhook-and-chaos` — Adding or modifying webhook events, HMAC-SHA256 signing/verification, or chaos fault rules.
- `release-localkpay` — Reviewing and verifying a Release Please PR before merging to publish PyPI and GHCR artifacts.

Additional references:
- Public user integration cheatsheet (for external consumers, not repo development): `skills/localkpay/SKILL.md`
- See [CONTRIBUTING.md](https://github.com/meowbutlerdev/localkpay/blob/main/CONTRIBUTING.md) and [SECURITY.md](https://github.com/meowbutlerdev/localkpay/blob/main/SECURITY.md).
