"""The committed ``kew.toml`` routes every delivery lane through Codex on GPT-6.

Guards the repo's committed delivery routing so a stray edit or merge cannot
silently change which runner or model dispatches launch. Update this file in
the same commit whenever the committed routing table changes intentionally.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).parent.parent.parent
_DELIVERY_RUNNER = "codex"
_EXPECTED_LANE_MODELS: dict[str, str] = {
    "default": "gpt-6.3-astra",
    "simple": "gpt-6.2-sol",
    "medium": "gpt-6.3-astra",
    "complex": "gpt-6.3-astra",
}


@pytest.fixture(scope="module")
def committed() -> dict:
    with (_REPO_ROOT / "kew.toml").open("rb") as fh:
        return tomllib.load(fh)


@pytest.mark.parametrize(
    ("lane", "expected_model"), sorted(_EXPECTED_LANE_MODELS.items())
)
def test_every_delivery_lane_routes_to_codex_gpt_6(
    committed: dict, lane: str, expected_model: str
) -> None:
    route = committed["routing"][lane]
    assert isinstance(route, dict), f"routing.{lane} must be an explicit table"
    assert route.get("runner") == _DELIVERY_RUNNER, route
    assert route.get("model") == expected_model, route


def test_codex_effort_is_xhigh(committed: dict) -> None:
    assert committed["agent"]["codex"]["reasoning_effort"] == "xhigh"


def test_every_delivery_model_is_priced(committed: dict) -> None:
    from kew.pricing import catalog_pricing

    prices = catalog_pricing()
    for model in set(_EXPECTED_LANE_MODELS.values()):
        assert model in prices


def test_the_reviewer_stays_independent_of_delivery_lanes(committed: dict) -> None:
    review = committed["review"]
    delivery_pairs = {
        (_DELIVERY_RUNNER, model) for model in _EXPECTED_LANE_MODELS.values()
    }
    assert (review["runner"], review["model"]) not in delivery_pairs
    assert review["runner"] == "claude-code"
    assert review["model"] == "claude-opus-5-6"
