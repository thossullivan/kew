"""Positive fleet-exclusion guard: epic:* nodes/PRs must never be picked up
by the fleet selector, conflict resolver, or auto-unblock.

Non-negotiable: the guard must be POSITIVE (skip anything carrying an
``epic:`` label) rather than relying on the negative assumption that epic
nodes never carry ``ready`` — reset paths (``reset_issue_to_ready``) re-add
``ready``, so an issue can legitimately carry both labels at once.
"""

import json
from typing import Any
from unittest.mock import MagicMock, patch

from kew.config import DispatchConfig, ResolveConfig


def _epic_issue(number: int, extra_labels: list[str] | None = None) -> dict[str, Any]:
    """Build an issue dict carrying both 'ready' and 'epic:alpha' labels."""
    labels = [{"name": "ready"}, {"name": "epic:alpha"}]
    for name in extra_labels or []:
        labels.append({"name": name})
    return {
        "number": number,
        "title": f"Epic node #{number}",
        "labels": labels,
        "body": "",
        "createdAt": "2024-01-01",
    }


def _plain_issue(number: int) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Plain issue #{number}",
        "labels": [{"name": "ready"}],
        "body": "",
        "createdAt": "2024-01-02",
    }


class TestSelectorExcludesEpicIssues:
    """(1) An issue carrying both 'ready' and 'epic:alpha' is never returned."""

    def test_first_eligible_skips_epic_labelled_issue(self):
        from kew.selector import _first_eligible

        issues = [_epic_issue(1), _plain_issue(2)]
        config = DispatchConfig()

        result = _first_eligible(issues, exclude=None, config=config)

        assert result is not None
        assert result["number"] == 2

    def test_first_eligible_returns_none_when_only_epic_issues(self):
        from kew.selector import _first_eligible

        issues = [_epic_issue(1), _epic_issue(2)]
        config = DispatchConfig()

        result = _first_eligible(issues, exclude=None, config=config)

        assert result is None

    @patch("kew.selector.run_with_backoff")
    def test_select_next_issue_never_returns_epic_node(self, mock_run: MagicMock):
        from kew.selector import select_next_issue

        # The gh CLI happily returns an epic-labelled issue that still
        # carries 'ready' (e.g. after a reset_issue_to_ready call).
        mock_run.return_value = MagicMock(
            returncode=0, stdout=json.dumps([_epic_issue(1)])
        )
        config = DispatchConfig()

        result = select_next_issue(config=config)

        assert result is None


class TestPollConflictingPRsExcludesEpic:
    """(4) _poll_conflicting_prs skips a CONFLICTING PR labelled 'epic:alpha'."""

    @patch("kew.scheduler.subprocess_run")
    def test_skips_epic_labelled_conflicting_pr(self, mock_run: MagicMock):
        from kew.scheduler import DispatchScheduler

        config = DispatchConfig(resolve=ResolveConfig(auto=True))
        scheduler = DispatchScheduler(config)

        epic_pr = {
            "number": 10,
            "headRefName": "agent/issue-10",
            "baseRefName": "main",
            "title": "Epic PR",
            "body": "Closes #10",
            "state": "OPEN",
            "mergeable": "CONFLICTING",
            "labels": [{"name": "agent-pr"}, {"name": "epic:alpha"}],
        }
        plain_pr = {
            "number": 20,
            "headRefName": "agent/issue-20",
            "baseRefName": "main",
            "title": "Plain PR",
            "body": "Closes #20",
            "state": "OPEN",
            "mergeable": "CONFLICTING",
            "labels": [{"name": "agent-pr"}],
        }
        mock_run.return_value = MagicMock(
            stdout=json.dumps([epic_pr, plain_pr]), returncode=0
        )

        result = scheduler._poll_conflicting_prs()

        assert [pr["number"] for pr in result] == [20]

    @patch("kew.scheduler.subprocess_run")
    def test_all_epic_yields_empty(self, mock_run: MagicMock):
        from kew.scheduler import DispatchScheduler

        config = DispatchConfig(resolve=ResolveConfig(auto=True))
        scheduler = DispatchScheduler(config)

        epic_pr = {
            "number": 10,
            "headRefName": "agent/issue-10",
            "baseRefName": "main",
            "title": "Epic PR",
            "body": "Closes #10",
            "state": "OPEN",
            "mergeable": "CONFLICTING",
            "labels": [{"name": "epic:alpha"}],
        }
        mock_run.return_value = MagicMock(stdout=json.dumps([epic_pr]), returncode=0)

        result = scheduler._poll_conflicting_prs()

        assert result == []
