"""Detached host-publication credential and diagnostic boundaries."""

from __future__ import annotations

import os
from typing import get_args
from unittest.mock import MagicMock

import pytest

import kew.publication as publication
import kew.publication_canonical as publication_canonical
import kew.publication_repository as publication_repository
from kew.orchestrator import _build_child_env
from kew.publication import (
    DETACHED_PUBLICATION_TOKEN_ENV,
    PublicationError,
    PublicationStep,
    activate_foreground_publication_token,
    capture_detached_publication_token,
    clear_foreground_publication_token,
    foreground_publication_token,
    publication_failure,
    publication_git_env,
    publication_subprocess_env,
    sanitize_publication_error,
    sanitize_publication_evidence,
    select_publication_mode,
)
from kew.publication_job import STEP_COMMIT, STEP_PR_CREATE, STEP_PUSH
from kew.subprocess_utils import strip_publication_credentials

_EXTRA_HEADER_KEY = "http.https://github.com/.extraHeader"


@pytest.mark.parametrize("scheme", ["", "socks5://"])
@pytest.mark.parametrize(
    "sanitize", [sanitize_publication_error, sanitize_publication_evidence]
)
def test_proxy_value_redacted_before_publication_truncation(
    monkeypatch, scheme, sanitize
):
    secret = f"{scheme}user:s3cret@proxy.invalid:3128"
    monkeypatch.setenv("HTTP_PROXY", secret)
    detail = "git push failed " + "x" * 455 + " " + secret + " tail"

    cleaned = sanitize(detail)

    assert "s3cret" not in cleaned
    assert "<HTTP_PROXY redacted>" in cleaned
    assert len(cleaned) <= 500


def test_checkout_publication_requires_explicit_uncontained_admission() -> None:
    with pytest.raises(
        PublicationError,
        match=r"#1218.*uncontained-publication",
    ):
        select_publication_mode("checkout")


def test_checkout_publication_accepts_explicit_uncontained_admission() -> None:
    assert (
        select_publication_mode(
            "checkout",
            dangerously_skip_containment=True,
        )
        == "checkout"
    )


