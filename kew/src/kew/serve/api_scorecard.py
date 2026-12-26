"""Read-only quality scorecard and routing recommendations."""

from fastapi import APIRouter, Depends, Query, Request

from kew.config import load_config, resolved_config_path
from kew.routing_advisor import DEFAULT_DAYS, DEFAULT_MIN_PRS
from kew.serve.security import read_guard
from kew.service.scorecard import RoutingScorecard, routing_scorecard

scorecard_router = APIRouter(dependencies=[Depends(read_guard)])


@scorecard_router.get("/api/scorecard")
def scorecard(
    request: Request,
    days: int = Query(default=DEFAULT_DAYS, ge=1, le=90),
    min_prs: int = Query(default=DEFAULT_MIN_PRS, ge=1),
) -> RoutingScorecard:
    """Compare configured routes against settled PRs in local run history."""
    with request.app.state.store_factory() as store:
        config = request.app.state.config
        path = resolved_config_path()
        if path is not None or config is None or store.list_config_overrides():
            config = load_config(config_path=path, store=store, allow_retired=True)
        return routing_scorecard(store, config, days=days, min_prs=min_prs)
