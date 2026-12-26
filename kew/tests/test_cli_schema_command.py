"""`kew schema` prints the live command tree as JSON."""

from __future__ import annotations

import json
import re
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any
from uuid import UUID

import pytest
import typer
from typer.core import TyperCommand
from typer.main import get_command
from typer.testing import CliRunner

from kew.cli import app
from kew.cli.schema import command_schema

REPO_ROOT = Path(__file__).resolve().parents[2]
PAGE_EXCEPTIONS = {"deny": "docs/cli/approve.md"}

runner = CliRunner()


def _schema() -> dict[str, Any]:
    result = runner.invoke(app, ["schema"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _visible_leaves(command: Any, path: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    """Visible leaf paths, walked independently of the code under test."""
    children = getattr(command, "commands", None)
    if children is None:
        return {path}
    leaves: set[tuple[str, ...]] = set()
    for name, child in children.items():
        if not child.hidden:
            leaves |= _visible_leaves(child, (*path, name))
    return leaves


def _assert_complete(root: Any, schema: dict[str, Any]) -> None:
    listed = {tuple(entry["path"]) for entry in schema["commands"]}
    missing = _visible_leaves(root) - listed
    assert not missing, f"visible commands missing from kew schema: {sorted(missing)}"
    for entry in schema["commands"]:
        top = entry["path"][0]
        page = REPO_ROOT / PAGE_EXCEPTIONS.get(top, f"docs/cli/{top}.md")
        assert page.is_file(), f"{entry['command']} has no docs page ({page})"
        assert entry["command"] in page.read_text(), (
            f"{page.name} never names {entry['command']}"
        )


@pytest.mark.policy
def test_schema_is_complete_and_every_command_has_a_docs_page() -> None:
    _assert_complete(get_command(app), _schema())


def test_complete_check_goes_red_on_an_omitted_command() -> None:
    root = get_command(app)
    schema = _schema()
    schema["commands"] = [
        entry for entry in schema["commands"] if entry["path"] != ["epic", "status"]
    ]
    with pytest.raises(AssertionError, match="epic', 'status"):
        _assert_complete(root, schema)


def test_complete_check_goes_red_on_an_undocumented_command() -> None:
    root: Any = get_command(app)
    root.commands["control-only"] = TyperCommand("control-only", help="Control.")
    with pytest.raises(AssertionError, match="kew control-only has no docs page"):
        _assert_complete(root, command_schema(root))


def test_hidden_commands_and_options_are_excluded() -> None:
    commands = _schema()["commands"]
    paths = {tuple(entry["path"]) for entry in commands}
    assert ("epic", "_tick") not in paths
    assert ("epic", "_review-node") not in paths
    assert not any(name.startswith("_") for path in paths for name in path)
    flags = {flag for e in commands for o in e["options"] for flag in o["flags"]}
    assert "--help" not in flags


def test_invocable_groups_are_listed_alongside_their_subcommands() -> None:
    paths = {tuple(entry["path"]) for entry in _schema()["commands"]}
    assert {("serve",), ("serve", "url"), ("doctor",)} <= paths
    assert ("epic",) not in paths


def _entry(schema: dict[str, Any], *path: str) -> dict[str, Any]:
    [entry] = [e for e in schema["commands"] if e["path"] == list(path)]
    return entry


def _option(entry: dict[str, Any], name: str) -> dict[str, Any]:
    [option] = [o for o in entry["options"] if name in o["flags"]]
    return option


def test_shape_of_every_entry() -> None:
    schema = _schema()
    assert schema["schema_version"] == 1
    for entry in schema["commands"]:
        assert set(entry) == {
            "path",
            "command",
            "help",
            "arguments",
            "options",
            "json",
            "exit_codes",
        }
        assert entry["command"] == " ".join(["kew", *entry["path"]])
        assert entry["help"], entry["command"]
        assert isinstance(entry["json"], bool)
        assert entry["json"] == any("--json" in o["flags"] for o in entry["options"])
        for option in entry["options"]:
            assert {"name", "type", "default", "required"} <= set(option)
            assert isinstance(option["type"], str)
            assert isinstance(option["required"], bool)
        for argument in entry["arguments"]:
            assert {"name", "type", "default", "required"} <= set(argument)


def test_shape_carries_concrete_types_defaults_and_json_support() -> None:
    schema = _schema()
    status = _entry(schema, "status")
    assert status["json"] is True
    assert _option(status, "--json")["type"] == "boolean"
    assert _option(status, "--json")["default"] is False

    init = _entry(schema, "init")
    assert init["json"] is False
    budget = _option(init, "--budget-per-issue")
    assert (budget["type"], budget["default"], budget["required"]) == (
        "float range",
        None,
        False,
    )
    assert _option(init, "--yes")["flags"] == ["--yes", "-y"]

    approve = _entry(schema, "approve")
    assert approve["arguments"] == [
        {
            "name": "ISSUE",
            "type": "integer",
            "required": True,
            "default": None,
            "multiple": False,
        }
    ]


def test_shape_names_an_exit_code_family_documented_in_the_scheme() -> None:
    text = (REPO_ROOT / "docs/cli/exit-codes.md").read_text()
    families = set(re.findall(r"^\| `([a-z-]+)` \|", text, re.MULTILINE))
    for entry in _schema()["commands"]:
        exit_codes = entry["exit_codes"]
        assert exit_codes["family"] == entry["path"][0]
        assert exit_codes["family"] in families, entry["command"]
        assert exit_codes["reference"].endswith("/cli/exit-codes/")


class _Mode(Enum):
    FAST = "fast"
    SAFE = "safe"


def _every_type(
    issue: Annotated[int, typer.Argument()],
    items: Annotated[list[str], typer.Argument(metavar="ITEM")],
    text: Annotated[str, typer.Option()] = "a",
    count: Annotated[int, typer.Option(min=0)] = 1,
    ratio: Annotated[float, typer.Option()] = 0.5,
    cap: Annotated[float | None, typer.Option(max=2)] = None,
    limits: Annotated[list[int] | None, typer.Option(min=1)] = None,
    force: Annotated[bool, typer.Option("--force")] = False,
    run_id: Annotated[UUID | None, typer.Option()] = None,
    where: Annotated[Path | None, typer.Option()] = None,
    config: Annotated[Path | None, typer.Option(dir_okay=False)] = None,
    root: Annotated[Path | None, typer.Option(file_okay=False)] = None,
    paths: Annotated[list[Path] | None, typer.Option()] = None,
    log: Annotated[typer.FileText | None, typer.Option()] = None,
    mode: Annotated[_Mode, typer.Option()] = _Mode.FAST,
    modes: Annotated[list[_Mode] | None, typer.Option()] = None,
) -> None:
    """Take one parameter of every kind."""


def test_every_parameter_kind_has_one_type_name_on_any_installed_typer() -> None:
    app = typer.Typer(add_completion=False)
    app.command("every-type")(_every_type)
    app.command("other")(lambda: None)
    entry = _entry(command_schema(get_command(app)), "every-type")

    assert [(a["name"], a["type"], a["multiple"]) for a in entry["arguments"]] == [
        ("ISSUE", "integer", False),
        ("ITEM", "text", True),
    ]
    assert {o["name"]: o["type"] for o in entry["options"]} == {
        "--text": "text",
        "--count": "integer range",
        "--ratio": "float",
        "--cap": "float range",
        "--limits": "integer range",
        "--force": "boolean",
        "--run-id": "uuid",
        "--where": "path",
        "--config": "file",
        "--root": "directory",
        "--paths": "path",
        "--log": "filename",
        "--mode": "choice",
        "--modes": "choice",
    }
    assert _option(entry, "--mode")["choices"] == ["fast", "safe"]
    assert _option(entry, "--modes")["choices"] == ["fast", "safe"]


def _descriptor(annotation: Any, **overrides: Any) -> SimpleNamespace:
    """The public attributes of the descriptor Typer 0.29 and later attach."""
    return SimpleNamespace(
        **{
            "annotation": annotation,
            "parameter_info": SimpleNamespace(min=None, max=None),
            "is_list": False,
            "is_file": False,
            "path_type": "path",
            "choices": None,
            **overrides,
        }
    )


def _typeless_option(flag: str, descriptor: SimpleNamespace) -> SimpleNamespace:
    """An option carrying ``type_descriptor`` and no Click ``type``."""
    return SimpleNamespace(
        param_type_name="option",
        name=flag.strip("-"),
        opts=[flag],
        secondary_opts=[],
        required=False,
        default=None,
        is_flag=False,
        multiple=descriptor.is_list,
        type_descriptor=descriptor,
    )


def test_parameters_without_a_click_type_are_described_from_their_descriptor() -> None:
    argument = SimpleNamespace(
        param_type_name="argument",
        name="issue",
        metavar=None,
        required=True,
        default=None,
        nargs=1,
        type_descriptor=_descriptor(int),
    )
    at_least_one = SimpleNamespace(min=1, max=None)
    options = [
        _typeless_option("--text", _descriptor(str)),
        _typeless_option(
            "--limits",
            _descriptor(list[int], is_list=True, parameter_info=at_least_one),
        ),
        _typeless_option("--root", _descriptor(Path, path_type="dir")),
        _typeless_option("--log", _descriptor(typer.FileText, is_file=True)),
        _typeless_option("--mode", _descriptor(_Mode, choices=tuple(_Mode))),
    ]
    command = SimpleNamespace(
        help="Control.", hidden=False, params=[argument, *options]
    )
    root = SimpleNamespace(commands={"control": command})

    entry = _entry(command_schema(root), "control")

    assert entry["arguments"] == [
        {
            "name": "ISSUE",
            "type": "integer",
            "required": True,
            "default": None,
            "multiple": False,
        }
    ]
    assert {o["name"]: o["type"] for o in entry["options"]} == {
        "--text": "text",
        "--limits": "integer range",
        "--root": "directory",
        "--log": "filename",
        "--mode": "choice",
    }
    assert _option(entry, "--mode")["choices"] == ["fast", "safe"]
    assert "choices" not in _option(entry, "--text")


@pytest.mark.parametrize(
    ("renamed", "expected"),
    [("str", "text"), ("int", "integer"), ("int range", "integer range")],
)
def test_types_typer_renamed_keep_their_click_names(
    renamed: str, expected: str
) -> None:
    option = _typeless_option("--value", _descriptor(str))
    option.type = SimpleNamespace(name=renamed)
    command = SimpleNamespace(help="Control.", hidden=False, params=[option])
    root = SimpleNamespace(commands={"control": command})

    entry = _entry(command_schema(root), "control")

    assert _option(entry, "--value")["type"] == expected
