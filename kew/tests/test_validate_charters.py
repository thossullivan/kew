"""Charter manifests must be safe to schedule before issue creation."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from kew.charter import path_matches_charter
from kew.charter_manifest import ManifestReport, glob_overlap_witness, validate_manifest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_charters.py"


def _slice(name: str, pattern: str, *dependencies: str) -> dict[str, object]:
    return {
        "id": name,
        "depends_on": list(dependencies),
        "charter": {"allowed_paths": [pattern], "max_risk_tier": "routine"},
    }


def _seam(tier: str = "critical", target: str = "uv.lock") -> dict[str, object]:
    return {"id": "seam", "charter": None, "risk_tier": tier, "target_files": [target]}


def _write(repo: Path, data: object) -> Path:
    manifest = repo / "plan.json"
    manifest.write_text(json.dumps(data))
    return manifest


def _check(repo: Path, data: object) -> ManifestReport:
    return validate_manifest(_write(repo, data), repo)


_segments = st.lists(
    st.sampled_from(["a", "b", ".py", "*", "**", ".*", "*b", "a*", "a**b"]),
    min_size=1,
    max_size=4,
).map("/".join)


@given(_segments, _segments)
def test_glob_intersection_is_symmetric_and_returns_only_shared_paths(left, right):
    witness = glob_overlap_witness(left, right)
    assert (witness is None) == (glob_overlap_witness(right, left) is None)
    if witness is not None:
        assert not {"", ".", ".."}.intersection(witness.split("/"))
        assert path_matches_charter(witness, [left])
        assert path_matches_charter(witness, [right])


def test_intersection_requires_a_valid_path_and_complete_directory_prefix():
    assert glob_overlap_witness("**/foo", "somefoo") is None
    assert glob_overlap_witness("a/*/b", "a/b") is None
    assert glob_overlap_witness("a/./b", "a/**") is None
    assert glob_overlap_witness("a/*", "a/*/b") is None
    assert glob_overlap_witness("a/**/b", "a/b") == "a/b"
    assert glob_overlap_witness(".*", "*.") not in {None, ".", ".."}


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("src/new_mod/**", "src/new_mod/api.py"),
        ("src/*_a.py", "src/b_*.py"),
        ("**/foo/**", "bar/**/baz.py"),
    ],
)
def test_prospective_overlap_names_both_scopes_and_witness(tmp_path, left, right):
    report = _check(tmp_path, [_slice("a", left), _slice("b", right)])
    assert not report.ok
    overlap = next(v for v in report.violations if v.kind == "overlap")
    assert overlap.nodes == ("a", "b")
    assert overlap.patterns == (left, right)
    assert path_matches_charter(overlap.path, [left])
    assert path_matches_charter(overlap.path, [right])


def test_overlapping_branches_report_tracked_files_and_respect_reachability(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "src").mkdir()
    path = "src/real file.py"
    (tmp_path / path).touch()
    subprocess.run(["git", "add", path], cwd=tmp_path, check=True)
    a = _slice("a", "src/**")
    b = _slice("b", "src/*.py", "a")
    c = _slice("c", "src/**", "b")
    ordered = _check(tmp_path, [c, a, b])
    assert ordered.ok
    assert ordered.levels == [["a"], ["b"], ["c"]]
    b["depends_on"] = []
    c["depends_on"] = []
    a["depends_on"] = ["b", "c"]
    siblings = _check(tmp_path, [a, b, c])
    assert not siblings.ok
    assert {v.nodes for v in siblings.violations} == {("b", "c")}
    assert path in {v.path for v in siblings.violations}
    a["depends_on"] = ["b"]
    assert ("a", "c") in {v.nodes for v in _check(tmp_path, [a, b, c]).violations}


def test_routine_scope_rejects_gate_patterns_even_in_empty_repo(tmp_path):
    patterns = [
        "conftest.py",
        "**/conftest.py",
        "uv.lock",
        "**/*.lock",
        "scripts/helper.py",
        "scripts/**",
        "pyproject.toml",
        "**/Dockerfile*",
        ".claude/**",
        "**",
        "*",
        "*.toml",
        "*.lock",
    ]
    charter = {"allowed_paths": patterns, "max_risk_tier": "routine"}
    report = _check(tmp_path, [{"id": "slice", "charter": charter}])
    assert not report.ok
    hits = {
        v.patterns[0]
        for v in report.violations
        if v.kind == "risk"
        and v.nodes == ("slice",)
        and v.path
        and v.tier == "critical"
    }
    assert hits == set(patterns)


def test_policy_intersections_and_seam_ceiling_use_only_local_config(tmp_path):
    config = """
