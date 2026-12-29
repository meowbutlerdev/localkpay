"""Tests for declarative YAML/JSON scenario presets (API, serve --config, and CLI)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from typer.testing import CliRunner

from localkpay.app import create_app
from localkpay.cli.main import app as cli_app
from localkpay.config import SandboxConfig
from localkpay.core.errors import EXIT_USAGE_ERROR
from localkpay.core.scenarios import load_scenario_file
from localkpay.webhooks.signer import verify_toss_webhook

if TYPE_CHECKING:
    from conftest import WebhookReceiverHandle

runner = CliRunner()


def test_load_scenario_file_yaml_and_json_and_errors(tmp_path: Path) -> None:
    yaml_file = tmp_path / "net_cancel.yaml"
    yaml_file.write_text(
        """
name: yaml-demo
reset: true
seeds:
  - provider: toss
    amount: 15000
    order_id: ord_yaml_1
    status: READY
faults:
  - path: /v1/payments/confirm
    mode: commit_then_fail
    status_code: 504
    times: 1
""",
        encoding="utf-8",
    )
    sc_yaml = load_scenario_file(yaml_file)
    assert sc_yaml.name == "yaml-demo"
    assert sc_yaml.reset is True
    assert len(sc_yaml.seeds) == 1
    assert sc_yaml.seeds[0].order_id == "ord_yaml_1"
    assert len(sc_yaml.faults) == 1
    assert sc_yaml.faults[0].mode == "commit_then_fail"

    json_file = tmp_path / "demo.json"
    json_file.write_text(
        json.dumps(
            {
                "reset": False,
                "seeds": [{"provider": "portone", "amount": 20000, "order_id": "po_json_1"}],
            }
        ),
        encoding="utf-8",
    )
    sc_json = load_scenario_file(json_file)
    assert sc_json.name == "demo"
    assert len(sc_json.seeds) == 1
    assert sc_json.seeds[0].provider == "portone"

    with pytest.raises(ValueError, match="찾을 수 없습니다"):
        load_scenario_file(tmp_path / "missing.yaml")

    bad_root = tmp_path / "bad.yaml"
    bad_root.write_text("- not-a-mapping\n", encoding="utf-8")
    with pytest.raises(ValueError, match="객체"):
        load_scenario_file(bad_root)


async def test_scenario_presets_and_apply_api(
    client: httpx.AsyncClient,
    webhook_receiver: WebhookReceiverHandle,
    sandbox_config: SandboxConfig,
) -> None:
    # 1. List built-in presets
    presets_res = await client.get("/_sandbox/scenarios/presets")
    assert presets_res.status_code == 200
    preset_names = {p["name"] for p in presets_res.json()}
    assert {"net-cancel-504", "webhook-duplicate", "webhook-out-of-order", "multi-pg-smoke"} <= (
        preset_names
    )

    # 2. Apply built-in preset by name
    apply_preset = await client.post("/_sandbox/scenarios/presets/net-cancel-504/apply")
    assert apply_preset.status_code == 200
    p_data = apply_preset.json()
    assert p_data["ok"] is True
    assert p_data["summary"] == {"seeds_count": 1, "faults_count": 1, "deliveries_count": 0}

    # Unknown preset -> 404
    missing = await client.post("/_sandbox/scenarios/presets/does-not-exist/apply")
    assert missing.status_code == 404
    assert missing.json()["code"] == "PRESET_NOT_FOUND"

    # 3. Apply custom scenario with reset + webhook_config + seeds + faults + webhooks
    custom_res = await client.post(
        "/_sandbox/scenarios/apply",
        json={
            "name": "full-e2e-scenario",
            "reset": True,
            "webhook_config": {
                "webhook_url": webhook_receiver.url,
                "auto_webhook": True,
            },
            "seeds": [
                {
                    "provider": "toss",
                    "amount": 25000,
                    "order_id": "ord_sc_e2e",
                    "status": "WAITING_FOR_DEPOSIT",
                    "method": "VIRTUAL_ACCOUNT",
                }
            ],
            "faults": [
                {
                    "path": "/v1/payments/*/cancel",
                    "mode": "http_error",
                    "status_code": 503,
                    "times": 1,
                }
            ],
            "webhooks": [
                {
                    "provider": "toss",
                    "event": "deposit.done",
                    "id": "ord_sc_e2e",
                    "repeat": 2,
                }
            ],
        },
    )
    assert custom_res.status_code == 200
    c_data = custom_res.json()
    assert c_data["ok"] is True
    assert c_data["summary"] == {"seeds_count": 1, "faults_count": 1, "deliveries_count": 2}
    assert c_data["webhook_config"]["webhook_url"] == webhook_receiver.url
    assert c_data["webhook_config"]["auto_webhook"] is True

    # Previous net-cancel-504 seed was cleared by reset=True
    state = (await client.get("/_sandbox/state")).json()
    assert [p["order_id"] for p in state["payments"]] == ["ord_sc_e2e"]
    assert state["payments"][0]["status"] == "DONE"
    assert len(state["faults"]) == 1
    assert state["faults"][0]["path"] == "/v1/payments/*/cancel"

    assert len(webhook_receiver.received) == 2
    for msg in webhook_receiver.received:
        assert verify_toss_webhook(
            raw_body=msg.raw_body,
            headers=msg.headers,
            secret=sandbox_config.webhook_secret,
        ).valid


async def test_create_app_with_initial_scenario_config() -> None:
    example_path = Path(__file__).resolve().parents[1] / "examples" / "scenario_net_cancel.yaml"
    scenario = load_scenario_file(example_path)
    app = create_app(SandboxConfig(), initial_scenario=scenario)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8787"
    ) as ac:
        state = (await ac.get("/_sandbox/state")).json()
        assert len(state["payments"]) == 1
        assert state["payments"][0]["order_id"] == "ord_scenario_504"
        assert len(state["faults"]) == 1
        assert state["faults"][0]["mode"] == "commit_then_fail"


def test_cli_scenario_list_and_apply_errors_and_live(
    live_sandbox_url: str, tmp_path: Path
) -> None:
    # 1. scenario list --json (no server needed)
    r_list = runner.invoke(cli_app, ["scenario", "list", "--json"])
    assert r_list.exit_code == 0, r_list.stdout
    presets = json.loads(r_list.stdout)
    assert any(p["name"] == "net-cancel-504" for p in presets)

    # 2. Usage errors -> exit code 2
    r_neither = runner.invoke(cli_app, ["scenario", "apply", "--json"])
    assert r_neither.exit_code == EXIT_USAGE_ERROR

    r_bad_preset = runner.invoke(
        cli_app, ["scenario", "apply", "--preset", "unknown_preset", "--json"]
    )
    assert r_bad_preset.exit_code == EXIT_USAGE_ERROR

    # 3. Apply built-in preset against live server
    r_preset = runner.invoke(
        cli_app,
        [
            "scenario",
            "apply",
            "--preset",
            "multi-pg-smoke",
            "--server",
            live_sandbox_url,
            "--json",
        ],
    )
    assert r_preset.exit_code == 0, r_preset.stdout
    applied = json.loads(r_preset.stdout)
    assert applied["summary"]["seeds_count"] == 5

    # 4. Apply YAML file against live server with --reset override
    yaml_file = tmp_path / "cli_scenario.yaml"
    yaml_file.write_text(
        """
