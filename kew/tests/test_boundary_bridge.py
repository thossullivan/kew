"""Boundary tests for the optional Python bridge to ``kew-boundary``."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kew._boundary import (
    tree_hash_via_boundary,
    verify_audit_chain_via_boundary,
    verify_ed25519_via_boundary,
    verify_receipt_via_boundary,
)
from kew.audit_chain import CHAIN_FORMAT_LEGACY, GENESIS_PREV, ChainRow
from kew.subprocess_utils import TOOL_PATHS


def _install_fake_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    shim = tmp_path / "kew-boundary"
    shim.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setitem(TOOL_PATHS, "kew-boundary", str(shim))


def test_refresh_uses_boundary_rows_once_per_model_and_matches_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kew.model_refresh import refresh_catalog

    _install_fake_boundary(
        tmp_path,
        monkeypatch,
        """
import json, sys
if sys.argv[1] != "eval-eol-feed":
    sys.exit(2)
model = json.load(sys.stdin)["models"][0]
print(json.dumps([
    dict(id=name, provider="anthropic", status="watch", shutdown=None,
         replacement=None, date_precision=None, evidence=[])
    for name in sorted([model["id"], *model["aliases"]])
]))
""",
    )
    feed = tmp_path / "feed.json"
    feed.write_text(
        json.dumps(
            {
                "spec": "model-eol/0.1",
                "publisher": "Anthropic",
                "generated": "2025-01-01T00:00:00Z",
                "models": [{"id": "new", "aliases": ["claude-sonnet-5", "extra"]}],
            }
        ),
        encoding="utf-8",
    )
    catalog = Path(__file__).parent / "fixtures/model_catalog/catalog.json"
    result = refresh_catalog(
        json.loads(catalog.read_text(encoding="utf-8")),
        eol_feeds=[str(feed)],
        include_openrouter=False,
    )
    assert result.payload["models"][0]["lifecycle"]["status"] == "watch"
    assert result.new_ids == []


@pytest.mark.parametrize("body", ["raise SystemExit(2)", "print('bad')", "print('[]')"])
def test_unexpected_feed_boundary_results_warn_and_use_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    body: str,
) -> None:
    from kew.model_eol_feed import parse_and_evaluate_feed

    _install_fake_boundary(tmp_path, monkeypatch, body)
    rows = parse_and_evaluate_feed(
        {
            "spec": "model-eol/0.1",
            "publisher": "Example",
            "generated": "2024-01-01T00:00:00Z",
            "models": [{"id": "m", "shutdown": "2024-01-03"}],
        },
        now_utc=datetime(2024, 1, 1, tzinfo=UTC),
        days=1,
    )
    assert [row.status for row in rows] == ["scheduled"]
    assert "eval-eol-feed" in caplog.text


def test_boundary_feed_rejection_is_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kew.model_eol_feed import FeedError, parse_and_evaluate_feed

    _install_fake_boundary(
        tmp_path, monkeypatch, 'import sys\nsys.exit("invalid feed from boundary")'
    )
    with pytest.raises(FeedError, match="invalid feed from boundary"):
        parse_and_evaluate_feed(
            {
                "spec": "model-eol/0.1",
                "publisher": "Example",
                "generated": "2024-01-01T00:00:00Z",
                "models": [],
            }
        )


def test_boundary_bridge_returns_none_when_binary_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delitem(TOOL_PATHS, "kew-boundary", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert verify_ed25519_via_boundary(b"\x01" * 32, b"msg", b"\x02" * 64) is None
    assert verify_receipt_via_boundary("proof", b"{}", "00" * 32) is None
    assert verify_audit_chain_via_boundary([]) is None
    assert tree_hash_via_boundary(tmp_path) is None


def test_boundary_bridge_roundtrips_ed25519_receipt_chain_and_tree_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = """
import json, sys
cmd = sys.argv[1]
if cmd == "verify-ed25519":
    msg = sys.stdin.buffer.read()
    sys.exit(0 if msg == b"valid" else 1)
if cmd == "verify-receipt":
    out = {
        "ok": True,
        "spec": "proof-receipt/0.1",
        "verifier_key_id": "k1",
        "canonical_sha256": "a" * 64,
        "error": None,
    }
    print(json.dumps(out))
    sys.exit(0)
