"""Commands for reviewing multiple local repositories."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer

from kew import portfolio
from kew.cli._apps import portfolio_app
from kew.config import ConfigError
from kew.ledger_identity import LedgerIdentityError
from kew.progress import _error
from kew.routing_advisor import DEFAULT_DAYS, DEFAULT_MIN_PRS
from kew.run_store import SchemaTooNewError
from kew.runner_fields import exception_text

PortfolioConfig = Annotated[
    Path | None,
    typer.Option(
        "--portfolio-config",
        dir_okay=False,
        help="Path to portfolio.toml (default: ~/.config/kew/portfolio.toml).",
    ),
]


@contextmanager
def _portfolio_errors() -> Iterator[None]:
    try:
        yield
    except (
        portfolio.PortfolioError,
        ConfigError,
        LedgerIdentityError,
        SchemaTooNewError,
    ) as exc:
        _error(exception_text(exc))
        raise typer.Exit(2) from exc


@portfolio_app.command("inbox")
def inbox(
    repos: Annotated[
        list[Path] | None,
        typer.Option(
            "--repo",
            "-r",
            file_okay=False,
            help="Repository checkout directory; repeat to query specific "
            "repositories.",
        ),
    ] = None,
    portfolio_config: PortfolioConfig = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit the aggregated inbox as JSON.")
    ] = False,
) -> None:
    """List elevated, critical, and HELD items that need human review."""
    with _portfolio_errors():
        report = portfolio.collect_portfolio_inbox(repos, config_path=portfolio_config)
        typer.echo(portfolio.render_portfolio_inbox(report, as_json=as_json))


@portfolio_app.command("scorecard")
def scorecard(
    repos: Annotated[
        list[Path] | None,
        typer.Option(
            "--repo",
            "-r",
            file_okay=False,
            help="Repository checkout directory; repeat to aggregate specific "
            "repositories.",
        ),
    ] = None,
    portfolio_config: PortfolioConfig = None,
    days: Annotated[
        int, typer.Option("--days", min=1, help="Reporting window in days.")
    ] = DEFAULT_DAYS,
    min_prs: Annotated[
        int,
        typer.Option(
            "--min-prs",
            min=1,
            help="Minimum settled PRs required for a routing recommendation.",
        ),
    ] = DEFAULT_MIN_PRS,
    as_json: Annotated[
        bool,
        typer.Option(
            "--json", help="Emit the aggregated scorecard and routing advice as JSON."
        ),
    ] = False,
) -> None:
    """Aggregate model outcomes and routing advice across repositories."""
    with _portfolio_errors():
        report = portfolio.build_portfolio_scorecard(
            repos, config_path=portfolio_config, days=days, min_prs=min_prs
        )
        typer.echo(portfolio.render_portfolio_scorecard(report, as_json=as_json))
