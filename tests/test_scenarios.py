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
    app = create_app(sandbox_config, initial_scenario=scenario)
    async with app.router.lifespan_context(app):
        assert len(webhook_receiver.received) == 1
        assert verify_toss_webhook(
            raw_body=webhook_receiver.received[0].raw_body,
            headers=webhook_receiver.received[0].headers,
            secret=sandbox_config.webhook_secret,
        ).valid
