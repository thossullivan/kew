"""Installing the native ``kew-boundary`` verifier from a release or a directory.

Every archive here is a real gzip tarball holding a real executable script, every
checksum a real SHA-256, and the release path is served by a real loopback
``HTTPServer``.
"""

from __future__ import annotations

import hashlib
import io
import json
import stat
import tarfile
import threading
from collections.abc import Iterator
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kew import subprocess_utils
from kew.boundary_install import (
    SUMS_NAME,
    BoundaryInstallError,
    BoundaryInstallRefused,
    host_target,
    install_boundary,
    parse_sha256sums,
)
from kew.cli import app
from kew.cli import doctor as doctor_module

TARGET = "linux-x86_64"
ARCHIVE = f"kew-boundary-{TARGET}.tar.gz"
VERSION_LINE = "kew-boundary 0.1.0"
GOOD_SCRIPT = f'#!/bin/sh\necho "{VERSION_LINE}"\n'.encode()
BROKEN_SCRIPT = b"#!/bin/sh\necho broken >&2\nexit 3\n"

runner = CliRunner()


def _tarball(members: list[tarfile.TarInfo], payloads: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for member in members:
            body = payloads.get(member.name)
            archive.addfile(member, io.BytesIO(body) if body is not None else None)
    return buffer.getvalue()


def _regular(name: str, body: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(body)
    info.mode = 0o755
    return info, body


def _binary_archive(body: bytes = GOOD_SCRIPT) -> bytes:
    info, payload = _regular("kew-boundary", body)
    return _tarball([info], {info.name: payload})


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _release_dir(
    root: Path, archive: bytes, *, sums: str | None = None, name: str = ARCHIVE
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_bytes(archive)
    text = sums if sums is not None else f"{_sha(archive)}  {name}\n"
    (root / SUMS_NAME).write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def release_server(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """A loopback HTTP server serving ``tmp_path / "srv"`` and its base URL."""
    root = tmp_path / "srv"
    root.mkdir()
    handler = partial(SimpleHTTPRequestHandler, directory=str(root))
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", root
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    ("system", "machine", "target"),
    [
        ("Darwin", "arm64", "darwin-arm64"),
        ("Linux", "x86_64", "linux-x86_64"),
        ("Linux", "aarch64", "linux-aarch64"),
        ("Linux", "arm64", "linux-aarch64"),
    ],
)
def test_host_target_names_each_published_archive(
    system: str, machine: str, target: str
) -> None:
    assert host_target(system, machine) == target


@pytest.mark.parametrize(
    ("system", "machine"),
    [("Darwin", "x86_64"), ("Windows", "AMD64"), ("Linux", "riscv64"), ("", "")],
)
def test_unsupported_platform_fails_closed(system: str, machine: str) -> None:
    with pytest.raises(BoundaryInstallError, match="no kew-boundary release"):
        host_target(system, machine)


def test_offline_install_writes_a_verified_executable(tmp_path: Path) -> None:
    archive = _binary_archive()
    source = _release_dir(tmp_path / "offline", archive)
    dest = tmp_path / "bin" / "kew-boundary"

    result = install_boundary(from_dir=source, dest=dest, target=TARGET)

    assert dest.read_bytes() == GOOD_SCRIPT
    assert stat.S_IMODE(dest.stat().st_mode) == 0o755
    assert result.version == VERSION_LINE
    assert result.archive_sha256 == _sha(archive)
    assert result.path == dest
    assert result.source == str(source)
    assert [p.name for p in dest.parent.iterdir()] == ["kew-boundary"]


def test_release_install_downloads_from_the_versioned_release(
    tmp_path: Path, release_server: tuple[str, Path]
) -> None:
    base_url, root = release_server
    archive = _binary_archive()
    _release_dir(root / "v2.2.0", archive)
    dest = tmp_path / "bin" / "kew-boundary"

    result = install_boundary(
        version="2.2.0", dest=dest, base_url=base_url, target=TARGET
    )

    assert dest.read_bytes() == GOOD_SCRIPT
    assert result.version == VERSION_LINE
    assert result.source == f"{base_url}/v2.2.0/{ARCHIVE}"


def test_release_install_refuses_a_version_that_is_not_x_y_z(tmp_path: Path) -> None:
    with pytest.raises(BoundaryInstallError, match="X.Y.Z"):
        install_boundary(version="2.2.0.dev1", dest=tmp_path / "kb", target=TARGET)


def test_release_install_refuses_plain_http_off_loopback(tmp_path: Path) -> None:
    with pytest.raises(BoundaryInstallError, match="refusing to download"):
        install_boundary(
            version="2.2.0",
            dest=tmp_path / "kb",
            base_url="http://releases.example.invalid",
            target=TARGET,
        )


def test_digest_mismatch_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    archive = _binary_archive()
    source = _release_dir(
        tmp_path / "offline", archive, sums=f"{'0' * 64}  {ARCHIVE}\n"
    )
    dest = tmp_path / "bin" / "kew-boundary"

    with pytest.raises(BoundaryInstallRefused, match="SHA-256 mismatch"):
        install_boundary(from_dir=source, dest=dest, target=TARGET)

    assert not dest.exists()


def test_missing_checksum_entry_is_refused(tmp_path: Path) -> None:
    archive = _binary_archive()
    other = "kew-boundary-darwin-arm64.tar.gz"
    source = _release_dir(
        tmp_path / "offline", archive, sums=f"{_sha(b'x')}  {other}\n"
    )

    with pytest.raises(BoundaryInstallRefused, match="no checksum entry"):
        install_boundary(from_dir=source, dest=tmp_path / "kb", target=TARGET)


@pytest.mark.parametrize(
    "text",
    [
        "",
        f"{'a' * 63}  {ARCHIVE}\n",
        f"{'A' * 64}  {ARCHIVE}\n",
        f"{'a' * 64} {ARCHIVE}\n",
        f"{'a' * 64}  ../{ARCHIVE}\n",
        f"{'a' * 64}  {ARCHIVE}\n{'b' * 64}  {ARCHIVE}\n",
        f"{'a' * 64}  {ARCHIVE}\ngarbage\n",
    ],
)
def test_checksum_file_is_parsed_strictly(text: str) -> None:
    with pytest.raises(BoundaryInstallRefused):
        parse_sha256sums(text)


def test_checksum_file_accepts_sha256sum_text_and_binary_lines() -> None:
    text = f"{'a' * 64}  {ARCHIVE}\n{'b' * 64} *kew-boundary-darwin-arm64.tar.gz\n"
    assert parse_sha256sums(text) == {
        ARCHIVE: "a" * 64,
        "kew-boundary-darwin-arm64.tar.gz": "b" * 64,
    }


def _symlink_archive() -> bytes:
    info = tarfile.TarInfo("kew-boundary")
    info.type = tarfile.SYMTYPE
    info.linkname = "/bin/sh"
    return _tarball([info], {})


def _hardlink_archive() -> bytes:
    link = tarfile.TarInfo("kew-boundary")
    link.type = tarfile.LNKTYPE
    link.linkname = "/bin/sh"
    return _tarball([link], {})


def _traversal_archive() -> bytes:
    info, body = _regular("../kew-boundary", GOOD_SCRIPT)
    return _tarball([info], {info.name: body})


def _directory_archive() -> bytes:
    info = tarfile.TarInfo("kew-boundary")
    info.type = tarfile.DIRTYPE
    return _tarball([info], {})


def _extra_member_archive() -> bytes:
    first, first_body = _regular("kew-boundary", GOOD_SCRIPT)
    second, second_body = _regular("README", b"hello\n")
    return _tarball(
        [first, second], {"kew-boundary": first_body, "README": second_body}
    )


@pytest.mark.parametrize(
    ("build", "reason"),
    [
        (_symlink_archive, "symlink"),
        (_hardlink_archive, "hardlink"),
        (_traversal_archive, "unsafe path"),
        (_directory_archive, "non-regular"),
        (_extra_member_archive, "unexpected member"),
    ],
)
def test_unsafe_archive_members_are_refused(tmp_path: Path, build, reason: str) -> None:
    source = _release_dir(tmp_path / "offline", build())
    dest = tmp_path / "bin" / "kew-boundary"

    with pytest.raises(BoundaryInstallRefused, match=reason):
        install_boundary(from_dir=source, dest=dest, target=TARGET)

    assert not dest.exists()


def test_macos_tar_metadata_member_is_skipped_not_installed(tmp_path: Path) -> None:
    meta, meta_body = _regular("._kew-boundary", b"\x00\x05\x16\x07appledouble")
    binary, binary_body = _regular("kew-boundary", GOOD_SCRIPT)
    archive = _tarball([meta, binary], {meta.name: meta_body, binary.name: binary_body})
    source = _release_dir(tmp_path / "offline", archive)
    dest = tmp_path / "bin" / "kew-boundary"

    install_boundary(from_dir=source, dest=dest, target=TARGET)

    assert dest.read_bytes() == GOOD_SCRIPT


def test_oversized_archive_is_refused(tmp_path: Path) -> None:
    archive = _binary_archive()
    source = _release_dir(tmp_path / "offline", archive)

    with pytest.raises(BoundaryInstallRefused, match="larger than"):
        install_boundary(
            from_dir=source,
            dest=tmp_path / "kb",
            target=TARGET,
            max_archive_bytes=len(archive) - 1,
        )


def test_existing_destination_needs_force(tmp_path: Path) -> None:
    source = _release_dir(tmp_path / "offline", _binary_archive())
    dest = tmp_path / "kew-boundary"
    dest.write_bytes(b"operator's own build\n")

    with pytest.raises(BoundaryInstallError, match="--force"):
        install_boundary(from_dir=source, dest=dest, target=TARGET)
    assert dest.read_bytes() == b"operator's own build\n"

    install_boundary(from_dir=source, dest=dest, target=TARGET, force=True)
    assert dest.read_bytes() == GOOD_SCRIPT


def test_binary_that_fails_version_probe_is_never_installed(tmp_path: Path) -> None:
    source = _release_dir(tmp_path / "offline", _binary_archive(BROKEN_SCRIPT))
    dest = tmp_path / "bin" / "kew-boundary"

    with pytest.raises(BoundaryInstallRefused, match="--version"):
        install_boundary(from_dir=source, dest=dest, target=TARGET)

    assert not dest.exists()
    assert list(dest.parent.iterdir()) == []


def test_cli_install_from_dir_reports_json(tmp_path: Path) -> None:
    archive = _binary_archive()
    source = _release_dir(tmp_path / "offline", archive, name=ARCHIVE)
    for target in ("darwin-arm64", "linux-x86_64", "linux-aarch64"):
        _release_dir(source, archive, name=f"kew-boundary-{target}.tar.gz")
    names = sorted(p.name for p in source.glob("*.tar.gz"))
    (source / SUMS_NAME).write_text(
        "".join(f"{_sha(archive)}  {name}\n" for name in names), encoding="utf-8"
    )
    dest = tmp_path / "bin" / "kew-boundary"

    result = runner.invoke(
        app,
        [
            "boundary",
            "install",
            "--from-dir",
            str(source),
            "--dest",
            str(dest),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["path"] == str(dest)
    assert payload["version"] == VERSION_LINE
    assert payload["archive_sha256"] == _sha(archive)
    assert payload["on_path"] is False


def test_cli_install_refusal_exits_one_with_the_reason(tmp_path: Path) -> None:
    archive = _binary_archive()
    source = tmp_path / "offline"
    source.mkdir()
    lines = []
    for target in ("darwin-arm64", "linux-x86_64", "linux-aarch64"):
        name = f"kew-boundary-{target}.tar.gz"
        (source / name).write_bytes(archive)
        lines.append(f"{'0' * 64}  {name}\n")
    (source / SUMS_NAME).write_text("".join(lines), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "boundary",
            "install",
            "--from-dir",
            str(source),
            "--dest",
            str(tmp_path / "kb"),
            "--json",
        ],
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "SHA-256 mismatch" in payload["error"]


def _put_boundary_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes | None
) -> Path:
    bin_dir = tmp_path / "path-bin"
    bin_dir.mkdir()
    if body is not None:
        shim = bin_dir / "kew-boundary"
        shim.write_bytes(body)
        shim.chmod(0o755)
    monkeypatch.delitem(subprocess_utils.TOOL_PATHS, "kew-boundary", raising=False)
    monkeypatch.setenv("PATH", str(bin_dir))
    return bin_dir


def test_cli_status_reports_the_native_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = _put_boundary_on_path(tmp_path, monkeypatch, GOOD_SCRIPT)

    result = runner.invoke(app, ["boundary", "status", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "backend": "rust",
        "path": str(bin_dir / "kew-boundary"),
        "version": VERSION_LINE,
    }


def test_cli_status_names_the_install_command_on_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put_boundary_on_path(tmp_path, monkeypatch, None)

    result = runner.invoke(app, ["boundary", "status"])

    assert result.exit_code == 0, result.output
    assert "backend: python" in result.output
    assert "kew boundary install" in result.output


def test_doctor_boundary_verifier_passes_with_the_native_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    bin_dir = _put_boundary_on_path(tmp_path, monkeypatch, GOOD_SCRIPT)

    assert doctor_module._check_boundary_verifier() is None

    output = capsys.readouterr()
    text = output.out + output.err
    assert "boundary-verifier: PASS" in text
    assert VERSION_LINE in text
    assert str(bin_dir / "kew-boundary") in text


def test_doctor_boundary_verifier_warns_on_the_python_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _put_boundary_on_path(tmp_path, monkeypatch, None)

    assert doctor_module._check_boundary_verifier() is not None

    output = capsys.readouterr()
    text = output.out + output.err
    assert "boundary-verifier: WARN" in text
    assert "fix: kew boundary install" in text
