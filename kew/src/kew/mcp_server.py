"""A Model Context Protocol server over kew's read-only governance checks.

JSON-RPC 2.0, one message per line, on stdin and stdout, using the standard
library alone. Every tool reads a repository or this host and reports; none
writes to git, configuration, the shadow journal or the audit ledger, and none
starts a model. Commands that do are not exposed under any name.

A tool that ran returns its document even when the verdict is negative. A tool
that could not run returns ``isError`` with the reason. A message the server
cannot accept gets a JSON-RPC error.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from kew import __version__
from kew._boundary import boundary_status
from kew.config import DispatchConfig, load_config
from kew.govern_review import ReviewReport, ReviewRequest, review_range
from kew.proof_emission import EmitRefused
from kew.readiness import readiness_report
from kew.shadow import (
    VALID_SHADOW_KINDS,
    compute_shadow_report,
    load_shadow_observations,
    shadow_journal_path,
    shadow_report_to_dict,
)
from kew.standing_merge import evaluate_standing_merge
from kew.subprocess_utils import register_tools

__all__ = [
    "MAX_LINE_BYTES",
    "PROTOCOL_VERSIONS",
    "handle_line",
    "serve_stdio",
    "tool_definitions",
]

_logger = logging.getLogger(__name__)

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE_BYTES = 1024 * 1024

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
_JSON_TYPES = {"string": str, "integer": int, "boolean": bool, "array": list}
_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


class _RpcError(Exception):
    """A message to answer with a JSON-RPC error object."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class _CouldNotRun(Exception):
    """A tool that could not reach a result; the message says why."""


_TOOL_FAILURES = (
    _CouldNotRun,
    EmitRefused,
    OSError,
    RuntimeError,
    ValueError,
    subprocess.SubprocessError,
)


