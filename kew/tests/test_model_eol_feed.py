"""Lifecycle feed behavior across the offline Python and boundary paths."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kew.model_eol_feed import (
    FeedError,
    feed_to_registry_rows,
    parse_and_evaluate_feed,
    parse_model_eol_feed,
)
from kew.model_eol_snapshot import RegistryError, load_registry
from kew.subprocess_utils import TOOL_PATHS


def test_offline_fallback_preserves_channel_evidence_and_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(TOOL_PATHS, "kew-boundary", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    now = datetime(2024, 2, 29, 12, tzinfo=UTC)
    payload = {
        "spec": "model-eol/0.1",
        "publisher": "Example",
        "generated": "2024-03-01T00:30:00+01:00",
        "models": [
            {
                "id": "new",
                "aliases": ["alias"],
                "shutdown": "2024-01-01",
                "distributions": [
                    {
                        "via": "channel",
                        "shutdown": "2024-03-02",
                        "source": "http://example.org/doc",
                    }
                ],
            }
        ],
    }
    with pytest.raises(FeedError, match="must be https"):
        parse_and_evaluate_feed(payload, now_utc=now, via="channel")
    rows = parse_and_evaluate_feed(
        payload, now_utc=now, days=1, via="channel", require_https_evidence=False
    )
    assert rows == feed_to_registry_rows(
        parse_model_eol_feed(payload),
        now_utc=now,
        days=1,
        via="channel",
        require_https_evidence=False,
    )
    assert [(r.id, r.status) for r in rows] == [
        ("alias", "scheduled"),
        ("new", "scheduled"),
    ]
    assert rows[0].evidence[0].checked_at == "2024-02-29"


def test_snapshot_feeds_enforce_the_generation_time_limit(tmp_path: Path) -> None:
    path = tmp_path / "feed.json"
    path.write_text(
        json.dumps(
            {
                "spec": "model-eol/0.1",
                "publisher": "Example",
                "generated": "9999-12-31T00:00:00Z",
                "models": [],
            }
        ),
        encoding="utf-8",
    )
    for source in (path, tmp_path):
        with pytest.raises(RegistryError, match="24h in the future"):
            load_registry(source)
