"""The MCP stdio server, driven over streams against real repositories."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from typer.testing import CliRunner

from kew import __version__, subprocess_utils
from kew.cli import app
from kew.mcp_server import (
    MAX_LINE_BYTES,
    PROTOCOL_VERSIONS,
    serve_stdio,
    tool_definitions,
)
from kew.shadow import (
    AGREE,
    KIND_REVIEW,
    ShadowObservation,
    append_shadow_observation,
    shadow_journal_path,
)

runner = CliRunner()

ROUTINE_PROOFS = ["static", "held_out_base", "invariants", "adversarial_review"]
KEW_TOML = (
    '[project]\nname = "demo"\n[logging]\ndir = "./ledger"\n'
    "[policy]\nenforce = true\nstanding_rule_auto_merge = true\n"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (repo / name).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "change")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository with a routine and a critical branch; the cwd is elsewhere."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    _commit(root, {"app.py": "x = 1\n", "kew.toml": KEW_TOML})
    _git(root, "checkout", "-q", "-b", "critical")
    _commit(root, {"Makefile": "all:\n"})
    _git(root, "checkout", "-q", "-b", "routine", "main")
    _commit(root, {"app.py": "x = 2\n"})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    gh_stub = stub_bin / "gh"
    gh_stub.write_text("#!/bin/sh\necho 'Logged in to github.com'\nexit 0\n")
    gh_stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "gh", str(gh_stub))
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("KEW_PROJECT", raising=False)
    return root


def _exchange(text: str, repo_dir: Path) -> list[dict[str, Any]]:
    """Every frame the server writes while reading *text* to its end."""
    replies = io.StringIO()
    serve_stdio(repo_dir, io.StringIO(text), replies)
    return [json.loads(line) for line in replies.getvalue().splitlines()]


def _request(method: str, params: Any = None, request_id: Any = 1) -> str:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message) + "\n"


def _call(served: Path, name: str, /, **arguments: Any) -> dict[str, Any]:
    [reply] = _exchange(
        _request("tools/call", {"name": name, "arguments": arguments}), served
    )
    result: dict[str, Any] = reply["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        assert result["structuredContent"] == {"error": text}
    else:
        assert json.loads(text) == result["structuredContent"]
    return result


def _document(served: Path, name: str, /, **arguments: Any) -> dict[str, Any]:
    result = _call(served, name, **arguments)
    assert result["isError"] is False, result
    document: dict[str, Any] = result["structuredContent"]
    return document


def _error_code(reply: dict[str, Any]) -> int:
    assert "result" not in reply
    code: int = reply["error"]["code"]
    return code


def _state(root: Path) -> dict[str, Any]:
    return {
        "refs": _git(root, "for-each-ref"),
        "head": _git(root, "symbolic-ref", "HEAD"),
        "files": {
            str(path.relative_to(root)): path.read_bytes()
            for path in sorted(root.rglob("*"))
            if path.is_file()
        },
    }


def test_a_client_session_runs_from_initialize_through_a_tool_call(repo: Path) -> None:
    session = (
        _request("initialize", {"protocolVersion": "2025-06-18"}, "init")
        + '{"jsonrpc": "2.0", "method": "notifications/initialized"}\n\n'
        + _request("ping", request_id=2)
        + _request("tools/list", request_id=3)
        + _request("tools/call", {"name": "kew_boundary_status"}, 4)
    )

    greeting, pong, listing, called = _exchange(session, repo)

    assert greeting == {
        "jsonrpc": "2.0",
        "id": "init",
        "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "kew", "version": __version__},
        },
    }
    assert pong == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert listing["result"]["tools"] == tool_definitions()
    assert called["id"] == 4
    assert set(called["result"]["structuredContent"]) == {"backend", "path", "version"}

    [unknown_version] = _exchange(
        _request("initialize", {"protocolVersion": "1999-01-01"}), repo
    )
    assert unknown_version["result"]["protocolVersion"] == PROTOCOL_VERSIONS[0]


def test_every_tool_is_declared_read_only_and_the_cli_prints_the_same_list(
    repo: Path,
) -> None:
    [listing] = _exchange(_request("tools/list"), repo)
    tools = listing["result"]["tools"]
    names = [tool["name"] for tool in tools]
    assert names == [tool["name"] for tool in tool_definitions()]
    assert len(names) == len(set(names)) > 0
    assert all(name.startswith("kew_") for name in names)
    assert {
        "kew_govern_review",
        "kew_govern_classify",
        "kew_govern_merge_check",
        "kew_govern_verify_receipt",
        "kew_doctor_standalone",
        "kew_boundary_status",
    } <= set(names)

    for tool in tools:
        assert tool["annotations"] == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False

    printed = runner.invoke(app, ["mcp", "tools", "--json"])
    assert printed.exit_code == 0, printed.output
    assert json.loads(printed.stdout) == listing["result"]
    prose = runner.invoke(app, ["mcp", "tools"])
    assert prose.exit_code == 0, prose.output
    assert [line.partition(":")[0] for line in prose.stdout.splitlines()] == names


def test_calling_every_tool_leaves_the_repository_and_environment_unchanged(
    repo: Path,
) -> None:
    before = _state(repo)
    environment = dict(os.environ)
    cwd = Path.cwd()
    ranged = {"base": "main", "head": "routine", "satisfied": ROUTINE_PROOFS}
    arguments: dict[str, dict[str, Any]] = {
        "kew_govern_review": ranged,
        "kew_govern_classify": ranged,
        "kew_govern_merge_check": {**ranged, "ci_passed": True},
        "kew_govern_verify_receipt": {
            "receipt_path": "absent.json",
            "pubkey_hex": "a" * 64,
        },
    }

    [listing] = _exchange(_request("tools/list"), repo)
    tools = listing["result"]["tools"]
    assert tools
    for tool in tools:
        name = tool["name"]
        _document(repo, name, **arguments.get(name, {}))
        assert _state(repo) == before, name
        assert dict(os.environ) == environment, name
        assert Path.cwd() == cwd, name
        assert list(cwd.iterdir()) == [], name


@pytest.mark.parametrize(
    "name",
    [
        *("kew_govern_publish", "kew_govern_approve", "kew_govern_merge"),
        *("kew_govern_keygen", "kew_govern_emit_receipt", "kew_dispatch"),
        *("publish", "approve", "merge", "keygen", "emit-receipt", "dispatch"),
        *("", "KEW_GOVERN_REVIEW", "kew_govern_review ", None, ["kew_govern_review"]),
    ],
)
def test_names_that_are_not_exposed_are_refused(repo: Path, name: Any) -> None:
    before = _state(repo)
    [reply] = _exchange(_request("tools/call", {"name": name}), repo)
    assert _error_code(reply) == -32602
    assert _state(repo) == before


def test_review_classify_and_merge_check_judge_a_real_range(repo: Path) -> None:
    proven = {"head": "routine", "satisfied": ROUTINE_PROOFS}

    ready = _document(repo, "kew_govern_review", **proven)
    assert (ready["verdict"], ready["shadow"], ready["recorded"]) == (
        "READY",
        True,
        False,
    )
    assert ready["touched_paths"] == ["app.py"]
    assert ready["head_sha"] == _git(repo, "rev-parse", "routine")
    unproven = _document(repo, "kew_govern_review", head="routine")
    assert unproven["verdict"] == "NEEDS_HUMAN_REVIEW"
    assert set(unproven["missing_proofs"]) == set(ROUTINE_PROOFS)

    classified = _document(repo, "kew_govern_classify", head="critical")
    printed = runner.invoke(
        app,
        ["govern", "classify", "--repo-dir", str(repo), "--head", "critical", "--json"],
    )
    assert classified == json.loads(printed.stdout)
    assert classified["tier"] == "critical"

    allowed = _document(repo, "kew_govern_merge_check", **proven, ci_passed=True)
    assert (allowed["eligible"], allowed["reasons"]) == (True, [])
    held = _document(repo, "kew_govern_merge_check", **proven)
    assert (held["eligible"], held["reasons"]) == (False, ["ci_not_passed"])
    critical = _document(
        repo, "kew_govern_merge_check", head="critical", ci_passed=True
    )
    assert "tier_requires_human_review" in critical["reasons"]


def test_a_relative_repo_dir_resolves_against_the_served_directory(repo: Path) -> None:
    review = _document(
        repo.parent, "kew_govern_review", repo_dir="repo", head="routine"
    )
    assert review["touched_paths"] == ["app.py"]


def test_receipts_verify_offline_and_tampering_is_a_negative_verdict(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = tmp_path / "seed.hex"
    generated = runner.invoke(
        app, ["govern", "keygen", "--seed-out", str(seed), "--json"]
    )
    public_hex = json.loads(generated.stdout)["public_key_hex"]
    monkeypatch.setenv("KEW_PROOF_SEED", seed.read_text().strip())
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "run.log").write_text("6 passed\n")
    receipt = tmp_path / "receipt.json"
    options = {
        "--kind": "behavioral",
        "--prover": "playwright",
        "--prover-version": "1.52.0",
        "--toolchain-image-digest": "sha256:" + "d" * 64,
        "--target-repo": "example/demo",
        "--checks-executed": "6",
        "--artifacts-dir": str(artifacts),
        "--artifact": "log:run.log",
        "--signing-key-env": "KEW_PROOF_SEED",
        "--key-id": "ci",
        "--output": str(receipt),
    }
    with monkeypatch.context() as inside:
        inside.chdir(repo)
        emitted = runner.invoke(
            app,
            ["govern", "emit-receipt", *(p for pair in options.items() for p in pair)],
        )
    assert emitted.exit_code == 0, emitted.output
    signed = json.loads(receipt.read_bytes())
    keyed = {"receipt_path": "../receipt.json", "pubkey_hex": public_hex}

    def verify(**extra: str) -> tuple[bool, list[str]]:
        verdict = _document(repo, "kew_govern_verify_receipt", **keyed, **extra)
        return verdict["passed"], verdict["reasons"]

    assert verify() == (True, [])
    bound = {
        "artifacts_dir": "../artifacts",
        "tree_sha": signed["evaluated_tree_sha256"],
        "key_id": "ci",
    }
    assert verify(**bound) == (True, [])
    assert verify(tree_sha="0" * 64) == (False, ["tree_sha256_mismatch"])
    (artifacts / "run.log").write_text("7 passed\n")
    assert verify(**bound) == (False, ["artifact_sha256_mismatch"])

    receipt.write_text(json.dumps({**signed, "checks_executed": 7}))
    assert verify() == (False, ["signature_invalid"])
    receipt.write_text(" " * (2 * 1024 * 1024))
    assert verify()[0] is False

    ungated = _call(repo, "kew_govern_verify_receipt", receipt_path="../receipt.json")
    assert ungated["isError"] is True


def test_doctor_reports_on_the_served_repository(repo: Path) -> None:
    report = _document(repo, "kew_doctor_standalone")
    checks = {check["id"]: check for check in report["checks"]}
    assert "boundary-verifier" in checks
    assert str(repo) in json.dumps(checks["project-config"])


def test_shadow_report_summarizes_the_served_journal(repo: Path) -> None:
    append_shadow_observation(
        shadow_journal_path(str(repo / "ledger")),
        ShadowObservation(
            observation_id="one",
            shadow_kind=KIND_REVIEW,
            candidate_id="candidate",
            item_id="item",
            pr_url=None,
            head_sha="a" * 40,
            live_decision="HELD",
            shadow_decision="HELD",
            agreement=AGREE,
            detail={},
            created_at=datetime.now(UTC).isoformat(),
        ),
    )
    before = _state(repo)

    everything = _document(repo, "kew_shadow_report", days=7)
    routes = _document(repo, "kew_shadow_report", kind="route")

    assert (everything["total_observations"], everything["days"]) == (1, 7)
    assert (routes["total_observations"], routes["kind"]) == (0, "route")
    assert _state(repo) == before


@pytest.mark.parametrize(
    ("line", "code", "request_id"),
    [
        ("{nope", -32700, None),
        ('{"jsonrpc": "2.0", "id": NaN, "method": "ping"}', -32700, None),
        ("[" * 200_000, -32700, None),
        ("\udcff", -32700, None),
        ("[]", -32600, None),
        ('[{"jsonrpc": "2.0", "id": 1, "method": "ping"}]', -32600, None),
        ("7", -32600, None),
        ('{"id": 1, "method": "ping"}', -32600, 1),
        ('{"jsonrpc": "2.0", "id": 1}', -32600, 1),
        ('{"jsonrpc": "2.0", "id": true, "method": "ping"}', -32600, None),
        ('{"jsonrpc": "2.0", "id": null, "method": "ping"}', -32600, None),
        ('{"jsonrpc": "2.0", "id": 1, "method": "govern/publish"}', -32601, 1),
        ('{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []}', -32602, 1),
        ('{"jsonrpc": "2.0", "id": 1, "method": "initialize"}', -32602, 1),
        ('"' + "x" * MAX_LINE_BYTES + '"', -32600, None),
        ('"' + "é" * (MAX_LINE_BYTES // 2) + '"', -32600, None),
    ],
    ids=lambda value: str(value)[:40],
)
def test_a_bad_message_gets_its_error_code_and_the_session_continues(
    repo: Path, line: str, code: int, request_id: int | None
) -> None:
    refused, pong = _exchange(line + "\n" + _request("ping", request_id=9), repo)
    assert (_error_code(refused), refused["id"]) == (code, request_id)
    assert pong == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_an_unterminated_oversized_line_is_refused_once(repo: Path) -> None:
    [refused] = _exchange("x" * (3 * MAX_LINE_BYTES), repo)
    assert _error_code(refused) == -32600


def test_a_tool_call_without_an_id_is_not_answered(repo: Path) -> None:
    message = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": "kew_boundary_status"},
    }
    assert _exchange(json.dumps(message) + "\n", repo) == []


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("kew_govern_review", {"shadow": False}),
        ("kew_govern_review", {"base": ""}),
        ("kew_govern_review", {"base": 1}),
        ("kew_govern_review", {"base": None}),
        ("kew_govern_review", {"head": "main\0x"}),
        ("kew_govern_review", {"repo_dir": "\ud800"}),
        ("kew_govern_classify", {"satisfied": "static,invariants"}),
        ("kew_govern_classify", {"satisfied": ["static", 1]}),
        ("kew_govern_merge_check", {"ci_passed": "true"}),
        ("kew_govern_merge_check", {"ci_passed": 1}),
        ("kew_govern_verify_receipt", {}),
        ("kew_govern_verify_receipt", {"receipt_path": "r", "pubkey_hex": "a" * 63}),
        (
            "kew_govern_verify_receipt",
            {"receipt_path": "r", "pubkey_hex": "a" * 64 + "\n"},
        ),
        ("kew_shadow_report", {"kind": "publish"}),
        ("kew_shadow_report", {"days": 0}),
        ("kew_shadow_report", {"days": True}),
        ("kew_shadow_report", {"days": 10**9}),
        ("kew_boundary_status", {"repo_dir": "."}),
        ("kew_boundary_status", []),
    ],
)
def test_arguments_outside_the_schema_are_invalid_params(
    repo: Path, name: str, arguments: Any
) -> None:
    [reply] = _exchange(
        _request("tools/call", {"name": name, "arguments": arguments}), repo
    )
    assert _error_code(reply) == -32602


@pytest.mark.parametrize(
    "tool", ["kew_govern_review", "kew_govern_classify", "kew_govern_merge_check"]
)
def test_a_ref_shaped_like_a_git_option_writes_nothing(repo: Path, tool: str) -> None:
    before = _state(repo)
    for ref in ("--output=planted", "-O", "main --output=planted", "no-such-ref"):
        assert _call(repo, tool, base=ref)["isError"] is True
        assert _call(repo, tool, head=ref)["isError"] is True
    assert _state(repo) == before


def test_an_unreadable_repository_or_configuration_is_a_tool_error(repo: Path) -> None:
    assert _call(repo, "kew_govern_review", repo_dir="absent")["isError"] is True
    assert _call(repo, "kew_doctor_standalone", repo_dir="app.py")["isError"] is True
    assert _call(repo.parent, "kew_govern_review")["isError"] is True

    (repo / "kew.toml").write_text("[policy\n")
    for name in ("kew_govern_review", "kew_govern_classify", "kew_govern_merge_check"):
        assert _call(repo, name, head="routine")["isError"] is True


@given(line=st.text(max_size=200))
@example(line="\ud800")
@example(line='{"jsonrpc": "2.0", "id": "\\ud800", "method": "ping"}')
def test_any_input_yields_only_json_rpc_frames(line: str) -> None:
    replies = io.StringIO()
    serve_stdio(Path("."), io.StringIO(line), replies)
    for frame in replies.getvalue().encode("utf-8").split(b"\n")[:-1]:
        assert json.loads(frame)["jsonrpc"] == "2.0"


@pytest.mark.parametrize("command", [["mcp"], ["mcp", "serve"]])
def test_the_command_serves_a_real_process_over_pipes(
    repo: Path, command: list[str]
) -> None:
    """Non-UTF-8 bytes or paths must not break the stream of frames."""
    expected_paths = ["app.py"]
    if sys.platform != "darwin":
        (repo / "caf\udce9.txt").touch()
        _commit(repo, {})
        expected_paths.append("caf\\udce9.txt")
    session = (
        _request("initialize", {"protocolVersion": PROTOCOL_VERSIONS[0]}, 1).encode()
        + b"\xff\n"
        + _request("tools/call", {"name": "kew_govern_review"}, 2).encode()
        + _request("tools/call", {"name": "kew_doctor_standalone"}, 3).encode()
        + _request("ping", request_id=4).encode()
    )

    served = subprocess.run(
        [sys.executable, "-m", "kew", *command, "--repo-dir", str(repo)],
        input=session,
        capture_output=True,
        timeout=120,
    )

    assert served.returncode == 0, served.stderr
    frames = [json.loads(line) for line in served.stdout.decode("utf-8").splitlines()]
    assert [frame["id"] for frame in frames] == [1, None, 2, 3, 4]
    assert frames[2]["result"]["structuredContent"]["touched_paths"] == expected_paths


def test_a_repo_dir_that_is_not_a_directory_exits_2_without_serving(
    tmp_path: Path,
) -> None:
    for command in (["mcp"], ["mcp", "serve"]):
        refused = runner.invoke(app, [*command, "--repo-dir", str(tmp_path / "absent")])
        assert refused.exit_code == 2
        assert refused.stdout == ""
        assert "--repo-dir" in refused.stderr
