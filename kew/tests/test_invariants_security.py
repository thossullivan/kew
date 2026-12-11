"""Zero-mock Layer 2 Hypothesis invariants for redaction and security hooks."""

from __future__ import annotations

import base64
import urllib.parse

from hypothesis import given, settings
from hypothesis import strategies as st

from kew.config import DispatchConfig
from kew.credential_redaction import (
    REFUSAL_MARKER,
    make_form,
    redact,
    source_forms,
)
from kew.security import render_security_hook

_SECRET_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
_SECRETS = st.text(alphabet=_SECRET_ALPHABET, min_size=16, max_size=40).map(
    lambda raw: f"sk-ant-kew-{raw}"
)
_NOISE = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789 \n\t:=/.,;()[]{}",
    min_size=0,
    max_size=60,
)


def _forms_for(secret: str) -> tuple[list[tuple[str, object]], dict[str, str]]:
    forms = [("API_KEY", form) for form in source_forms(secret)]
    return forms, {"API_KEY": "[REDACTED:API_KEY]"}


@settings(max_examples=80, deadline=None)
@given(prefix=_NOISE, secret=_SECRETS, suffix=_NOISE)
def test_redact_never_leaks_raw_or_encoded_secret(
    prefix: str, secret: str, suffix: str
) -> None:
    """Raw, percent-encoded, and base64 forms of a secret never survive redaction."""
    forms, markers = _forms_for(secret)
    b64 = base64.b64encode(secret.encode("utf-8")).decode("ascii")
    pct = urllib.parse.quote(secret, safe="")
    payload = f"{prefix}{secret} {pct} {b64}{suffix}"

    cleaned = redact(payload, forms, markers)

    assert secret not in cleaned
    assert b64 not in cleaned
    assert pct not in cleaned


@settings(max_examples=80, deadline=None)
@given(
    prefix=_NOISE,
    secret=_SECRETS,
    suffix=_NOISE,
    limit=st.integers(min_value=16, max_value=256),
)
def test_redact_respects_output_limit_and_never_reexposes_on_truncation(
    prefix: str, secret: str, suffix: str, limit: int
) -> None:
    """Truncating to *limit* never exceeds *limit* (unless refused) and never leaks."""
    forms, markers = _forms_for(secret)
    payload = f"{prefix}{secret}{suffix}{secret}"

    cleaned = redact(payload, forms, markers, limit=limit)

    assert secret not in cleaned
    if cleaned != REFUSAL_MARKER:
        assert len(cleaned) <= limit


@settings(max_examples=60, deadline=None)
@given(text=_NOISE, secret=_SECRETS)
def test_redact_is_idempotent(text: str, secret: str) -> None:
    """Redacting an already-redacted string leaves it unchanged."""
    forms, markers = _forms_for(secret)
    once = redact(f"{text}{secret}{text}", forms, markers)
    twice = redact(once, forms, markers)
    assert twice == once


@settings(max_examples=40, deadline=None)
@given(
    prefix_patterns=st.lists(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-./",
            min_size=1,
            max_size=24,
        ),
        max_size=5,
    ),
    exact_patterns=st.lists(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-./",
            min_size=1,
            max_size=24,
        ),
        max_size=5,
    ),
)
def test_security_hook_renders_valid_shell_for_arbitrary_config_patterns(
    prefix_patterns: list[str], exact_patterns: list[str]
) -> None:
    """Rendered security guard script always embeds core guards and stays non-empty."""
    config = DispatchConfig(
        security={
            "blocked_prefix_patterns": prefix_patterns,
            "blocked_exact_patterns": exact_patterns,
        }
    )
    script = render_security_hook(config)
    assert script.startswith("#!/")
    assert "git push" in script
    assert "rm -rf" in script


@settings(max_examples=40, deadline=None)
@given(secret=_SECRETS)
def test_make_form_matches_its_own_literal(secret: str) -> None:
    """A compiled secret form always redacts an exact occurrence of itself."""
    form = make_form(secret)
    cleaned = redact(f"header {secret} trailer", [("TOKEN", form)], {"TOKEN": "[MASK]"})
    assert secret not in cleaned
    assert "[MASK]" in cleaned
