---
name: release-localkpay
description: >
  Verifies release readiness for a localkpay Release Please PR before merging to main for automated PyPI and GHCR publishing.
  Use when inspecting a Release Please PR, verifying uv.lock and pyproject.toml version sync, or troubleshooting release-please.yml publishing failures.
  Do not use for feature development, bug fixes, or manually editing version numbers or CHANGELOG.md.
---

# Verify a `localkpay` Release Please Release

## Goal
Confirm that the Release Please PR (`chore(release): X.Y.Z`) cleanly synchronizes `pyproject.toml`, `uv.lock`, `.release-please-manifest.json`, and `CHANGELOG.md`, passes all CI/container checks, and is ready to merge on `main` for automated PyPI (OIDC) and multi-arch GHCR publishing.

## Prerequisites
- Read `.github/workflows/release-please.yml`, `release-please-config.json`, and `.release-please-manifest.json`.
- Read `.github/workflows/ci.yml` to verify the required `verify` gate status check (which aggregates `test-python` and `docker-smoke`).
- Confirm all intended feature/fix PRs have been Squash-merged into `main` with Conventional Commit titles.

## Workflow
1. **Inspect the Release Please PR diff:** Verify `pyproject.toml` (`project.version`), `uv.lock` (`localkpay` package version), `.release-please-manifest.json`, and `CHANGELOG.md` all reflect the expected SemVer version (`src/localkpay/__init__.py` reads `__version__` dynamically via `importlib.metadata`).
2. **Run full local verification (if checking out the release branch):**
   - `uv lock --check`
   - `uv sync --frozen`
   - `uv run ruff check .`
   - `uv run mypy src`
   - `uv run pytest -v`
   - `uv build`
3. **Verify container build (if Docker is available):** Run `docker build -t localkpay:ci .` and verify `GET /health` returns `200` and `GET /` serves the dashboard.
4. **Approve & merge Release PR (only after explicit user confirmation):** Merging the Release PR into `main` triggers `.github/workflows/release-please.yml` to create the `vX.Y.Z` tag and GitHub Release, then run `build` → `publish-pypi` (OIDC) and `publish-ghcr` (`linux/amd64`, `linux/arm64`).

## Constraints
- Never manually edit version numbers (`pyproject.toml`, `uv.lock`, `.release-please-manifest.json`) or `CHANGELOG.md` outside of Release Please unless recovering from a broken release with explicit user approval.
- Never commit `dist/` build outputs to Git.
- Never push directly to `main` or merge a Release PR without explicit user confirmation.

## Verification Checklist
- [ ] `pyproject.toml`, `uv.lock`, and `.release-please-manifest.json` all contain the exact same target version.
- [ ] `uv lock --check && uv run ruff check . && uv run mypy src && uv run pytest -v && uv build` all succeed.
- [ ] All required CI checks on the Release PR are green.
- [ ] Working tree is clean of untracked `dist/` or temporary files.