name: cli-yaml-test
seeds:
  - provider: toss
    amount: 9900
    order_id: cli_sc_ord_1
    status: READY
faults:
  - path: /v1/payments/confirm
    mode: delay
    delay_ms: 50
    times: 1
""",
        encoding="utf-8",
    )
    r_file = runner.invoke(
        cli_app,
        [
            "scenario",
            "apply",
            "--file",
            str(yaml_file),
            "--reset",
            "--server",
            live_sandbox_url,
            "--json",
        ],
    )
    assert r_file.exit_code == 0, r_file.stdout
    applied_file = json.loads(r_file.stdout)
    assert applied_file["reset"] is True
    assert applied_file["summary"] == {
        "seeds_count": 1,
        "faults_count": 1,
        "deliveries_count": 0,
    }


async def test_scenario_apply_is_atomic_and_prevalidates_webhooks(
    client: httpx.AsyncClient,
) -> None:
    # Seed baseline payment and configure an existing webhook_url
    baseline = await client.post(
        "/_sandbox/seed",
        json={"provider": "toss", "amount": 10000, "order_id": "ord_keep_me", "status": "READY"},
    )
    assert baseline.status_code == 200

    # 1. Built-in preset requiring webhooks fails with 400 when webhook_url is unset,
    #    without wiping existing state or committing partial seeds.
    res_missing_url = await client.post("/_sandbox/scenarios/presets/webhook-duplicate/apply")
    assert res_missing_url.status_code == 400
    assert res_missing_url.json()["code"] == "WEBHOOK_URL_MISSING"

    state_after_missing = (await client.get("/_sandbox/state")).json()
    assert [p["order_id"] for p in state_after_missing["payments"]] == ["ord_keep_me"]

    # 2. Partial seed failure (2nd seed invalid tax_free_amount > amount) rolls back
    #    reset, 1st seed, faults, and does not mutate webhook_config.
    cfg_res = await client.patch(
        "/_sandbox/webhooks/config",
        json={"webhook_url": "http://keep.local/wh", "auto_webhook": False},
    )
    assert cfg_res.status_code == 200

    res_bad_seed = await client.post(
        "/_sandbox/scenarios/apply",
        json={
            "name": "partial-fail-seed",
            "reset": True,
            "webhook_config": {"webhook_url": "http://overwrite.local/wh", "auto_webhook": True},
            "seeds": [
                {"provider": "toss", "amount": 10000, "order_id": "ord_temp_1"},
                {
                    "provider": "toss",
                    "amount": 10000,
                    "tax_free_amount": 20000,
                    "order_id": "ord_temp_2",
                },
            ],
            "faults": [{"path": "/v1/payments/confirm", "mode": "http_error", "status_code": 500}],
        },
    )
    assert res_bad_seed.status_code == 400
    assert res_bad_seed.json()["code"] == "INVALID_TAX_FREE_AMOUNT"

    state_after_bad = (await client.get("/_sandbox/state")).json()
    assert [p["order_id"] for p in state_after_bad["payments"]] == ["ord_keep_me"]
    assert state_after_bad["faults"] == []
    assert state_after_bad["webhook_config"]["webhook_url"] == "http://keep.local/wh"
    assert state_after_bad["webhook_config"]["auto_webhook"] is False

    # 3. Missing payment ref in webhooks rolls back reset + seeds + faults atomically.
    res_bad_wh_ref = await client.post(
        "/_sandbox/scenarios/apply",
        json={
            "name": "bad-wh-ref",
            "reset": True,
            "seeds": [{"provider": "toss", "amount": 10000, "order_id": "ord_temp_3"}],
            "webhooks": [
                {
                    "provider": "toss",
                    "event": "deposit.done",
                    "id": "ord_does_not_exist",
                    "url": "http://example.local/wh",
                }
            ],
        },
    )
    assert res_bad_wh_ref.status_code == 404
    assert res_bad_wh_ref.json()["code"] == "PAYMENT_NOT_FOUND"

    state_after_ref = (await client.get("/_sandbox/state")).json()
    assert [p["order_id"] for p in state_after_ref["payments"]] == ["ord_keep_me"]


def test_cli_scenario_apply_preserves_explicit_null_webhook_url(
    live_sandbox_url: str, tmp_path: Path
) -> None:
    # Set a webhook_url first
    patch_res = httpx.patch(
        f"{live_sandbox_url}/_sandbox/webhooks/config",
        json={"webhook_url": "http://localhost:9999/wh", "auto_webhook": True},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["webhook_url"] == "http://localhost:9999/wh"

    clear_yaml = tmp_path / "clear_wh.yaml"
    clear_yaml.write_text(
        """
