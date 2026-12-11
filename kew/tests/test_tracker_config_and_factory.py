"""[tracker] config section + the epic DependencySource factory.

Spec: docs/superpowers/specs/2026-07-01-linear-surface-design.md@4a387c0b §Config.
One tracker per project; default github (zero change for existing users).
"""

import pytest
from pydantic import ValidationError

from kew.config import DispatchConfig, TrackerConfig
from kew.graph.adapters import make_dependency_source
from kew.graph.adapters.github_convention import GitHubConventionSource
from kew.graph.adapters.github_native import GitHubNativeSource
from kew.graph.adapters.linear_native import LinearSource


class TestTrackerConfig:
    def test_default_is_github(self):
        cfg = DispatchConfig()
        assert cfg.tracker.type == "github"
        assert cfg.tracker.linear.in_review_state == "In Review"

    def test_linear_type_parses(self):
        cfg = DispatchConfig.model_validate(
            {"tracker": {"type": "linear", "linear": {"in_review_state": "In QA"}}}
        )
        assert cfg.tracker.type == "linear"
        assert cfg.tracker.linear.in_review_state == "In QA"

    def test_unknown_type_rejected(self):
        with pytest.raises(ValidationError):
            TrackerConfig.model_validate({"type": "jira"})


class TestMakeDependencySource:
    def test_github_default(self):
        cfg = DispatchConfig(project={"repo": "acme/widgets"})
        src = make_dependency_source(cfg, env={})
        # The native adapter is the GitHub default since W2.8a; the probe runs
        # on the first read, not here, and its fallback is the convention read.
        assert isinstance(src, GitHubNativeSource)
        assert src.repo == "acme/widgets"
        assert isinstance(src._fallback, GitHubConventionSource)

    def test_linear_requires_api_key(self):
        cfg = DispatchConfig.model_validate({"tracker": {"type": "linear"}})
        with pytest.raises(RuntimeError, match="LINEAR_API_KEY"):
            make_dependency_source(cfg, env={})

    def test_linear_with_key(self):
        cfg = DispatchConfig.model_validate(
            {"tracker": {"type": "linear", "linear": {"in_review_state": "In QA"}}}
        )
        src = make_dependency_source(cfg, env={"LINEAR_API_KEY": "lin_x"})
        assert isinstance(src, LinearSource)
        assert src._in_review_state == "In QA"

    def test_epic_prefix_reaches_github_source(self):
        cfg = DispatchConfig(project={"repo": "acme/widgets"})
        src = make_dependency_source(cfg, env={}, epic_prefix="milestone:")
        assert src.epic_prefix == "milestone:"


class TestDriverTrackerBoundary:
    def test_driver_commands_can_construct_their_source(self):
        """Merge regression (PR #448 x #449): the driver commands reference
        GitHubConventionSource at call time; the Linear branch had replaced
        the module import with the factory, leaving a runtime NameError the
        auto-merge could not see."""
        import kew.cli as cli
        from kew.graph.adapters.github_convention import GitHubConventionSource

        assert cli.GitHubConventionSource is GitHubConventionSource
