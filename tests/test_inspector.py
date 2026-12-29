"""Tests for dashboard inspector expansion (request headers & Idempotency-Key history)."""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
from typer.testing import CliRunner

from localkpay.cli.main import app as cli_app
from localkpay.core.db import Database
from localkpay.core.errors import EXIT_USAGE_ERROR
from localkpay.core.idempotency import IdempotencyStore

runner = CliRunner()


def _toss_auth_header(secret: str = "test_sk_localkpay") -> str:
    token = base64.b64encode(f"{secret}:".encode()).decode()
    return f"Basic {token}"


async def test_request_logs_and_idempotency_history_api(client: httpx.AsyncClient) -> None:
    headers_1 = {
        "Authorization": _toss_auth_header(),
        "Idempotency-Key": "idem-inspect-001",
        "X-Custom-Trace": "trace-abc-123",
    }

    # 1. First request (miss -> saved)
    res1 = await client.post(
        "/v1/payments/confirm",
        headers=headers_1,
        json={"paymentKey": "tgen_insp_1", "orderId": "ord_insp_1", "amount": 15000},
    )
    assert res1.status_code == 200

    # 2. Replay with identical payload
    res2 = await client.post(
        "/v1/payments/confirm",
        headers=headers_1,
        json={"paymentKey": "tgen_insp_1", "orderId": "ord_insp_1", "amount": 15000},
    )
    assert res2.status_code == 200
    assert res2.headers.get("X-Idempotency-Replayed") == "true"

    # 3. Conflict with different payload
    res3 = await client.post(
        "/v1/payments/confirm",
        headers=headers_1,
        json={"paymentKey": "tgen_insp_1", "orderId": "ord_insp_1", "amount": 19000},
    )
    assert res3.status_code == 409

    # 4. Query /_sandbox/requests (newest first)
    req_res = await client.get("/_sandbox/requests", params={"idempotency_key": "idem-inspect-001"})
    assert req_res.status_code == 200
    logs = req_res.json()
    assert len(logs) == 3

    outcomes = [item["idempotency_outcome"] for item in logs]
    assert outcomes == ["conflict", "replay", "miss"]
    statuses = [item["status_code"] for item in logs]
    assert statuses == [409, 200, 200]

    # Request headers preserved (case-insensitive header keys lowercased by ASGI)
    first_req_headers = {k.lower(): v for k, v in logs[2]["request_headers"].items()}
    assert first_req_headers["idempotency-key"] == "idem-inspect-001"
    assert first_req_headers["x-custom-trace"] == "trace-abc-123"
    assert first_req_headers["authorization"].startswith("Basic ")

    # Replay response header recorded
    replay_resp_headers = {k.lower(): v for k, v in logs[1]["response_headers"].items()}
    assert replay_resp_headers.get("x-idempotency-replayed") == "true"

    # 5. Query /_sandbox/idempotency
    idem_res = await client.get(
        "/_sandbox/idempotency", params={"provider": "toss", "idempotency_key": "idem-inspect-001"}
    )
    assert idem_res.status_code == 200
    records = idem_res.json()
    assert len(records) == 1
    rec = records[0]
    assert rec["provider"] == "toss"
    assert rec["endpoint"] == "/v1/payments/confirm"
    assert rec["status_code"] == 200
    assert rec["replay_count"] == 1
    assert rec["conflict_count"] == 1
    stored_req_hdrs = {k.lower(): v for k, v in rec["request_headers"].items()}
    assert stored_req_hdrs["x-custom-trace"] == "trace-abc-123"

    # 6. State summary includes counts
    state = (await client.get("/_sandbox/state")).json()
    assert state["requests_count"] == 3
    assert state["idempotency_count"] == 1

    # 7. Dashboard HTML exposes both new tabs
    dash = await client.get("/")
    assert dash.status_code == 200
    assert 'id="tab-requests"' in dash.text
    assert 'id="tab-idempotency"' in dash.text
    assert "/_sandbox/requests" in dash.text
    assert "/_sandbox/idempotency" in dash.text

    # 8. Reset clears both request_logs and idempotency_records
    reset_res = await client.delete("/_sandbox/reset")
    assert reset_res.status_code == 200
    assert (await client.get("/_sandbox/requests")).json() == []
    assert (await client.get("/_sandbox/idempotency")).json() == []


