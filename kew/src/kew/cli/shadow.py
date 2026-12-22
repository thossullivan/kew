"""`kew shadow` command group: passive shadow-mode status and counterfactual reports."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated

import typer

from kew import cli as _c
from kew.cli._apps import shadow_app
from kew.progress import _error
from kew.shadow import (
    VALID_SHADOW_KINDS,
    compute_shadow_report,
    load_shadow_observations,
    render_shadow_report,
    shadow_journal_path,
    shadow_report_to_dict,
)


@shadow_app.command("status")
def shadow_status(
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Show configured shadow targets and recorded observation counts."""
    config = _c.load_config()
    journal = shadow_journal_path(config.logging.dir)
    observations = load_shadow_observations(journal)
    payload = {
        "schema": 1,
        "enabled": config.shadow.enabled,
        "daily_usd": config.shadow.daily_usd,
        "targets": {
            "policy": config.shadow.policy.enabled,
            "review": config.shadow.review.enabled,
            "route": config.shadow.route.enabled,
        },
        "journal_path": str(journal),
        "total_observations": len(observations),
        "settled_observations": sum(
            1 for o in observations if o.settled_outcome is not None
        ),
        "total_cost_usd": round(sum(o.cost_usd for o in observations), 6),
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
        return
    state = "enabled" if payload["enabled"] else "disabled"
    typer.echo(
        f"Shadow mode: {state} (daily cap ${config.shadow.daily_usd:.2f})\n"
        f"Targets: policy={config.shadow.policy.enabled}, "
        f"review={config.shadow.review.enabled}, route={config.shadow.route.enabled}\n"
        f"Observations: {payload['total_observations']} "
        f"({payload['settled_observations']} settled)"
    )


@shadow_app.command("report")
def shadow_report(
    kind: Annotated[
        str | None,
        typer.Option("--kind", help="Filter by shadow kind: policy, review, or route."),
    ] = None,
    days: Annotated[
        int,
        typer.Option("--days", help="Reporting window in days."),
    ] = 30,
    min_samples: Annotated[
        int,
        typer.Option(
            "--min-samples",
            help="Minimum settled observations for promotion readiness.",
        ),
    ] = 10,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Summarize counterfactual shadow observations and promotion readiness."""
    if days < 1:
        _error("--days must be at least 1")
        raise typer.Exit(2)
    if min_samples < 1:
        _error("--min-samples must be at least 1")
        raise typer.Exit(2)
    if kind is not None and kind not in VALID_SHADOW_KINDS:
        _error(f"--kind must be one of: {', '.join(sorted(VALID_SHADOW_KINDS))}")
        raise typer.Exit(2)

    config = _c.load_config()
    now = datetime.now(UTC)
    since = now - timedelta(days=days)
    journal = shadow_journal_path(config.logging.dir)
    observations = load_shadow_observations(journal, since=since)
    report = compute_shadow_report(observations, kind=kind, min_samples=min_samples)
    if json_output:
        typer.echo(
            json.dumps(shadow_report_to_dict(report, days=days, now=now), indent=2)
        )
        return
    typer.echo(render_shadow_report(report, days=days, now=now), nl=False)
