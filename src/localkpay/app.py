"""FastAPI application factory with chaos and idempotency middlewares."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import parse_qsl, urlencode

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse

from localkpay import __version__
from localkpay.admin.dashboard import render_dashboard_html
from localkpay.admin.router import router as admin_router
from localkpay.chaos.engine import ChaosEngine, build_fault_error_body
from localkpay.config import SandboxConfig
from localkpay.core.db import Database, dumps_json, now_utc_iso
from localkpay.core.errors import DomainError, format_provider_error
from localkpay.core.idempotency import (
    IdempotencyStore,
    hash_request_body,
    infer_provider_and_endpoint,
)
from localkpay.core.models import validate_webhook_url
from localkpay.http_utils import MAX_REQUEST_BODY_BYTES as MAX_REQUEST_BODY_BYTES
from localkpay.http_utils import (
    PayloadTooLargeError,
    read_body_limited,
)
from localkpay.providers.kakaopay.router import (
    build_kakaopay_mock_checkout_router,
    build_kakaopay_router,
)
from localkpay.providers.naverpay.router import (
    build_naverpay_mock_checkout_router,
    build_naverpay_router,
)
from localkpay.providers.nicepay.router import build_nicepay_router
from localkpay.providers.portone.router import build_portone_router
from localkpay.providers.toss.router import build_toss_router
from localkpay.scenarios import ScenarioDefinition, apply_scenario_sync_parts
from localkpay.webhooks.dispatcher import WebhookDispatcher

OPENAPI_TAGS: list[dict[str, str]] = [
    {
        "name": "sandbox-admin",
        "description": (
            "**localkpay 제어 플레인** (`/_sandbox/*`, `/health`) · "
            "결제 시드(`seed`), 상태 조회(`state`), 전체 초기화(`reset`), "
            "카오스 장애 주입(`faults`), 웹훅 트리거·전달 이력·실제 HMAC/SHA-256 검증"
        ),
    },
    {
        "name": "toss-v2",
        "description": (
            "**토스페이먼츠 v2** (`/v1/...`, `/toss/v1/...` 호환) · "
            "인증: `Authorization: Basic base64(test_sk_localkpay:)` "
            "(우측 상단 Authorize → `TossBasicAuth`에 Username=`test_sk_localkpay`, Password=비움)"
        ),
    },
    {
        "name": "portone-v2",
        "description": (
            "**포트원(PortOne) V2** (`/payments/...`, `/portone/payments/...` 호환) · "
            "인증: `Authorization: PortOne test_portone_secret_localkpay` "
            "(Authorize → `PortOneAuth`)"
        ),
    },
    {
        "name": "nicepay-v1",
        "description": (
            "**나이스페이먼츠 REST API v1** (`/nicepay/v1/...`, 토스 `/v1/...`과 충돌 방지를 위해 "
            "`/nicepay` 프리픽스 사용 — 앱에서 `BASE_URL=http://localhost:8787/nicepay` 지정) · "
            "인증: `Basic base64(S2_test_nicepay_client:test_nicepay_secret_localkpay)` "
            "(Authorize → `NicePayBasicAuth`)"
        ),
    },
    {
        "name": "kakaopay-v1",
        "description": (
            "**카카오페이 온라인결제 v1** (`/online/v1/payment/...`, `/kakaopay/...` 호환) · "
            "인증: `Authorization: SECRET_KEY test_kakaopay_secret_localkpay` "
            "(Authorize → `KakaoPayAuth`, 구 `KakaoAK` 사용 시 401 경고)"
        ),
    },
    {
        "name": "naverpay",
        "description": (
            "**네이버페이 결제형 REST API** (`/payments/v2/...`, `/payments/v1/cancel`, "
            "`/naverpay/...` 호환 · 단일 흐름 내 v2/v1/v2.2 혼합 규격) · "
            "인증: `X-Naver-Client-Id` & `X-Naver-Client-Secret` "
            "(Authorize → `NaverPayClientId` + `NaverPayClientSecret`)"
        ),
    },
]


def _build_idempotency_conflict_body(provider: str, idempotency_key: str) -> dict[str, Any]:
    message = (
        f"Idempotency-Key '{idempotency_key}' was already used "
        "with a different request payload."
    )
    return format_provider_error(
        provider,
        code="IDEMPOTENCY_KEY_CONFLICT",
        message=message,
        nicepay_code="4090",
    )


logger = logging.getLogger(__name__)

_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-naver-client-secret",
        "cookie",
        "set-cookie",
        "x-api-key",
    }
)
_AUTH_SCHEME_HEADERS = frozenset({"authorization", "proxy-authorization"})
_SENSITIVE_BODY_KEYS = frozenset(
    {
        "cardno",
        "cardnumber",
        "card_number",
        "number",
        "cardpw",
        "cardpassword",
        "card_password",
        "expyear",
        "exp_year",
        "expmonth",
        "exp_month",
        "cardexpirationyear",
        "cardexpirationmonth",
        "expirationyear",
        "expirationmonth",
        "idno",
        "id_no",
        "encdata",
        "secretkey",
        "secret_key",
        "cidsecret",
        "cid_secret",
        "authkey",
        "auth_key",
        "accountnumber",
        "account_number",
        "refundaccount",
        "refund_account",
        "password",
        "cvc",
        "cvv",
        "billingpw",
    }
)



_CSP_DEFAULT_HTML = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)
_CSP_SWAGGER_DOCS = (
    "default-src 'self' https://cdn.jsdelivr.net; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.jsdelivr.net; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def _apply_security_headers(response: Response, path: str) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    content_type = (response.headers.get("content-type") or "").lower()
    if "text/html" in content_type:
        csp = _CSP_SWAGGER_DOCS if path == "/docs" else _CSP_DEFAULT_HTML
        response.headers.setdefault("Content-Security-Policy", csp)
    return response


def _sanitize_headers(headers: dict[str, str]) -> dict[str, str]:
    sanitized: dict[str, str] = {}
    for key, val in headers.items():
        low = key.lower()
        if low in _AUTH_SCHEME_HEADERS:
            parts = val.strip().split(None, 1)
            sanitized[key] = f"{parts[0]} [REDACTED]" if len(parts) == 2 else "[REDACTED]"
        elif low in _SENSITIVE_HEADERS:
            sanitized[key] = "[REDACTED]"
        else:
            sanitized[key] = val
    return sanitized


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: "[REDACTED]" if str(k).lower() in _SENSITIVE_BODY_KEYS else _sanitize_json_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_json_value(item) for item in value]
    return value


def _sanitize_body_text(raw_bytes: bytes, max_len: int = 16384) -> str:
    text = raw_bytes.decode("utf-8", errors="replace")
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        if "=" in text and "\n" not in text:
            pairs = parse_qsl(text, keep_blank_values=True)
            if pairs and any(k.lower() in _SENSITIVE_BODY_KEYS for k, _ in pairs):
                redacted_pairs = [
                    (k, "[REDACTED]" if k.lower() in _SENSITIVE_BODY_KEYS else v)
                    for k, v in pairs
                ]
                return urlencode(redacted_pairs)[:max_len]
        return text[:max_len]
    if isinstance(parsed, (dict, list)):
        return dumps_json(_sanitize_json_value(parsed))[:max_len]
    return text[:max_len]


def create_app(
    config: SandboxConfig | None = None,
    *,
    initial_scenario: ScenarioDefinition | None = None,
    server_ready_event: asyncio.Event | None = None,
) -> FastAPI:
    """Create and configure a stateful localkpay FastAPI instance."""
    cfg = config or SandboxConfig()
    if cfg.webhook_url:
        cfg.webhook_url = validate_webhook_url(
            cfg.webhook_url, allowed_hosts=cfg.webhook_allowed_hosts
        )
    db = Database(cfg.normalized_db_path)
    chaos = ChaosEngine(db)
    idempotency = IdempotencyStore(db)
    dispatcher = WebhookDispatcher(db, cfg)
    initial_webhook_url_snapshot: str | None = None
    if initial_scenario is not None:
        try:
            apply_scenario_sync_parts(
                db=db,
                chaos=chaos,
                config=cfg,
                scenario=initial_scenario,
                validate_webhooks=True,
            )
            initial_webhook_url_snapshot = cfg.webhook_url
        except Exception:
            db.close()
            raise
    idempotency_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
    idempotency_lock_refs: dict[tuple[str, str, str], int] = {}

    @asynccontextmanager
    async def _acquire_idempotency_lock(
        lock_key: tuple[str, str, str],
    ) -> AsyncIterator[None]:
        lock = idempotency_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            idempotency_locks[lock_key] = lock
        idempotency_lock_refs[lock_key] = idempotency_lock_refs.get(lock_key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = idempotency_lock_refs.get(lock_key, 1) - 1
            if remaining <= 0:
                idempotency_lock_refs.pop(lock_key, None)
                idempotency_locks.pop(lock_key, None)
            else:
                idempotency_lock_refs[lock_key] = remaining

    async def _dispatch_initial_webhooks() -> None:
        assert initial_scenario is not None
        if server_ready_event is not None:
            await server_ready_event.wait()
        for wh in initial_scenario.webhooks:
            try:
                await dispatcher.trigger(
                    provider=wh.provider,
                    event=wh.event,
                    payment_ref=wh.id,
                    target_url=wh.url or initial_webhook_url_snapshot,
                    repeat=wh.repeat,
                    out_of_order=wh.out_of_order,
                    corrupt_signature=wh.corrupt_signature,
                    stale_timestamp_sec=wh.stale_timestamp_sec,
                    rotate_secret=wh.rotate_secret,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Failed to dispatch initial scenario webhook (%s %s %s)",
                    wh.provider,
                    wh.event,
                    wh.id,
                )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        startup_webhook_task: asyncio.Task[None] | None = None
        try:
            if initial_scenario is not None and initial_scenario.webhooks:
                startup_webhook_task = asyncio.create_task(_dispatch_initial_webhooks())
            app_instance.state.startup_webhook_task = startup_webhook_task
            yield
        finally:
            if startup_webhook_task is not None and not startup_webhook_task.done():
                startup_webhook_task.cancel()
                with suppress(asyncio.CancelledError):
                    await startup_webhook_task
            db.close()

    app = FastAPI(
        title="localkpay",
        version=__version__,
        description=(
            "Stateful local PG & webhook mock sandbox for Korean payment gateways "
            "(Toss Payments v2, PortOne V2, NicePayments v1, KakaoPay v1, NaverPay)."
        ),
        openapi_tags=OPENAPI_TAGS,
        docs_url=None,
        lifespan=lifespan,
    )
    app.state.config = cfg
    app.state.db = db
    app.state.chaos = chaos
    app.state.idempotency = idempotency
    app.state.webhook_dispatcher = dispatcher

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
        provider, _ = infer_provider_and_endpoint(request.url.path)
        body = format_provider_error(provider, code=exc.code, message=exc.message)
        return JSONResponse(status_code=exc.status_code, content=body)

    @app.middleware("http")
    async def sandbox_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        path = request.url.path
        if (
            request.method.upper() == "OPTIONS"
            or path.startswith("/_sandbox")
            or path.startswith("/_mock")
            or path in {
                "/",
                "/favicon.ico",
                "/health",
                "/docs",
                "/openapi.json",
            }
        ):
            return _apply_security_headers(await call_next(request), path)

        content_length_hdr = request.headers.get("content-length")
        if content_length_hdr:
            try:
                if int(content_length_hdr) > MAX_REQUEST_BODY_BYTES:
                    return _apply_security_headers(
                        JSONResponse(
                            status_code=413,
                            content=format_provider_error(
                                infer_provider_and_endpoint(path)[0],
                                code="PAYLOAD_TOO_LARGE",
                                message="요청 본문이 허용 크기를 초과했습니다.",
                            ),
                        ),
                        path,
                    )
            except ValueError:
                pass

        started = time.perf_counter()
        provider, norm_endpoint = infer_provider_and_endpoint(path)
        full_path = f"{path}?{request.url.query}" if request.url.query else path
        req_headers = _sanitize_headers({str(k): str(v) for k, v in request.headers.items()})
        raw_body: bytes | None = None
        idempotency_key = request.headers.get("Idempotency-Key")
        is_idempotent_post = request.method.upper() == "POST" and bool(idempotency_key)
        idempotency_outcome: str | None = None
        fault_mode: str | None = None

        def _persist_request_log(
            *,
            status_code: int,
            resp_headers: dict[str, str],
            resp_bytes: bytes,
        ) -> None:
            duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
            req_body_text = _sanitize_body_text(raw_body) if raw_body is not None else ""
            resp_body_text = _sanitize_body_text(resp_bytes)
            safe_resp_headers = _sanitize_headers(resp_headers)
            try:
                with db.transaction() as conn:
                    conn.execute(
                        """
                        INSERT INTO request_logs (
                            id, provider, method, path, endpoint,
                            idempotency_key, idempotency_outcome, fault_mode,
                            request_headers_json, request_body,
                            status_code, response_headers_json, response_body,
                            duration_ms, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            f"req_{uuid.uuid4().hex[:14]}",
                            provider,
                            request.method.upper(),
                            full_path,
                            norm_endpoint,
                            idempotency_key,
                            idempotency_outcome,
                            fault_mode,
                            dumps_json(req_headers),
                            req_body_text,
                            status_code,
                            dumps_json(safe_resp_headers),
                            resp_body_text,
                            duration_ms,
                            now_utc_iso(),
                        ),
                    )
            except Exception:
                logger.exception(
                    "Failed to persist request log for %s %s",
                    request.method.upper(),
                    full_path,
                )

        async def _execute_request() -> Response:
            nonlocal idempotency_outcome, fault_mode, raw_body
            request_hash: str | None = None
            if is_idempotent_post and idempotency_key:
                try:
                    raw_body = await read_body_limited(request, MAX_REQUEST_BODY_BYTES)
                except PayloadTooLargeError as exc:
                    return JSONResponse(
                        status_code=exc.status_code,
                        content=format_provider_error(
                            provider, code=exc.code, message=exc.message
                        ),
                    )
                request_hash = hash_request_body(raw_body)
                lookup = idempotency.check(
                    provider=provider,
                    endpoint=norm_endpoint,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                )
                idempotency_outcome = lookup.outcome
                if lookup.outcome == "conflict":
                    return JSONResponse(
                        status_code=409,
                        content=_build_idempotency_conflict_body(provider, idempotency_key),
                    )
                if lookup.outcome == "replay":
                    replay_headers = dict(lookup.response_headers or {})
                    replay_headers["X-Idempotency-Replayed"] = "true"
                    return Response(
                        content=lookup.response_body,
                        status_code=lookup.status_code,
                        media_type="application/json",
                        headers=replay_headers,
                    )

            rule = chaos.match_and_consume(path, request.method)
            if rule is not None:
                fault_mode = rule.mode
                if rule.mode == "delay":
                    if rule.delay_ms > 0:
                        await asyncio.sleep(rule.delay_ms / 1000.0)
                elif rule.mode == "timeout":
                    delay = rule.delay_ms if rule.delay_ms > 0 else 500
                    await asyncio.sleep(delay / 1000.0)
                    return JSONResponse(
                        status_code=rule.status_code,
                        content=build_fault_error_body(provider, rule),
                        headers={"X-Localkpay-Fault": "timeout"},
                    )
                elif rule.mode == "http_error":
                    if rule.delay_ms > 0:
                        await asyncio.sleep(rule.delay_ms / 1000.0)
                    return JSONResponse(
                        status_code=rule.status_code,
                        content=build_fault_error_body(provider, rule),
                        headers={"X-Localkpay-Fault": "http_error"},
                    )

            if raw_body is None:
                try:
                    raw_body = await read_body_limited(request, MAX_REQUEST_BODY_BYTES)
                except PayloadTooLargeError as exc:
                    return JSONResponse(
                        status_code=exc.status_code,
                        content=format_provider_error(
                            provider, code=exc.code, message=exc.message
                        ),
                    )
            response = await call_next(request)

            # Read response body so we can both save idempotency and handle commit_then_fail
            body_chunks: list[bytes] = []
            async for chunk in response.body_iterator:  # type: ignore[attr-defined]
                if isinstance(chunk, str):
                    body_chunks.append(chunk.encode("utf-8"))
                else:
                    body_chunks.append(bytes(chunk))
            resp_body_bytes = b"".join(body_chunks)

            if (
                is_idempotent_post
                and idempotency_key
                and request_hash is not None
                and response.status_code < 500
                and response.status_code not in {401, 403, 422}
                and not (rule is not None and rule.mode == "commit_then_fail")
            ):
                idempotency.save(
                    provider=provider,
                    endpoint=norm_endpoint,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    status_code=response.status_code,
                    response_body=resp_body_bytes.decode("utf-8", errors="replace"),
                    response_headers={},
                    request_headers=req_headers,
                )

            if rule is not None and rule.mode == "commit_then_fail":
                if rule.delay_ms > 0:
                    await asyncio.sleep(rule.delay_ms / 1000.0)
                return JSONResponse(
                    status_code=rule.status_code,
                    content=build_fault_error_body(provider, rule),
                    headers={"X-Localkpay-Fault": "commit_then_fail"},
                )

            return Response(
                content=resp_body_bytes,
                status_code=response.status_code,
                headers=dict(response.headers),
                media_type=response.media_type,
            )

        try:
            if is_idempotent_post and idempotency_key:
                async with _acquire_idempotency_lock((provider, norm_endpoint, idempotency_key)):
                    final_response = await _execute_request()
            else:
                final_response = await _execute_request()
        except Exception as exc:
            _persist_request_log(
                status_code=500,
                resp_headers={},
                resp_bytes=f"{type(exc).__name__}: {exc}".encode(),
            )
            raise

        raw_resp_body = final_response.body
        resp_bytes = (
            raw_resp_body if isinstance(raw_resp_body, bytes) else bytes(raw_resp_body)
        )
        resp_headers = {str(k): str(v) for k, v in final_response.headers.items()}
        _persist_request_log(
            status_code=final_response.status_code,
            resp_headers=resp_headers,
            resp_bytes=resp_bytes,
        )
        return _apply_security_headers(final_response, path)

    # Register CORSMiddleware after sandbox_middleware so Starlette's LIFO stack
    # runs CORS outermost (handling OPTIONS preflight and adding CORS headers to
    # early chaos/idempotency responses).
    if cfg.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_origins,
            allow_credentials="*" not in cfg.cors_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.get("/", include_in_schema=False)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(content=render_dashboard_html(cfg), status_code=200)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/docs", include_in_schema=False)
    def custom_swagger_ui() -> HTMLResponse:
        swagger_resp = get_swagger_ui_html(
            openapi_url=app.openapi_url or "/openapi.json",
            title=f"{app.title} — API Docs",
            swagger_ui_parameters={
                "docExpansion": "none",
                "persistAuthorization": True,
                "displayRequestDuration": True,
            },
        )
        fix_scroll_script = (
            "<script>"
            "(function(){"
            "var obs=new MutationObserver(function(muts){"
            "muts.forEach(function(m){"
            "m.addedNodes.forEach(function(n){"
            "if(n.nodeType===1&&(n.classList.contains('dialog-ux')||"
            "(n.querySelector&&n.querySelector('.modal-ux')))){"
            "setTimeout(function(){"
            "if(document.activeElement)document.activeElement.blur();"
            "document.querySelectorAll('.modal-ux,.modal-ux-content,.dialog-ux')"
            ".forEach(function(el){el.scrollTop=0;});"
            "},0);"
            "}"
            "});"
            "});"
            "});"
            "obs.observe(document.body,{childList:true,subtree:true});"
            "})();"
            "</script></body>"
        )
        raw = swagger_resp.body
        html_bytes = bytes(raw) if not isinstance(raw, bytes) else raw
        html_str = html_bytes.decode("utf-8")
        return HTMLResponse(content=html_str.replace("</body>", fix_scroll_script, 1))

    @app.get("/health", tags=["sandbox-admin"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(admin_router)
    app.include_router(build_toss_router(""))
    app.include_router(build_toss_router("/toss"), include_in_schema=False)
    app.include_router(build_nicepay_router("/nicepay"))
    # Mount NaverPay before PortOne so static /payments/v1/cancel matches NaverPay
    app.include_router(build_naverpay_router(""))
    app.include_router(build_naverpay_router("/naverpay"), include_in_schema=False)
    app.include_router(build_naverpay_mock_checkout_router(), include_in_schema=False)
    app.include_router(build_portone_router(""))
    app.include_router(build_portone_router("/portone"), include_in_schema=False)
    app.include_router(build_kakaopay_router(""))
    app.include_router(build_kakaopay_router("/kakaopay"), include_in_schema=False)
    app.include_router(build_kakaopay_mock_checkout_router(), include_in_schema=False)
    return app
