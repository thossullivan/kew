"""Check direct dependencies and operations on read and publication paths."""

import ast
from pathlib import Path

import pytest
from support.source_ast import callee, calls, keyword, texts

pytestmark = pytest.mark.policy

_SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "kew"
_SUBPROCESS = {"subprocess", "subprocess_utils", "kew.subprocess_utils"}
_NETWORK = {"urllib", "http", "httpx", "requests", "socket"}


def _module_tree(module: str) -> ast.Module:
    path = _SRC_ROOT.joinpath(*module.split(".")).with_suffix(".py")
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _flight_read_modules() -> list[str]:
    flight = sorted((_SRC_ROOT / "flight").glob("*.py"))
    return [f"flight.{path.stem}" for path in flight] + ["service.runs"]


def _aliases(tree: ast.Module) -> dict[str, str]:
    return {
        alias.asname: alias.name
        for alias in ast.walk(tree)
        if isinstance(alias, ast.alias) and alias.asname
    }


def _dynamic_imports(call: ast.Call, aliases: dict[str, str]) -> set[str]:
    name = callee(call)
    loader = aliases.get(name, name)
    if loader not in {"__import__", "import_module"}:
        return set()
    arg = call.args[0] if call.args else keyword(call, "name")
    if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
        return set()
    module = arg.value
    if module.startswith("."):
        module = "kew." + module.lstrip(".")
    modules = {module}
    if loader == "__import__":
        members = call.args[3] if len(call.args) > 3 else keyword(call, "fromlist")
        if members is not None:
            modules.update(f"{module}.{member}" for member in texts(members))
    return modules


def _imports(tree: ast.Module) -> set[str]:
    """Include package members, relative imports and literal dynamic imports."""
    modules: set[str] = set()
    aliases = _aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = f"kew.{base}".rstrip(".")
            modules.add(base)
            modules.update(f"{base}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call):
            modules.update(_dynamic_imports(node, aliases))
    return modules


def _forbidden_imports(modules: set[str], roots: set[str]) -> set[str]:
    return {
        module
        for module in modules
        if any(module == root or module.startswith(root + ".") for root in roots)
    }


def _git_command_lines(tree: ast.Module) -> set[int]:
    lines = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            args = [*node.args, *(kw.value for kw in node.keywords)]
        elif isinstance(node, ast.Subscript):
            args = [node.slice]
        else:
            continue
        if any("git" in texts(arg) for arg in args):
            lines.add(node.lineno)
    return lines


def test_flight_read_path_imports_no_subprocess_surface() -> None:
    for module in _flight_read_modules():
        imports = _imports(_module_tree(module))
        assert not _forbidden_imports(imports, _SUBPROCESS), module


def test_model_eol_snapshot_has_no_network_subprocess_or_write_ast() -> None:
    tree = _module_tree("model_eol_snapshot")
    forbidden = _SUBPROCESS | _NETWORK | {"warnings", "hashlib"}
    assert not _forbidden_imports(_imports(tree), forbidden)

    aliases = _aliases(tree)
    names = {callee(call) for call in calls(tree)}
    names.update(aliases[name] for name in names & aliases.keys())
    assert not names & {"urlopen", "write_text", "write_bytes", "mkdir"}


def test_publication_worker_ast_respects_git_selector_and_forge_boundaries() -> None:
    tree = _module_tree("publication_worker")
    imports = _imports(tree)
    assert "kew.publication_repository" in imports
    assert not _forbidden_imports(imports, _SUBPROCESS | _NETWORK)
    assert "TOOL_PATHS" not in _aliases(tree)
    for module in imports:
        assert not module.startswith(("kew.github_", "kew.graph.adapters")), module
        assert not any(part.startswith("forge") for part in module.split(".")), module
        assert "TOOL_PATHS" not in module.split("."), module

    references = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    references.update(
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    )
    assert "next_publication_job" in references
    assert not references & {
        "TOOL_PATHS",
        "list_publication_jobs",
        "active_publication_job",
        "publication_job_for_attempt",
        "legacy_publication_backlog",
    }
    assert not _git_command_lines(tree)
