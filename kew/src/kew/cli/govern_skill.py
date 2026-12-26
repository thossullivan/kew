"""`kew govern skill` — install or inspect the packaged ``kew-govern`` agent skill."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from kew.govern_skill import (
    GOVERN_SKILL_NAME,
    GOVERN_SKILL_SCHEMA_VERSION,
    SkillInstallError,
    SkillTarget,
    build_govern_manifest,
    install_govern_skill,
    load_govern_skill_markdown,
)
from kew.progress import _error

govern_skill_app = typer.Typer(
    help="Install or print the packaged kew-govern skill and tool manifest."
)


@govern_skill_app.command("install")
def govern_skill_install(
    target: Annotated[
        SkillTarget,
        typer.Option(
            "--target",
            help=(
                "Install layout: agents (.agents/skills), claude (.claude/skills), "
                "or custom."
            ),
        ),
    ] = "agents",
    root: Annotated[
        Path,
        typer.Option(
            "--root",
            help=(
                "Base directory for agents or claude targets "
                "(default: current directory)."
            ),
        ),
    ] = Path("."),
    dest: Annotated[
        Path | None,
        typer.Option(
            "--dest",
            help="Explicit destination file path when --target is custom.",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Overwrite an existing regular SKILL.md at the destination.",
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document on stdout."),
    ] = False,
) -> None:
    """Install the packaged kew-govern skill for an external coding agent."""
    try:
        result = install_govern_skill(
            target=target,
            root=root,
            dest=dest,
            force=force,
        )
    except SkillInstallError as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "schema": GOVERN_SKILL_SCHEMA_VERSION,
                        "ok": False,
                        "skill": GOVERN_SKILL_NAME,
                        "error": str(exc),
                    },
                    indent=2,
                )
            )
        else:
            _error(f"kew govern skill install: {exc}")
        raise typer.Exit(exc.exit_code) from None

    if json_output:
        typer.echo(json.dumps(result.to_dict(target=target), indent=2))
        return
    verb = "Updated" if result.overwrote else "Installed"
    typer.echo(
        f"{verb} {GOVERN_SKILL_NAME} at {result.path}\n"
        f"sha256: {result.sha256}\n"
        f"bytes: {result.bytes_written}"
    )


@govern_skill_app.command("print")
def govern_skill_print(
    manifest: Annotated[
        bool,
        typer.Option(
            "--manifest",
            help="Print the machine-readable JSON tool manifest instead of SKILL.md.",
        ),
    ] = False,
) -> None:
    """Print the packaged kew-govern SKILL.md or its JSON tool manifest."""
    if manifest:
        typer.echo(json.dumps(build_govern_manifest(), indent=2))
        return
    typer.echo(load_govern_skill_markdown(), nl=False)
