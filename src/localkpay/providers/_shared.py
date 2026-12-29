"""Shared helper utilities reused across PG provider implementations."""

from __future__ import annotations

import html
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def append_query_params(url: str, params: dict[str, str]) -> str:
    """Safely append one or more URL-encoded query parameters, preserving fragment."""
    parts = urlsplit(url)
    query_items = parse_qsl(parts.query, keep_blank_values=True)
    query_items.extend(params.items())
    new_query = urlencode(query_items)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def mask_card_number(
    raw: str | None,
    *,
    default: str = "433012******1234",
    min_masked: int = 0,
    fallback_to_raw: bool = False,
) -> str:
    """Mask the middle digits of a card number while keeping BIN (6) and last 4 digits."""
    if not raw:
        return default
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) >= 10:
        masked_len = max(len(digits) - 10, min_masked)
        return f"{digits[:6]}{'*' * masked_len}{digits[-4:]}"
    return raw if fallback_to_raw else default


def render_mock_checkout_html(
    *,
    page_title: str,
    heading: str,
    id_label: str,
    item_id: str,
    item_name: str,
    amount: int,
    approve_bg: str,
    approve_fg: str,
) -> str:
    """Render a lightweight local mock checkout HTML page for browser / E2E testing."""
    safe_title = html.escape(page_title)
    safe_heading = html.escape(heading)
    safe_label = html.escape(id_label)
    safe_id = html.escape(item_id)
    safe_item = html.escape(item_name)
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <title>{safe_title}</title>
  <style>
    body {{
      font-family: -apple-system, sans-serif;
      max-width: 420px; margin: 48px auto; padding: 24px;
      border: 1px solid #e5e7eb; border-radius: 12px;
    }}
    h1 {{ font-size: 18px; margin-bottom: 12px; }}
    .meta {{ color: #4b5563; font-size: 14px; margin-bottom: 20px; }}
    .actions {{ display: flex; flex-direction: column; gap: 10px; }}
    a.btn {{
      display: block; text-align: center; padding: 12px;
      border-radius: 8px; text-decoration: none; font-weight: 600;
    }}
    a.approve {{ background: {approve_bg}; color: {approve_fg}; }}
    a.cancel {{ background: #e5e7eb; color: #111827; }}
    a.fail {{ background: #fee2e2; color: #991b1b; }}
  </style>
</head>
<body>
  <h1>{safe_heading}</h1>
  <div class="meta">
    <div><strong>{safe_label}:</strong> {safe_id}</div>
    <div><strong>상품명:</strong> {safe_item}</div>
    <div><strong>결제금액:</strong> {amount:,}원</div>
  </div>
  <div class="actions">
    <a class="btn approve" href="?action=approve">결제 승인</a>
    <a class="btn cancel" href="?action=cancel">결제 취소</a>
    <a class="btn fail" href="?action=fail">결제 실패</a>
  </div>
</body>
</html>"""
