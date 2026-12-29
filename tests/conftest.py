"""Shared pytest fixtures for localkpay integration tests."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from localkpay.app import create_app
from localkpay.config import SandboxConfig

LOCAL_HOST = "127.0.0.1"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((LOCAL_HOST, 0))
        return int(s.getsockname()[1])


def _local_url(port: int, path: str = "") -> str:
    return f"http://{LOCAL_HOST}:{port}{path}"


@dataclass
class ReceivedWebhook:
    """Captured webhook HTTP request on the local receiver server."""

    headers: dict[str, str]
    raw_body: str
    json_body: dict[str, Any] | None
    received_at: float


@dataclass
class WebhookReceiverHandle:
    """Running local HTTP server capturing incoming webhooks."""

    url: str
    received: list[ReceivedWebhook] = field(default_factory=list)
    response_status: int = 200
    _server: uvicorn.Server | None = None
    _thread: threading.Thread | None = None

    def clear(self) -> None:
        self.received.clear()


@pytest.fixture
def webhook_receiver() -> Generator[WebhookReceiverHandle, None, None]:
    """Spin up a real local HTTP webhook receiver server."""
    port = _find_free_port()
    handle = WebhookReceiverHandle(url=_local_url(port, "/webhook"))

    receiver_app = FastAPI()

    @receiver_app.post("/webhook")
    async def receive(request: Request) -> JSONResponse:
        raw_bytes = await request.body()
        raw_text = raw_bytes.decode("utf-8")
        try:
            parsed = await request.json()
        except Exception:
            parsed = None
        handle.received.append(
            ReceivedWebhook(
                headers={k.lower(): v for k, v in request.headers.items()},
                raw_body=raw_text,
                json_body=parsed if isinstance(parsed, dict) else None,
                received_at=time.time(),
            )
        )
        return JSONResponse(
            content={"received": True},
            status_code=handle.response_status,
        )

    config = uvicorn.Config(
        receiver_app,
        host=LOCAL_HOST,
        port=port,
        log_level="error",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 5.0
    while not server.started and time.time() < deadline:
        time.sleep(0.02)

    handle._server = server
    handle._thread = thread
    try:
        yield handle
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)


@pytest.fixture
def sandbox_config() -> SandboxConfig:
    """Default test SandboxConfig (in-memory SQLite, no TCP socket required)."""
    return SandboxConfig(
        host=LOCAL_HOST,
        port=8787,
        db_path=":memory:",
        webhook_url=None,
    )


@pytest.fixture
def app(sandbox_config: SandboxConfig) -> FastAPI:
    """Fresh FastAPI sandbox app with in-memory SQLite."""
    return create_app(sandbox_config)


@pytest.fixture
async def client(app: FastAPI) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Async HTTPX client mounted directly against the FastAPI ASGI app."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost:8787"
    ) as ac:
        yield ac


@pytest.fixture
def live_sandbox_url(webhook_receiver: WebhookReceiverHandle) -> Generator[str, None, None]:
    """Spin up a real local TCP uvicorn server running localkpay (for CLI & E2E tests)."""
    port = _find_free_port()
    cfg = SandboxConfig(
        host=LOCAL_HOST,
        port=port,
        db_path=":memory:",
        webhook_url=webhook_receiver.url,
    )
    sandbox_app = create_app(cfg)
    uv_cfg = uvicorn.Config(sandbox_app, host=LOCAL_HOST, port=port, log_level="error")
    server = uvicorn.Server(uv_cfg)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 5.0
    while not server.started and time.time() < deadline:
        time.sleep(0.02)

    try:
        yield _local_url(port)
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)
