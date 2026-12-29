"""Typer CLI entry point for localkpay."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from typing import Any

import httpx
import typer
import uvicorn
from rich.console import Console
from rich.table import Table
from rich.text import Text

from localkpay import __version__
from localkpay.app import create_app
from localkpay.config import SandboxConfig
from localkpay.core.errors import (
    EXIT_CONNECTION_ERROR,
    EXIT_USAGE_ERROR,
    EXIT_VERIFICATION_ERROR,
    DomainError,
    SelfRecoveryError,
)
from localkpay.core.scenarios import (
    BUILTIN_SCENARIOS,
    ScenarioDefinition,
    list_builtin_presets,
    load_scenario_file,
)
from localkpay.webhooks.dispatcher import WebhookDispatcher
from localkpay.webhooks.signer import (
    verify_nicepay_webhook,
    verify_portone_webhook,
    verify_toss_webhook,
)

DEFAULT_SERVER_URL = "http://localhost:8787"

app = typer.Typer(
    name="localkpay",
    help="Stateful local PG & webhook mock sandbox CLI for Korean payment gateways.",
    no_args_is_help=True,
)
fault_app = typer.Typer(help="Manage chaos fault injection rules.", no_args_is_help=True)
app.add_typer(fault_app, name="fault")
scenario_app = typer.Typer(
    help="Apply or list declarative YAML/JSON scenario presets.", no_args_is_help=True
)
app.add_typer(scenario_app, name="scenario")

console = Console()
err_console = Console(stderr=True)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"localkpay {__version__}")
        raise typer.Exit(code=0)


@app.callback()
def _main_callback(
    _version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show localkpay version and exit.",
    ),
) -> None:
    """Global CLI options."""


def _server_url(server: str | None) -> str:
    return (server or os.environ.get("LOCALKPAY_URL") or DEFAULT_SERVER_URL).rstrip("/")


def _emit_json(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(err: SelfRecoveryError, *, as_json: bool) -> None:
    if as_json:
        typer.echo(err.format_json())
    else:
        err_console.print(err.format_text())
    raise typer.Exit(code=err.exit_code)


class _LocalkpayUvicornServer(uvicorn.Server):
    """Uvicorn server that signals an asyncio.Event once listening sockets are bound."""

    def __init__(self, config: uvicorn.Config, ready_event: asyncio.Event) -> None:
        super().__init__(config)
        self._ready_event = ready_event

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            self._ready_event.set()


def _compute_scenario_timeout(scenario: ScenarioDefinition) -> float:
    total_deliveries = sum(
        wh.repeat * (2 if wh.out_of_order else 1) for wh in scenario.webhooks
    )
    return max(
        15.0,
        total_deliveries * WebhookDispatcher.MANUAL_WEBHOOK_TIMEOUT_SEC + 15.0,
    )


def _request_sandbox(
    method: str,
    path: str,
    *,
    server: str | None,
    as_json: bool,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> Any:
    base = _server_url(server)
    url = f"{base}{path}"
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.request(method, url, json=json_body, params=params)
    except httpx.TimeoutException as exc:
        _fail(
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
        _fail(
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
        _fail(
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


@app.command()
def serve(
    host: str = typer.Option(
        "127.0.0.1", "--host", envvar="LOCALKPAY_HOST", help="Bind host."
    ),
    port: int = typer.Option(
        8787, "--port", envvar="LOCALKPAY_PORT", help="Bind port."
    ),
    db: str = typer.Option(
        "memory", "--db", envvar="LOCALKPAY_DB_PATH", help="'memory' or SQLite file path."
    ),
    webhook_url: str | None = typer.Option(
        None, "--webhook-url", envvar="LOCALKPAY_WEBHOOK_URL", help="Default webhook URL."
    ),
    auto_webhook: bool = typer.Option(
        False,
        "--auto-webhook",
        envvar="LOCALKPAY_AUTO_WEBHOOK",
        help="Automatically dispatch signed webhooks on payment confirm/cancel.",
    ),
    toss_secret: str = typer.Option(
        "test_sk_localkpay",
        "--toss-secret",
        envvar="LOCALKPAY_TOSS_SECRET",
        help="Toss Payments v2 secret key.",
    ),
    portone_secret: str = typer.Option(
        "test_portone_secret_localkpay",
        "--portone-secret",
        envvar="LOCALKPAY_PORTONE_SECRET",
        help="PortOne V2 API secret.",
    ),
    kakaopay_secret: str = typer.Option(
        "test_kakaopay_secret_localkpay",
        "--kakaopay-secret",
        envvar="LOCALKPAY_KAKAOPAY_SECRET",
        help="KakaoPay SECRET_KEY.",
    ),
    naverpay_client_id: str = typer.Option(
        "test_npay_client_id",
        "--naverpay-client-id",
        envvar="LOCALKPAY_NAVERPAY_CLIENT_ID",
        help="NaverPay X-Naver-Client-Id.",
    ),
    naverpay_client_secret: str = typer.Option(
        "test_npay_client_secret",
        "--naverpay-client-secret",
        envvar="LOCALKPAY_NAVERPAY_CLIENT_SECRET",
        help="NaverPay X-Naver-Client-Secret.",
    ),
    nicepay_client_id: str = typer.Option(
        "S2_test_nicepay_client",
        "--nicepay-client-id",
        envvar="LOCALKPAY_NICEPAY_CLIENT_ID",
        help="NicePayments v1 Client Key (Basic auth username).",
    ),
    nicepay_secret: str = typer.Option(
        "test_nicepay_secret_localkpay",
        "--nicepay-secret",
        envvar="LOCALKPAY_NICEPAY_SECRET",
        help="NicePayments v1 Secret Key (Basic auth password & webhook signature).",
    ),
    webhook_secret: str = typer.Option(
        "whsec_dGVzdF93ZWJob29rX3NlY3JldF9sb2NhbGtwYXk=",
        "--webhook-secret",
        envvar="LOCALKPAY_WEBHOOK_SECRET",
        help="Webhook HMAC signing secret.",
    ),
    cors_origins: str | None = typer.Option(
        None,
        "--cors-origins",
        envvar="LOCALKPAY_CORS_ORIGINS",
        help="Comma-separated allowed CORS origins (e.g. 'http://localhost:3000').",
    ),
    config_file: str | None = typer.Option(
        None,
        "--config",
        "-c",
        envvar="LOCALKPAY_CONFIG",
        help="Path to a YAML/JSON declarative scenario file to apply on startup.",
    ),
) -> None:
    """Start the local stateful PG mock sandbox server."""
    parsed_cors = (
        [o.strip() for o in cors_origins.split(",") if o.strip()] if cors_origins else []
    )
    initial_scenario: ScenarioDefinition | None = None
    if config_file:
        try:
            initial_scenario = load_scenario_file(config_file)
        except Exception as exc:
            _fail(
                SelfRecoveryError(
                    cause=f"시나리오 설정 파일 로드 실패 ({config_file}): {exc}",
                    expected="유효한 YAML/JSON 시나리오 파일",
                    recovery="localkpay serve --config examples/scenario_net_cancel.yaml",
                    exit_code=EXIT_USAGE_ERROR,
                ),
                as_json=False,
            )
    cfg = SandboxConfig(
        host=host,
        port=port,
        db_path=db,
        webhook_url=webhook_url,
        auto_webhook=auto_webhook,
        toss_secret_key=toss_secret,
        portone_api_secret=portone_secret,
        kakaopay_secret_key=kakaopay_secret,
        naverpay_client_id=naverpay_client_id,
        naverpay_client_secret=naverpay_client_secret,
        nicepay_client_id=nicepay_client_id,
        nicepay_secret_key=nicepay_secret,
        webhook_secret=webhook_secret,
        cors_origins=parsed_cors,
    )
    ready_event = asyncio.Event()
    try:
        sandbox_app = create_app(
            cfg,
            initial_scenario=initial_scenario,
            server_ready_event=ready_event,
        )
    except DomainError as exc:
        _fail(
            SelfRecoveryError(
                cause=f"시나리오 적용 실패 ({config_file}): {exc.message}",
                expected=(
                    "유효한 시드·장애 규칙·웹훅 설정 "
                    "(웹훅 포함 시 --webhook-url 또는 webhook_config.webhook_url 필요)"
                ),
                recovery="localkpay serve --config examples/scenario_net_cancel.yaml",
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=False,
        )
    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    auto_wh = f"ON ({cfg.webhook_url})" if (cfg.auto_webhook and cfg.webhook_url) else "OFF"
    scenario_line = (
        f"\n  Scenario  : {initial_scenario.name or config_file} "
        f"(seeds={len(initial_scenario.seeds)}, faults={len(initial_scenario.faults)}, "
        f"webhooks={len(initial_scenario.webhooks)})"
        if initial_scenario is not None
        else ""
    )
    console.print(
        f"[bold green]localkpay[/bold green] listening on http://{host}:{port}\n"
        f"  Dashboard : http://{display_host}:{port}/\n"
        f"  API Docs  : http://{display_host}:{port}/docs\n"
        f"  Storage   : {cfg.normalized_db_path} | Auto-Webhook: {auto_wh}"
        f"{scenario_line}"
    )
    uv_config = uvicorn.Config(sandbox_app, host=host, port=port, log_level="info")
    _LocalkpayUvicornServer(uv_config, ready_event).run()


@app.command()
def seed(
    provider: str = typer.Option(
        ..., "--provider", help="toss | portone | nicepay | kakaopay | naverpay"
    ),
    amount: int = typer.Option(..., "--amount", help="Payment total amount (KRW)."),
    order_id: str | None = typer.Option(None, "--order-id", help="Custom order ID."),
    payment_key: str | None = typer.Option(None, "--payment-key", help="Custom payment key / TID."),
    status: str = typer.Option(
        "READY", "--status", help="READY | DONE | PAID | ADMISSION | WAITING_FOR_DEPOSIT"
    ),
    with_pg_token: bool = typer.Option(
        False, "--with-pg-token", help="Pre-issue one-time pg_token (KakaoPay)."
    ),
    server: str | None = typer.Option(None, "--server", help="Sandbox server URL."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """Seed a payment directly into a target state without browser checkout."""
    prov = provider.lower()
    if prov not in {"toss", "portone", "nicepay", "kakaopay", "naverpay"}:
        _fail(
            SelfRecoveryError(
                cause=f"지원하지 않는 provider입니다: {provider!r}",
                expected="toss | portone | nicepay | kakaopay | naverpay",
                recovery="localkpay seed --provider toss --amount 10000 --json",
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )
    if amount <= 0:
        _fail(
            SelfRecoveryError(
                cause=f"결제 금액은 0보다 커야 합니다 (입력값: {amount}).",
                expected="1 이상의 정수 금액",
                recovery=f"localkpay seed --provider {prov} --amount 10000 --json",
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )

    payload: dict[str, Any] = {
        "provider": prov,
        "amount": amount,
        "status": status,
        "with_pg_token": with_pg_token,
    }
    if order_id:
        payload["order_id"] = order_id
    if payment_key:
        payload["payment_key"] = payment_key

    data = _request_sandbox(
        "POST", "/_sandbox/seed", server=server, as_json=as_json, json_body=payload
    )
    if as_json:
        _emit_json(data)
    else:
        console.print(
            f"[green]Seeded[/green] {data['provider']} "
            f"order_id={data['order_id']} payment_key={data['payment_key']} "
            f"status={data['status']} amount={data['total_amount']:,}"
        )


@app.command()
def trigger(
    provider: str = typer.Option(..., "--provider", help="toss | portone | nicepay"),
    event: str = typer.Option(
        ..., "--event", help="deposit.done | payment.paid | payment.canceled"
    ),
    payment_id: str = typer.Option(..., "--id", help="order_id or payment_id / tid."),
    url: str | None = typer.Option(None, "--url", help="Override target webhook URL."),
    repeat: int = typer.Option(1, "--repeat", help="Number of duplicate deliveries."),
    out_of_order: bool = typer.Option(
        False, "--out-of-order", help="Send CANCELED before DONE/PAID."
    ),
    corrupt_signature: bool = typer.Option(
        False, "--corrupt-signature", help="Flip 1 byte in signature header."
    ),
    stale_timestamp: int = typer.Option(
        0, "--stale-timestamp", help="Shift timestamp backward by N seconds."
    ),
    rotate_secret: bool = typer.Option(
        False, "--rotate-secret", help="Send dual signatures (new + previous secret)."
    ),
    server: str | None = typer.Option(None, "--server", help="Sandbox server URL."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """Trigger signed webhooks with optional chaos behaviors."""
    prov = provider.lower()
    if prov not in {"toss", "portone", "nicepay"}:
        _fail(
            SelfRecoveryError(
                cause=f"웹훅 트리거는 toss, portone, nicepay만 지원합니다 (입력값: {provider!r}).",
                expected="toss | portone | nicepay",
                recovery=(
                    "localkpay trigger --provider toss --event deposit.done "
                    "--id <order_id> --json"
                ),
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )

    payload: dict[str, Any] = {
        "provider": prov,
        "event": event,
        "id": payment_id,
        "url": url,
        "repeat": repeat,
        "out_of_order": out_of_order,
        "corrupt_signature": corrupt_signature,
        "stale_timestamp_sec": stale_timestamp,
        "rotate_secret": rotate_secret,
    }
    data = _request_sandbox(
        "POST", "/_sandbox/webhooks/trigger", server=server, as_json=as_json, json_body=payload
    )
    if as_json:
        _emit_json(data)
    else:
        deliveries = data.get("deliveries", [])
        console.print(f"[green]Triggered[/green] {len(deliveries)} webhook delivery(ies).")


@app.command()
def replay(
    delivery_id: str = typer.Option(..., "--id", help="Webhook delivery ID (e.g. whd_...)."),
    url: str | None = typer.Option(None, "--url", help="Override target webhook URL."),
    resign: bool = typer.Option(
        True,
        "--resign/--no-resign",
        help="Re-sign with fresh timestamp (default) or replay original headers/body verbatim.",
    ),
    server: str | None = typer.Option(None, "--server", help="Sandbox server URL."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """Replay a single recorded webhook delivery by its delivery ID."""
    payload: dict[str, Any] = {"resign": resign}
    if url:
        payload["url"] = url
    data = _request_sandbox(
        "POST",
        f"/_sandbox/webhooks/deliveries/{delivery_id}/replay",
        server=server,
        as_json=as_json,
        json_body=payload,
    )
    if as_json:
        _emit_json(data)
    else:
        delivery = data.get("delivery", {})
        status = delivery.get("response_status") or "ERR"
        console.print(
            f"[green]Replayed[/green] {delivery_id} -> {delivery.get('id')} "
            f"(attempt=#{delivery.get('attempt')}, status={status}, resign={resign})"
        )


@fault_app.command("add")
def fault_add(
    path: str = typer.Option(..., "--path", help="Endpoint path or glob pattern."),
    mode: str = typer.Option(
        ..., "--mode", help="commit_then_fail | http_error | timeout | delay"
    ),
    status_code: int = typer.Option(504, "--status", help="HTTP status code to return."),
    times: int = typer.Option(1, "--times", help="Hits before auto-clear (0 = unlimited)."),
    delay_ms: int = typer.Option(0, "--delay-ms", help="Artificial latency in milliseconds."),
    method: str | None = typer.Option(None, "--method", help="Optional HTTP method filter."),
    provider: str | None = typer.Option(None, "--provider", help="Optional provider filter."),
    server: str | None = typer.Option(None, "--server", help="Sandbox server URL."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """Register a chaos fault rule on the sandbox server."""
    valid_modes = {"commit_then_fail", "http_error", "timeout", "delay"}
    if mode not in valid_modes:
        _fail(
            SelfRecoveryError(
                cause=f"지원하지 않는 장애 모드입니다: {mode!r}",
                expected="commit_then_fail | http_error | timeout | delay",
                recovery=(
                    'localkpay fault add --path "/v1/payments/confirm" '
                    "--mode commit_then_fail --status 504 --times 1 --json"
                ),
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )

    payload: dict[str, Any] = {
        "path": path,
        "mode": mode,
        "status_code": status_code,
        "times": times,
        "delay_ms": delay_ms,
        "method": method,
        "provider": provider,
    }
    data = _request_sandbox(
        "POST", "/_sandbox/faults", server=server, as_json=as_json, json_body=payload
    )
    if as_json:
        _emit_json(data)
    else:
        console.print(
            f"[yellow]Fault added[/yellow] id={data['id']} mode={data['mode']} "
            f"path={data['path']} status={data['status_code']} times={data['times']}"
        )


@fault_app.command("list")
def fault_list(
    server: str | None = typer.Option(None, "--server", help="Sandbox server URL."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """List active chaos fault rules."""
    data = _request_sandbox("GET", "/_sandbox/faults", server=server, as_json=as_json)
    if as_json:
        _emit_json(data)
        return
    table = Table(title="Active Chaos Fault Rules")
    table.add_column("ID")
    table.add_column("Mode")
    table.add_column("Path")
    table.add_column("Status")
    table.add_column("Hits/Times")
    for f in data:
        table.add_row(
            str(f["id"]),
            str(f["mode"]),
            str(f["path"]),
            str(f["status_code"]),
            f"{f['hit_count']}/{f['times'] or 'inf'}",
        )
    console.print(table)


@fault_app.command("clear")
def fault_clear(
    server: str | None = typer.Option(None, "--server", help="Sandbox server URL."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """Clear all active chaos fault rules."""
    data = _request_sandbox("DELETE", "/_sandbox/faults", server=server, as_json=as_json)
    if as_json:
        _emit_json(data)
    else:
        console.print(f"[green]Cleared[/green] {data['deleted']} fault rule(s).")


@scenario_app.command("list")
def scenario_list(
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """List built-in declarative scenario presets."""
    presets = list_builtin_presets()
    if as_json:
        _emit_json(presets)
        return
    table = Table(title="Built-in Scenario Presets")
    table.add_column("Name")
    table.add_column("Seeds")
    table.add_column("Faults")
    table.add_column("Webhooks")
    table.add_column("Description")
    for p in presets:
        table.add_row(
            str(p["name"]),
            str(p["seeds_count"]),
            str(p["faults_count"]),
            str(p["webhooks_count"]),
            str(p["description"]),
        )
    console.print(table)


@scenario_app.command("apply")
def scenario_apply(
    file: str | None = typer.Option(
        None, "--file", "-f", help="Path to YAML/JSON scenario file."
    ),
    preset: str | None = typer.Option(
        None, "--preset", "-p", help="Built-in scenario preset name."
    ),
    reset_override: bool | None = typer.Option(
        None,
        "--reset/--no-reset",
        help="Override scenario's reset flag before applying.",
    ),
    timeout: float | None = typer.Option(
        None,
        "--timeout",
        help="HTTP request timeout in seconds (defaults to auto-scaled webhook budget).",
    ),
    server: str | None = typer.Option(None, "--server", help="Sandbox server URL."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """Apply a YAML/JSON scenario file or built-in preset to a running sandbox server."""
    if timeout is not None and timeout <= 0:
        _fail(
            SelfRecoveryError(
                cause=f"--timeout은 0보다 큰 값이어야 합니다 (입력값: {timeout}).",
                expected="0보다 큰 초 단위 실수(예: 30, 60)",
                recovery="localkpay scenario apply --preset net-cancel-504 --timeout 30 --json",
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )
    if bool(file) == bool(preset):
        _fail(
            SelfRecoveryError(
                cause="--file 또는 --preset 중 정확히 하나를 지정해야 합니다.",
                expected="--file <path.yaml|path.json> 또는 --preset <name>",
                recovery="localkpay scenario list --json",
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )

    if preset:
        if preset not in BUILTIN_SCENARIOS:
            available = ", ".join(sorted(BUILTIN_SCENARIOS))
            _fail(
                SelfRecoveryError(
                    cause=f"존재하지 않는 내장 프리셋입니다: {preset!r}",
                    expected=f"사용 가능한 프리셋: {available}",
                    recovery="localkpay scenario list --json",
                    exit_code=EXIT_USAGE_ERROR,
                ),
                as_json=as_json,
            )
        scenario = BUILTIN_SCENARIOS[preset].model_copy(deep=True)
    else:
        assert file is not None
        try:
            scenario = load_scenario_file(file)
        except Exception as exc:
            _fail(
                SelfRecoveryError(
                    cause=f"시나리오 파일 파싱/검증 실패 ({file}): {exc}",
                    expected="유효한 YAML/JSON 시나리오 파일",
                    recovery=(
                        "localkpay scenario apply "
                        "--file examples/scenario_net_cancel.yaml --json"
                    ),
                    exit_code=EXIT_USAGE_ERROR,
                ),
                as_json=as_json,
            )

    if reset_override is not None:
        scenario.reset = reset_override

    effective_timeout = timeout if timeout is not None else _compute_scenario_timeout(scenario)
    data = _request_sandbox(
        "POST",
        "/_sandbox/scenarios/apply",
        server=server,
        as_json=as_json,
        json_body=scenario.model_dump(mode="json", exclude_unset=True),
        timeout=effective_timeout,
    )
    if as_json:
        _emit_json(data)
    else:
        summary = data.get("summary", {})
        console.print(
            f"[green]Applied scenario[/green] {data.get('name') or '(unnamed)'} "
            f"(seeds={summary.get('seeds_count', 0)}, "
            f"faults={summary.get('faults_count', 0)}, "
            f"deliveries={summary.get('deliveries_count', 0)})"
        )


@app.command()
def inspect(
    provider: str | None = typer.Option(None, "--provider", help="Filter by provider."),
    deliveries: bool = typer.Option(False, "--deliveries", help="Show webhook delivery history."),
    requests_log: bool = typer.Option(
        False, "--requests", help="Show recorded PG API request logs and headers."
    ),
    idempotency_log: bool = typer.Option(
        False, "--idempotency", help="Show recorded Idempotency-Key history."
    ),
    idempotency_key: str | None = typer.Option(
        None, "--idempotency-key", help="Filter request/idempotency logs by exact Idempotency-Key."
    ),
    limit: int = typer.Option(200, "--limit", help="Maximum rows for --requests / --idempotency."),
    server: str | None = typer.Option(None, "--server", help="Sandbox server URL."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """Inspect current sandbox payments, faults, webhook deliveries, requests, or idempotency."""
    selected_views = sum(bool(v) for v in (deliveries, requests_log, idempotency_log))
    if selected_views > 1:
        _fail(
            SelfRecoveryError(
                cause=(
                    "--deliveries, --requests, --idempotency 옵션은 "
                    "동시에 하나만 사용할 수 있습니다."
                ),
                expected="단일 조회 뷰 옵션 (--deliveries | --requests | --idempotency)",
                recovery="localkpay inspect --requests --json",
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )
    if idempotency_key is not None and not (requests_log or idempotency_log):
        _fail(
            SelfRecoveryError(
                cause=(
                    "--idempotency-key 필터는 --requests 또는 --idempotency 옵션과 "
                    "함께 사용해야 합니다."
                ),
                expected="--requests 또는 --idempotency와 함께 --idempotency-key 지정",
                recovery=(
                    f"localkpay inspect --requests --idempotency-key {idempotency_key} --json "
                    f"(또는 --idempotency)"
                ),
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )

    params: dict[str, Any] = {}
    if provider:
        params["provider"] = provider

    if requests_log:
        if idempotency_key:
            params["idempotency_key"] = idempotency_key
        params["limit"] = limit
        data = _request_sandbox(
            "GET", "/_sandbox/requests", server=server, as_json=as_json, params=params
        )
        if as_json:
            _emit_json(data)
            return
        table = Table(title="API Request Logs")
        table.add_column("PG")
        table.add_column("Method / Path")
        table.add_column("Status")
        table.add_column("Idempotency-Key")
        table.add_column("Fault")
        table.add_column("Duration")
        for r in data:
            idem_cell = str(r.get("idempotency_key") or "-")
            if r.get("idempotency_outcome"):
                idem_cell = f"{idem_cell} ({r['idempotency_outcome']})"
            table.add_row(
                Text(str(r["provider"])),
                Text(f"{r['method']} {r['path']}"),
                Text(str(r["status_code"])),
                Text(idem_cell),
                Text(str(r.get("fault_mode") or "-")),
                Text(f"{r.get('duration_ms', 0)}ms"),
            )
        console.print(table)
        return

    if idempotency_log:
        if idempotency_key:
            params["idempotency_key"] = idempotency_key
        params["limit"] = limit
        data = _request_sandbox(
            "GET", "/_sandbox/idempotency", server=server, as_json=as_json, params=params
        )
        if as_json:
            _emit_json(data)
            return
        table = Table(title="Idempotency-Key History")
        table.add_column("PG")
        table.add_column("Idempotency-Key")
        table.add_column("Endpoint")
        table.add_column("Status")
        table.add_column("Replay / Conflict")
        for item in data:
            table.add_row(
                Text(str(item["provider"])),
                Text(str(item["idempotency_key"])),
                Text(str(item["endpoint"])),
                Text(str(item["status_code"])),
                Text(f"{item.get('replay_count', 0)} / {item.get('conflict_count', 0)}"),
            )
        console.print(table)
        return

    if deliveries:
        data = _request_sandbox(
            "GET",
            "/_sandbox/webhooks/deliveries",
            server=server,
            as_json=as_json,
            params=params or None,
        )
        if as_json:
            _emit_json(data)
            return
        table = Table(title="Webhook Deliveries")
        table.add_column("ID")
        table.add_column("Provider")
        table.add_column("Event")
        table.add_column("Status")
        table.add_column("Attempt")
        for d in data:
            table.add_row(
                Text(str(d["id"])),
                Text(str(d["provider"])),
                Text(str(d["event_type"])),
                Text(str(d["response_status"])),
                Text(str(d["attempt"])),
            )
        console.print(table)
        return

    data = _request_sandbox(
        "GET", "/_sandbox/state", server=server, as_json=as_json, params=params or None
    )
    if as_json:
        _emit_json(data)
        return
    table = Table(title="Sandbox Payments")
    table.add_column("Provider")
    table.add_column("Order ID")
    table.add_column("Payment Key")
    table.add_column("Status")
    table.add_column("Balance / Total")
    for p in data.get("payments", []):
        table.add_row(
            Text(str(p["provider"])),
            Text(str(p["order_id"])),
            Text(str(p["payment_key"])),
            Text(str(p["status"])),
            Text(f"{p['balance_amount']:,} / {p['total_amount']:,}"),
        )
    console.print(table)


@app.command()
def reset(
    server: str | None = typer.Option(None, "--server", help="Sandbox server URL."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """Reset all sandbox state (payments, cancels, idempotency keys, faults, deliveries)."""
    data = _request_sandbox("DELETE", "/_sandbox/reset", server=server, as_json=as_json)
    if as_json:
        _emit_json(data)
    else:
        console.print("[green]Sandbox state reset complete.[/green]")


@app.command("verify-webhook")
def verify_webhook(
    provider: str = typer.Option(..., "--provider", help="toss | portone | nicepay"),
    secret: str = typer.Option(..., "--secret", help="Webhook HMAC or NicePayments secret key."),
    headers: str = typer.Option("{}", "--headers", help="JSON object of received HTTP headers."),
    body: str = typer.Option(..., "--body", help="Exact raw webhook request body string."),
    max_age: int = typer.Option(300, "--max-age", help="Max allowed timestamp age in seconds."),
    as_json: bool = typer.Option(False, "--json", help="Output machine-readable JSON."),
) -> None:
    """Verify a Toss v2, PortOne V2, or NicePayments v1 webhook signature locally."""
    prov = provider.lower()
    if prov not in {"toss", "portone", "nicepay"}:
        _fail(
            SelfRecoveryError(
                cause=f"지원하지 않는 provider입니다: {provider!r}",
                expected="toss | portone | nicepay",
                recovery=(
                    "localkpay verify-webhook --provider toss --secret <SECRET> "
                    "--headers '<JSON>' --body '<RAW>' --json"
                ),
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )

    try:
        parsed_headers = json.loads(headers)
        if not isinstance(parsed_headers, dict):
            raise ValueError("Headers must be a JSON object.")
        header_map = {str(k): str(v) for k, v in parsed_headers.items()}
    except Exception as exc:
        _fail(
            SelfRecoveryError(
                cause=f"--headers JSON 파싱 실패: {exc}",
                expected='유효한 JSON 객체 문자열 (예: \'{"webhook-id":"..."}\')',
                recovery=(
                    "localkpay verify-webhook --provider portone --secret <SECRET> "
                    "--headers '{\"webhook-id\":\"...\",\"webhook-timestamp\":\"...\","
                    "\"webhook-signature\":\"...\"}' --body '<RAW>' --json"
                ),
                exit_code=EXIT_USAGE_ERROR,
            ),
            as_json=as_json,
        )

    if prov == "toss":
        result = verify_toss_webhook(
            raw_body=body, headers=header_map, secret=secret, max_age_sec=max_age
        )
    elif prov == "portone":
        result = verify_portone_webhook(
            raw_body=body, headers=header_map, secret=secret, max_age_sec=max_age
        )
    else:
        result = verify_nicepay_webhook(raw_body=body, secret_key=secret)

    if not result.valid:
        _fail(
            SelfRecoveryError(
                cause=result.reason,
                expected=f"유효한 {prov} HMAC-SHA256 서명 및 {max_age}초 이내 타임스탬프",
                recovery=(
                    "수신한 raw body 바이트(재직렬화 금지)와 시크릿 키, "
                    "타임스탬프 허용 오차(--max-age)를 확인하세요."
                ),
                exit_code=EXIT_VERIFICATION_ERROR,
                details={"provider": prov, "valid": False},
            ),
            as_json=as_json,
        )

    out = {
        "ok": True,
        "valid": True,
        "provider": prov,
        "reason": result.reason,
        "matched_signature": result.matched_signature,
    }
    if as_json:
        _emit_json(out)
    else:
        console.print(f"[green]VALID[/green] ({prov}): {result.reason}")


if __name__ == "__main__":
    app()