[policy.tiers]
formal_spec_paths = ["proofs/*.spec"]
[policy.tiers.critical]
paths = ["alembic/versions/*.py", "src/security/**"]
[policy.tiers.elevated]
paths = ["feeds/**"]
[epic]
merge_gate_paths = ["checks/**"]
"""
    (tmp_path / "kew.toml").write_text(config)
    scopes = ["alembic/**", "alembic/versions/*.py", "src/**", "proofs/**", "checks/**"]
    charter = {"allowed_paths": [*scopes, "feeds/**"], "max_risk_tier": "routine"}
    node = {"id": "slice", "charter": charter}
    report = _check(tmp_path, {"nodes": [node]})
    hits = {(v.patterns[0], v.tier) for v in report.violations if v.nodes == ("slice",)}
    assert hits == {(p, "critical") for p in scopes} | {("feeds/**", "elevated")}
    assert _check(tmp_path, [_seam("elevated", "feeds/data.py")]).ok
    assert not _check(tmp_path, [_seam("elevated", "src/security/key.py")]).ok
    child = tmp_path / "isolated"
    child.mkdir()
    assert _check(child, [node]).ok


def test_non_git_walk_checks_actual_files_but_ignores_caches(tmp_path):
    (tmp_path / "src").mkdir()
    cache = tmp_path / "src" / ".venv"
    cache.mkdir()
    (cache / "uv.lock").touch()
    nodes = [_slice("a", "src/**")]
    assert _check(tmp_path, nodes).ok
    (tmp_path / "src" / "uv.lock").touch()
    report = _check(tmp_path, nodes)
    assert [(v.path, v.tier) for v in report.violations] == [
        ("src/uv.lock", "critical")
    ]


def test_bad_config_and_missing_repository_fail_closed(tmp_path):
    manifest = _write(tmp_path, [_slice("a", "src/widgets/**")])
    assert not validate_manifest(manifest, tmp_path / "missing").ok
    for config in (
        "[",
        "policy = 1",
        "policy.tiers.typo = []",
        "epic.merge_gate_paths = 1",
        "policy.tier.critical.paths = ['src/**']",
        "unknown.section = 1",
    ):
        (tmp_path / "kew.toml").write_text(config)
        report = validate_manifest(manifest, tmp_path)
        assert not report.ok
        assert "kew.toml" in str(report.violations)


def test_invalid_graph_reports_cycle_self_edge_and_unknown_dependency(tmp_path):
    report = _check(
        tmp_path,
        [
            _slice("a", "a", "b"),
            _slice("b", "b", "a"),
            _slice("c", "c", "c", "missing"),
        ],
    )
    assert not report.ok
    assert report.levels == []
    errors = {v.kind: v.nodes for v in report.violations}
    assert set(errors["cycle"]) == {"a", "b"}
    assert errors["self_edge"] == ("c",)
    assert "missing" in errors["dangling"]


def test_json_rejects_ambiguous_or_incomplete_nodes(tmp_path):
    node = _slice("a", "src/**")
    for invalid in (
        [],
        {"issues": [node], "nodes": [node]},
        {"nodes": [node], "extra": 1},
        {"nodes": [node], "schema": float("nan")},
        [node, node],
        [node | {"local_id": "b"}],
        [node | {"id": " "}],
        [node | {"extra": 1}],
        [node | {"depends_on": "b"}],
        [{"id": "a"}],
        [{"id": "a", "charter": None}],
        [_seam("routine")],
        [_seam("fake")],
        [node | {"charter": {"allowed_paths": ["src/**"]}}],
        [node | {"target_files": ["outside"]}],
        [_slice("a", "src/*.py") | {"target_files": ["src/**/*.py"]}],
    ):
        assert not _check(tmp_path, invalid).ok, invalid
    path = tmp_path / "duplicate.json"
    path.write_text(
        '{"nodes":[{"id":"a","id":"b","charter":null,"target_files":["a"]}]}'
    )
    assert not validate_manifest(path, tmp_path).ok


@pytest.mark.parametrize("pattern", ["", "/", "/abs", "a/../b", "a\\b", "a\0b"])
def test_unsafe_seam_targets_fail_closed(tmp_path, pattern):
    assert not _check(tmp_path, [_seam(target=pattern)]).ok


def test_body_charter_cannot_be_bypassed_or_contradicted(tmp_path):
    charter = {"allowed_paths": ["src/**"], "max_risk_tier": "routine"}
    body = f"```kew-charter\n{json.dumps(charter)}\n```"
    issue = {"local_id": "a", "body": body, "target_files": ["src/a.py"]}
    assert _check(tmp_path, {"issues": [issue]}).ok
    assert _check(tmp_path, [issue | {"charter": charter}]).ok
    for overrides in (
        {"charter": None},
        {"charter": charter | {"max_risk_tier": "critical"}},
        {"charter": charter, "body": "```kew-charter\nbad\n```"},
        {"charter": charter | {"required_proofs": "static"}},
        {"charter": charter | {"extra": True}},
    ):
        assert not _check(tmp_path, [issue | overrides]).ok


def test_seam_and_slice_targets_participate_in_scope_checks(tmp_path):
    seam = {"id": "base", "charter": None, "target_files": ["src/uv.lock"]}
    draft = _slice("slice", "src/**") | {"target_files": ["src/uv.lock"]}
    report = _check(tmp_path, [seam, draft])
    assert not report.ok
    assert any(
        v.kind == "overlap" and v.nodes == ("base", "slice") and v.path == "src/uv.lock"
        for v in report.violations
    )
    assert any(
        v.kind == "risk" and v.patterns == ("src/uv.lock",) and v.tier == "critical"
        for v in report.violations
    )


def test_toml_issues_accept_plan_metadata_and_local_ids(tmp_path):
    path = tmp_path / "plan.toml"
    path.write_text("""