def test_legacy_sqlite_idempotency_table_migrates_safely(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    raw = sqlite3.connect(db_file)
    raw.execute(
        """
        CREATE TABLE idempotency_records (
            provider TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            status_code INTEGER NOT NULL,
            response_body TEXT NOT NULL,
            response_headers_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            PRIMARY KEY(provider, endpoint, idempotency_key)
        )
        """
    )
    raw.commit()
    raw.close()

    db = Database(str(db_file))
    try:
        store = IdempotencyStore(db)
        store.save(
            provider="toss",
            endpoint="/v1/payments/confirm",
            idempotency_key="legacy-key-1",
            request_hash="abc123",
            status_code=200,
            response_body='{"ok":true}',
            request_headers={"X-Legacy-Test": "yes"},
        )
        items = store.list_records(idempotency_key="legacy-key-1")
        assert len(items) == 1
        assert items[0]["request_headers"] == {"X-Legacy-Test": "yes"}
        assert items[0]["replay_count"] == 0
        assert items[0]["conflict_count"] == 0
    finally:
        db.close()


def test_cli_inspect_requests_and_idempotency(live_sandbox_url: str) -> None:
    # Trigger a Toss request with Idempotency-Key against the live server
    res = httpx.post(
        f"{live_sandbox_url}/v1/payments/confirm",
        headers={
            "Authorization": _toss_auth_header(),
            "Idempotency-Key": "cli-insp-key-1",
            "X-Cli-Check": "ok",
        },
        json={"paymentKey": "tgen_cli_insp_1", "orderId": "ord_cli_insp_1", "amount": 12000},
    )
    assert res.status_code == 200

    r_req = runner.invoke(
        cli_app,
        [
            "inspect",
            "--requests",
            "--idempotency-key",
            "cli-insp-key-1",
            "--server",
            live_sandbox_url,
            "--json",
        ],
    )
    assert r_req.exit_code == 0, r_req.stdout
    req_items = json.loads(r_req.stdout)
    assert len(req_items) == 1
    assert req_items[0]["idempotency_key"] == "cli-insp-key-1"
    hdrs = {k.lower(): v for k, v in req_items[0]["request_headers"].items()}
    assert hdrs["x-cli-check"] == "ok"

    r_idem = runner.invoke(
        cli_app,
        [
            "inspect",
            "--idempotency",
            "--idempotency-key",
            "cli-insp-key-1",
            "--server",
            live_sandbox_url,
            "--json",
        ],
    )
    assert r_idem.exit_code == 0, r_idem.stdout
    idem_items = json.loads(r_idem.stdout)
    assert len(idem_items) == 1
    assert idem_items[0]["idempotency_key"] == "cli-insp-key-1"

    # Combining multiple view flags exits with EXIT_USAGE_ERROR
    r_conflict = runner.invoke(
        cli_app,
        ["inspect", "--requests", "--idempotency", "--json"],
    )
    assert r_conflict.exit_code == EXIT_USAGE_ERROR


def test_cli_inspect_idempotency_key_requires_requests_or_idempotency_view() -> None:
    for args in (
        ["inspect", "--idempotency-key", "idem-1", "--json"],
        ["inspect", "--deliveries", "--idempotency-key", "idem-1", "--json"],
    ):
        res = runner.invoke(cli_app, args)
        assert res.exit_code == EXIT_USAGE_ERROR, res.stdout
        payload = json.loads(res.stdout)
        assert payload["ok"] is False
        assert "--idempotency-key" in payload["error"]["cause"]
        assert "--requests" in payload["error"]["recovery"]


async def test_request_logs_redact_sensitive_headers_and_card_fields(
    client: httpx.AsyncClient,
) -> None:
    nicepay_token = base64.b64encode(
        b"S2_test_nicepay_client:test_nicepay_secret_localkpay"
    ).decode()
    res = await client.post(
        "/nicepay/v1/subscribe/regist",
        headers={
            "Authorization": f"Basic {nicepay_token}",
            "Idempotency-Key": "idem-redact-1",
            "X-Naver-Client-Secret": "super-secret-value",
        },
        json={
            "orderId": "ord-redact-1",
            "cardNo": "4111222233334444",
            "expYear": "29",
            "expMonth": "12",
            "idNo": "900101",
            "cardPw": "12",
        },
    )
    assert res.status_code == 200

    logs = (
        await client.get("/_sandbox/requests", params={"idempotency_key": "idem-redact-1"})
    ).json()
    assert len(logs) == 1
    hdrs = {k.lower(): v for k, v in logs[0]["request_headers"].items()}
    assert hdrs["authorization"] == "Basic [REDACTED]"
    assert hdrs["x-naver-client-secret"] == "[REDACTED]"
    assert nicepay_token not in logs[0]["request_headers"].get("authorization", "")

    body = json.loads(logs[0]["request_body"])
    assert body["cardNo"] == "[REDACTED]"
    assert body["cardPw"] == "[REDACTED]"
    assert body["idNo"] == "[REDACTED]"
    assert body["orderId"] == "ord-redact-1"

    idem = (
        await client.get("/_sandbox/idempotency", params={"idempotency_key": "idem-redact-1"})
    ).json()
    assert len(idem) == 1
    idem_hdrs = {k.lower(): v for k, v in idem[0]["request_headers"].items()}
    assert idem_hdrs["authorization"] == "Basic [REDACTED]"
    assert idem_hdrs["x-naver-client-secret"] == "[REDACTED]"


async def test_log_persistence_failure_does_not_fail_committed_payment() -> None:
    from unittest.mock import patch

    from localkpay.app import create_app

    app = create_app()
    orig_tx = app.state.db.transaction

    class _FailOnRequestLogConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, params: Any = ()) -> Any:
            if "INSERT INTO request_logs" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return self._inner.execute(sql, params)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    @contextmanager
    def _fail_on_log_tx() -> Iterator[Any]:
        with orig_tx() as conn:
            yield _FailOnRequestLogConn(conn)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        with patch.object(app.state.db, "transaction", side_effect=_fail_on_log_tx):
            res = await ac.post(
                "/v1/payments/confirm",
                headers={"Authorization": _toss_auth_header()},
                json={"paymentKey": "tgen_logfail_1", "orderId": "ord_logfail_1", "amount": 5000},
            )
        assert res.status_code == 200
        state = (await ac.get("/_sandbox/state")).json()
        assert len(state["payments"]) == 1
        assert state["payments"][0]["status"] == "DONE"
    app.state.db.close()


