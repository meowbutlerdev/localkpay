"""Watch Korean PG official documentation/spec pages for changes.

Computes normalized SHA-256 hashes for each supported PG provider, compares them
against a baseline JSON state file, and builds a Markdown GitHub Issue body
when changes are detected.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx

PG_SPEC_TARGETS: dict[str, str] = {
    "toss": "https://docs.tosspayments.com/reference",
    "portone": "https://developers.portone.io/api/rest-v2/payment",
    "nicepay": "https://github.com/nicepayments/nicepay-manual/blob/main/common/api.md",
    "kakaopay": "https://developers.kakaopay.com/docs/payment/online/common",
    "naverpay": "https://docs.pay.naver.com/docs/common/online-payment-overview/",
}

DEFAULT_STATE_FILE = Path(".github/pg-watch-state.json")
_WHITESPACE_RE = re.compile(r"[ \t]+")


class _VisibleTextExtractor(HTMLParser):
    """Extract visible text from HTML while skipping script and style blocks."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        return "\n".join(self._chunks)


def _strip_html_if_needed(text: str) -> str:
    lowered = text.lstrip().lower()
    if lowered.startswith("<!doctype html") or lowered.startswith("<html"):
        parser = _VisibleTextExtractor()
        parser.feed(text)
        return parser.get_text()
    return text


def normalize_spec_text(text: str) -> str:
    """Normalize line endings and whitespace noise for deterministic hashing."""
    raw = _strip_html_if_needed(text)
    normalized_lines: list[str] = []
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cleaned = _WHITESPACE_RE.sub(" ", line).strip()
        if cleaned:
            normalized_lines.append(cleaned)
    return "\n".join(normalized_lines)


def compute_spec_hash(text: str) -> str:
    """Return the SHA-256 hex digest of normalized spec content."""
    normalized = normalize_spec_text(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def detect_changes(
    current: dict[str, str],
    baseline: dict[str, str],
) -> list[dict[str, str | None]]:
    """Return a list of modified or newly added provider hash records."""
    changes: list[dict[str, str | None]] = []
    for provider in sorted(current.keys()):
        new_hash = current[provider]
        old_hash = baseline.get(provider)
        if old_hash != new_hash:
            changes.append(
                {
                    "provider": provider,
                    "old_hash": old_hash,
                    "new_hash": new_hash,
                    "url": PG_SPEC_TARGETS.get(provider),
                }
            )
    return changes


def build_issue_body(
    changes: list[dict[str, Any]],
    errors: dict[str, str] | None = None,
) -> str:
    """Build a Markdown GitHub Issue body summarizing detected PG spec changes."""
    lines: list[str] = [
        "## PG 공식 문서·스펙 변경 감지",
        "",
        "아래 PG 프로바이더의 공식 문서/스펙 해시 변경이 감지되었습니다. "
        "`localkpay`의 라우터·스키마·에러 코드·웹훅 서명 규격에 영향이 있는지 확인해 주세요.",
        "",
        "| Provider | Previous Hash | Current Hash | Spec URL |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for item in changes:
        provider = str(item["provider"])
        old_hash = item.get("old_hash")
        new_hash = str(item["new_hash"])
        old_display = f"`{str(old_hash)[:12]}`" if old_hash else "_(new)_"
        new_display = f"`{new_hash[:12]}`"
        url = item.get("url") or PG_SPEC_TARGETS.get(provider, "-")
        lines.append(f"| `{provider}` | {old_display} | {new_display} | {url} |")

    if errors:
        lines.extend(
            [
                "",
                "### 수집 실패 항목",
                "",
            ]
        )
        for provider, message in sorted(errors.items()):
            lines.append(f"- `{provider}`: {message}")

    lines.extend(
        [
            "",
            "### 확인 체크리스트",
            "- [ ] 변경된 엔드포인트·요청/응답 필드·에러 코드가 있는지 확인",
            "- [ ] `src/localkpay/providers/<provider>/` 및 `tests/` 업데이트 필요 여부 검토",
            "- [ ] 확인 완료 후 `.github/pg-watch-state.json` 기준 해시 갱신",
        ]
    )
    return "\n".join(lines) + "\n"


def fetch_provider_hashes(
    targets: dict[str, str],
    timeout: float = 15.0,
) -> tuple[dict[str, str], dict[str, str]]:
    """Fetch each target URL and return (hashes, errors)."""
    hashes: dict[str, str] = {}
    errors: dict[str, str] = {}
    headers = {"User-Agent": "localkpay-pg-spec-watch/1.0"}
    with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
        for provider, url in sorted(targets.items()):
            try:
                resp = client.get(url)
                resp.raise_for_status()
                hashes[provider] = compute_spec_hash(resp.text)
            except Exception as exc:
                errors[provider] = str(exc)
    return hashes, errors


def load_baseline(state_file: Path) -> dict[str, str]:
    """Load baseline provider hashes from a JSON file if it exists."""
    if not state_file.is_file():
        return {}
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        prog="pg_spec_watch.py",
        description="Check Korean PG official documentation/spec pages for changes.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_FILE,
        help="Path to JSON baseline hash state file.",
    )
    parser.add_argument(
        "--update-state",
        action="store_true",
        help="Write newly fetched hashes back to --state-file.",
    )
    parser.add_argument(
        "--issue-body-out",
        type=Path,
        default=None,
        help="Write Markdown issue body to this path when changes are detected.",
    )
    parser.add_argument(
        "--providers",
        type=str,
        default=None,
        help="Comma-separated subset of providers to check.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="HTTP request timeout in seconds.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output machine-readable JSON summary.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = parse_args(argv)
    if args.providers:
        selected = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
        unknown = [p for p in selected if p not in PG_SPEC_TARGETS]
        if unknown:
            print(f"Unknown provider(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        targets = {p: PG_SPEC_TARGETS[p] for p in selected}
    else:
        targets = dict(PG_SPEC_TARGETS)

    baseline = load_baseline(args.state_file)
    current, errors = fetch_provider_hashes(targets, timeout=args.timeout)
    changes = detect_changes(current, baseline)

    if args.update_state and current:
        merged = dict(baseline)
        merged.update(current)
        args.state_file.parent.mkdir(parents=True, exist_ok=True)
        args.state_file.write_text(
            json.dumps(merged, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    if args.issue_body_out is not None:
        if changes:
            args.issue_body_out.parent.mkdir(parents=True, exist_ok=True)
            args.issue_body_out.write_text(
                build_issue_body(changes, errors=errors or None),
                encoding="utf-8",
            )
        elif args.issue_body_out.exists():
            args.issue_body_out.unlink()

    summary: dict[str, Any] = {
        "checked": sorted(targets.keys()),
        "changed_count": len(changes),
        "changes": changes,
        "errors": errors,
    }
    if args.as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif changes:
        print(build_issue_body(changes, errors=errors or None))
    elif errors:
        print("PG spec fetch completed with errors:", file=sys.stderr)
        for provider, message in sorted(errors.items()):
            print(f"- {provider}: {message}", file=sys.stderr)
    else:
        print("No PG spec changes detected.")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
