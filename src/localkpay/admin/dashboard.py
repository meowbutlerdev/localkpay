"""Minimal, utilitarian local web inspector & control console served at GET /."""

from __future__ import annotations

import html
import json
from functools import lru_cache
from importlib import resources

from localkpay.config import SandboxConfig


@lru_cache(maxsize=1)
def _load_dashboard_template() -> str:
    return (
        resources.files("localkpay.admin.static")
        .joinpath("dashboard.html")
        .read_text(encoding="utf-8")
    )


def render_dashboard_html(config: SandboxConfig) -> str:
    """Render the self-contained local developer console without external dependencies."""
    auto_enabled = bool(config.auto_webhook and config.webhook_url)
    auto_wh_label = "AUTO-WEBHOOK ON" if auto_enabled else "AUTO-WEBHOOK OFF"
    auto_wh_cls = "badge-ok" if auto_enabled else "badge-info"

    js_config = json.dumps(
        {
            "webhook_url": config.webhook_url or "",
            "toss_key": config.toss_secret_key,
            "portone_key": config.portone_api_secret,
            "nicepay_client_id": config.nicepay_client_id,
            "nicepay_secret": config.nicepay_secret_key,
            "kakao_key": config.kakaopay_secret_key,
            "naver_client_id": config.naverpay_client_id,
            "naver_client_secret": config.naverpay_client_secret,
            "webhook_secret": config.webhook_secret,
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")

    replacements = {
        "__AUTO_WH_CLS__": auto_wh_cls,
        "__AUTO_WH_LABEL__": auto_wh_label,
        "__WEBHOOK_URL_LABEL__": html.escape(config.webhook_url or "미설정", quote=True),
        "__PORT__": str(config.port),
        "__TOSS_KEY__": html.escape(config.toss_secret_key),
        "__PORTONE_KEY__": html.escape(config.portone_api_secret),
        "__NICEPAY_CLIENT_ID__": html.escape(config.nicepay_client_id),
        "__NICEPAY_SECRET__": html.escape(config.nicepay_secret_key),
        "__KAKAO_KEY__": html.escape(config.kakaopay_secret_key),
        "__NAVER_CLIENT_ID__": html.escape(config.naverpay_client_id),
        "__NAVER_CLIENT_SECRET__": html.escape(config.naverpay_client_secret),
        "__WEBHOOK_SECRET__": html.escape(config.webhook_secret),
        "__LOCALKPAY_CONFIG_JSON__": js_config,
    }

    rendered = _load_dashboard_template()
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)
    return rendered