if cmd == "verify-audit-chain":
    rows = json.loads(sys.stdin.read())
    out = {
        "ok": True,
        "broken_at_id": None,
        "head_hash": "b" * 64,
        "count": len(rows),
    }
    print(json.dumps(out))
    sys.exit(0)
if cmd == "tree-hash":
    print("c" * 64)
    sys.exit(0)
sys.exit(2)
"""
    _install_fake_boundary(tmp_path, monkeypatch, script)

    assert verify_ed25519_via_boundary(b"\x01" * 32, b"valid", b"\x02" * 64) is True
    assert verify_ed25519_via_boundary(b"\x01" * 32, b"tampered", b"\x02" * 64) is False
    assert verify_ed25519_via_boundary(b"short", b"valid", b"\x02" * 64) is False

    receipt_res = verify_receipt_via_boundary(
        "proof", json.dumps({"spec": "proof-receipt/0.1"}).encode(), "00" * 32
    )
    assert receipt_res is not None
    assert receipt_res["ok"] is True

    row = ChainRow(
        id=1,
        timestamp="2026-12-22T00:00:00+00:00",
        event="dispatch.start",
        run_id="r1",
        issue_num=1,
        repo="o/r",
        actor_type="host",
        actor_id="kew",
        endpoint=None,
        policy_hash=None,
        payload=None,
        prev_hash=GENESIS_PREV,
        chain_format=CHAIN_FORMAT_LEGACY,
    )
    chain_res = verify_audit_chain_via_boundary([row])
    assert chain_res == {
        "ok": True,
        "broken_at_id": None,
        "head_hash": "b" * 64,
        "count": 1,
    }

    assert tree_hash_via_boundary(tmp_path) == "c" * 64


def test_ed25519_tree_hash_and_audit_chain_prefer_boundary_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kew._boundary import boundary_status, verify_audit_chain_preferred
    from kew._ed25519 import verify_ed25519
    from kew.security_gate import compute_git_tree_sha256

    calls_log = tmp_path / "calls.log"
    script = f"""
import json, pathlib, sys
log = pathlib.Path({str(calls_log)!r})
cmd = sys.argv[1]
with log.open("a", encoding="utf-8") as fh:
    fh.write(cmd + "\\n")
if cmd == "--version":
    print("kew-boundary 0.1.0")
    sys.exit(0)
if cmd == "verify-ed25519":
    sys.exit(0 if sys.stdin.buffer.read() == b"rust-path" else 1)
if cmd == "tree-hash":
    print("d" * 64)
    sys.exit(0)
if cmd == "verify-audit-chain":
    rows = json.loads(sys.stdin.read())
    print(json.dumps({{
        "ok": True,
        "broken_at_id": None,
        "head_hash": "e" * 64,
        "count": len(rows),
    }}))
    sys.exit(0)
sys.exit(2)
"""
    _install_fake_boundary(tmp_path, monkeypatch, script)

    status = boundary_status()
    assert status["backend"] == "rust"
    assert status["version"] == "kew-boundary 0.1.0"

    assert verify_ed25519(b"\x01" * 32, b"rust-path", b"\x02" * 64) is True
    assert compute_git_tree_sha256(tmp_path) == "d" * 64

    row = ChainRow(
        id=1,
        timestamp="2026-12-22T00:00:00+00:00",
        event="dispatch.start",
        run_id="r1",
        issue_num=1,
        repo="o/r",
        actor_type="host",
        actor_id="kew",
        endpoint=None,
        policy_hash=None,
        payload=None,
        prev_hash=GENESIS_PREV,
        chain_format=CHAIN_FORMAT_LEGACY,
    )
    chain_res = verify_audit_chain_preferred([row])
    assert chain_res.ok is True
    assert chain_res.head_hash == "e" * 64
    assert calls_log.read_text(encoding="utf-8").splitlines() == [
        "--version",
        "verify-ed25519",
        "tree-hash",
        "verify-audit-chain",
    ]

    monkeypatch.delitem(TOOL_PATHS, "kew-boundary", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    fallback_status = boundary_status()
    assert fallback_status["backend"] == "python"
    assert fallback_status["path"] is None
    assert verify_ed25519(b"\x01" * 32, b"rust-path", b"\x02" * 64) is False
    fallback_chain = verify_audit_chain_preferred([row])
    assert fallback_chain.ok is True
    assert fallback_chain.head_hash != "e" * 64
