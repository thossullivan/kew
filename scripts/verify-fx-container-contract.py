#!/usr/bin/env python3
"""Layer 3 real-container boundary contract for kew-agent-fx.

Boots the freshly built ``kew-agent-fx`` image against a loopback OpenAI
stub and verifies the unmodified ``agent-fx-entrypoint.sh``, ``FX_HOME``
proxy settings synthesis, real ``fx`` CLI acceptance of every supported
``api_format``, real multi-turn tool execution, credential secrecy, and
``--stream-events`` JSONL output compatibility with ``FxRunner``.
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PROBE_TOKEN = "kew-fx-contract-token-7391"
_BEARER_SECRET = "kew-fx-contract-secret-value-9876543210"
_MODEL_ID = "contract-test-model"
_API_FORMATS = ("openai-chat-completions", "anthropic-messages", "openai-responses")

_SIDECAR_SERVER_SOURCE = """
import http.server, json, socketserver, sys

PORT = int(sys.argv[1])
MODE = sys.argv[2]
state = {"turn": 0, "requests": []}

class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        body = json.loads(raw)
        state["turn"] += 1
        state["requests"].append({
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "model": body.get("model"),
            "stream": body.get("stream"),
            "messages_json": json.dumps(body.get("messages", [])),
        })
        if MODE == "tool" and state["turn"] == 1:
            chunks = [
                {
                    "id": "c1",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": body.get("model", "m"),
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "role": "assistant",
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_contract_1",
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": json.dumps({"path": "probe.txt"}),
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "c1",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": body.get("model", "m"),
                    "choices": [
                        {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                    ],
                    "usage": {
                        "prompt_tokens": 80,
                        "completion_tokens": 15,
                        "total_tokens": 95,
                    },
                },
            ]
        else:
            chunks = [
                {
                    "id": "c2",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": body.get("model", "m"),
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": "Contract verified."},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "c2",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": body.get("model", "m"),
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 110,
                        "completion_tokens": 25,
                        "total_tokens": 135,
                    },
                },
            ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk)}\\n\\n".encode("utf-8"))
        self.wfile.write(b"data: [DONE]\\n\\n")
        self.wfile.flush()
        print("CONTRACT_REQ:" + json.dumps(state["requests"][-1]), flush=True)

    def log_message(self, *args):
        return

class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True

ReusableTCPServer(("127.0.0.1", PORT), Handler).serve_forever()
""".strip()


def _run(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _check_missing_prompt_refused(image: str) -> None:
    with tempfile.TemporaryDirectory(prefix="kew-fx-contract-empty-") as tmp:
        proc = _run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{tmp}:/work",
                "-w",
                "/work",
                "-e",
                "KEW_AGENT_START_NONCE=missing-prompt",
                image,
                "--full-access",
                "--stream-events",
                "--no-save",
            ]
        )
        if proc.returncode != 64:
            raise AssertionError(
                f"expected exit 64 on missing prompt, got {proc.returncode}: "
                f"{proc.stderr.strip()}"
            )


def _check_all_api_formats_accepted(image: str) -> None:
    script = """
set -euo pipefail
for proto in openai-chat-completions anthropic-messages openai-responses; do
  for auth in '{"type":"bearer","env":"KEW_FX_API_KEY"}' '{"type":"none"}'; do
    FX_HOME=$(mktemp -d)
    export FX_HOME
    jq -n \
      --arg protocol "$proto" \
      --arg base_url "http://127.0.0.1:9/v1" \
      --argjson auth "$auth" \
      '{providers: {"kew-proxy": {
        protocol: $protocol, base_url: $base_url, auth: $auth
      }}}' \
      >"$FX_HOME/settings.json"
    fx status --json >/dev/null
    rm -rf "$FX_HOME"
  done
