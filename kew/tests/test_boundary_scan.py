"""Exercise the publication scanner with real byte streams and optional Rust."""

from __future__ import annotations

import base64
import json
import os
import shutil
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kew import _boundary, publication_scan
from kew.subprocess_utils import TOOL_PATHS, run_bytes


@settings(max_examples=35, deadline=None)
@given(
    suffix=st.text(max_size=18),
    prefix=st.binary(max_size=2),
    payload=st.binary(max_size=24),
)
def test_encoded_binary_hits_match_python_without_exposing_credentials(
    suffix: str, prefix: bytes, payload: bytes
) -> None:
    value = "private fixture +/?🔑" + suffix
    raw = value.encode()
    wrapped = prefix + raw + payload
    forms = [
        raw,
        raw.hex().swapcase().encode(),
        quote(value, safe="").encode(),
        quote_plus(value, safe="").encode(),
        base64.b64encode(wrapped),
        "\v".join(base64.urlsafe_b64encode(wrapped).decode()).encode().rstrip(b"="),
    ]
    shape = b"sk-or-v1-" + b"z" * 17
    content = b"\xff\0".join([*forms, shape, shape])
    values = [("held", value), ("other", value), ("short", "private")]
    objects = [("blob", content), ("tree", content), ("commit", content)]
    expected = publication_scan._Tally()
    needles = publication_scan._needles(values)
    for i, (kind, data) in enumerate(objects):
        expected.scan(str(i), kind, data, needles)
    expected.settle_shapes(lambda oid, text: False, float("inf"))
    binary = os.environ.get("KEW_BOUNDARY_BIN")
    with pytest.MonkeyPatch.context() as patch:
        if binary:
            patch.setitem(TOOL_PATHS, "kew-boundary", binary)
            request = json.dumps(
                {
                    "values": [{"name": value, "value": value}],
                    "objects": [
                        {
                            "object_type": "blob",
                            "content_b64": base64.b64encode(content).decode(),
                        }
                    ],
                }
            ).encode()
            proc = run_bytes(["kew-boundary", "scan-bytes"], stdin=request, env={})
            assert proc.returncode == 0
            assert proc.stderr == b""
            assert b"private" not in proc.stdout
            assert b"zzzzzz" not in proc.stdout
            assert all(form not in proc.stdout for form in forms)
            assert _boundary.scan_bytes_via_boundary(values, objects) is not None
        scanner = publication_scan._Scanner(values, float("inf"))
        for i, (kind, data) in enumerate(objects):
            scanner.visit(str(i), kind, data)
        tally = scanner.finish()
        tally.settle_shapes(lambda oid, text: False, float("inf"))
        actual = tally.result(1)
    assert actual == expected.result(1)
    assert "private" not in json.dumps(actual.payload())


def test_absent_boundary_scans_each_object_in_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(TOOL_PATHS, "kew-boundary", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    secret = "example synthetic secret"
    values = [("held", secret)]
    assert (
        _boundary.scan_bytes_via_boundary(values, [("blob", secret.encode())]) is None
    )
    scanner = publication_scan._Scanner(values, float("inf"))
    scanner.visit("a", "blob", secret[:10].encode())
    scanner.visit("b", "blob", secret[10:].encode())
    scanner.visit("c", "commit", secret.encode())
    assert scanner.finish().result(2).matches == {"commit_value_raw": 1}


def test_failed_and_invalid_process_results_rescan_without_logging_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cat = shutil.which("cat")
    assert cat is not None
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(TOOL_PATHS, "kew-boundary", cat)
    value = "private fixture example"
    for response in (None, value, '{"objects":[],"overflow":null}'):
        if response is not None:
            (tmp_path / "scan-bytes").write_text(response)
        caplog.clear()
        scanner = publication_scan._Scanner([("held", value)], float("inf"))
        scanner.visit("a", "blob", value.encode())
        assert scanner.finish().result(1).matches == {"value_raw": 1}
        assert "scan-bytes" in caplog.text
        assert value not in caplog.text
