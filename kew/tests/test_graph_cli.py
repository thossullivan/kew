import json
import subprocess
from typing import Any
from unittest.mock import patch

from typer.testing import CliRunner

from kew.cli import epic_app
from kew.graph.adapters.github_convention import GitHubConventionSource
from kew.graph.build import build_graph
from kew.graph.domain import Edge, Graph, Node, NodeStatus

runner = CliRunner()


def _graph_with_cycle():
    n = [
        Node(id=str(i), title=f"t{i}", status=NodeStatus.TODO, epic_ref="foo")
        for i in (1, 2)
    ]
    return Graph(n, [Edge("1", "2"), Edge("2", "1")])


def _clean_graph():
    n = [
        Node(id=str(i), title=f"t{i}", status=NodeStatus.TODO, epic_ref="foo")
        for i in (1, 2)
    ]
    return Graph(n, [Edge("1", "2")])


def test_graph_command_emits_mermaid():
    with patch("kew.cli._load_epic_graph", return_value=_clean_graph()):
        result = runner.invoke(epic_app, ["graph", "foo", "--format", "mermaid"])
    assert result.exit_code == 0
    assert "graph TD" in result.stdout


def test_validate_fails_on_cycle():
    with patch("kew.cli._load_epic_graph", return_value=_graph_with_cycle()):
        result = runner.invoke(epic_app, ["validate", "foo"])
    assert result.exit_code == 1
    assert "cycle" in result.stdout.lower()


def test_validate_passes_clean():
    with patch("kew.cli._load_epic_graph", return_value=_clean_graph()):
        result = runner.invoke(epic_app, ["validate", "foo"])
    assert result.exit_code == 0


def test_validate_warns_on_a_two_comment_body_and_still_passes():
    graph = _clean_graph()
    graph.multi_depends = ["2"]
    with patch("kew.cli._load_epic_graph", return_value=graph):
        result = runner.invoke(epic_app, ["validate", "foo"])
    assert result.exit_code == 0
    assert "Warning: #2 carries more than one kew:depends comment" in result.stdout
    assert "OK: 2 nodes" in result.stdout


def _issue(number: int, body: str, state: str = "OPEN") -> dict[str, Any]:
    return {
        "number": number,
        "title": f"t{number}",
        "url": f"https://github.com/o/r/issues/{number}",
        "state": state,
        "stateReason": None,
        "labels": [{"name": "epic:foo"}],
        "body": body,
    }


def _graph_from_bodies(bodies: dict[int, str], outside: tuple[int, ...] = ()):
    """Build the epic graph the way `kew epic validate` does, faking only gh."""
    members = [_issue(n, body) for n, body in bodies.items()]

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "issue", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(members), "")
        number = int(cmd[3])
        if number in outside:
            closed = _issue(number, "", state="CLOSED")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(closed), "")
        return subprocess.CompletedProcess(cmd, 1, "", "not found")

    return build_graph(GitHubConventionSource(repo="o/r", run_fn=run), "foo")


def test_validate_reports_a_cycle_written_with_hash_and_bare_tokens():
    graph = _graph_from_bodies(
        {1: "<!-- kew:depends #2 -->", 2: "<!-- kew:depends 1 -->"}, outside=(1, 2)
    )
    with patch("kew.cli._load_epic_graph", return_value=graph):
        result = runner.invoke(epic_app, ["validate", "foo"])
    assert result.exit_code == 1
    assert "Cycle detected" in result.stdout


def test_validate_counts_members_and_names_external_nodes_apart():
    graph = _graph_from_bodies(
        {1: "", 2: "<!-- kew:depends #1 #900 -->"}, outside=(900,)
    )
    with patch("kew.cli._load_epic_graph", return_value=graph):
        result = runner.invoke(epic_app, ["validate", "foo"])
    assert result.exit_code == 0
    assert "OK: 2 nodes, 2 dependency levels." in result.stdout
    assert "External dependencies (outside the epic): ['900']" in result.stdout


def test_validate_prints_no_warning_for_single_comment_bodies():
    with patch("kew.cli._load_epic_graph", return_value=_clean_graph()):
        result = runner.invoke(epic_app, ["validate", "foo"])
    assert "Warning" not in result.stdout


def test_graph_invalid_format_errors_cleanly():
    with patch("kew.cli._load_epic_graph", return_value=_clean_graph()):
        result = runner.invoke(epic_app, ["graph", "foo", "--format", "svg"])
    assert result.exit_code == 2
    assert result.exception is None or isinstance(result.exception, SystemExit)


def _graph_with_dangling_dep():
    # Node "1" is TODO and depends on "999", which is not a known node (dangling).
    n = [Node(id="1", title="t1", status=NodeStatus.TODO, epic_ref="foo")]
    return Graph(n, [Edge("999", "1")])
