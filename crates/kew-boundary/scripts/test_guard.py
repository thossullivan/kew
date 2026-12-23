"""Exercise the built guard CLI from kew/ with KEW_BOUNDARY_BIN set."""

import json
import os

from check_parity import _configure_boundary_binary

from kew.subprocess_utils import run_bytes


def test_guard_rejects_invalid_options_before_reading_input() -> None:
    _configure_boundary_binary()
    for args in (
        ["--unknown"],
        [os.fsdecode(b"\xff")],
        ["positional"],
        ["--extra-exact"],
        ["--extra-prefix", "--extra-exact", "cmd"],
        ["--allowed-branch-prefix", ""],
        ["--protected-base-branch", "base", "--protected-base-branch", "other"],
    ):
        result = run_bytes(["kew-boundary", "guard", *args], stdin=b"{}")
        assert result.returncode == 2 and result.stderr and not result.stdout, result


def test_guard_rejects_non_string_tool_names_and_invalid_utf8() -> None:
    _configure_boundary_binary()
    payloads = [json.dumps({"tool_name": name}).encode() for name in (True, 1, [], {})]
    for payload in [*payloads, b'{"tool_name":"\xff"}']:
        result = run_bytes(["kew-boundary", "guard"], stdin=payload)
        assert result.returncode == 1, result
        hook = json.loads(result.stdout)["hookSpecificOutput"]
        assert hook["hookEventName"] == "PreToolUse"
        assert hook["permissionDecision"] == "deny"
        assert hook["permissionDecisionReason"].startswith("BLOCKED by security hook:")


def test_guard_matches_literal_patterns_without_shell_tools() -> None:
    _configure_boundary_binary()
    pattern = 'publish "$file"'
    cmd = ["kew-boundary", "guard", "--extra-exact", pattern]
    for suffix, deny in ((" now", True), (".txt", False)):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": f"exec /bin/{pattern}{suffix}"},
        }
        result = run_bytes(cmd, stdin=json.dumps(payload).encode(), env={"PATH": ""})
        assert result.returncode == 0 and not result.stderr, result
        if deny:
            hook = json.loads(result.stdout)["hookSpecificOutput"]
            assert hook["permissionDecision"] == "deny"
            assert pattern in hook["permissionDecisionReason"]
        else:
            assert result.stdout == b""
