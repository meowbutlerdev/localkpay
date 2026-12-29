"""HTTP sandbox client and agent-friendly error/JSON output helpers for localkpay CLI."""

from __future__ import annotations

import json
import os
from typing import Any

import httpx
import typer
from rich.console import Console

from localkpay.core.errors import (
    EXIT_CONNECTION_ERROR,
    EXIT_USAGE_ERROR,
    SelfRecoveryError,
)

DEFAULT_SERVER_URL = "http://localhost:8787"

ALL_PROVIDERS = frozenset({"toss", "portone", "nicepay", "kakaopay", "naverpay"})
WEBHOOK_PROVIDERS = frozenset({"toss", "portone", "nicepay"})

console = Console()
err_console = Console(stderr=True)


def server_url(server: str | None) -> str:
    """Resolve the target sandbox server URL from CLI flag, env var, or default."""
    return (server or os.environ.get("LOCALKPAY_URL") or DEFAULT_SERVER_URL).rstrip("/")


def emit_json(data: Any) -> None:
    """Print pretty-formatted UTF-8 JSON to stdout."""
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def fail(err: SelfRecoveryError, *, as_json: bool) -> None:
    """Emit a structured self-recovery error and exit with its contract exit code."""
    if as_json:
        typer.echo(err.format_json())
    else:
        err_console.print(err.format_text())
    raise typer.Exit(code=err.exit_code)


def request_sandbox(
    method: str,
    path: str,
    *,
    server: str | None,
    as_json: bool,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> Any:
    """Send a synchronous HTTP request to the local sandbox control plane."""
    base = server_url(server)
    url = f"{base}{path}"
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.request(method, url, json=json_body, params=params)
    except httpx.TimeoutException as exc:
        fail(
            SelfRecoveryError(
                cause=(
                    f"localkpay 샌드박스 서버({base}) 응답이 {timeout:g}초 내에 "
                    f"완료되지 않았습니다: {exc} "
                    "(서버가 이미 시드·장애 규칙·웹훅 변경을 커밋했을 수 있습니다.)"
                ),
                expected=f"{timeout:g}초 이내 완료되는 샌드박스 API 응답",
                recovery=(
                    f"localkpay inspect --server {base} --json "
                    f"및 localkpay inspect --deliveries --server {base} --json 으로 "
                    "현재 적용 상태를 확인하세요."
                ),
                exit_code=EXIT_CONNECTION_ERROR,
            ),
            as_json=as_json,
        )
    except (httpx.ConnectError, httpx.NetworkError) as exc:
        fail(
            SelfRecoveryError(
                cause=f"localkpay 샌드박스 서버({base})에 연결할 수 없습니다: {exc}",
                expected=f"{base}에서 실행 중인 localkpay 서버",
                recovery="localkpay serve --port 8787",
                exit_code=EXIT_CONNECTION_ERROR,
            ),
            as_json=as_json,
        )

    if resp.status_code >= 400:
        try:
            detail = resp.json()
        except Exception:
            detail = resp.text
        fail(
            SelfRecoveryError(
                cause=f"샌드박스 API 요청 실패 (HTTP {resp.status_code}): {detail}",
                expected="유효한 리소스 ID 및 파라미터",
                recovery=f"localkpay inspect --server {base} --json",
                exit_code=EXIT_USAGE_ERROR,
                details={"status_code": resp.status_code, "response": detail},
            ),
            as_json=as_json,
        )
    return resp.json()