def test_capture_reads_stored_gh_auth_before_detach(monkeypatch) -> None:
    monkeypatch.delenv("KEW_DETACHED_PUBLICATION_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setitem(publication.TOOL_PATHS, "gh", "/usr/bin/gh")
    mock_run = MagicMock(
        return_value=MagicMock(returncode=0, stdout="gho_from_keychain\n")
    )
    monkeypatch.setattr("kew.publication.run", mock_run)

    assert capture_detached_publication_token() == "gho_from_keychain"
    mock_run.assert_called_once_with(["gh", "auth", "token"], check=False, timeout=10)


def test_publication_error_detail_is_bounded_and_secret_free() -> None:
    detail = sanitize_publication_error(
        "fatal: https://alice:password@github.com/o/r?token=ghp_abcdefgh "
        "authorization: Bearer bearer-secret\n" + "x" * 800
    )

    assert len(detail) == 500
    assert "alice" not in detail
    assert "password" not in detail
    assert "ghp_abcdefgh" not in detail
    assert "bearer-secret" not in detail
    assert "https://github.com/o/r" in detail


_evidence = sanitize_publication_evidence


def test_operator_facing_errors_keep_the_salvage_path() -> None:
    """The push-failure message names the preserved checkout on purpose;
    only durable evidence is path-redacted."""
    detail = sanitize_publication_error(
        "git push failed (checkout preserved at /tmp/wt) — push manually"
    )

    assert "/tmp/wt" in detail


def test_evidence_redacts_absolute_path_ancestry() -> None:
    detail = _evidence(
        "missing /Users/someone/Projects/x/logs/secret-layout/manifest.json"
    )

    assert "/Users/" not in detail
    assert "Projects" not in detail
    assert "secret-layout" not in detail
    assert "<path>/manifest.json" in detail


def test_evidence_redacts_home_relative_path_ancestry() -> None:
    detail = _evidence("missing ~/Projects/x/logs/secret-layout/manifest.json")

    assert "~/" not in detail
    assert "Projects" not in detail
    assert "secret-layout" not in detail
    assert "<path>/manifest.json" in detail


def test_evidence_redacts_file_uri_paths() -> None:
    detail = _evidence(
        "unable to open file:///Users/someone/Projects/kew/logs/dispatch/dispatch.db"
    )

    assert "/Users/" not in detail
    assert "file://" not in detail
    assert "<path>/dispatch.db" in detail


def test_evidence_preserves_sanitized_url_path() -> None:
    detail = _evidence(
        "fetch https://example.com/api/v1/resource?token=secret failed at "
        "/Users/someone/private/result.json"
    )

    assert "https://example.com/api/v1/resource" in detail
    assert "token=secret" not in detail
    assert "/Users/" not in detail
    assert "<path>/result.json" in detail


def test_evidence_preserves_relative_path() -> None:
    detail = _evidence("missing logs/dispatch/x.txt")

    assert detail == "missing logs/dispatch/x.txt"


def test_evidence_redacts_colon_prefixed_paths() -> None:
    """The ``word:/abs/path`` shape — fatal:, sqlite: — is a path, not prose."""
    detail = _evidence("fatal:/Users/alice/private/file.txt")

    assert detail == "fatal:<path>/file.txt"


def test_evidence_redacts_every_file_uri_form() -> None:
    """RFC 8089 allows one slash and an authority, not only ``file:///``."""
    assert (
        _evidence("missing file:/Users/alice/private/file.txt")
        == "missing <path>/file.txt"
    )
    assert (
        _evidence("missing file://localhost/Users/alice/private/file.txt")
        == "missing <path>/file.txt"
    )


def test_evidence_collapses_slash_runs_before_redacting() -> None:
    """``//Users`` and ``a//b`` are the same paths wearing extra separators."""
    assert (
        _evidence("missing //Users/alice/private/file.txt") == "missing <path>/file.txt"
    )
    assert (
        _evidence("missing /Users/alice//private/file.txt") == "missing <path>/file.txt"
    )


def test_evidence_redacts_quoted_paths_with_spaces() -> None:
    """Git quotes the path it reports; the quoted span is one path, spaces
    and all."""
    detail = _evidence(
        "unable to access '/Users/alice/Client X/secret-layout/manifest.json'"
    )

    assert detail == "unable to access '<path>/manifest.json'"


def test_evidence_decodes_encoded_separators() -> None:
    """%2F ancestry is still ancestry."""
    detail = _evidence("missing file:///%2FUsers%2Falice%2Fprivate%2Ffile.txt")

    assert "Users" not in detail
    assert "<path>/file.txt" in detail


def test_evidence_redacts_a_spliced_secret_after_decoding() -> None:
    """A %2F splice must not hide a secret assignment from the secret rule —
    decoding runs before every judging rule, not after."""
    detail = _evidence("prefix%2Ftoken=after_decode_secret")

    assert "after_decode_secret" not in detail
    assert "token=<redacted>" in detail


def test_evidence_decodes_nested_encodings() -> None:
    """%252F is %2F wearing a second coat."""
    detail = _evidence("missing file:///%252FUsers%252Falice%252Fprivate%252Ffile.txt")

    assert "Users" not in detail
    assert "%2F" not in detail.upper().replace("%252F", "")
    assert "<path>/file.txt" in detail


def test_evidence_redacts_named_home_and_home_variable_paths() -> None:
    """``~alice/``, ``$HOME/`` and ``${HOME}/`` are ancestry like ``~/``."""
    assert _evidence("missing ~alice/private/x") == "missing <path>/x"
    assert _evidence("missing $HOME/private/x") == "missing <path>/x"
    assert _evidence("missing ${HOME}/private/x") == "missing <path>/x"


def test_evidence_redacts_rsync_and_drive_prefixed_paths() -> None:
    assert _evidence("missing host:/Users/x/private/y") == "missing host:<path>/y"
    assert _evidence("missing C:/Users/x/private/y") == "missing C:<path>/y"


def test_evidence_redacts_a_double_quoted_path_with_an_apostrophe() -> None:
    """One branch per quote character: the other quote may sit inside."""
    detail = _evidence('missing "/Users/x/it\'s odd/f.txt"')

    assert detail == 'missing "<path>/f.txt"'


def test_evidence_redacts_after_an_unclosed_quote() -> None:
    """A dangling quote must not disarm the token rule."""
    detail = _evidence('missing "/Users/x/private/y')

    assert detail == 'missing "<path>/y'


def test_evidence_leaves_non_path_slashes_alone() -> None:
    """The boundary rules must not eat scheme remnants, versions, or dates."""
    assert (
        _evidence("ssh://git@host/a/b and 3.12/site-packages")
        == "ssh://git@host/a/b and 3.12/site-packages"
    )
    assert _evidence("2026/08/18 ratio 1/2") == "2026/08/18 ratio 1/2"


def test_evidence_leaves_tilde_fractions_alone() -> None:
    """``~`` names a home only before ``/`` or a username — not a fraction."""
    assert _evidence("approx ~5/10 done") == "approx ~5/10 done"
    assert _evidence("~=3/4") == "~=3/4"


def test_git_env_appends_after_inherited_git_config_entries(monkeypatch) -> None:
    """The auth entry must extend the caller's git config, never overwrite it."""
    monkeypatch.setenv(DETACHED_PUBLICATION_TOKEN_ENV, "gho_tok")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")

    env = publication_git_env()

    assert env is not None
    assert env["GIT_CONFIG_COUNT"] == "3"
    assert env["GIT_CONFIG_KEY_2"] == _EXTRA_HEADER_KEY
    assert env["GIT_CONFIG_VALUE_2"].startswith("Authorization: Basic ")
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "gho_tok" not in env["GIT_CONFIG_VALUE_2"]


def test_git_env_resets_an_unusable_git_config_count(monkeypatch) -> None:
    """A malformed inherited count must not drop the credential entry."""
    monkeypatch.setenv(DETACHED_PUBLICATION_TOKEN_ENV, "gho_tok")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "not-a-number")

    env = publication_git_env()

    assert env is not None
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == _EXTRA_HEADER_KEY


