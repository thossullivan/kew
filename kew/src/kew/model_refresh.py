"""``kew models refresh``: merge fetched prices and lifecycle into the catalog.

Two sources feed the packaged model catalog (``models.json``):

- prices from the OpenRouter models API (``$/token`` strings, stored as
  ``$/MTok``);
- lifecycle from ``model-eol/0.1`` feeds (HTTPS feed URLs, SHA-256-verified
  ``model-eol/publication@0.1`` manifests, or local offline feed files and
  directories).

Fetched data is untrusted: it sets cost figures and routing facts. A source sets
only a row's price and lifecycle. It never sets an id, display name, runner,
routable flag, lane default or alias, and it never adds a row; an id a source
names that the catalog lacks is listed in the report for a person to add. Every
fetched value a refresh would use is checked before anything is written, and
any failure refuses the whole refresh with the row named.

A row whose ``price_source`` is ``first-party`` keeps its price; an OpenRouter
value that disagrees goes into the report only.

Nothing here runs at dispatch time. Governed cost reads the committed catalog,
so a dispatch is priced the same way on every machine.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from kew.model_catalog import CatalogError, parse_catalog
from kew.model_eol_feed import (
    EOL_FEED_SPEC as EOL_FEED_SPEC,
)
from kew.model_eol_feed import (
    EvaluatedLifecycle,
    FeedError,
    evaluate_feed_entry,
    parse_model_eol_feed,
)

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_PREFIX = "openrouter/"
EOL_PUBLICATION_SCHEMA = "model-eol/publication@0.1"
PRICE_CEILING_PER_MTOK = 1000.0
LARGE_CHANGE_RATIO = 2.0
_FETCH_TIMEOUT_SECONDS = 30
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_PRICE_FIELDS = (("input_per_mtok", "prompt"), ("output_per_mtok", "completion"))
_VERSION_DASH = re.compile(r"(?<=\d)-(?=\d)")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

Fetch = Callable[[str], Any]
FetchBytes = Callable[[str], bytes]


class RefreshError(ValueError):
    """Fetched data failed a check; nothing was written."""


def fetch_bytes(url: str) -> bytes:
    """GET *url* over HTTPS and return raw response bytes within size limits."""
    if not url.startswith("https://"):
        raise RefreshError(f"refusing non-https source URL: {url!r}")
    with urllib.request.urlopen(url, timeout=_FETCH_TIMEOUT_SECONDS) as resp:  # nosec B310
        if not str(resp.geturl()).startswith("https://"):
            raise RefreshError(f"{url!r} redirected off https to {resp.geturl()!r}")
        body: bytes = resp.read(_MAX_RESPONSE_BYTES + 1)
    if len(body) > _MAX_RESPONSE_BYTES:
        raise RefreshError(f"{url!r} answered more than {_MAX_RESPONSE_BYTES} bytes")
    return body


def fetch_json(url: str) -> Any:
    """GET *url* over HTTPS and decode its JSON body."""
    return json.loads(fetch_bytes(url))


@dataclass(frozen=True)
class Change:
    """One field a refresh changes (or would change) on one row."""

    model: str
    field: str
    old: str
    new: str
    source: str


@dataclass
class RefreshResult:
    """The merged catalog payload and everything the report lists."""

    payload: dict[str, Any]
    sources: list[str]
    price_changes: list[Change] = field(default_factory=list)
    lifecycle_changes: list[Change] = field(default_factory=list)
    disagreements: list[Change] = field(default_factory=list)
    new_ids: list[tuple[str, str]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.price_changes or self.lifecycle_changes)


def _openrouter_slugs(row: Mapping[str, Any]) -> tuple[str, ...]:
    """The OpenRouter model ids that may price one catalog row."""
    model_id = str(row["id"])
    if model_id.startswith(OPENROUTER_PREFIX):
        return (model_id.removeprefix(OPENROUTER_PREFIX),)
    base = f"{row['provider']}/{model_id}"
    dotted = f"{row['provider']}/{_VERSION_DASH.sub('.', model_id)}"
    return (base,) if dotted == base else (base, dotted)


def _openrouter_index(payload: Any) -> dict[str, Mapping[str, Any]]:
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, list):
        raise RefreshError(f"{OPENROUTER_MODELS_URL}: response has no 'data' array")
    return {
        item["id"]: item
        for item in data
        if isinstance(item, Mapping) and isinstance(item.get("id"), str)
    }


def _per_mtok(value: Any, model: str, name: str) -> float:
    """A fetched ``$/token`` price as ``$/MTok``, inside the bounds."""
    try:
        per_token = float(value) if isinstance(value, str | int | float) else math.nan
    except ValueError:
        per_token = math.nan
    if isinstance(value, bool) or not math.isfinite(per_token):
        raise RefreshError(f"row {model!r} field {name!r}: not a price: {value!r}")
    price = round(per_token * 1_000_000, 6)
    if not 0 < price < PRICE_CEILING_PER_MTOK:
        raise RefreshError(
            f"row {model!r} field {name!r}: ${price}/MTok is outside "
            f"(0, {PRICE_CEILING_PER_MTOK})"
        )
    return price


def _quote(item: Mapping[str, Any], model: str) -> dict[str, float]:
    pricing = item.get("pricing")
    if not isinstance(pricing, Mapping):
        raise RefreshError(f"row {model!r} field 'price': OpenRouter has no pricing")
    return {
        name: _per_mtok(pricing.get(key), model, f"price.{name}")
        for name, key in _PRICE_FIELDS
    }


def _check_ratio(model: str, name: str, old: float, new: float) -> str | None:
    if old <= 0:
        return None
    ratio = new / old
    if 1 / LARGE_CHANGE_RATIO <= ratio <= LARGE_CHANGE_RATIO:
        return None
    return (
        f"row {model!r} field 'price.{name}': ${old} -> ${new}/MTok is a "
        f"{ratio:.2f}x change; rerun with --accept-large-change after checking it"
    )


def _price_changes(
    row: Mapping[str, Any], quote: dict[str, float]
) -> list[tuple[str, float | None, float]]:
    """(field, old, new) for each price field the quote moves."""
    old_price = row["price"]
    moved = []
    for name, new in quote.items():
        old = None if old_price is None else float(old_price[name])
        if old != new:
            moved.append((name, old, new))
    return moved


def _apply_quote(
    row: dict[str, Any],
    quote: dict[str, float],
    result: RefreshResult,
    accept_large_change: bool,
) -> list[str]:
    model = str(row["id"])
    first_party = row["price_source"] == "first-party"
    changes: list[Change] = []
    errors: list[str] = []
    for name, old, new in _price_changes(row, quote):
        changes.append(
            Change(model, f"price.{name}", _num(old), _num(new), OPENROUTER_MODELS_URL)
        )
        problem = None if old is None else _check_ratio(model, name, old, new)
        if problem and not first_party and not accept_large_change:
            errors.append(problem)
    if first_party:
        result.disagreements += changes
    elif not errors:
        result.price_changes += changes
        old_price = row["price"]
        row["price"] = (
            {**quote, "tiers": []} if old_price is None else {**old_price, **quote}
        )
    return errors


def _openrouter_new_ids(
    rows: list[dict[str, Any]], unclaimed: set[str]
) -> list[tuple[str, str]]:
    """Unclaimed OpenRouter ids under a vendor the catalog already routes to."""
    vendors = {
        str(row["id"]).removeprefix(OPENROUTER_PREFIX).split("/")[0]
        for row in rows
        if str(row["id"]).startswith(OPENROUTER_PREFIX)
    }
    return [
        (f"{OPENROUTER_PREFIX}{slug}", OPENROUTER_MODELS_URL)
        for slug in sorted(unclaimed)
        if slug.split("/")[0] in vendors
    ]


def _merge_prices(
    rows: list[dict[str, Any]],
    index: Mapping[str, Mapping[str, Any]],
    result: RefreshResult,
    accept_large_change: bool,
) -> list[str]:
    errors: list[str] = []
    unclaimed = set(index)
    for row in rows:
        slug = next((s for s in _openrouter_slugs(row) if s in index), None)
        if slug is None:
            continue
        unclaimed.discard(slug)
        try:
            quote = _quote(index[slug], str(row["id"]))
        except RefreshError as exc:
            errors.append(str(exc))
            continue
        errors += _apply_quote(row, quote, result, accept_large_change)
    result.new_ids += _openrouter_new_ids(rows, unclaimed)
    return errors


def _feed_rows(
    payload: Any,
    source_label: str,
    *,
    now_utc: datetime | None = None,
) -> tuple[list[EvaluatedLifecycle], list[str]]:
    try:
        feed = parse_model_eol_feed(
            payload, now_utc=now_utc, check_future_generated=True
        )
    except FeedError as exc:
        return [], [f"{source_label}: {exc}"]
    rows: list[EvaluatedLifecycle] = []
    errors: list[str] = []
    for entry in feed.models:
        try:
            rows.append(
                evaluate_feed_entry(
                    entry,
                    feed,
                    now_utc=now_utc,
                    require_https_evidence=True,
                )
            )
        except FeedError as exc:
            errors.append(f"{source_label}: row {entry.id!r}: {exc}")
    return rows, errors


def _lifecycle_of(
    feed_row: EvaluatedLifecycle, existing_evidence: list[dict[str, Any]]
) -> dict[str, Any]:
    evidence = (
        [
            {"kind": e.kind, "url": e.url, "checkedAt": e.checked_at}
            for e in feed_row.evidence
        ]
        if feed_row.evidence
        else existing_evidence
    )
    lifecycle: dict[str, Any] = {
        "status": feed_row.status,
        "shutdown": feed_row.shutdown,
        "replacement": feed_row.replacement,
        "evidence": evidence,
    }
    if feed_row.date_precision is not None:
        lifecycle["date_precision"] = feed_row.date_precision
    return lifecycle


def _lifecycle_text(key: str, value: Any) -> str:
    if key == "evidence":
        return ", ".join(str(item["url"]) for item in value) or "none"
    return "null" if value is None else str(value)


def _record_lifecycle_diff(
    row: dict[str, Any], new: dict[str, Any], source_label: str, result: RefreshResult
) -> None:
    old = row["lifecycle"]
    keys = ("status", "shutdown", "date_precision", "replacement", "evidence")
    for key in keys:
        old_val = old.get(key)
        new_val = new.get(key)
        if old_val != new_val:
            result.lifecycle_changes.append(
                Change(
                    str(row["id"]),
                    f"lifecycle.{key}",
                    _lifecycle_text(key, old_val),
                    _lifecycle_text(key, new_val),
                    source_label,
                )
            )


def _merge_lifecycle(
    rows: list[dict[str, Any]],
    feed_rows: list[EvaluatedLifecycle],
    source_label: str,
    result: RefreshResult,
) -> None:
    by_name = {name: row for row in rows for name in (row["id"], *row["aliases"])}
    for feed_row in feed_rows:
        candidates = (feed_row.id, *feed_row.aliases)
        row = next((by_name[name] for name in candidates if name in by_name), None)
        if row is None:
            result.new_ids.append((feed_row.id, source_label))
            continue
        new = _lifecycle_of(feed_row, list(row["lifecycle"]["evidence"]))
        _record_lifecycle_diff(row, new, source_label, result)
        row["lifecycle"] = new


def _is_url(source: str) -> bool:
    return source.startswith(("https://", "http://"))


def _read_local_json(path: Path) -> tuple[bytes, Any]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise RefreshError(f"unable to read local feed {path}: {exc}") from exc
    try:
        return raw, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RefreshError(f"invalid JSON in local feed {path}: {exc}") from exc


def _verify_sha256(raw: bytes, expected: str, label: str) -> None:
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected:
        raise RefreshError(
            f"{label}: SHA-256 mismatch (expected {expected}, got {actual})"
        )


def _validate_manifest_entry(item: Any, manifest_label: str) -> tuple[str, str]:
    if not isinstance(item, Mapping):
        raise RefreshError(f"{manifest_label}: feed entry must be a JSON object")
    feed_url = item.get("url")
    digest = item.get("sha256")
    if not isinstance(feed_url, str) or not feed_url.startswith("https://"):
        raise RefreshError(
            f"{manifest_label}: feed entry url must be https: {feed_url!r}"
        )
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise RefreshError(
            f"{manifest_label}: feed entry {feed_url!r} has invalid sha256: {digest!r}"
        )
    return feed_url, digest


def _resolve_manifest_feeds(
    manifest: Mapping[str, Any],
    manifest_label: str,
    *,
    local_dir: Path | None,
    get_bytes: FetchBytes,
) -> list[tuple[str, Any]]:
    feeds = manifest.get("feeds")
    if not isinstance(feeds, list) or not feeds:
        raise RefreshError(
            f"{manifest_label}: publication manifest has no 'feeds' array"
        )
    resolved: list[tuple[str, Any]] = []
    for item in feeds:
        feed_url, expected_sha = _validate_manifest_entry(item, manifest_label)
        if local_dir is not None:
            local_file = local_dir / "feeds" / Path(feed_url).name
            raw, payload = _read_local_json(local_file)
            _verify_sha256(raw, expected_sha, str(local_file))
            resolved.append((str(local_file), payload))
        else:
            raw = get_bytes(feed_url)
            _verify_sha256(raw, expected_sha, feed_url)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RefreshError(f"{feed_url}: invalid JSON: {exc}") from exc
            resolved.append((feed_url, payload))
    return resolved


def _is_publication_manifest(payload: Any) -> bool:
    return (
        isinstance(payload, Mapping) and payload.get("schema") == EOL_PUBLICATION_SCHEMA
    )


def _load_local_eol_source(
    path: Path, *, get_bytes: FetchBytes
) -> list[tuple[str, Any]]:
    if path.is_dir():
        files = sorted(p for p in path.iterdir() if p.suffix == ".json")
        if not files:
            raise RefreshError(f"no .json feed files found in directory {path}")
        return [(str(f), _read_local_json(f)[1]) for f in files]
    _, payload = _read_local_json(path)
    if _is_publication_manifest(payload):
        return _resolve_manifest_feeds(
            payload, str(path), local_dir=path.parent, get_bytes=get_bytes
        )
    return [(str(path), payload)]


def _load_eol_source(
    source: str,
    *,
    get_json: Fetch,
    get_bytes: FetchBytes,
) -> list[tuple[str, Any]]:
    if source.startswith("http://"):
        raise RefreshError(f"refusing non-https source URL: {source!r}")
    if not source.startswith("https://"):
        return _load_local_eol_source(Path(source), get_bytes=get_bytes)
    payload = get_json(source)
    if _is_publication_manifest(payload):
        return _resolve_manifest_feeds(
            payload, source, local_dir=None, get_bytes=get_bytes
        )
    return [(source, payload)]


def _collect_eol_sources(
    eol_feeds: Sequence[str],
    eol_feeds_dir: Path | None,
    eol_index: str | None,
) -> list[str]:
    sources = list(eol_feeds)
    if eol_feeds_dir is not None:
        sources.append(str(eol_feeds_dir))
    if eol_index is not None:
        sources.append(eol_index)
    return sources


_PROTECTED_KEYS = (
    "id",
    "display_name",
    "provider",
    "runner",
    "price_source",
    "routable",
    "default_lanes",
    "aliases",
)


def _require_identity_kept(before: list[Any], after: list[Any]) -> None:
    """Belt and braces: the merge changed nothing but price and lifecycle."""
    protected = [{k: row[k] for k in _PROTECTED_KEYS} for row in before]
    if protected != [{k: row[k] for k in _PROTECTED_KEYS} for row in after]:
        raise RefreshError("refresh changed a field a source may not set")


def refresh_catalog(
    catalog: Mapping[str, Any],
    *,
    eol_feeds: Sequence[str] = (),
    eol_feeds_dir: Path | None = None,
    eol_index: str | None = None,
    include_openrouter: bool = True,
    accept_large_change: bool = False,
    fetch: Fetch | None = None,
    fetch_raw: FetchBytes | None = None,
    now_utc: datetime | None = None,
) -> RefreshResult:
    """Fetch every source and merge it into a copy of *catalog*.

    Raises :class:`RefreshError` naming each failing row when any fetched value
    fails a check; the caller writes nothing in that case.
    """
    get = fetch_json if fetch is None else fetch
    get_bytes = fetch_bytes if fetch_raw is None else fetch_raw
    try:
        parse_catalog(catalog)
    except CatalogError as exc:
        raise RefreshError(f"the committed catalog does not validate: {exc}") from exc
    payload: dict[str, Any] = json.loads(json.dumps(catalog))
    rows: list[dict[str, Any]] = payload["models"]
    initial_sources = [OPENROUTER_MODELS_URL] if include_openrouter else []
    result = RefreshResult(payload=payload, sources=initial_sources)
    errors: list[str] = []
    if include_openrouter:
        errors += _merge_prices(
            rows,
            _openrouter_index(get(OPENROUTER_MODELS_URL)),
            result,
            accept_large_change,
        )
    for source in _collect_eol_sources(eol_feeds, eol_feeds_dir, eol_index):
        for label, feed_payload in _load_eol_source(
            source, get_json=get, get_bytes=get_bytes
        ):
            result.sources.append(label)
            feed_rows, feed_errors = _feed_rows(feed_payload, label, now_utc=now_utc)
            errors += feed_errors
            _merge_lifecycle(rows, feed_rows, label, result)
    if errors:
        raise RefreshError("refresh refused; nothing written:\n" + "\n".join(errors))
    _require_identity_kept(list(catalog["models"]), rows)
    try:
        parse_catalog(payload)
    except CatalogError as exc:
        raise RefreshError(f"refresh refused; nothing written: {exc}") from exc
    return result


def render_catalog(payload: Mapping[str, Any]) -> str:
    """The committed ``models.json`` text for *payload*."""
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def write_catalog(path: Path, payload: Mapping[str, Any]) -> None:
    """Replace *path* atomically, so a failed write leaves the old bytes."""
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(render_catalog(payload))
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _num(value: float | None) -> str:
    return "none" if value is None else f"{value:g}"


def _cell(value: str) -> str:
    """Fetched text as an inert table cell: one line, no pipes, no markup."""
    text = " ".join(value.split()).replace("`", "'").replace("|", "\\|")
    return f"`{text}`"


def _change_table(title: str, changes: list[Change], old: str, new: str) -> list[str]:
    lines = [f"### {title}", ""]
    if not changes:
        return [*lines, "None.", ""]
    lines += [f"| Model | Field | {old} | {new} | Source |", "|---|---|---|---|---|"]
    lines += [
        "| "
        + " | ".join(_cell(v) for v in (c.model, c.field, c.old, c.new, c.source))
        + " |"
        for c in changes
    ]
    return [*lines, ""]


def render_report(result: RefreshResult) -> str:
    """The Markdown report; it becomes the refresh PR body."""
    lines = ["## Model catalog refresh", "", "Sources:", ""]
    lines += [f"- {_cell(url)}" for url in result.sources]
    lines.append("")
    lines += _change_table("Price changes", result.price_changes, "Old", "New")
    lines += _change_table("Lifecycle changes", result.lifecycle_changes, "Old", "New")
    lines += _change_table(
        "First-party prices OpenRouter disagrees with (not applied)",
        result.disagreements,
        "Catalog",
        "OpenRouter",
    )
    lines += ["### New ids (not added; a person adds the row)", ""]
    if result.new_ids:
        lines += ["| Id | Source |", "|---|---|"]
        lines += [f"| {_cell(i)} | {_cell(src)} |" for i, src in result.new_ids]
    else:
        lines.append("None.")
    return "\n".join(lines) + "\n"
