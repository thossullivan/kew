"""Read human review queues and model outcomes across local kew repositories."""

from __future__ import annotations

import json
import os
import sqlite3
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from kew.audit import DEFAULT_ANCHORS_PATH
from kew.config import DispatchConfig, load_config
from kew.ledger_identity import canonical_project_root, open_managed_store
from kew.report import load_pr_quality
from kew.risk_tier import TIER_CRITICAL, TIER_ELEVATED
from kew.routing_advisor import (
    DEFAULT_DAYS,
    DEFAULT_MIN_PRS,
    RoutingRecommendation,
    recommend_routing,
    render_recommendations,
)
from kew.run_store import SqliteRunStore
from kew.scorecard import (
    ModelScorecard,
    build_scorecard,
    render_model_scorecard,
    scorecard_rows,
)

if TYPE_CHECKING:
    from kew.service.models import DashboardRowDTO

DEFAULT_PORTFOLIO_CONFIG_PATH = Path("~/.config/kew/portfolio.toml")
PORTFOLIO_CONFIG_ENV = "KEW_PORTFOLIO_CONFIG"


class PortfolioError(ValueError):
    """A portfolio configuration or repository could not supply a report."""


@dataclass(frozen=True)
class PortfolioRepo:
    name: str
    path: Path
    repo_slug: str


@dataclass(frozen=True)
class InboxItem:
    repo: str
    item_id: str
    kind: str
    tier: str
    summary: str
    pr_url: str | None = None
    command: str = ""
    age: str = ""


@dataclass(frozen=True)
class PortfolioInboxReport:
    repos: tuple[str, ...]
    items: tuple[InboxItem, ...]
    unavailable: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class PortfolioScorecardReport:
    repos: tuple[str, ...]
    days: int
    generated_at: datetime
    scorecard: ModelScorecard
    recommendations: tuple[RoutingRecommendation, ...]


def _checkout(path: Path, *, config_path: Path | None = None) -> Path:
    base = config_path.parent if config_path else Path()
    try:
        return (base / path.expanduser()).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        source = config_path or "--repo"
        raise PortfolioError(f"{source}: invalid checkout path {path}") from exc


def _configured_paths(path: Path) -> list[Path]:
    try:
        path = path.expanduser()
        if not path.is_file():
            raise FileNotFoundError("Expected a portfolio configuration file")
        with path.open("rb") as stream:
            entries = tomllib.load(stream).get("repos")
    except (OSError, RuntimeError, ValueError) as exc:
        raise PortfolioError(
            f"Cannot read portfolio configuration {path}: {exc}"
        ) from exc
    if (
        not isinstance(entries, list)
        or not entries
        or not all(isinstance(entry, str) and entry.strip() for entry in entries)
    ):
        raise PortfolioError(
            f"{path}: expected a nonempty repos array of checkout paths"
        )
    return [_checkout(Path(entry), config_path=path) for entry in entries]


def _projects(
    repos: Sequence[Path] | None,
    config_path: Path | None,
    env: Mapping[str, str] | None = None,
) -> dict[PortfolioRepo, DispatchConfig]:
    if repos:
        paths = [_checkout(p) for p in repos]
    else:
        environment = os.environ if env is None else env
        path = config_path or Path(
            environment.get(PORTFOLIO_CONFIG_ENV) or DEFAULT_PORTFOLIO_CONFIG_PATH
        )
        paths = _configured_paths(path)
    projects = {}
    names = set()
    for root in dict.fromkeys(paths):
        config_file = root / "kew.toml"
        if not config_file.is_file():
            raise PortfolioError(f"Missing repository configuration: {config_file}")
        config = load_config(config_file, env={})
        name = config.project.repo or root.name
        if name in names:
            raise PortfolioError(f"Duplicate portfolio repository: {name}")
        names.add(name)
        projects[PortfolioRepo(name, root, config.project.repo)] = config
    return projects


