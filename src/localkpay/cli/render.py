"""Rich table renderers for localkpay CLI output."""

from __future__ import annotations

from typing import Any

from rich.table import Table
from rich.text import Text


def build_faults_table(faults: list[dict[str, Any]]) -> Table:
    """Render active chaos fault rules as a Rich table."""
    table = Table(title="Active Chaos Fault Rules")
    table.add_column("ID")
    table.add_column("Mode")
    table.add_column("Path")
    table.add_column("Status")
    table.add_column("Hits/Times")
    for f in faults:
        table.add_row(
            str(f["id"]),
            str(f["mode"]),
            str(f["path"]),
            str(f["status_code"]),
            f"{f['hit_count']}/{f['times'] or 'inf'}",
        )
    return table


def build_scenarios_table(presets: list[dict[str, Any]]) -> Table:
    """Render built-in declarative scenario presets as a Rich table."""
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
    return table


def build_request_logs_table(rows: list[dict[str, Any]]) -> Table:
    """Render recorded PG API request logs as a Rich table."""
    table = Table(title="API Request Logs")
    table.add_column("PG")
    table.add_column("Method / Path")
    table.add_column("Status")
    table.add_column("Idempotency-Key")
    table.add_column("Fault")
    table.add_column("Duration")
    for r in rows:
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
    return table


def build_idempotency_table(rows: list[dict[str, Any]]) -> Table:
    """Render recorded Idempotency-Key history as a Rich table."""
    table = Table(title="Idempotency-Key History")
    table.add_column("PG")
    table.add_column("Idempotency-Key")
    table.add_column("Endpoint")
    table.add_column("Status")
    table.add_column("Replay / Conflict")
    for item in rows:
        table.add_row(
            Text(str(item["provider"])),
            Text(str(item["idempotency_key"])),
            Text(str(item["endpoint"])),
            Text(str(item["status_code"])),
            Text(f"{item.get('replay_count', 0)} / {item.get('conflict_count', 0)}"),
        )
    return table


def build_deliveries_table(rows: list[dict[str, Any]]) -> Table:
    """Render webhook delivery attempts as a Rich table."""
    table = Table(title="Webhook Deliveries")
    table.add_column("ID")
    table.add_column("Provider")
    table.add_column("Event")
    table.add_column("Status")
    table.add_column("Attempt")
    for d in rows:
        table.add_row(
            Text(str(d["id"])),
            Text(str(d["provider"])),
            Text(str(d["event_type"])),
            Text(str(d["response_status"])),
            Text(str(d["attempt"])),
        )
    return table


def build_payments_table(payments: list[dict[str, Any]]) -> Table:
    """Render sandbox payments state as a Rich table."""
    table = Table(title="Sandbox Payments")
    table.add_column("Provider")
    table.add_column("Order ID")
    table.add_column("Payment Key")
    table.add_column("Status")
    table.add_column("Balance / Total")
    for p in payments:
        table.add_row(
            Text(str(p["provider"])),
            Text(str(p["order_id"])),
            Text(str(p["payment_key"])),
            Text(str(p["status"])),
            Text(f"{p['balance_amount']:,} / {p['total_amount']:,}"),
        )
    return table