name: clear-webhook-url
webhook_config:
  webhook_url: null
  auto_webhook: false
""",
        encoding="utf-8",
    )
    r_clear = runner.invoke(
        cli_app,
        [
            "scenario",
            "apply",
            "--file",
            str(clear_yaml),
            "--server",
            live_sandbox_url,
            "--json",
        ],
    )
    assert r_clear.exit_code == 0, r_clear.stdout
    data = json.loads(r_clear.stdout)
    assert data["webhook_config"]["webhook_url"] is None
    assert data["webhook_config"]["auto_webhook"] is False

    state = httpx.get(f"{live_sandbox_url}/_sandbox/state").json()
    assert state["webhook_config"]["webhook_url"] is None
    assert state["webhook_config"]["auto_webhook"] is False


def test_cli_serve_config_domain_error_exits_with_usage_error(tmp_path: Path) -> None:
    bad_seed_yaml = tmp_path / "bad_seed.yaml"
    bad_seed_yaml.write_text(
        """
name: invalid-tax-free
seeds:
  - provider: toss
    amount: 10000
    tax_free_amount: 20000
""",
        encoding="utf-8",
    )
    r_seed = runner.invoke(cli_app, ["serve", "--config", str(bad_seed_yaml)])
    assert r_seed.exit_code == EXIT_USAGE_ERROR
    assert "시나리오 적용 실패" in r_seed.output

    missing_wh_yaml = tmp_path / "missing_wh.yaml"
    missing_wh_yaml.write_text(
        """