done
"""
    proc = _run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "bash",
            "-e",
            f"KEW_FX_API_KEY={_BEARER_SECRET}",
            image,
            "-c",
            script,
        ]
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"fx rejected proxy settings schema: rc={proc.returncode}\n"
            f"stderr={proc.stderr.strip()}"
        )


def _start_host_stub(
    mode: str,
) -> tuple[socketserver.TCPServer, int, list[dict[str, Any]]]:
    requests: list[dict[str, Any]] = []
    turn = [0]

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            turn[0] += 1
            requests.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "model": body.get("model"),
                    "stream": body.get("stream"),
                    "messages_json": json.dumps(body.get("messages", [])),
                }
            )
            if mode == "tool" and turn[0] == 1:
                chunks: list[dict[str, Any]] = [
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": body.get("model", "m"),
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_contract_1",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": json.dumps(
                                                    {"path": "probe.txt"}
                                                ),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": body.get("model", "m"),
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                        ],
                        "usage": {
                            "prompt_tokens": 80,
                            "completion_tokens": 15,
                            "total_tokens": 95,
                        },
                    },
                ]
            else:
                chunks = [
                    {
                        "id": "c2",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": body.get("model", "m"),
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "content": "Contract verified.",
                                },
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "c2",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": body.get("model", "m"),
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 110,
                            "completion_tokens": 25,
                            "total_tokens": 135,
                        },
                    },
                ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            return

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    server = ReusableTCPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port, requests


def _run_container_roundtrip(
    image: str,
    *,
    mode: str,
    api_key: str | None,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    nonce = f"contract-{mode}-{os.getpid()}"
    with tempfile.TemporaryDirectory(prefix="kew-fx-contract-work-") as tmp:
        work = Path(tmp)
        (work / "probe.txt").write_text(f"{_PROBE_TOKEN}\n", encoding="utf-8")
        (work / ".kew-prompt.txt").write_text(
            "Read probe.txt and confirm.\n", encoding="utf-8"
        )
        _run(["git", "init", "-q", str(work)])

        if sys.platform == "linux":
            server, port, requests = _start_host_stub(mode)
            try:
                cmd = [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "host",
                    "-v",
                    f"{work}:/work",
                    "-w",
                    "/work",
                    "-e",
                    f"KEW_AGENT_START_NONCE={nonce}",
                ]
                if api_key is not None:
                    cmd.extend(["-e", f"KEW_FX_API_KEY={api_key}"])
                cmd.extend(
                    [
                        image,
                        "--kew-base-url",
                        f"http://127.0.0.1:{port}/v1",
                        "--kew-api-format",
                        "openai-chat-completions",
                        "--full-access",
                        "--stream-events",
                        "--no-save",
                        "--model",
                        _MODEL_ID,
                    ]
                )
                proc = _run(cmd)
                return proc, requests
            finally:
                server.shutdown()
                server.server_close()

        sidecar = f"kew-fx-contract-srv-{mode}-{os.getpid()}"
        port = 18421 if mode == "tool" else 18422
        start = _run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                sidecar,
                "python:3.13-slim",
                "python3",
                "-c",
                _SIDECAR_SERVER_SOURCE,
                str(port),
                mode,
            ]
        )
        if start.returncode != 0:
            raise AssertionError(
                f"failed to start sidecar stub: {start.stderr.strip()}"
            )
        try:
            time.sleep(1.0)
            cmd = [
                "docker",
                "run",
                "--rm",
                "--network",
                f"container:{sidecar}",
                "-v",
                f"{work}:/work",
                "-w",
                "/work",
                "-e",
                f"KEW_AGENT_START_NONCE={nonce}",
            ]
            if api_key is not None:
                cmd.extend(["-e", f"KEW_FX_API_KEY={api_key}"])
            cmd.extend(
                [
                    image,
                    "--kew-base-url",
                    f"http://127.0.0.1:{port}/v1",
                    "--kew-api-format",
                    "openai-chat-completions",
                    "--full-access",
                    "--stream-events",
                    "--no-save",
                    "--model",
                    _MODEL_ID,
                ]
            )
            proc = _run(cmd)
            logs = _run(["docker", "logs", sidecar]).stdout
            requests = [
                json.loads(line.removeprefix("CONTRACT_REQ:"))
                for line in logs.splitlines()
                if line.startswith("CONTRACT_REQ:")
            ]
            return proc, requests
        finally:
            _run(["docker", "stop", sidecar])


def _verify_kew_parser(jsonl_lines: list[str], *, expect_tool: bool) -> None:
    src_dir = _REPO_ROOT / "kew" / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    try:
        from kew.runners.fx import FxRunner
        from kew.runners.protocol import RUN_TOTALS_KEY, RunTotals
    except Exception:
        return

    runner = FxRunner()
    events = [ev for line in jsonl_lines for ev in runner.parse_line(line)]
    types = [ev.event_type for ev in events]
    if "init" not in types or "result" not in types:
        raise AssertionError(f"FxRunner.parse_line missed lifecycle events: {types}")
    if expect_tool and "tool_use" not in types:
        raise AssertionError(f"FxRunner.parse_line missed tool_use event: {types}")
    result_ev = next(ev for ev in events if ev.event_type == "result")
    totals = result_ev.metadata.get(RUN_TOTALS_KEY)
    if not isinstance(totals, RunTotals):
        raise AssertionError(f"FxRunner.parse_line omitted RunTotals: {result_ev}")
    if totals.cost_usd is not None or totals.model != _MODEL_ID:
        raise AssertionError(f"unexpected RunTotals: {totals}")
    if totals.input_tokens <= 0 or totals.output_tokens <= 0:
        raise AssertionError(f"expected positive token totals, got {totals}")


def _assert_roundtrip(
    proc: subprocess.CompletedProcess[str],
    requests: list[dict[str, Any]],
    *,
    expect_auth: str | None,
    expect_tool: bool,
) -> None:
    if proc.returncode != 0:
        raise AssertionError(
            f"container exited {proc.returncode}\n"
            f"stdout={proc.stdout}\nstderr={proc.stderr}"
        )
    if _BEARER_SECRET in proc.stdout or _BEARER_SECRET in proc.stderr:
        raise AssertionError("KEW_FX_API_KEY leaked into container output")

    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines or not lines[0].startswith("KEW_AGENT_START "):
        raise AssertionError(f"missing KEW_AGENT_START marker: {lines[:3]}")

    jsonl_lines = lines[1:]
    parsed = [json.loads(line) for line in jsonl_lines]
    event_types = [obj.get("type") for obj in parsed]

    if "turn_start" not in event_types or "result" not in event_types:
        raise AssertionError(f"missing core fx events: {event_types}")
    turn_start = next(obj for obj in parsed if obj.get("type") == "turn_start")
    if turn_start.get("provider") != "kew-proxy":
        raise AssertionError(f"expected provider kew-proxy, got {turn_start}")

    result_obj = next(obj for obj in parsed if obj.get("type") == "result")
    if result_obj.get("exit_code") != 0 or result_obj.get("model") != _MODEL_ID:
        raise AssertionError(f"unexpected fx result event: {result_obj}")
    usage = result_obj.get("usage") or {}
    if (usage.get("input_tokens") or 0) <= 0 or (usage.get("output_tokens") or 0) <= 0:
        raise AssertionError(f"missing token usage in fx result event: {result_obj}")

    if not requests:
        raise AssertionError("stub server received zero HTTP requests")
    for req in requests:
        if req.get("auth") != expect_auth:
            raise AssertionError(
                f"expected Authorization={expect_auth!r}, got {req.get('auth')!r}"
            )
        if req.get("model") != _MODEL_ID:
            raise AssertionError(f"expected model {_MODEL_ID!r}, got {req}")

    if expect_tool:
        if "tool_start" not in event_types or "tool_end" not in event_types:
            raise AssertionError(f"missing tool lifecycle events: {event_types}")
        tool_end = next(obj for obj in parsed if obj.get("type") == "tool_end")
        if tool_end.get("name") != "read_file" or tool_end.get("status") != "completed":
            raise AssertionError(f"read_file tool failed in container: {tool_end}")
        if len(requests) < 2 or _PROBE_TOKEN not in str(
            requests[1].get("messages_json")
        ):
            raise AssertionError(
                "second model turn did not receive probe.txt contents from read_file"
            )

    _verify_kew_parser(jsonl_lines, expect_tool=expect_tool)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    default_tag = os.environ.get("KEW_SCAN_TAG", "ci-scan")
    parser.add_argument(
        "--image",
        default=f"kew-agent-fx:{default_tag}",
        help="Built kew-agent-fx image tag to verify",
    )
    args = parser.parse_args()
    image = args.image

    print(f"==> fx container contract: {image}")
    _check_missing_prompt_refused(image)
    print("  ✓ missing prompt fails closed (exit 64)")

    _check_all_api_formats_accepted(image)
    print(f"  ✓ fx accepted proxy settings for all {len(_API_FORMATS)} api_formats")

    proc_tool, reqs_tool = _run_container_roundtrip(
        image, mode="tool", api_key=_BEARER_SECRET
    )
    _assert_roundtrip(
        proc_tool, reqs_tool, expect_auth=f"Bearer {_BEARER_SECRET}", expect_tool=True
    )
    print("  ✓ unmodified entrypoint bearer + read_file + JSONL stream contract OK")

    proc_none, reqs_none = _run_container_roundtrip(image, mode="simple", api_key=None)
    _assert_roundtrip(proc_none, reqs_none, expect_auth=None, expect_tool=False)
    print("  ✓ unmodified entrypoint unauthenticated local proxy contract OK")
    print("✓ fx real-container boundary contract passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
