"""Sealed contract tests for PG spec change watcher & GitHub Actions workflow."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import get_args

from localkpay.core.models import ProviderName

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "pg-spec-watch.yml"
SCRIPT_PATH = REPO_ROOT / "scripts" / "pg_spec_watch.py"
EXPECTED_PROVIDERS = set(get_args(ProviderName))


def _load_watcher_module() -> ModuleType:
    assert SCRIPT_PATH.is_file(), f"Missing watcher script: {SCRIPT_PATH}"
    spec = importlib.util.spec_from_file_location("pg_spec_watch", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_workflow_file_exists_and_has_required_sections() -> None:
    assert WORKFLOW_PATH.is_file(), f"Missing workflow file: {WORKFLOW_PATH}"
    content = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert "schedule:" in content
    assert "cron:" in content
    assert "workflow_dispatch:" in content
    assert "issues: write" in content
    assert "scripts/pg_spec_watch.py" in content
    assert any(
        marker in content
        for marker in ("gh issue create", "actions/github-script", "issues.create")
    ), "Workflow must create a GitHub Issue when PG spec changes are detected."


def test_watcher_script_covers_all_five_providers() -> None:
    mod = _load_watcher_module()
    targets = getattr(mod, "PG_SPEC_TARGETS", None)
    assert isinstance(targets, dict), "PG_SPEC_TARGETS must be a dict mapping provider -> URL"
    assert EXPECTED_PROVIDERS.issubset(set(targets.keys())), (
        f"PG_SPEC_TARGETS must include all 5 providers: {sorted(EXPECTED_PROVIDERS)}"
    )
    for provider in EXPECTED_PROVIDERS:
        url = targets[provider]
        assert isinstance(url, str) and url.startswith("https://"), (
            f"Target URL for {provider} must be an https:// string"
        )


def test_normalize_and_hash_ignores_whitespace_noise() -> None:
    mod = _load_watcher_module()
    h1 = mod.compute_spec_hash("  POST /v1/payments/confirm  \n\n  status: DONE \r\n")
    h2 = mod.compute_spec_hash("POST /v1/payments/confirm\nstatus: DONE")
    h3 = mod.compute_spec_hash("POST /v2/payments/confirm\nstatus: DONE")

    assert isinstance(h1, str) and len(h1) == 64
    assert h1 == h2, "Whitespace-only differences must produce the same spec hash"
    assert h1 != h3, "Meaningful spec changes must produce a different hash"


def test_detect_changes_returns_empty_when_unchanged() -> None:
    mod = _load_watcher_module()
    baseline = {"toss": "a" * 64, "kakaopay": "b" * 64}
    assert mod.detect_changes(dict(baseline), baseline) == []


def test_detect_changes_reports_modified_and_new_providers() -> None:
    mod = _load_watcher_module()
    baseline = {"toss": "a" * 64, "kakaopay": "b" * 64}
    current = {"toss": "c" * 64, "kakaopay": "b" * 64, "naverpay": "d" * 64}

    changes = mod.detect_changes(current, baseline)
    assert isinstance(changes, list)
    by_provider = {item["provider"]: item for item in changes}

    assert set(by_provider.keys()) == {"toss", "naverpay"}
    assert by_provider["toss"]["old_hash"] == "a" * 64
    assert by_provider["toss"]["new_hash"] == "c" * 64
    assert by_provider["naverpay"]["new_hash"] == "d" * 64


def test_build_issue_body_contains_provider_and_hashes() -> None:
    mod = _load_watcher_module()
    changes = [
        {
            "provider": "toss",
            "old_hash": "1" * 64,
            "new_hash": "2" * 64,
        }
    ]
    body = mod.build_issue_body(changes)
    assert isinstance(body, str) and len(body.strip()) > 20
    assert "toss" in body.lower()
    assert "11111111" in body
    assert "22222222" in body


def test_watcher_cli_help_exits_zero() -> None:
    assert SCRIPT_PATH.is_file(), f"Missing watcher script: {SCRIPT_PATH}"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"--help failed: {proc.stderr}"
    assert "usage" in (proc.stdout + proc.stderr).lower()
