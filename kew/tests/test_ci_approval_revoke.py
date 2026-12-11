"""The host clears human CI approval before it pushes new agent code.

Private-repository CI runs an agent PR on the self-hosted runner only while
the ``labels.ci_approved`` label is present (tests/test_workflow_agent_pr_gate.py).
These tests pin the host half: every host push path that can update an
existing agent PR removes that label first, fails closed when it cannot, and a
first publication never adds it.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from kew import dispatch_core, resolve, review
from kew.config import DispatchConfig, LabelConfig, ProjectConfig
from kew.publication import PublicationError
from kew.publication_canonical import CanonicalNoChange, CanonicalPublication

pytestmark = pytest.mark.usefixtures("real_ci_approval_revoke")

SHA = "a" * 40
PUBLICATION = CanonicalPublication(
    commit_sha="b" * 40,
    tree_sha="c" * 40,
    parent_shas=(SHA,),
    changed_paths=("src/x.py",),
    flags=(),
)


def _config(**labels: str) -> DispatchConfig:
    return DispatchConfig(
        project=ProjectConfig(repo="owner/repo"), labels=LabelConfig(**labels)
    )


class _GitHub:
    """A fake ``gh`` that records every command, in order, with the pushes."""

    def __init__(self, prs: list[dict[str, Any]], *, fail: str = "") -> None:
        self.prs = prs
        self.fail = fail
        self.calls: list[list[str]] = []

    def run(self, cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        self.calls.append(list(cmd))
        method = cmd[cmd.index("--method") + 1] if "--method" in cmd else ""
        if self.fail == method:
            return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 502")
        if method == "GET":
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.prs), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def push(self, *_args: Any, **_kwargs: Any) -> CanonicalPublication:
        self.calls.append(["git", "push"])
        return PUBLICATION

    def methods(self) -> list[str]:
        return [
            cmd[cmd.index("--method") + 1] if "--method" in cmd else " ".join(cmd)
            for cmd in self.calls
        ]


def _pr(number: int, *labels: str) -> dict[str, Any]:
    return {"number": number, "labels": [{"name": label} for label in labels]}


# --- the helper -------------------------------------------------------------


def test_removes_the_approval_label_from_the_open_pr_on_the_branch() -> None:
    github = _GitHub([_pr(12, "agent-pr", "ci-approved")])
    with patch.object(dispatch_core, "run", github.run):
        cleared = dispatch_core.revoke_ci_approval("agent/issue-5", _config())
    assert cleared == (12,)
    lookup, delete = github.calls
    assert "repos/owner/repo/pulls" in lookup
    assert "head=owner:agent/issue-5" in lookup and "state=open" in lookup
    assert delete[-1] == "repos/owner/repo/issues/12/labels/ci-approved"
    assert delete[delete.index("--method") + 1] == "DELETE"


def test_uses_the_configured_label_name() -> None:
    github = _GitHub([_pr(3, "agent-pr", "ci-approved", "run ci")])
    with patch.object(dispatch_core, "run", github.run):
        cleared = dispatch_core.revoke_ci_approval("b", _config(ci_approved="run ci"))
    assert cleared == (3,)
    assert github.calls[-1][-1] == "repos/owner/repo/issues/3/labels/run%20ci"


def test_an_unapproved_pr_or_no_pr_is_left_alone() -> None:
    for prs in ([], [_pr(12, "agent-pr")]):
        github = _GitHub(prs)
        with patch.object(dispatch_core, "run", github.run):
            assert dispatch_core.revoke_ci_approval("b", _config()) == ()
        assert github.methods() == ["GET"]


@pytest.mark.parametrize("failing", ["GET", "DELETE"])
def test_fails_closed_when_github_cannot_answer(failing: str) -> None:
    github = _GitHub([_pr(12, "ci-approved")], fail=failing)
    with (
        patch.object(dispatch_core, "run", github.run),
        pytest.raises(PublicationError),
    ):
        dispatch_core.revoke_ci_approval("b", _config())


def test_a_malformed_lookup_fails_closed() -> None:
    def run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout='{"message": "x"}', stderr="")

    with patch.object(dispatch_core, "run", run), pytest.raises(PublicationError):
        dispatch_core.revoke_ci_approval("b", _config())


# --- dispatch publication ---------------------------------------------------

NO_CHANGE = CanonicalNoChange(artifact=MagicMock(), base_sha=SHA, tree_sha="d" * 40)


class _Publisher:
    """A publication step that honours ``before_push`` like the real ones.

    With a new head it runs the hook, then pushes. With no change it returns
    no-change evidence and never runs the hook: that is the contract of
    ``publish_checkout`` and the checkout escape hatch.
    """

    def __init__(self, github: _GitHub, *, changed: bool, result: Any = None) -> None:
        self.github = github
        self.changed = changed
        self.result = result
        self.hooks: list[Any] = []

    def __call__(self, *_args: Any, **kwargs: Any) -> Any:
        hook = kwargs.get("before_push")
        self.hooks.append(hook)
        if not self.changed:
            return NO_CHANGE if self.result is None else self.result
        if hook is not None:
            hook()
        self.github.calls.append(["git", "push"])
        return PUBLICATION if self.result is None else self.result


def _push_and_open_pr(github: _GitHub, publisher: _Publisher) -> str | None:
    with (
        patch.object(dispatch_core, "run", github.run),
        patch.object(
            dispatch_core, "select_publication_mode", return_value="canonical"
        ),
        patch.object(dispatch_core, "_git_push_branch", publisher),
        patch.object(
            dispatch_core,
            "_create_pull_request",
            return_value=("https://github.com/owner/repo/pull/12", 12),
        ),
    ):
        return dispatch_core._push_and_open_pr(
            Path("/tmp/checkout"), "agent/issue-5", "5", "Fix", _config()
        )


def test_a_first_publication_never_adds_the_approval_label() -> None:
    github = _GitHub([])
    assert _push_and_open_pr(github, _Publisher(github, changed=True))
    assert github.methods() == ["GET", "git push", "POST"]
    label_call = github.calls[-1]
    assert "labels[]=agent-pr" in label_call
    assert not any("ci-approved" in part for cmd in github.calls for part in cmd)


def test_a_republish_onto_an_approved_pr_clears_approval_before_the_push() -> None:
    github = _GitHub([_pr(12, "agent-pr", "ci-approved")])
    assert _push_and_open_pr(github, _Publisher(github, changed=True))
    assert github.methods()[:3] == ["GET", "DELETE", "git push"]


def test_no_push_when_approval_cannot_be_cleared() -> None:
    github = _GitHub([_pr(12, "agent-pr", "ci-approved")], fail="DELETE")
    with pytest.raises(PublicationError):
        _push_and_open_pr(github, _Publisher(github, changed=True))
    assert "git push" not in github.methods()


def test_a_no_change_republish_keeps_the_approval() -> None:
    github = _GitHub([_pr(12, "agent-pr", "ci-approved")])
    _push_and_open_pr(github, _Publisher(github, changed=False))
    assert "DELETE" not in github.methods()


def _continuation(
    github: _GitHub, publisher: _Publisher, tmp_path: Path, *, canonical: bool
) -> Any:
    config = _config()
    if not canonical:
        config.publication.publish = "checkout"
    ctx = SimpleNamespace(
        config=config,
        worktree_dir=tmp_path,
        branch="agent/issue-5",
        publication_base_sha=SHA,
        item_id="5",
        issue_num=5,
        issue_title="Fix the widget",
        store=None,
        run_id="run-1",
    )
    with (
        patch.object(dispatch_core, "run", github.run),
        patch.object(dispatch_core, "_git_push_branch", publisher),
        patch.object(dispatch_core, "select_publication_mode"),
        patch.object(dispatch_core.worktree, "publish_existing_pr_branch", publisher),
        patch.object(dispatch_core, "_defer_publication", return_value="deferred"),
    ):
        return dispatch_core._publish_existing_pr_continuation(
            ctx, SimpleNamespace(run_id="run-1", log_file=None), tmp_path, False
        )


@pytest.mark.parametrize("canonical", [True, False])
def test_existing_pr_continuation_clears_approval_before_the_push(
    tmp_path: Path, canonical: bool
) -> None:
    github = _GitHub([_pr(12, "agent-pr", "ci-approved")])
    outcome = _continuation(
        github, _Publisher(github, changed=True), tmp_path, canonical=canonical
    )
    assert outcome is None
    assert github.methods() == ["GET", "DELETE", "git push"]


@pytest.mark.parametrize("canonical", [True, False])
def test_a_no_change_continuation_keeps_the_approval(
    tmp_path: Path, canonical: bool
) -> None:
    github = _GitHub([_pr(12, "agent-pr", "ci-approved")])
    publisher = _Publisher(github, changed=False, result=NO_CHANGE)
    outcome = _continuation(github, publisher, tmp_path, canonical=canonical)
    assert outcome is None
    assert github.methods() == []
    assert publisher.hooks and publisher.hooks[0] is not None


def test_a_continuation_whose_approval_cannot_be_cleared_defers(
    tmp_path: Path,
) -> None:
    github = _GitHub([_pr(12, "ci-approved")], fail="GET")
    outcome = _continuation(
        github, _Publisher(github, changed=True), tmp_path, canonical=True
    )
    assert outcome == "deferred"
    assert "git push" not in github.methods()


# --- remediation flows -------------------------------------------------------


def _review_flow(tmp_path: Path, mode: str) -> Any:
    flow = object.__new__(review._ReviewDispatch)
    flow.config = _config()
    flow.store = None
    flow.producer_run_id = None
    flow.result = SimpleNamespace(run_id="run-1")
    flow.publication_mode = mode
    flow.worktree_dir = tmp_path
    flow.branch_name = "agent/issue-5"
    # ``integrated_base_sha`` is the base commit kew's own checkout integration
    # merged, which canonical publication reads to tell that merge's content
    # from a copy of a base head it never merged.
    flow.checkout = SimpleNamespace(head_sha=SHA, integrated_base_sha="e" * 40)
    flow.pr_number = 12
    flow.host_publishes = True
    flow.item_id = None
    # The PR's base, which canonical publication reads for the protected-path
    # review flags.
    flow.base_branch = "main"
    return flow


def _conflict_resolution(publisher: _Publisher, tmp_path: Path) -> Any:
    with (
        patch.object(resolve, "_require_remediation_publication"),
        patch.object(
            resolve, "_publication_extraction_boundary", return_value=(None, None)
        ),
        patch.object(resolve, "_publish_resolved_branch", publisher),
        patch.object(resolve, "cleanup_worktree"),
    ):
        return resolve._finish_conflict_resolution(
            result=SimpleNamespace(exit_code=0, stop_reason="", run_id="run-1"),
            containment=None,
            host_publication=True,
            publication_mode="canonical",
            worktree_dir=tmp_path,
            conflict_info=SimpleNamespace(base_sha=SHA, strategy_used="merge"),
            pr_number=12,
            issue_number=5,
            branch_name="agent/issue-5",
            base_branch="main",
            expected_head_sha=SHA,
            config=_config(),
            store=None,
        )


@pytest.mark.parametrize("changed", [True, False])
def test_conflict_resolution_clears_approval_only_for_a_new_head(
    tmp_path: Path, changed: bool
) -> None:
    github = _GitHub([_pr(12, "agent-pr", "ci-approved")])
    with patch.object(dispatch_core, "run", github.run):
        outcome = _conflict_resolution(_Publisher(github, changed=changed), tmp_path)
    assert outcome.exit_code == 0
    assert github.methods() == (["GET", "DELETE", "git push"] if changed else [])


# --- the hook reaches the step that pushes -----------------------------------


def _forwarded(call: Any, target: tuple[Any, str], **patches: Any) -> Any:
    """Run *call* with *target* faked, and return the hook it received."""
    seen: dict[str, Any] = {}

    def fake(*_args: Any, **kwargs: Any) -> Any:
        seen["hook"] = kwargs.get("before_push")
        return patches.pop("_result", PUBLICATION)

    module, name = target
    with patch.object(module, name, fake):
        call()
    return seen.get("hook")