epic = "widgets"
plan_path = ".kew/docs/plans/widgets.md"
[[issues]]
local_id = "widget"
title = "Add a widget"
priority = "p1-high"
complexity = "simple"
type = "feature"
[issues.charter]
allowed_paths = ["src/widgets/**"]
max_risk_tier = "routine"
required_proofs = ["static"]
""")
    assert validate_manifest(path, tmp_path).ok
    assert validate_manifest(path.rename(tmp_path / "manifest"), tmp_path).ok


def _cli(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-dir", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_cli_reports_success_and_conflicts_in_text_and_json(tmp_path):
    nodes = [_seam(), _slice("a", "src/a/**", "seam"), _slice("b", "src/b/**", "seam")]
    path = str(_write(tmp_path, {"nodes": nodes}))
    result = _cli(tmp_path, path)
    assert result.returncode == 0 and result.stdout and not result.stderr
    result = _cli(tmp_path, "--manifest", path, "--json")
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout) == {
        "ok": True,
        "nodes": ["a", "b", "seam"],
        "levels": [["seam"], ["a", "b"]],
        "violations": [],
    }
    _write(tmp_path, [*nodes, _slice("c", "src/a/file.py", "seam")])
    result = _cli(tmp_path, path)
    assert result.returncode == 1 and not result.stdout
    assert "overlap" in result.stderr and "src/a/file.py" in result.stderr
    result = _cli(tmp_path, path, "--json")
    assert result.returncode == 1 and not result.stderr
    assert not json.loads(result.stdout)["ok"]
    assert json.loads(result.stdout)["violations"][0]["kind"] == "overlap"
    assert _cli(tmp_path, "--json", "--manifest", path).stdout == result.stdout


def test_cli_requires_one_readable_manifest(tmp_path):
    path = str(_write(tmp_path, [_seam()]))
    for args in ((), (path, "--manifest", path), (str(tmp_path / "absent"),)):
        result = _cli(tmp_path, "--json", *args)
        assert result.returncode == 1 and not result.stderr
        assert json.loads(result.stdout)["violations"]
