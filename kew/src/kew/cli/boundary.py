"""`kew boundary` — report and install the native ``kew-boundary`` verifier."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated

import typer

from kew._boundary import boundary_status
from kew.boundary_install import (
    BoundaryInstall,
    BoundaryInstallError,
    default_dest,
    install_boundary,
)
from kew.cli._apps import boundary_app
from kew.progress import _error, _success, _warn

INSTALL_COMMAND = "kew boundary install"


@boundary_app.command("status")
def boundary_status_command(
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Show which verifier backend is active: native Rust or the Python fallback."""
    info = boundary_status()
    if json_output:
        typer.echo(json.dumps(info, indent=2))
        return
    typer.echo(f"backend: {info['backend']}")
    typer.echo(f"path: {info['path'] or '-'}")
    typer.echo(f"version: {info['version'] or '-'}")
    if info["backend"] != "rust":
        typer.echo(
            f"kew-boundary is not on PATH; `{INSTALL_COMMAND}` installs the "
            "SHA-256-verified release binary."
        )


def _on_path(path: Path) -> bool:
    entries = os.environ.get("PATH", "").split(os.pathsep)
    parent = path.parent.resolve()
    return any(entry and Path(entry).resolve() == parent for entry in entries)


def _report_install(result: BoundaryInstall, *, json_output: bool) -> None:
    on_path = _on_path(result.path)
    if json_output:
        typer.echo(
            json.dumps({"ok": True, **result.to_dict(), "on_path": on_path}, indent=2)
        )
        return
    _success(f"installed {result.version} at {result.path}")
    typer.echo(f"source: {result.source}")
    typer.echo(f"archive sha256: {result.archive_sha256}")
    if not on_path:
        _warn(
            f"{result.path.parent} is not on PATH; kew finds kew-boundary only "
            "through PATH"
        )


@boundary_app.command("install")
def boundary_install_command(
    version: Annotated[
        str | None,
        typer.Option(
            "--version",
            help="Release version X.Y.Z to download (default: this kew's version).",
        ),
    ] = None,
    dest: Annotated[
        Path | None,
        typer.Option(
            "--dest", help="Install path (default: ~/.local/bin/kew-boundary)."
        ),
    ] = None,
    from_dir: Annotated[
        Path | None,
        typer.Option(
            "--from-dir",
            help="Offline directory holding the release archive and SHA256SUMS.",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Replace an existing file at the install path."),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Install the SHA-256-verified native kew-boundary binary."""
    try:
        result = install_boundary(
            version=version,
            dest=dest or default_dest(),
            from_dir=from_dir,
            force=force,
        )
    except BoundaryInstallError as exc:
        if json_output:
            typer.echo(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            _error(f"kew boundary install: {exc}")
        raise typer.Exit(exc.exit_code) from exc
    _report_install(result, json_output=json_output)
