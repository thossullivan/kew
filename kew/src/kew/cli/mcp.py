"""`kew mcp` — serve kew's read-only governance checks to MCP clients."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from kew.cli._apps import mcp_app
from kew.command_outcome import COULD_NOT_RUN_EXIT_CODE
from kew.mcp_server import serve_stdio, tool_definitions
from kew.progress import _error

_RepoDir = Annotated[
    Path,
    typer.Option(
        "--repo-dir",
        help="Repository the tools read, and the base for a relative repo_dir.",
    ),
]


def _serve(repo_dir: Path) -> None:
    if not repo_dir.is_dir():
        _error(f"kew mcp: --repo-dir {str(repo_dir)!r} is not a directory")
        raise typer.Exit(COULD_NOT_RUN_EXIT_CODE)
    serve_stdio(repo_dir)


@mcp_app.callback(invoke_without_command=True)
def mcp(ctx: typer.Context, repo_dir: _RepoDir = Path(".")) -> None:
    """Serve kew's read-only governance checks to MCP clients over stdio."""
    ctx.obj = repo_dir
    if ctx.invoked_subcommand is None:
        _serve(repo_dir)


@mcp_app.command("serve")
def mcp_serve(
    ctx: typer.Context,
    repo_dir: Annotated[
        Path | None,
        typer.Option(
            "--repo-dir",
            help=(
                "Repository the tools read, and the base for a relative repo_dir "
                "(default: the one given to kew mcp)."
            ),
        ),
    ] = None,
) -> None:
    """Serve the tools over stdio until stdin closes, as bare kew mcp does."""
    _serve(repo_dir if repo_dir is not None else ctx.obj)


@mcp_app.command("tools")
def mcp_tools(
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print the tools/list result as JSON on stdout."),
    ] = False,
) -> None:
    """List the tools the server exposes, without starting it."""
    tools = tool_definitions()
    if json_output:
        typer.echo(json.dumps({"tools": tools}, indent=2))
        return
    for tool in tools:
        typer.echo(f"{tool['name']}: {tool['description']}")