@dataclass(frozen=True)
class _Tool:
    """One exposed check: what a client sends and what answers it.

    ``call`` receives the resolved repository and the validated arguments.
    """

    name: str
    description: str
    call: Callable[[Path, Mapping[str, Any]], dict[str, Any]]
    properties: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    required: tuple[str, ...] = ()

    def definition(self) -> dict[str, Any]:
        """The tool as ``tools/list`` describes it."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": {
                    name: dict(schema) for name, schema in self.properties.items()
                },
                "required": list(self.required),
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY),
        }


def _config(root: Path) -> DispatchConfig:
    from kew.cli.govern import own_config_path

    return load_config(own_config_path(root))


def _review(root: Path, arguments: Mapping[str, Any]) -> ReviewReport:
    _require_git()
    return review_range(
        ReviewRequest(
            repo_dir=root,
            config=_config(root),
            base=arguments.get("base", "main"),
            head=arguments.get("head", "HEAD"),
            satisfied=tuple(arguments.get("satisfied", ())),
            shadow=True,
        )
    )


def _require_git() -> None:
    if "git" in register_tools(required=("git",)):
        raise _CouldNotRun("git is not on the server's PATH")


def _govern_review(root: Path, arguments: Mapping[str, Any]) -> dict[str, Any]:
    return _review(root, arguments).payload()


def _govern_classify(root: Path, arguments: Mapping[str, Any]) -> dict[str, Any]:
    report = _review(root, arguments).payload()
    kept = (
        *("schema", "base", "head", "head_sha", "touched_paths", "integrity_flags"),
        *("tier", "merge_mode", "required_proofs", "satisfied_proofs"),
        *("missing_proofs", "escalation_reasons", "eligible_for_auto_merge"),
    )
    return {name: report[name] for name in kept} | {
        "verifier_backend": boundary_status()["backend"]
    }


def _govern_merge_check(root: Path, arguments: Mapping[str, Any]) -> dict[str, Any]:
    _require_git()
    return evaluate_standing_merge(
        root,
        arguments.get("base", "main"),
        arguments.get("head", "HEAD"),
        _config(root),
        satisfied_proofs=tuple(arguments.get("satisfied", ())),
        ci_passed=arguments.get("ci_passed", False),
    ).payload()


def _govern_verify_receipt(root: Path, arguments: Mapping[str, Any]) -> dict[str, Any]:
    from kew.cli.govern import verify_receipt

    artifacts_dir = arguments.get("artifacts_dir")
    verdict = verify_receipt(
        root,
        root / arguments["receipt_path"],
        tree_sha=arguments.get("tree_sha"),
        artifacts_dir=None if artifacts_dir is None else root / artifacts_dir,
        pubkey_hex=arguments.get("pubkey_hex"),
        key_id=arguments.get("key_id"),
    )
    return verdict.model_dump(mode="json")


def _doctor_standalone(root: Path, arguments: Mapping[str, Any]) -> dict[str, Any]:
    from kew.cli.doctor import run_checks

    return readiness_report(run_checks(_config(root), standalone=True))


def _boundary_status(root: Path, arguments: Mapping[str, Any]) -> dict[str, Any]:
    return boundary_status()


def _shadow_report(root: Path, arguments: Mapping[str, Any]) -> dict[str, Any]:
    days = arguments.get("days", 30)
    now = datetime.now(UTC)
    observations = load_shadow_observations(
        shadow_journal_path(_config(root).logging.dir),
        since=now - timedelta(days=days),
    )
    report = compute_shadow_report(observations, kind=arguments.get("kind"))
    return shadow_report_to_dict(report, days=days, now=now)


_HEX64 = "^[0-9a-f]{64}$"
_REPO_DIR = {
    "type": "string",
    "minLength": 1,
    "default": ".",
    "description": (
        "Repository to read. A relative path resolves against the server's --repo-dir."
    ),
}
_RANGE: dict[str, Mapping[str, Any]] = {
    "base": {
        "type": "string",
        "minLength": 1,
        "default": "main",
        "description": "Base git ref; the range starts at its merge base with head.",
    },
    "head": {
        "type": "string",
        "minLength": 1,
        "default": "HEAD",
        "description": "Candidate git ref.",
    },
    "repo_dir": _REPO_DIR,
    "satisfied": {
        "type": "array",
        "items": {"type": "string", "minLength": 1},
        "default": [],
        "description": (
            "Names of proofs already verified for this head. Taken as given, "
            "never checked."
        ),
    },
}

_TOOLS = {
    tool.name: tool
    for tool in (
        _Tool(
            "kew_govern_review",
            "Review the commits head adds since its merge base with base, offline "
            "and without a model: verdict, findings, integrity flags, risk tier and "
            "missing proofs. Always a shadow review, and never recorded.",
            _govern_review,
            _RANGE,
        ),
        _Tool(
            "kew_govern_classify",
            "Classify the risk tier of base...head, with its integrity flags and "
            "whether its proof bundle is eligible for auto-merge.",
            _govern_classify,
            _RANGE,
        ),
        _Tool(
            "kew_govern_merge_check",
            "Decide whether base...head may merge unattended under the repository's "
            "standing rule, with every reason it may not. Merges and records nothing.",
            _govern_merge_check,
            _RANGE
            | {
                "ci_passed": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Whether required CI passed on head. Taken as given, "
                        "never checked."
                    ),
                }
            },
        ),
        _Tool(
            "kew_govern_verify_receipt",
            "Verify a proof-receipt/0.1 file offline, against pubkey_hex when given "
            "and the repository's [verify.proof_gate] otherwise. With pubkey_hex the "
            "tree and artifacts are checked only when tree_sha and artifacts_dir are "
            "given.",
            _govern_verify_receipt,
            {
                "receipt_path": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Receipt JSON file. A relative path resolves against repo_dir."
                    ),
                },
                "repo_dir": _REPO_DIR,
                "tree_sha": {
                    "type": "string",
                    "pattern": _HEX64,
                    "description": "Expected tree SHA-256.",
                },
                "artifacts_dir": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Directory the receipt's artifacts are checked under. A "
                        "relative path resolves against repo_dir."
                    ),
                },
                "pubkey_hex": {
                    "type": "string",
                    "pattern": "^[0-9a-fA-F]{64}$",
                    "description": "Ed25519 public key to verify the signature with.",
                },
                "key_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "verifier_key_id pubkey_hex belongs to. Defaults to the one "
                        "the receipt names; refused without pubkey_hex."
                    ),
                },
            },
            ("receipt_path",),
        ),
        _Tool(
            "kew_doctor_standalone",
            "Run the kew doctor checks that standalone governance needs and return "
            "the readiness report.",
            _doctor_standalone,
            {"repo_dir": _REPO_DIR},
        ),
        _Tool(
            "kew_boundary_status",
            "Report whether kew verifies signatures with the native kew-boundary "
            "binary or the Python fallback.",
            _boundary_status,
        ),
        _Tool(
            "kew_shadow_report",
            "Summarize the shadow observations recorded in the server's repository "
            "and whether they support promotion.",
            _shadow_report,
            {
                "kind": {
                    "type": "string",
                    "enum": sorted(VALID_SHADOW_KINDS),
                    "description": "Only observations of this kind.",
                },
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3650,
                    "default": 30,
                    "description": "Reporting window in days.",
                },
            },
        ),
    )
}


def tool_definitions() -> list[dict[str, Any]]:
    """Every exposed tool as ``tools/list`` returns it, in a fixed order."""
    return [tool.definition() for tool in _TOOLS.values()]


def _usable_text(value: str) -> bool:
    try:
        return b"\0" not in value.encode("utf-8")
    except UnicodeEncodeError:
        return False


def _string_problem(value: str, schema: Mapping[str, Any]) -> str | None:
    if not _usable_text(value):
        return "must be valid Unicode without NUL"
    if len(value) < schema.get("minLength", 0):
        return "must not be empty"
    if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
        return f"must match {schema['pattern']}"
    if "enum" in schema and value not in schema["enum"]:
        return f"must be one of: {', '.join(schema['enum'])}"
    return None


def _value_problem(value: Any, schema: Mapping[str, Any]) -> str | None:
    """Why *value* breaks *schema*, or ``None`` when it does not."""
    expected = schema["type"]
    of_type: bool = type(value) is _JSON_TYPES[expected]
    if not of_type:
        return f"must be of type {expected}"
    if expected == "string":
        return _string_problem(value, schema)
    if expected == "integer" and not schema["minimum"] <= value <= schema["maximum"]:
        return f"must be between {schema['minimum']} and {schema['maximum']}"
    if expected == "array":
        problems = (_value_problem(item, schema["items"]) for item in value)
        return next((f"items {found}" for found in problems if found), None)
    return None


def _check_arguments(tool: _Tool, arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise _RpcError(INVALID_PARAMS, "arguments must be an object")
    for name in tool.required:
        if name not in arguments:
            raise _RpcError(INVALID_PARAMS, f"{tool.name} requires {name}")
    for name, value in arguments.items():
        if name not in tool.properties:
            raise _RpcError(INVALID_PARAMS, f"{tool.name} has no argument {name!r}")
        problem = _value_problem(value, tool.properties[name])
        if problem is not None:
            raise _RpcError(INVALID_PARAMS, f"{name} {problem}")
    return arguments


@contextlib.contextmanager
def _selected_project(directory: Path) -> Iterator[None]:
    """Resolve kew's configuration from *directory*, never the server's cwd."""
    previous = os.environ.get("KEW_PROJECT")
    os.environ["KEW_PROJECT"] = str(directory)
    try:
        yield
    finally:
        if previous is None:
            del os.environ["KEW_PROJECT"]
        else:
            os.environ["KEW_PROJECT"] = previous


def _run_tool(
    tool: _Tool, base_dir: Path, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    from kew.cli.govern import own_config_path

    root = (base_dir / arguments.get("repo_dir", ".")).resolve()
    if not root.is_dir():
        raise _CouldNotRun(f"{root} is not a directory")
    with _selected_project(own_config_path(root).parent):
        return tool.call(root, arguments)


def _tool_result(
    document: dict[str, Any], *, text: str, failed: bool
) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": document,
        "isError": failed,
    }


def _call_tool(params: Mapping[str, Any], base_dir: Path) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str):
        raise _RpcError(INVALID_PARAMS, "name must be a string")
    tool = _TOOLS.get(name)
    if tool is None:
        raise _RpcError(INVALID_PARAMS, f"Unknown tool: {name!r}")
    arguments = _check_arguments(tool, params.get("arguments", {}))
    try:
        document = _run_tool(tool, base_dir, arguments)
    except _TOOL_FAILURES as exc:
        reason = str(exc) or type(exc).__name__
        return _tool_result({"error": reason}, text=reason, failed=True)
    except SystemExit as exc:
        reason = f"the check exited with status {exc.code}; see the server's stderr"
        return _tool_result({"error": reason}, text=reason, failed=True)
    return _tool_result(document, text=_encode(document), failed=False)


def _initialize(params: Mapping[str, Any], base_dir: Path) -> dict[str, Any]:
    """Agree on the client's protocol version, or offer the newest one here."""
    requested = params.get("protocolVersion")
    if not isinstance(requested, str):
        raise _RpcError(INVALID_PARAMS, "protocolVersion must be a string")
    agreed = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
    return {
        "protocolVersion": agreed,
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "kew", "version": __version__},
    }


