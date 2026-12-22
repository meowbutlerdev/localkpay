---
name: release-localkpay
description: >
  Prepares a SemVer release of localkpay with synchronized version strings, changelog updates, and distribution checks before tagging vX.Y.Z.
  Use when bumping versions, updating CHANGELOG.md, or validating PyPI/GHCR release readiness on dev/main.
  Do not use for feature development, bug fixes, or routine PRs against dev.
---

# Prepare a `localkpay` SemVer Release

## Goal
Ensure `pyproject.toml`, `src/localkpay/__init__.py`, `CHANGELOG.md`, and distribution artifacts (`uv build` + Docker smoke test) are synchronized and ready for a `vX.Y.Z` tag push.

## Prerequisites
- Read `.github/workflows/release.yml` and `.github/workflows/ci.yml` to verify exact release gates.
- Read `pyproject.toml`, `src/localkpay/__init__.py`, and `CHANGELOG.md`.
- Confirm all target PRs are merged into `dev` and approved for release to `main`.

## Workflow
1. **Sync version strings:** Update `project.version` in `pyproject.toml` and `__version__` in `src/localkpay/__init__.py` to the exact same SemVer string (`X.Y.Z`). `.github/workflows/release.yml` aborts publishing if `tag != v{pyproject_ver}` or `__version__ != pyproject_ver`.
2. **Update `CHANGELOG.md`:** Move entries from `Unreleased` (if present) into `## [X.Y.Z] - YYYY-MM-DD` summarizing user-facing provider, CLI, webhook, and chaos changes.
3. **Run full local verification:**
   - `uv sync --frozen`
   - `uv run ruff check .`
   - `uv run mypy src`
   - `uv run pytest -v`
   - `uv build`
4. **Verify container build (if Docker is available):** Run `docker build -t localkpay:ci .` and verify `GET /health` returns `200` and `GET /` serves the dashboard.
5. **Merge & tag (only after explicit user confirmation):** Merge `dev` into `main`, create annotated tag `vX.Y.Z`, and push to trigger `.github/workflows/release.yml` (PyPI OIDC + multi-arch GHCR).

## Constraints
- Never commit `dist/` build outputs to Git.
- Never push directly to `main` or push release tags without explicit user confirmation.
- Never mismatch `pyproject.toml`, `src/localkpay/__init__.py`, and the `vX.Y.Z` tag.

## Verification Checklist
- [ ] `pyproject.toml` `project.version` equals `localkpay.__version__`.
- [ ] `CHANGELOG.md` includes the new version section and release date.
- [ ] `uv run ruff check . && uv run mypy src && uv run pytest -v && uv build` all succeed.
- [ ] Working tree is clean of untracked `dist/` or temporary files.