async def test_unhandled_exception_is_logged_as_500() -> None:
    from localkpay.app import create_app

    app = create_app()

    @app.get("/v1/boom")
    async def _boom() -> dict[str, str]:
        raise RuntimeError("simulated crash")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.get("/v1/boom")
        assert res.status_code == 500
        logs = (await ac.get("/_sandbox/requests", params={"q": "boom"})).json()
        assert len(logs) == 1
        assert logs[0]["status_code"] == 500
        assert "simulated crash" in logs[0]["response_body"]
    app.state.db.close()


async def test_early_fault_does_not_wait_for_slow_non_idempotent_body() -> None:
    import asyncio
    import time

    from localkpay.app import create_app

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        await ac.post(
            "/_sandbox/faults",
            json={
                "path": "/v1/payments/confirm",
                "mode": "timeout",
                "status_code": 504,
                "delay_ms": 10,
                "times": 1,
            },
        )

        async def _slow_body() -> AsyncIterator[bytes]:
            await asyncio.sleep(0.35)
            yield b'{"paymentKey":"tgen_slow","orderId":"ord_slow","amount":1000}'

        started = time.perf_counter()
        res = await ac.post(
            "/v1/payments/confirm",
            headers={
                "Authorization": _toss_auth_header(),
                "Content-Type": "application/json",
            },
            content=_slow_body(),
        )
        elapsed = time.perf_counter() - started
        assert res.status_code == 504
        assert res.headers.get("X-Localkpay-Fault") == "timeout"
        assert elapsed < 0.25
    app.state.db.close()


async def test_server_side_search_and_pagination_beyond_page_size(
    client: httpx.AsyncClient,
) -> None:
    # Seed 5 requests (1 nicepay + 4 toss) and verify offset/limit/q/X-Total-Count
    nicepay_token = base64.b64encode(
        b"S2_test_nicepay_client:test_nicepay_secret_localkpay"
    ).decode()
    await client.post(
        "/nicepay/v1/subscribe/regist",
        headers={
            "Authorization": f"Basic {nicepay_token}",
            "Idempotency-Key": "old-nicepay-key",
        },
        json={"orderId": "ord-np-1", "cardNo": "4111222233334444"},
    )
    for idx in range(4):
        await client.post(
            "/v1/payments/confirm",
            headers={
                "Authorization": _toss_auth_header(),
                "Idempotency-Key": f"toss-key-{idx}",
            },
            json={
                "paymentKey": f"tgen_pg_{idx}",
                "orderId": f"ord_pg_{idx}",
                "amount": 1000 + idx,
            },
        )

    page1 = await client.get("/_sandbox/requests", params={"limit": 2, "offset": 0})
    assert page1.headers.get("X-Total-Count") == "5"
    assert len(page1.json()) == 2

    page3 = await client.get("/_sandbox/requests", params={"limit": 2, "offset": 4})
    assert page3.headers.get("X-Total-Count") == "5"
    assert len(page3.json()) == 1
    assert page3.json()[0]["provider"] == "nicepay"

    filtered = await client.get("/_sandbox/requests", params={"q": "old-nicepay"})
    assert filtered.headers.get("X-Total-Count") == "1"
    assert filtered.json()[0]["idempotency_key"] == "old-nicepay-key"

    idem_q = await client.get(
        "/_sandbox/idempotency", params={"q": "old-nicepay", "limit": 1, "offset": 0}
    )
    assert idem_q.headers.get("X-Total-Count") == "1"
    assert idem_q.json()[0]["idempotency_key"] == "old-nicepay-key"


def test_cli_inspect_tables_escape_rich_markup_keys(live_sandbox_url: str) -> None:
    res = httpx.post(
        f"{live_sandbox_url}/v1/payments/confirm",
        headers={
            "Authorization": _toss_auth_header(),
            "Idempotency-Key": "[/trace]",
        },
        json={"paymentKey": "tgen_markup_1", "orderId": "ord_markup_1", "amount": 5000},
    )
    assert res.status_code == 200

    for flag in ("--requests", "--idempotency"):
        result = runner.invoke(
            cli_app,
            ["inspect", flag, "--idempotency-key", "[/trace]", "--server", live_sandbox_url],
        )
        assert result.exit_code == 0, result.stdout
        assert "[/trace]" in result.stdout