def load_portfolio_repos(
    repos: Sequence[Path] | None = None,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[PortfolioRepo, ...]:
    """Resolve explicit checkouts or the configured list in selection order."""
    return tuple(_projects(repos, config_path, env))


@contextmanager
def _ledger(repo: PortfolioRepo, config: DispatchConfig) -> Iterator[SqliteRunStore]:
    db_path = Path(config.logging.dir) / "dispatch.db"
    if not db_path.is_file():
        raise PortfolioError(f"Missing ledger for {repo.name}: {db_path}")
    try:
        root = canonical_project_root(repo.path)
        with open_managed_store(
            project_root=root,
            db_path=db_path,
            anchors_path=root / DEFAULT_ANCHORS_PATH,
            read_only=True,
        ) as store:
            yield store
    except (OSError, sqlite3.Error) as exc:
        raise PortfolioError(f"Cannot read ledger for {repo.name}: {exc}") from exc


def _review_items(
    repo: str,
    entries: Sequence[DashboardRowDTO],
    tiers: Mapping[str, str | None],
) -> Iterator[InboxItem]:
    for entry in entries:
        tier = tiers.get(entry.url or "")
        if entry.type in {"approval_hold", "budget_hold"}:
            tier = "HELD"
        elif tier not in {TIER_ELEVATED, TIER_CRITICAL}:
            continue
        yield InboxItem(
            repo=repo,
            item_id=entry.item_id or "",
            kind=entry.type,
            tier=tier,
            summary=entry.sentence or entry.reason,
            pr_url=entry.url,
            command=entry.command,
            age=entry.age,
        )


def collect_portfolio_inbox(
    repos: Sequence[Path] | None = None,
    *,
    config_path: Path | None = None,
    now: datetime | None = None,
) -> PortfolioInboxReport:
    """Collect holds and high-risk reviews from each repository's human queue."""
    from kew.service.needs_you import needs_you_set

    projects = _projects(repos, config_path)
    instant = now or datetime.now(UTC)
    items: list[InboxItem] = []
    unavailable = {}
    for repo, config in projects.items():
        with _ledger(repo, config) as store:
            queue = needs_you_set(store, config, now=instant)
            tiers = {
                row.pr_url: row.risk_tier
                for row in store.list_pr_outcome_quality(repo=repo.repo_slug)
            }
        if queue.unavailable:
            unavailable[repo.name] = tuple(queue.unavailable)
        items.extend(_review_items(repo.name, queue.entries, tiers))
    return PortfolioInboxReport(
        tuple(p.name for p in projects), tuple(items), unavailable
    )


def render_portfolio_inbox(
    report: PortfolioInboxReport, *, as_json: bool = False
) -> str:
    """List review items and identify incomplete sources even for an empty inbox."""
    if as_json:
        return json.dumps(asdict(report))
    lines = [f"Review inbox: {', '.join(report.repos)}"]
    for item in report.items:
        lines.append(f"{item.repo} {item.item_id} [{item.tier}] {item.summary}")
        lines.extend(f"  {text}" for text in (item.pr_url, item.command) if text)
    if not report.items:
        lines.append("No review items found.")
    for repo, sources in report.unavailable.items():
        lines.append(f"{repo} unavailable: {', '.join(sources)}")
    return "\n".join(lines)


def build_portfolio_scorecard(
    repos: Sequence[Path] | None = None,
    *,
    config_path: Path | None = None,
    days: int = DEFAULT_DAYS,
    min_prs: int = DEFAULT_MIN_PRS,
    now: datetime | None = None,
) -> PortfolioScorecardReport:
    """Compare the first repository's routes with outcomes across the portfolio."""
    instant = now or datetime.now(UTC)
    try:
        since = instant - timedelta(days=days)
    except OverflowError as exc:
        raise PortfolioError("--days exceeds the supported date range") from exc
    projects = _projects(repos, config_path)
    records = []
    quality = {}
    for repo, config in projects.items():
        with _ledger(repo, config) as store:
            runs = store.list_since(since)
            records.extend(runs)
            quality.update(load_pr_quality(store, config, runs))
    card = build_scorecard(records, quality_by_pr=quality)
    baseline = next(iter(projects.values()))
    advice = recommend_routing(
        card, baseline.routing, min_prs=min_prs, fallback_model=baseline.agent.model
    )
    return PortfolioScorecardReport(
        tuple(p.name for p in projects), days, instant, card, tuple(advice)
    )


def render_portfolio_scorecard(
    report: PortfolioScorecardReport, *, as_json: bool = False
) -> str:
    """Render the combined model rows and routing recommendations."""
    if as_json:
        return json.dumps(
            {
                "repos": report.repos,
                "days": report.days,
                "generated_at": report.generated_at.isoformat(),
                "quality_observed": report.scorecard.quality_observed,
                "rows": scorecard_rows(report.scorecard),
                "recommendations": [asdict(item) for item in report.recommendations],
            }
        )
    card = render_model_scorecard(
        report.scorecard,
        repo=", ".join(report.repos),
        days=report.days,
        now=report.generated_at,
    )
    return f"{card}\n{render_recommendations(report.recommendations)}"