def test_git_env_is_none_without_a_captured_token(monkeypatch) -> None:
    monkeypatch.delenv(DETACHED_PUBLICATION_TOKEN_ENV, raising=False)

    assert publication_git_env() is None


def test_publication_failure_keeps_the_typed_step() -> None:
    step, detail = publication_failure(PublicationError("pr_create", "boom"))

    assert step == "pr_create"
    assert detail == "boom"


def test_publication_failure_prefers_the_terminal_step_over_quoted_commits() -> None:
    """A failed push quotes commit text; the step must stay the real one."""
    step, _ = publication_failure(
        RuntimeError(
            "error: failed to push some refs; "
            "hint: Updates were rejected because a commit exists remotely"
        )
    )

    assert step == "push"


def test_publication_failure_infers_unknown_for_opaque_errors() -> None:
    step, detail = publication_failure(RuntimeError("connection reset"))

    assert step == "unknown"
    assert detail == "connection reset"


def test_the_push_and_pr_create_steps_are_the_typed_publication_steps() -> None:
    """I09B records a step before every effect, and a failure reports one after.

    They have to be the same strings: a row saying ``pr_create`` was attempted
    and an error saying ``pr_create`` failed are the same fact from two sides,
    and two vocabularies for one step would let a reader believe they are not.
    """
    assert {STEP_COMMIT, STEP_PUSH, STEP_PR_CREATE} <= set(get_args(PublicationStep))