name: missing-webhook-url
seeds:
  - provider: toss
    amount: 10000
    order_id: ord_serve_wh_1
webhooks:
  - provider: toss
    event: deposit.done
    id: ord_serve_wh_1
""",
        encoding="utf-8",
    )
    r_wh = runner.invoke(cli_app, ["serve", "--config", str(missing_wh_yaml)])
    assert r_wh.exit_code == EXIT_USAGE_ERROR
    normalized_out = " ".join(r_wh.output.split())
    assert "웹훅 수신 URL이 설정되지 않았습니다" in normalized_out


async def test_create_app_lifespan_dispatches_initial_scenario_webhooks(
    webhook_receiver: WebhookReceiverHandle,
    sandbox_config: SandboxConfig,
) -> None:
    import asyncio

    from localkpay.core.scenarios import ScenarioDefinition, ScenarioWebhookTrigger, SeedRequest

    scenario = ScenarioDefinition(
        name="startup-webhook-test",
        reset=True,
        seeds=[
            SeedRequest(
                provider="toss",
                amount=15000,
                order_id="ord_lifespan_1",
                status="WAITING_FOR_DEPOSIT",
                method="VIRTUAL_ACCOUNT",
            )
        ],
        webhooks=[
            ScenarioWebhookTrigger(
                provider="toss",
                event="deposit.done",
                id="ord_lifespan_1",
                url=webhook_receiver.url,
            )
        ],
    )
    ready_event = asyncio.Event()
    app = create_app(sandbox_config, initial_scenario=scenario, server_ready_event=ready_event)
    async with app.router.lifespan_context(app):
        # Lifespan yields immediately without blocking on webhook delivery before server is ready.
        task = app.state.startup_webhook_task
        assert task is not None
        assert not task.done()
        assert len(webhook_receiver.received) == 0

        # Once socket bind completes and ready_event is set, webhook is dispatched.
        ready_event.set()
        await asyncio.wait_for(task, timeout=5.0)
        assert len(webhook_receiver.received) == 1
        assert verify_toss_webhook(
            raw_body=webhook_receiver.received[0].raw_body,
            headers=webhook_receiver.received[0].headers,
            secret=sandbox_config.webhook_secret,
        ).valid


async def test_scenario_rejects_overflow_stale_timestamp_before_commit(
    client: httpx.AsyncClient,
) -> None:
    baseline = await client.post(
        "/_sandbox/seed",
        json={
            "provider": "toss",
            "amount": 10000,
            "order_id": "ord_keep_overflow",
            "status": "READY",
        },
    )
    assert baseline.status_code == 200

    res = await client.post(
        "/_sandbox/scenarios/apply",
        json={
            "name": "overflow-stale-ts",
            "reset": True,
            "seeds": [{"provider": "toss", "amount": 12000, "order_id": "ord_new_overflow"}],
            "webhooks": [
                {
                    "provider": "toss",
                    "event": "payment.paid",
                    "id": "ord_new_overflow",
                    "url": "http://example.local/wh",
                    "stale_timestamp_sec": 10**12,
                }
            ],
        },
    )
    assert res.status_code == 422

    # Baseline payment remains intact; reset/seed was never committed.
    state = (await client.get("/_sandbox/state")).json()
    assert [p["order_id"] for p in state["payments"]] == ["ord_keep_overflow"]


async def test_scenario_fault_rules_preserve_deterministic_order(
    client: httpx.AsyncClient,
) -> None:
    import base64

    auth_header = "Basic " + base64.b64encode(b"test_sk_localkpay:").decode("ascii")

    scenario_payload = {
        "name": "ordered-faults",
        "reset": True,
        "seeds": [
            {
                "provider": "toss",
                "amount": 10000,
                "order_id": "ord_fault_order_1",
                "payment_key": "tgen_fault_order_1",
                "status": "READY",
            }
        ],
        "faults": [
            {
                "path": "/v1/payments/confirm",
                "mode": "http_error",
                "status_code": 502,
                "times": 1,
            },
            {
                "path": "/v1/payments/confirm",
                "mode": "commit_then_fail",
                "status_code": 504,
                "times": 1,
            },
        ],
    }

    # Repeat multiple times to ensure random UUID tie-breaking never flips order.
    for _ in range(5):
        res = await client.post("/_sandbox/scenarios/apply", json=scenario_payload)
        assert res.status_code == 200
        state = (await client.get("/_sandbox/state")).json()
        assert [f["mode"] for f in state["faults"]] == ["http_error", "commit_then_fail"]

        # 1st call hits http_error (502, times=1 exhausted)
        r1 = await client.post(
            "/v1/payments/confirm",
            headers={"Authorization": auth_header},
            json={
                "paymentKey": "tgen_fault_order_1",
                "orderId": "ord_fault_order_1",
                "amount": 10000,
            },
        )
        assert r1.status_code == 502
        assert r1.headers.get("X-Localkpay-Fault") == "http_error"

        # 2nd call hits commit_then_fail (504, times=1 exhausted)
        r2 = await client.post(
            "/v1/payments/confirm",
            headers={"Authorization": auth_header},
            json={
                "paymentKey": "tgen_fault_order_1",
                "orderId": "ord_fault_order_1",
                "amount": 10000,
            },
        )
        assert r2.status_code == 504
        assert r2.headers.get("X-Localkpay-Fault") == "commit_then_fail"


async def test_scenario_apply_snapshots_webhook_url_against_concurrent_mutation(
    sandbox_config: SandboxConfig,
) -> None:
    from localkpay.chaos.engine import ChaosEngine
    from localkpay.core.db import Database
    from localkpay.core.scenarios import (
        ScenarioDefinition,
        ScenarioWebhookConfig,
        ScenarioWebhookTrigger,
        SeedRequest,
        apply_scenario,
    )
    from localkpay.webhooks.dispatcher import WebhookDispatcher

    db = Database(":memory:")
    chaos = ChaosEngine(db)
    dispatcher = WebhookDispatcher(db, sandbox_config)
    seen_urls: list[str | None] = []

    async def fake_trigger(**kwargs: object) -> list[dict[str, object]]:
        target_url = kwargs.get("target_url")
        seen_urls.append(str(target_url) if target_url is not None else None)
        # Simulate another concurrent request clearing config.webhook_url mid-dispatch
        sandbox_config.webhook_url = None
        return [{"id": f"whd_{len(seen_urls)}", "target_url": target_url}]

    dispatcher.trigger = fake_trigger  # type: ignore[method-assign]

    scenario = ScenarioDefinition(
        name="snapshot-url-test",
        reset=True,
        webhook_config=ScenarioWebhookConfig(webhook_url="http://receiver-a.local/wh"),
        seeds=[
            SeedRequest(provider="toss", amount=10000, order_id="ord_snap_1", status="DONE"),
            SeedRequest(provider="toss", amount=10000, order_id="ord_snap_2", status="DONE"),
        ],
        webhooks=[
            ScenarioWebhookTrigger(provider="toss", event="payment.paid", id="ord_snap_1"),
            ScenarioWebhookTrigger(provider="toss", event="payment.paid", id="ord_snap_2"),
        ],
    )
    try:
        result = await apply_scenario(
            db=db,
            chaos=chaos,
            config=sandbox_config,
            dispatcher=dispatcher,
            scenario=scenario,
        )
        assert seen_urls == ["http://receiver-a.local/wh", "http://receiver-a.local/wh"]
        assert result["webhook_config"]["webhook_url"] == "http://receiver-a.local/wh"
    finally:
        db.close()


def test_cli_scenario_timeout_budget_and_validation() -> None:
    from localkpay.cli.main import _compute_scenario_timeout
    from localkpay.core.scenarios import ScenarioDefinition, ScenarioWebhookTrigger

    empty_sc = ScenarioDefinition(name="empty")
    assert _compute_scenario_timeout(empty_sc) == 15.0

    repeat_sc = ScenarioDefinition(
        name="repeat-3",
        webhooks=[
            ScenarioWebhookTrigger(
                provider="toss", event="deposit.done", id="ord_1", repeat=3
            )
        ],
    )
    assert _compute_scenario_timeout(repeat_sc) == 45.0

    ooo_sc = ScenarioDefinition(
        name="ooo-2",
        webhooks=[
            ScenarioWebhookTrigger(
                provider="portone",
                event="payment.paid",
                id="po_1",
                repeat=2,
                out_of_order=True,
            )
        ],
    )
    assert _compute_scenario_timeout(ooo_sc) == 55.0

    r_bad_timeout = runner.invoke(
        cli_app, ["scenario", "apply", "--preset", "net-cancel-504", "--timeout", "0", "--json"]
    )
    assert r_bad_timeout.exit_code == EXIT_USAGE_ERROR


async def test_lifespan_shutdown_records_cancelled_in_flight_webhook_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from localkpay.core.db import Database
    from localkpay.core.scenarios import ScenarioDefinition, ScenarioWebhookTrigger, SeedRequest

    db_file = tmp_path / "shutdown_cancel.db"
    cfg = SandboxConfig(db_path=str(db_file))
    scenario = ScenarioDefinition(
        name="shutdown-cancel-test",
        reset=True,
        seeds=[
            SeedRequest(
                provider="toss",
                amount=15000,
                order_id="ord_cancel_lifespan_1",
                status="DONE",
            )
        ],
        webhooks=[
            ScenarioWebhookTrigger(
                provider="toss",
                event="payment.paid",
                id="ord_cancel_lifespan_1",
                url="http://slow-receiver.local/wh",
            )
        ],
    )

    started_evt = asyncio.Event()

    async def slow_post(self: httpx.AsyncClient, *args: object, **kwargs: object) -> httpx.Response:
        started_evt.set()
        await asyncio.sleep(60)
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", slow_post)

    app = create_app(cfg, initial_scenario=scenario)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(started_evt.wait(), timeout=2.0)
        # Exiting lifespan cancels in-flight startup_webhook_task before closing DB

    # Verify the cancelled attempt was persisted before DB closed
    check_db = Database(str(db_file))
    try:
        rows = check_db.fetchall("SELECT * FROM webhook_deliveries")
        assert len(rows) == 1
        assert rows[0]["success"] == 0
        assert "cancelled" in str(rows[0]["error"]).lower()
    finally:
        check_db.close()


async def test_webhook_send_once_enforces_total_wall_clock_timeout(
    sandbox_config: SandboxConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from localkpay.core.db import Database
    from localkpay.core.scenarios import SeedRequest, seed_payment_record
    from localkpay.webhooks.dispatcher import WebhookDispatcher

    async def hanging_post(
        self: httpx.AsyncClient, *args: object, **kwargs: object
    ) -> httpx.Response:
        await asyncio.sleep(10)
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", hanging_post)

    db = Database(":memory:")
    try:
        seed_payment_record(
            db,
            SeedRequest(provider="toss", amount=10000, order_id="ord_wall_to_1", status="DONE"),
        )
        dispatcher = WebhookDispatcher(db, sandbox_config)
        deliveries = await dispatcher.trigger(
            provider="toss",
            event="payment.paid",
            payment_ref="ord_wall_to_1",
            target_url="http://hang.local/wh",
            timeout_sec=0.05,
        )
        assert len(deliveries) == 1
        assert deliveries[0]["success"] is False
        assert "timed out after 0.05s" in str(deliveries[0]["error"])
    finally:
        db.close()


def test_cli_request_timeout_message_mentions_commit_and_inspect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_timeout(self: httpx.Client, *args: object, **kwargs: object) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(httpx.Client, "request", raise_timeout)
    res = runner.invoke(
        cli_app,
        ["scenario", "apply", "--preset", "net-cancel-504", "--timeout", "1", "--json"],
    )
    assert res.exit_code == 3
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert "커밋했을 수 있습니다" in payload["error"]["cause"]
    assert "localkpay inspect" in payload["error"]["recovery"]
