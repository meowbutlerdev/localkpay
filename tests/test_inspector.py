"""Tests for dashboard inspector expansion (request headers & Idempotency-Key history)."""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path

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