def _ping(params: Mapping[str, Any], base_dir: Path) -> dict[str, Any]:
    return {}


def _list_tools(params: Mapping[str, Any], base_dir: Path) -> dict[str, Any]:
    if params.get("cursor") is not None:
        raise _RpcError(INVALID_PARAMS, "tools/list has a single page; drop cursor")
    return {"tools": tool_definitions()}


_METHODS: dict[str, Callable[[Mapping[str, Any], Path], dict[str, Any]]] = {
    "initialize": _initialize,
    "ping": _ping,
    "tools/list": _list_tools,
    "tools/call": _call_tool,
}


def _encode(value: Any) -> str:
    """One line of strict JSON.

    A lone surrogate, which a non-UTF-8 path decodes to, becomes the literal
    text of its escape: strict JSON parsers reject it otherwise.
    """
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    return _LONE_SURROGATE.sub(lambda found: f"\\\\u{ord(found[0]):04x}", text)


def _error_frame(request_id: str | int | None, code: int, message: str) -> str:
    return _encode(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }
    )


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _parse(line: str) -> Any:
    try:
        size = len(line.encode("utf-8"))
        if size <= MAX_LINE_BYTES:
            return json.loads(line, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        raise _RpcError(PARSE_ERROR, "Parse error") from None
    raise _oversized()


def _oversized() -> _RpcError:
    return _RpcError(INVALID_REQUEST, f"Message exceeds {MAX_LINE_BYTES} bytes")


def _request_id(message: Any) -> str | int | None:
    """The id to answer under, or ``None`` when there is no usable one."""
    found = message.get("id") if isinstance(message, dict) else None
    usable = isinstance(found, str | int) and not isinstance(found, bool)
    return found if usable else None


def _check_envelope(message: Any, request_id: str | int | None) -> None:
    if not isinstance(message, dict):
        raise _RpcError(INVALID_REQUEST, "A message must be one JSON object")
    if message.get("jsonrpc") != "2.0":
        raise _RpcError(INVALID_REQUEST, 'jsonrpc must be "2.0"')
    if not isinstance(message.get("method"), str):
        raise _RpcError(INVALID_REQUEST, "method must be a string")
    if "id" in message and request_id is None:
        raise _RpcError(INVALID_REQUEST, "id must be a string or an integer")


def _answer(message: Mapping[str, Any], base_dir: Path) -> dict[str, Any]:
    method = _METHODS.get(message["method"])
    if method is None:
        raise _RpcError(METHOD_NOT_FOUND, f"Method not found: {message['method']}")
    params = message.get("params", {})
    if not isinstance(params, dict):
        raise _RpcError(INVALID_PARAMS, "params must be an object")
    return method(params, base_dir)


def handle_line(line: str, base_dir: Path) -> str | None:
    """The reply to one message, or ``None`` for a notification.

    A notification is never acted on, whatever method it names. *base_dir* is
    what a relative ``repo_dir`` resolves against.
    """
    request_id: str | int | None = None
    try:
        message = _parse(line)
        request_id = _request_id(message)
        _check_envelope(message, request_id)
        if "id" not in message:
            return None
        result = _answer(message, base_dir)
        return _encode({"jsonrpc": "2.0", "id": request_id, "result": result})
    except _RpcError as exc:
        return _error_frame(request_id, exc.code, str(exc))
    except Exception:  # noqa: BLE001 - one broken request must not end the session
        _logger.exception("kew mcp: internal error")
        return _error_frame(request_id, INTERNAL_ERROR, "Internal error")


def _reply(line: str, stdin: TextIO, base_dir: Path) -> str | None:
    """Answer one bounded read, dropping the rest of a line that is too long."""
    if len(line) <= MAX_LINE_BYTES or line.endswith("\n"):
        return handle_line(line.removesuffix("\n"), base_dir)
    while line and not line.endswith("\n"):
        line = stdin.readline(MAX_LINE_BYTES)
    refusal = _oversized()
    return _error_frame(None, refusal.code, str(refusal))


def _serve(base_dir: Path, stdin: TextIO, stdout: TextIO) -> None:
    with contextlib.redirect_stdout(sys.stderr):
        while line := stdin.readline(MAX_LINE_BYTES + 1):
            if not line.strip(" \t\r\n"):
                continue
            reply = _reply(line, stdin, base_dir)
            if reply is not None:
                stdout.write(reply + "\n")
                stdout.flush()


@contextlib.contextmanager
def _process_streams() -> Iterator[tuple[TextIO, TextIO]]:
    """This process's stdin and stdout, taken away from everything else in it.

    For the rest of the process descriptor 0 reads as empty and descriptor 1 is
    stderr, so no library or child process can consume a message or print into
    the protocol.
    """
    sys.stdout.flush()
    requests, replies = os.dup(0), os.dup(1)
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    os.close(empty)
    os.dup2(2, 1)
    with (
        open(
            requests, encoding="utf-8", errors="surrogateescape", newline="\n"
        ) as stdin,
        open(replies, "w", encoding="utf-8", newline="\n") as stdout,
    ):
        yield stdin, stdout


def serve_stdio(
    repo_dir: Path, stdin: TextIO | None = None, stdout: TextIO | None = None
) -> None:
    """Answer messages until *stdin* ends or the client stops reading.

    Without both streams the process's own are used, and stay reserved for the
    protocol afterwards. Only JSON-RPC messages are written to *stdout*.
    """
    base_dir = repo_dir.resolve()
    with contextlib.suppress(BrokenPipeError):
        if stdin is not None and stdout is not None:
            _serve(base_dir, stdin, stdout)
            return
        with _process_streams() as (requests, replies):
            _serve(base_dir, requests, replies)
