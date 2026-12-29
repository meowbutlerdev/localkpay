"""Milestone 6 tests: Typer CLI commands, --json output, exit codes, and self-recovery errors."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

from typer.testing import CliRunner

from localkpay.cli.main import app
from localkpay.core.db import now_kst_iso
from localkpay.core.errors import (
    EXIT_CONNECTION_ERROR,
    EXIT_USAGE_ERROR,
    EXIT_VERIFICATION_ERROR,
)
from localkpay.webhooks.signer import sign_portone_webhook, sign_toss_webhook

if TYPE_CHECKING:
    from conftest import WebhookReceiverHandle

runner = CliRunner()


def test_cli_full_workflow_against_live_server(
    live_sandbox_url: str,
    webhook_receiver: WebhookReceiverHandle,
) -> None:
    # 1. Seed Toss payment via CLI --json
    r_seed = runner.invoke(
        app,
        [
            "seed",
            "--provider",
            "toss",
            "--amount",
            "12000",
            "--order-id",
            "cli_ord_1",
            "--status",
            "WAITING_FOR_DEPOSIT",
            "--server",
            live_sandbox_url,
            "--json",
        ],
    )
    assert r_seed.exit_code == 0, r_seed.stdout
    seeded = json.loads(r_seed.stdout)
    assert seeded["order_id"] == "cli_ord_1"
    assert seeded["total_amount"] == 12000

    # 2. Inspect state
    r_insp = runner.invoke(
        app, ["inspect", "--provider", "toss", "--server", live_sandbox_url, "--json"]
    )
    assert r_insp.exit_code == 0
    state = json.loads(r_insp.stdout)
    assert len(state["payments"]) == 1

    # 3. Fault add -> list -> clear
    r_fadd = runner.invoke(
        app,
        [
            "fault",
            "add",
            "--path",
            "/v1/payments/confirm",
            "--mode",
            "commit_then_fail",
            "--status",
            "504",
            "--times",
            "1",
            "--server",
            live_sandbox_url,
            "--json",
        ],
    )
    assert r_fadd.exit_code == 0
    assert json.loads(r_fadd.stdout)["mode"] == "commit_then_fail"

    r_flist = runner.invoke(app, ["fault", "list", "--server", live_sandbox_url, "--json"])
    assert r_flist.exit_code == 0
    assert len(json.loads(r_flist.stdout)) == 1

    r_fclear = runner.invoke(app, ["fault", "clear", "--server", live_sandbox_url, "--json"])
    assert r_fclear.exit_code == 0
    assert json.loads(r_fclear.stdout)["deleted"] == 1

    # 4. Trigger webhook to live webhook_receiver
    r_trig = runner.invoke(
        app,
        [
            "trigger",
            "--provider",
            "toss",
            "--event",
            "deposit.done",
            "--id",
            "cli_ord_1",
            "--url",
            webhook_receiver.url,
            "--repeat",
            "2",
            "--server",
            live_sandbox_url,
            "--json",
        ],
    )
    assert r_trig.exit_code == 0, r_trig.stdout
    assert len(webhook_receiver.received) == 2

    # 5. Inspect deliveries
    r_del = runner.invoke(
        app, ["inspect", "--deliveries", "--server", live_sandbox_url, "--json"]
    )
    assert r_del.exit_code == 0
    deliveries = json.loads(r_del.stdout)
    assert len(deliveries) == 2

    # 5b. Replay a single webhook delivery via CLI
    first_delivery_id = deliveries[0]["id"]
    r_replay = runner.invoke(
        app,
        ["replay", "--id", first_delivery_id, "--server", live_sandbox_url, "--json"],
    )
    assert r_replay.exit_code == 0, r_replay.stdout
    replayed = json.loads(r_replay.stdout)
    assert replayed["ok"] is True
    assert replayed["replayed_from"] == first_delivery_id
    assert replayed["resigned"] is True
    assert replayed["delivery"]["attempt"] == 3
    assert replayed["delivery"]["success"] is True
    assert len(webhook_receiver.received) == 3

    r_replay_missing = runner.invoke(
        app,
        ["replay", "--id", "whd_nonexistent", "--server", live_sandbox_url, "--json"],
    )
    assert r_replay_missing.exit_code == EXIT_USAGE_ERROR

    # 6. Reset sandbox
    r_reset = runner.invoke(app, ["reset", "--server", live_sandbox_url, "--json"])
    assert r_reset.exit_code == 0
    assert json.loads(r_reset.stdout)["ok"] is True

    r_after = runner.invoke(app, ["inspect", "--server", live_sandbox_url, "--json"])
    assert json.loads(r_after.stdout)["payments"] == []


def test_cli_verify_webhook_valid_and_invalid() -> None:
    # Toss valid
    secret = "cli_toss_secret"
    body = '{"eventType":"PAYMENT_STATUS_CHANGED"}'
    ts = now_kst_iso()
    sig = sign_toss_webhook(body, ts, secret)
    headers = json.dumps(
        {
            "tosspayments-webhook-signature": sig,
            "tosspayments-webhook-transmission-time": ts,
        }
    )
    ok_r = runner.invoke(
        app,
        [
            "verify-webhook",
            "--provider",
            "toss",
            "--secret",
            secret,
            "--headers",
            headers,
            "--body",
            body,
            "--json",
        ],
    )
    assert ok_r.exit_code == 0
    assert json.loads(ok_r.stdout)["valid"] is True

    # PortOne invalid -> exit code 4 with self-recovery payload
    po_secret = "whsec_dGVzdF93ZWJob29rX3NlY3JldF9sb2NhbGtwYXk="
    po_ts = str(int(time.time()))
    po_sig = sign_portone_webhook(body, "msg_1", po_ts, po_secret)
    po_headers = json.dumps(
        {
            "webhook-id": "msg_1",
            "webhook-timestamp": po_ts,
            "webhook-signature": po_sig[:-1] + ("A" if po_sig[-1] != "A" else "B"),
        }
    )
    bad_r = runner.invoke(
        app,
        [
            "verify-webhook",
            "--provider",
            "portone",
            "--secret",
            po_secret,
            "--headers",
            po_headers,
            "--body",
            body,
            "--json",
        ],
    )
    assert bad_r.exit_code == EXIT_VERIFICATION_ERROR
    err_data = json.loads(bad_r.stdout)
    assert err_data["ok"] is False
    assert err_data["error"]["recovery"]


def test_cli_exit_codes_for_usage_and_connection_errors() -> None:
    # Exit code 2: invalid provider
    bad_prov = runner.invoke(
        app, ["seed", "--provider", "invalid_pg", "--amount", "1000", "--json"]
    )
    assert bad_prov.exit_code == EXIT_USAGE_ERROR
    err_obj = json.loads(bad_prov.stdout)
    assert "recovery" in err_obj["error"]

    # Exit code 3: unreachable server
    conn_err = runner.invoke(
        app, ["inspect", "--server", "http://localhost:19999", "--json"]
    )
    assert conn_err.exit_code == EXIT_CONNECTION_ERROR
    conn_obj = json.loads(conn_err.stdout)
    assert "localkpay serve" in conn_obj["error"]["recovery"]
