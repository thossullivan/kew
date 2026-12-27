"""Boundary tests for `kew govern keygen` and `verify-receipt --pubkey-hex`."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from kew._ed25519 import ed25519_public_key
from kew.cli import app
from kew.config import ProofGateConfig

runner = CliRunner()

KEY_ID = "ci-verifier"


def _keygen(seed_out: Path, *extra: str) -> Result:
    return runner.invoke(app, ["govern", "keygen", "--seed-out", str(seed_out), *extra])


def _read_seed(seed_out: Path) -> str:
    seed_hex = seed_out.read_text(encoding="ascii").strip()
    assert re.fullmatch(r"[0-9a-f]{64}", seed_hex)
    return seed_hex


@pytest.mark.parametrize("json_output", [True, False])
def test_keygen_writes_a_private_seed_and_prints_only_the_public_half(
    tmp_path: Path, json_output: bool
) -> None:
    seed_out = tmp_path / "keys dir" / "proof-seed.hex"

    result = _keygen(
        seed_out, "--key-id", 'ci "v1"', *(["--json"] if json_output else [])
    )

    assert result.exit_code == 0, result.output
    seed_hex = _read_seed(seed_out)
    public_hex = ed25519_public_key(bytes.fromhex(seed_hex)).hex()
    assert stat.S_IMODE(seed_out.stat().st_mode) == 0o600
    assert seed_hex not in (result.stdout + result.stderr).lower()
    if json_output:
        assert json.loads(result.stdout) == {
            "schema": 1,
            "key_id": 'ci "v1"',
            "public_key_hex": public_hex,
            "seed_path": str(seed_out),
        }
        return
    snippet = re.search(r"^\[verify\.proof_gate\..*\n.*$", result.stdout, re.M)
    export = re.search(r"^export .*$", result.stdout, re.M)
    assert snippet is not None and export is not None
    gate = tomllib.loads(snippet[0])["verify"]["proof_gate"]
    policy = ProofGateConfig.model_validate({"receipt_path": "receipt.json", **gate})
    assert policy.verifying_keys == {'ci "v1"': public_hex}
    exported = subprocess.run(
        ["sh", "-c", f'{export[0]}\nprintf %s "$KEW_PROOF_SEED"'],
        check=True,
        capture_output=True,
        text=True,
    )
    assert exported.stdout == seed_hex


def test_keygen_replaces_an_existing_seed_only_with_force(tmp_path: Path) -> None:
    seed_out = tmp_path / "seed.hex"
    seed_out.write_text("previous\n", encoding="ascii")
    seed_out.chmod(0o644)
    hard_link = tmp_path / "other-name.hex"
    os.link(seed_out, hard_link)

    refused = _keygen(seed_out)
    assert refused.exit_code == 2, refused.output
    assert "--force" in refused.stderr
    assert seed_out.read_text(encoding="ascii") == "previous\n"

    forced = _keygen(seed_out, "--force", "--json")
    assert forced.exit_code == 0, forced.output
    seed = bytes.fromhex(_read_seed(seed_out))
    payload = json.loads(forced.stdout)
    assert payload["public_key_hex"] == ed25519_public_key(seed).hex()
    assert stat.S_IMODE(seed_out.stat().st_mode) == 0o600
    assert hard_link.read_text(encoding="ascii") == "previous\n"
    assert list(tmp_path.glob(".*")) == []


@pytest.mark.parametrize("force", [(), ("--force",)])
@pytest.mark.parametrize("target", ["symlink", "dangling", "directory", "fifo"])
def test_keygen_refuses_targets_that_are_not_regular_files(
    tmp_path: Path, target: str, force: tuple[str, ...]
) -> None:
    victim = tmp_path / "victim"
    seed_out = tmp_path / "seed.hex"
    if target == "directory":
        seed_out.mkdir()
    elif target == "fifo":
        os.mkfifo(seed_out)
    else:
        seed_out.symlink_to(victim)
        if target == "symlink":
            victim.write_text("do not touch\n", encoding="ascii")
    before = sorted(os.listdir(tmp_path))
    mode_before = seed_out.lstat().st_mode

    result = _keygen(seed_out, *force)

    assert result.exit_code == 2, result.output
    assert "not a regular file" in result.stderr
    assert sorted(os.listdir(tmp_path)) == before
    assert seed_out.lstat().st_mode == mode_before
    if target == "symlink":
        assert victim.read_text(encoding="ascii") == "do not touch\n"


@pytest.mark.parametrize("key_id", ["", "  ", " padded", "two\nlines"])
def test_keygen_refuses_an_unusable_key_id_without_writing(
    tmp_path: Path, key_id: str
) -> None:
    seed_out = tmp_path / "seed.hex"
    result = _keygen(seed_out, "--key-id", key_id)
    assert result.exit_code == 2, result.output
    assert "--key-id must be" in result.stderr
    assert not seed_out.exists()


def _emit_signed_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, str]:
    """Emit a receipt from an ungated repo with a fresh key; the cwd is that repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n")
    for args in (
        ["init", "-b", "main"],
        ["add", "."],
        ["-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "one"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    monkeypatch.chdir(repo)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "run.log").write_text("6 passed\n")

    seed_out = tmp_path / "seed.hex"
    generated = _keygen(seed_out, "--key-id", KEY_ID, "--json")
    assert generated.exit_code == 0, generated.output
    monkeypatch.setenv("KEW_PROOF_SEED", _read_seed(seed_out))
    receipt = tmp_path / "receipt.json"
    options = {
        "--kind": "behavioral",
        "--prover": "playwright",
        "--prover-version": "1.52.0",
        "--toolchain-image-digest": "sha256:" + "d" * 64,
        "--target-repo": "example/demo",
        "--checks-executed": "6",
        "--artifacts-dir": str(artifacts),
        "--artifact": "log:run.log",
        "--signing-key-env": "KEW_PROOF_SEED",
        "--key-id": KEY_ID,
        "--output": str(receipt),
    }
    flat = [part for pair in options.items() for part in pair]
    emitted = runner.invoke(app, ["govern", "emit-receipt", *flat])
    assert emitted.exit_code == 0, emitted.output
    return receipt, artifacts, json.loads(generated.stdout)["public_key_hex"]


def _verify(*args: str | Path) -> Result:
    return runner.invoke(
        app, ["govern", "verify-receipt", *(str(arg) for arg in args), "--json"]
    )


def _reasons(result: Result) -> list[str]:
    assert result.exit_code == 1, result.output
    reasons: list[str] = json.loads(result.stdout)["reasons"]
    return reasons


def test_generated_key_verifies_a_receipt_without_a_configured_proof_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt, artifacts, public_hex = _emit_signed_receipt(tmp_path, monkeypatch)
    keyed = ("--receipt", receipt, "--pubkey-hex", public_hex)
    checked = (*keyed, "--artifacts-dir", artifacts)
    tree_sha = json.loads(receipt.read_bytes())["evaluated_tree_sha256"]

    for accepted in (
        checked,
        (*checked, "--key-id", KEY_ID, "--tree-sha", tree_sha),
        ("--receipt", receipt, "--pubkey-hex", public_hex.upper()),
    ):
        passed = _verify(*accepted)
        assert passed.exit_code == 0, passed.output
        assert json.loads(passed.stdout)["passed"] is True

    assert _reasons(_verify(*checked, "--tree-sha", "0" * 64)) == [
        "tree_sha256_mismatch"
    ]
    assert _reasons(_verify(*checked, "--key-id", "other")) == ["signature_invalid"]
    other_key = ed25519_public_key(bytes(32)).hex()
    assert _reasons(_verify("--receipt", receipt, "--pubkey-hex", other_key)) == [
        "signature_invalid"
    ]

    (artifacts / "run.log").write_text("7 passed\n")
    assert _reasons(_verify(*checked)) == ["artifact_sha256_mismatch"]


def test_standalone_verification_refuses_tampered_unsigned_and_unreadable_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt, _, public_hex = _emit_signed_receipt(tmp_path, monkeypatch)
    signed = json.loads(receipt.read_bytes())
    keyed = ("--receipt", receipt, "--pubkey-hex", public_hex)

    receipt.write_text(json.dumps({**signed, "checks_executed": 7}))
    assert _reasons(_verify(*keyed)) == ["signature_invalid"]
    unsigned = {**signed, "verifier_key_id": None, "signature_hex": None}
    receipt.write_text(json.dumps(unsigned))
    assert _reasons(_verify(*keyed)) == ["signature_invalid"]
    receipt.write_text("[" * 100_000)
    assert _reasons(_verify(*keyed)) == ["receipt_invalid"]
    receipt.unlink()
    assert _reasons(_verify(*keyed)) == ["receipt_missing"]


def test_standalone_verification_reports_bad_arguments_as_could_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt, _, public_hex = _emit_signed_receipt(tmp_path, monkeypatch)
    for malformed in ("", public_hex[:-1], public_hex + "0", "zz" * 32):
        refused = _verify("--receipt", receipt, "--pubkey-hex", malformed)
        assert refused.exit_code == 2, refused.output
        assert "--pubkey-hex" in refused.stderr

    no_receipt = _verify("--pubkey-hex", public_hex)
    assert no_receipt.exit_code == 2, no_receipt.output
    assert "--receipt" in no_receipt.stderr

    blank_id = _verify(
        "--receipt", receipt, "--pubkey-hex", public_hex, "--key-id", " "
    )
    assert blank_id.exit_code == 2, blank_id.output

    unkeyed = _verify("--receipt", receipt, "--key-id", KEY_ID)
    assert unkeyed.exit_code == 2, unkeyed.output
    assert "--pubkey-hex" in unkeyed.stderr

    unconfigured = _verify("--receipt", receipt)
    assert unconfigured.exit_code == 2, unconfigured.output
    assert "[verify.proof_gate]" in unconfigured.stderr
    assert "--pubkey-hex" in unconfigured.stderr


def test_pubkey_hex_defaults_to_the_configured_receipt_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt, _, public_hex = _emit_signed_receipt(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    (repo / "kew.toml").write_text(
        '[verify.proof_gate]\nreceipt_path = "proof.json"\n', encoding="utf-8"
    )
    receipt.rename(repo / "proof.json")

    passed = _verify("--pubkey-hex", public_hex)

    assert passed.exit_code == 0, passed.output


@pytest.mark.parametrize("command", ["verify", "verify-receipt"])
def test_verify_help_names_what_the_receipt_is_checked_against(command: str) -> None:
    result = runner.invoke(app, ["govern", command, "--help"])
    assert result.exit_code == 0, result.output
    text = " ".join(result.output.split())
    assert "against ." not in text
    assert "proof-receipt/0.1 against verify.proof_gate or --pubkey-hex" in text
