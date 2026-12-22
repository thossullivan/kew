"""Offline ``model-eol/0.1`` feed parser and 5-step lifecycle evaluator.

Prefer the Rust evaluator for complete feeds. The Python parser and
evaluator remain independent, offline implementations.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from kew.model_eol_snapshot import EvidenceRecord, RegistryError, RegistryRow

EOL_FEED_SPEC = "model-eol/0.1"
DEFAULT_RETIRING_DAYS = 90
DATE_PRECISIONS = frozenset({"exact", "earliest", "tentative"})
DISTRIBUTION_STATUSES = frozenset({"active", "legacy", "extended-access", "retired"})

_FEED_REQUIRED_KEYS = frozenset({"spec", "publisher", "generated", "models"})
_FEED_OPTIONAL_KEYS = frozenset({"source", "note", "policy"})
_POLICY_KEYS = frozenset({"min_notice_days", "source"})
_MODEL_REQUIRED_KEYS = frozenset({"id"})
_MODEL_OPTIONAL_KEYS = frozenset(
    {
        "aliases",
        "announced",
        "shutdown",
        "date_precision",
        "replacement",
        "replacement_options",
        "replacement_note",
        "notes",
        "source",
        "distributions",
    }
)
_DIST_REQUIRED_KEYS = frozenset({"via"})
_DIST_OPTIONAL_KEYS = frozenset(
    {"announced", "shutdown", "date_precision", "status", "source"}
)

_MAX_SAFE_INT = 9007199254740991
_MAX_GENERATED_FUTURE = timedelta(hours=24)
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_URL_RE = re.compile(r"^[Hh][Tt][Tt][Pp][Ss]?:[^\x00-\x1f\x7f-\x9f]*$")
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])$")
_RFC3339_RE = re.compile(
    r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)


class FeedError(RegistryError):
    """A ``model-eol/0.1`` feed document failed schema or contract validation."""


@dataclass(frozen=True)
class FeedPolicy:
    """Publisher deprecation notice policy declared at the feed root."""

    min_notice_days: int
    source: str


@dataclass(frozen=True)
class FeedDistribution:
    """Per-distribution channel lifecycle record attached to a model entry."""

    via: str
    announced: str | None = None
    shutdown: str | None = None
    date_precision: str | None = None
    status: str | None = None
    source: str | None = None


@dataclass(frozen=True)
class FeedModelEntry:
    """One validated model row from a ``model-eol/0.1`` feed."""

    id: str
    aliases: tuple[str, ...] = ()
    announced: str | None = None
    shutdown: str | None = None
    date_precision: str | None = None
    replacement: str | None = None
    replacement_options: tuple[str, ...] = ()
    replacement_note: str | None = None
    notes: str | None = None
    source: str | None = None
    distributions: tuple[FeedDistribution, ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        """Primary id followed by all declared aliases."""
        return (self.id, *self.aliases)


@dataclass(frozen=True)
class ModelEolFeed:
    """Validated ``model-eol/0.1`` feed document."""

    spec: str
    publisher: str
    generated: str
    models: tuple[FeedModelEntry, ...]
    source: str | None = None
    note: str | None = None
    policy: FeedPolicy | None = None

    @property
    def checked_at(self) -> str:
        """UTC calendar date (``YYYY-MM-DD``) of ``generated``."""
        dt = datetime.fromisoformat(self.generated).astimezone(UTC)
        return dt.date().isoformat()


@dataclass(frozen=True)
class EvaluatedLifecycle:
    """Result of the 5-step ``model-eol/0.1`` lifecycle evaluation for one row."""

    id: str
    aliases: tuple[str, ...]
    provider: str
    status: str
    shutdown: str | None
    date_precision: str | None
    replacement: str | None
    evidence: tuple[EvidenceRecord, ...]


def _check_keys(
    value: Any,
    required: frozenset[str],
    optional: frozenset[str],
    what: str,
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise FeedError(f"{what} must be a JSON object")
    keys = set(value)
    missing = sorted(required - keys)
    unexpected = sorted(keys - required - optional)
    if missing or unexpected:
        raise FeedError(f"{what} has missing={missing} unexpected={unexpected} fields")
    return value


def _check_text(
    value: Any, what: str, *, max_len: int = 4096, nonempty: bool = False
) -> str:
    if not isinstance(value, str):
        raise FeedError(f"{what} must be a string")
    if nonempty and not value:
        raise FeedError(f"{what} must be a nonempty string")
    if len(value) > max_len or _CONTROL_RE.search(value):
        raise FeedError(f"{what} contains invalid characters or exceeds length limit")
    return value


def _check_url(value: Any, what: str) -> str:
    text = _check_text(value, what, max_len=4096, nonempty=True)
    if not _URL_RE.fullmatch(text):
        raise FeedError(f"{what} must be an http(s) URL: {text!r}")
    return text


def _check_model_id(value: Any, what: str) -> str:
    text = _check_text(value, what, max_len=256, nonempty=True)
    if not _MODEL_ID_RE.fullmatch(text):
        raise FeedError(f"{what} is not a valid model id: {text!r}")
    return text


def _check_iso_date(value: Any, what: str) -> str:
    text = _check_text(value, what, max_len=32, nonempty=True)
    if not _ISO_DATE_RE.fullmatch(text):
        raise FeedError(f"{what} must be an ISO YYYY-MM-DD date: {text!r}")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise FeedError(f"{what} must be an ISO YYYY-MM-DD date: {text!r}") from exc
    return text


def _check_generated(
    value: Any,
    *,
    now_utc: datetime | None,
    check_future_generated: bool,
) -> str:
    text = _check_text(value, "feed generated", max_len=64, nonempty=True)
    if not _RFC3339_RE.fullmatch(text):
        raise FeedError(f"feed generated must be an RFC 3339 timestamp: {text!r}")
    try:
        parsed = datetime.fromisoformat(text).astimezone(UTC)
    except ValueError as exc:
        raise FeedError(
            f"feed generated must be a valid RFC 3339 timestamp: {text!r}"
        ) from exc
    if check_future_generated:
        now = datetime.now(UTC) if now_utc is None else now_utc.astimezone(UTC)
        if parsed > now + _MAX_GENERATED_FUTURE:
            raise FeedError(f"feed generated is more than 24h in the future: {text!r}")
    return text


def _check_precision(value: Any, what: str) -> str:
    text = _check_text(value, what, max_len=32, nonempty=True)
    if text not in DATE_PRECISIONS:
        raise FeedError(
            f"{what} must be one of {sorted(DATE_PRECISIONS)}, got {text!r}"
        )
    return text


def _check_date_pair(
    announced: str | None,
    shutdown: str | None,
    precision: str | None,
    what: str,
) -> None:
    if announced is not None and shutdown is not None and shutdown < announced:
        raise FeedError(
            f"{what} shutdown {shutdown!r} precedes announced {announced!r}"
        )
    if precision == "tentative":
        if shutdown is None:
            raise FeedError(f"{what} with date_precision='tentative' requires shutdown")
        if announced is not None:
            raise FeedError(
                f"{what} with date_precision='tentative' must not set announced"
            )


def _parse_policy(value: Any) -> FeedPolicy:
    fields = _check_keys(value, _POLICY_KEYS, frozenset(), "feed policy")
    days = fields["min_notice_days"]
    if (
        isinstance(days, bool)
        or not isinstance(days, int)
        or not 0 <= days <= _MAX_SAFE_INT
    ):
        raise FeedError(
            f"feed policy min_notice_days must be an integer >= 0: {days!r}"
        )
    return FeedPolicy(
        min_notice_days=days,
        source=_check_url(fields["source"], "feed policy source"),
    )


def _parse_distribution(value: Any, model_id: str) -> FeedDistribution:
    what = f"{model_id} distribution"
    fields = _check_keys(value, _DIST_REQUIRED_KEYS, _DIST_OPTIONAL_KEYS, what)
    via = _check_text(fields["via"], f"{what} via", max_len=256, nonempty=True)
    announced = (
        _check_iso_date(fields["announced"], f"{what} announced")
        if "announced" in fields
        else None
    )
    shutdown = (
        _check_iso_date(fields["shutdown"], f"{what} shutdown")
        if "shutdown" in fields
        else None
    )
    precision = (
        _check_precision(fields["date_precision"], f"{what} date_precision")
        if "date_precision" in fields
        else None
    )
    status = None
    if "status" in fields:
        status = _check_text(fields["status"], f"{what} status", nonempty=True)
        if status not in DISTRIBUTION_STATUSES:
            raise FeedError(
                f"{what} status must be one of {sorted(DISTRIBUTION_STATUSES)}, "
                f"got {status!r}"
            )
    _check_date_pair(announced, shutdown, precision, what)
    if precision == "tentative" and status == "retired":
        raise FeedError(
            f"{what} with date_precision='tentative' cannot have status='retired'"
        )
    source = (
        _check_url(fields["source"], f"{what} source") if "source" in fields else None
    )
    return FeedDistribution(
        via=via,
        announced=announced,
        shutdown=shutdown,
        date_precision=precision,
        status=status,
        source=source,
    )


def _parse_id_list(value: Any, what: str, *, require_unique: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise FeedError(f"{what} must be a non-empty JSON array")
    items = tuple(_check_model_id(item, what) for item in value)
    if require_unique and len(set(items)) != len(items):
        raise FeedError(f"{what} contains duplicate entries")
    return items


def _parse_replacements(
    fields: Mapping[str, Any], model_id: str
) -> tuple[str | None, tuple[str, ...]]:
    has_single = "replacement" in fields
    has_options = "replacement_options" in fields
    if has_single and has_options:
        raise FeedError(
            f"{model_id} cannot declare both 'replacement' and 'replacement_options'"
        )
    replacement = (
        _check_model_id(fields["replacement"], f"{model_id} replacement")
        if has_single
        else None
    )
    options = (
        _parse_id_list(
            fields["replacement_options"],
            f"{model_id} replacement_options",
            require_unique=False,
        )
        if has_options
        else ()
    )
    return replacement, options


def _parse_distributions(
    fields: Mapping[str, Any], model_id: str
) -> tuple[FeedDistribution, ...]:
    if "distributions" not in fields:
        return ()
    raw = fields["distributions"]
    if not isinstance(raw, list):
        raise FeedError(f"{model_id} distributions must be a JSON array")
    return tuple(_parse_distribution(item, model_id) for item in raw)


def _parse_model_entry(value: Any, index: int) -> FeedModelEntry:
    label = (
        value["id"]
        if isinstance(value, Mapping) and isinstance(value.get("id"), str)
        else f"#{index}"
    )
    fields = _check_keys(
        value, _MODEL_REQUIRED_KEYS, _MODEL_OPTIONAL_KEYS, f"feed model {label!r}"
    )
    model_id = _check_model_id(fields["id"], f"feed model {label!r} id")
    aliases = (
        _parse_id_list(fields["aliases"], f"{model_id} aliases", require_unique=True)
        if "aliases" in fields
        else ()
    )
    announced = (
        _check_iso_date(fields["announced"], f"{model_id} announced")
        if "announced" in fields
        else None
    )
    shutdown = (
        _check_iso_date(fields["shutdown"], f"{model_id} shutdown")
        if "shutdown" in fields
        else None
    )
    precision = (
        _check_precision(fields["date_precision"], f"{model_id} date_precision")
        if "date_precision" in fields
        else None
    )
    _check_date_pair(announced, shutdown, precision, model_id)
    replacement, options = _parse_replacements(fields, model_id)
    return FeedModelEntry(
        id=model_id,
        aliases=aliases,
        announced=announced,
        shutdown=shutdown,
        date_precision=precision,
        replacement=replacement,
        replacement_options=options,
        replacement_note=(
            _check_text(fields["replacement_note"], f"{model_id} replacement_note")
            if "replacement_note" in fields
            else None
        ),
        notes=(
            _check_text(fields["notes"], f"{model_id} notes")
            if "notes" in fields
            else None
        ),
        source=(
            _check_url(fields["source"], f"{model_id} source")
            if "source" in fields
            else None
        ),
        distributions=_parse_distributions(fields, model_id),
    )


def _require_unique_feed_keys(entries: tuple[FeedModelEntry, ...]) -> None:
    seen: set[str] = set()
    for entry in entries:
        for key in entry.names:
            if key in seen:
                raise FeedError(f"feed has duplicate model key {key!r}")
            seen.add(key)


def parse_model_eol_feed(
    payload: Any,
    *,
    now_utc: datetime | None = None,
    check_future_generated: bool = False,
) -> ModelEolFeed:
    """Validate and parse a ``model-eol/0.1`` JSON object."""
    if not isinstance(payload, Mapping) or payload.get("spec") != EOL_FEED_SPEC:
        raise FeedError(f"not a {EOL_FEED_SPEC} feed")
    fields = _check_keys(
        payload, _FEED_REQUIRED_KEYS, _FEED_OPTIONAL_KEYS, f"{EOL_FEED_SPEC} feed"
    )
    publisher = _check_text(
        fields["publisher"], "feed publisher", max_len=256, nonempty=True
    )
    generated = _check_generated(
        fields["generated"],
        now_utc=now_utc,
        check_future_generated=check_future_generated,
    )
    models_raw = fields["models"]
    if not isinstance(models_raw, list):
        raise FeedError("feed 'models' must be a JSON array")
    entries = tuple(
        _parse_model_entry(item, idx) for idx, item in enumerate(models_raw)
    )
    _require_unique_feed_keys(entries)
    return ModelEolFeed(
        spec=EOL_FEED_SPEC,
        publisher=publisher,
        generated=generated,
        models=entries,
        source=(
            _check_url(fields["source"], "feed source") if "source" in fields else None
        ),
        note=_check_text(fields["note"], "feed note") if "note" in fields else None,
        policy=_parse_policy(fields["policy"]) if "policy" in fields else None,
    )


def _days_until(iso_date: str, now_utc: datetime) -> int:
    target = datetime.fromisoformat(f"{iso_date}T00:00:00+00:00")
    return math.ceil((target - now_utc).total_seconds() / 86400.0)


@dataclass(frozen=True)
class _ChannelClock:
    shutdown: str | None
    announced: str | None
    date_precision: str | None
    dist_status: str | None
    source: str | None


def _resolve_channel(
    entry: FeedModelEntry, feed: ModelEolFeed, via: str | None
) -> _ChannelClock:
    if via is not None:
        dist = next((d for d in entry.distributions if d.via == via), None)
        if dist is not None:
            return _ChannelClock(
                shutdown=dist.shutdown,
                announced=dist.announced,
                date_precision=dist.date_precision,
                dist_status=dist.status,
                source=dist.source or entry.source or feed.source,
            )
    return _ChannelClock(
        shutdown=entry.shutdown,
        announced=entry.announced,
        date_precision=entry.date_precision,
        dist_status=None,
        source=entry.source or feed.source,
    )


def _compute_status(clock: _ChannelClock, *, days: int, now_utc: datetime) -> str:
    if clock.dist_status == "retired":
        return "retired"
    if clock.shutdown is not None:
        if clock.date_precision == "tentative" and clock.announced is None:
            return "scheduled"
        remaining = _days_until(clock.shutdown, now_utc)
        if remaining < 0:
            return "retired"
        return "retiring" if remaining <= days else "scheduled"
    return "watch" if clock.announced is not None else "ok"


def _build_evidence(
    source_url: str | None, checked_at: str, model_id: str, *, require_https: bool
) -> tuple[EvidenceRecord, ...]:
    if source_url is None:
        return ()
    if require_https and not source_url.startswith("https://"):
        raise FeedError(f"{model_id} evidence url must be https: {source_url!r}")
    return (
        EvidenceRecord(
            kind="provider-lifecycle-doc",
            url=source_url,
            checked_at=checked_at,
        ),
    )


def evaluate_feed_entry(
    entry: FeedModelEntry,
    feed: ModelEolFeed,
    *,
    via: str | None = None,
    days: int = DEFAULT_RETIRING_DAYS,
    now_utc: datetime | None = None,
    require_https_evidence: bool = True,
) -> EvaluatedLifecycle:
    """Apply the 5-step ``model-eol/0.1`` status algorithm to *entry*."""
    now = datetime.now(UTC) if now_utc is None else now_utc.astimezone(UTC)
    clock = _resolve_channel(entry, feed, via)
    status = _compute_status(clock, days=days, now_utc=now)
    replacement = (
        entry.replacement
        if entry.replacement is not None
        else (entry.replacement_options[0] if entry.replacement_options else None)
    )
    evidence = _build_evidence(
        clock.source,
        feed.checked_at,
        entry.id,
        require_https=require_https_evidence,
    )
    return EvaluatedLifecycle(
        id=entry.id,
        aliases=entry.aliases,
        provider=feed.publisher.lower(),
        status=status,
        shutdown=clock.shutdown,
        date_precision=clock.date_precision,
        replacement=replacement,
        evidence=evidence,
    )


def feed_to_registry_rows(
    feed: ModelEolFeed,
    *,
    via: str | None = None,
    days: int = DEFAULT_RETIRING_DAYS,
    now_utc: datetime | None = None,
    require_https_evidence: bool = True,
) -> tuple[RegistryRow, ...]:
    """Expand a parsed ``model-eol/0.1`` feed into sorted :class:`RegistryRow`s."""
    rows: list[RegistryRow] = []
    for entry in feed.models:
        evaluated = evaluate_feed_entry(
            entry,
            feed,
            via=via,
            days=days,
            now_utc=now_utc,
            require_https_evidence=require_https_evidence,
        )
        for name in entry.names:
            rows.append(
                RegistryRow(
                    id=name,
                    provider=evaluated.provider,
                    status=evaluated.status,
                    shutdown=evaluated.shutdown,
                    replacement=evaluated.replacement,
                    evidence=evaluated.evidence,
                    date_precision=evaluated.date_precision,
                )
            )
    rows.sort(key=lambda row: row.id)
    return tuple(rows)


def parse_and_evaluate_feed(
    payload: Any,
    *,
    via: str | None = None,
    days: int = DEFAULT_RETIRING_DAYS,
    now_utc: datetime | None = None,
    require_https_evidence: bool = True,
) -> tuple[RegistryRow, ...]:
    """Validate a feed and expand its rows using one UTC reference time."""
    from kew._boundary import eval_eol_feed_via_boundary

    now = datetime.now(UTC) if now_utc is None else now_utc.astimezone(UTC)
    rows = eval_eol_feed_via_boundary(
        payload,
        via=via,
        days=days,
        now_utc=now,
        require_https_evidence=require_https_evidence,
    )
    if rows is not None:
        return rows
    feed = parse_model_eol_feed(payload, now_utc=now, check_future_generated=True)
    return feed_to_registry_rows(
        feed,
        via=via,
        days=days,
        now_utc=now,
        require_https_evidence=require_https_evidence,
    )


__all__ = [
    "DATE_PRECISIONS",
    "DEFAULT_RETIRING_DAYS",
    "DISTRIBUTION_STATUSES",
    "EOL_FEED_SPEC",
    "EvaluatedLifecycle",
    "FeedDistribution",
    "FeedError",
    "FeedModelEntry",
    "FeedPolicy",
    "ModelEolFeed",
    "evaluate_feed_entry",
    "feed_to_registry_rows",
    "parse_and_evaluate_feed",
    "parse_model_eol_feed",
]