def test_foreground_activation_populates_publication_env_without_mutating_os_environ(
    monkeypatch,
) -> None:
    """Foreground auth lives only in process memory and never mutates os.environ."""
    monkeypatch.delenv(DETACHED_PUBLICATION_TOKEN_ENV, raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setitem(publication.TOOL_PATHS, "gh", "/usr/bin/gh")
    mock_run = MagicMock(
        return_value=MagicMock(returncode=0, stdout="gho_foreground_tok\n")
    )
    monkeypatch.setattr("kew.publication.run", mock_run)

    captured = activate_foreground_publication_token(host="github.com")

    assert captured == "gho_foreground_tok"
    assert DETACHED_PUBLICATION_TOKEN_ENV not in os.environ
    assert "GH_TOKEN" not in os.environ
    assert "GITHUB_TOKEN" not in os.environ
    sub_env = publication_subprocess_env()
    assert sub_env is not None
    assert sub_env["GH_TOKEN"] == "gho_foreground_tok"
    git_env = publication_git_env(host="github.com")
    assert git_env is not None
    assert git_env["GIT_CONFIG_KEY_0"] == _EXTRA_HEADER_KEY
    mock_run.assert_called_once_with(["gh", "auth", "token"], check=False, timeout=10)

    clear_foreground_publication_token()
    assert publication_subprocess_env() is None
    assert publication_git_env() is None


def test_foreground_activation_keeps_orchestrator_foreground_env_contract(
    monkeypatch,
) -> None:
    """Activating foreground auth does not flip detached_publication in orchestrator."""
    monkeypatch.delenv(DETACHED_PUBLICATION_TOKEN_ENV, raising=False)
    monkeypatch.setenv("GH_TOKEN", "gho_agent_ambient")

    token = activate_foreground_publication_token(host="github.com")

    assert token == "gho_agent_ambient"
    assert DETACHED_PUBLICATION_TOKEN_ENV not in os.environ
    agent_env = _build_child_env()
    assert agent_env["GH_TOKEN"] == "gho_agent_ambient"


def test_foreground_capture_passes_hostname_for_non_github_host(monkeypatch) -> None:
    """Non-github.com hosts pass --hostname to gh auth token."""
    monkeypatch.delenv(DETACHED_PUBLICATION_TOKEN_ENV, raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_ENTERPRISE_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ENTERPRISE_TOKEN", raising=False)
    monkeypatch.setitem(publication.TOOL_PATHS, "gh", "/usr/bin/gh")
    mock_run = MagicMock(
        return_value=MagicMock(returncode=0, stdout="gho_enterprise_tok\n")
    )
    monkeypatch.setattr("kew.publication.run", mock_run)

    with foreground_publication_token(host="ghe.example.com") as token:
        assert token == "gho_enterprise_tok"
        mock_run.assert_called_once_with(
            ["gh", "auth", "token", "--hostname", "ghe.example.com"],
            check=False,
            timeout=10,
        )
        matched = publication_git_env(host="GHE.EXAMPLE.COM")
        assert matched is not None
        assert (
            matched["GIT_CONFIG_KEY_0"] == "http.https://ghe.example.com/.extraHeader"
        )
        assert publication_git_env(host="github.com") is None
        assert publication_git_env(host="evil.example") is None

    assert publication_subprocess_env() is None


def test_publication_git_env_refuses_cross_host_for_detached_and_foreground(
    monkeypatch,
) -> None:
    """Neither detached nor foreground tokens may ever bind to a mismatched host."""
    monkeypatch.setenv(DETACHED_PUBLICATION_TOKEN_ENV, "gho_detached")

    assert publication_git_env(host="github.com") is not None
    assert publication_git_env(host="evil.example") is None

    monkeypatch.delenv(DETACHED_PUBLICATION_TOKEN_ENV, raising=False)
    monkeypatch.setenv("GH_TOKEN", "gho_fg_only")
    activate_foreground_publication_token(host="github.com")
    monkeypatch.delenv("GH_TOKEN", raising=False)

    assert publication_git_env(host="github.com") is not None
    assert publication_git_env(host="evil.example") is None


def test_fetch_env_and_canonical_write_env_block_cross_host_token_leak(
    monkeypatch,
) -> None:
    """HTTPS fetch and canonical write helpers never attach a token to another host."""
    monkeypatch.setenv(DETACHED_PUBLICATION_TOKEN_ENV, "gho_detached_secret")

    evil_fetch = publication_repository._fetch_env("https://evil.example/o/r.git")
    assert "GIT_CONFIG_KEY_0" not in evil_fetch
    assert "GIT_CONFIG_VALUE_0" not in evil_fetch

    good_fetch = publication_repository._fetch_env("https://github.com/o/r.git")
    assert good_fetch["GIT_CONFIG_KEY_0"] == _EXTRA_HEADER_KEY

    evil_canonical = publication_canonical._remote_write_env(
        "https://evil.example/o/r.git"
    )
    assert "GIT_CONFIG_KEY_0" not in evil_canonical
    assert "GIT_CONFIG_VALUE_0" not in evil_canonical

    good_canonical = publication_canonical._remote_write_env(
        "https://github.com/o/r.git"
    )
    assert good_canonical["GIT_CONFIG_KEY_0"] == _EXTRA_HEADER_KEY


def test_strip_publication_credentials_isolates_child_env_from_tokens(
    monkeypatch,
) -> None:
    """strip_publication_credentials removes forge and ssh tokens cleanly."""
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_ambient")
    monkeypatch.setenv(DETACHED_PUBLICATION_TOKEN_ENV, "gho_detached")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
    activate_foreground_publication_token(host="github.com")

    stripped = strip_publication_credentials()

    assert "GH_TOKEN" not in stripped
    assert "GITHUB_TOKEN" not in stripped
    assert DETACHED_PUBLICATION_TOKEN_ENV not in stripped
    assert "SSH_AUTH_SOCK" not in stripped
