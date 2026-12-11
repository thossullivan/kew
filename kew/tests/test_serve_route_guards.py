"""Structural authorization coverage for EVERY route the serve app exposes.

The #1662 archetype: an unguarded route passed every suite because nothing
enumerated ``app.routes``. This walk is total — mounts, nested routers and
app-level routes included — and every route must land in exactly one bucket:

* an API route carrying the guard its method shape requires;
* one of the two auth-bootstrap exemptions;
* a NAMED non-API exemption with its reason.

Anything else fails, so a new route (or a new mount) cannot slip in unguarded.
"""

from contextlib import nullcontext
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from starlette.routing import Mount, Route, WebSocketRoute

from kew.serve.app import create_app
from kew.serve.security import read_guard, require_write, sensitive_read

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_UNGUARDED_API_ROUTES = {
    ("/api/auth/login", frozenset({"POST"})): "session bootstrap",
    ("/api/auth/session", frozenset({"GET"})): "authentication health probe",
}

_EXEMPT_NON_API_ROUTES = {
    ("/{_path:path}", frozenset({"GET"})): "missing-build placeholder (reads nothing)",
}

_EXEMPT_MOUNT_PATH = ""


def _is_exempt_mount(route: Mount) -> bool:
    return route.path == _EXEMPT_MOUNT_PATH and isinstance(route.app, StaticFiles)


_SENSITIVE_READS = {("/api/runs/{run_id}/prompt", frozenset({"GET"}))}


def _walk(routes: list[Any], prefix: str = "") -> list[tuple[str, Any]]:
    """Every route reachable from ``routes``, with mount prefixes applied."""
    found: list[tuple[str, Any]] = []
    for route in routes:
        if isinstance(route, Mount):
            if _is_exempt_mount(route):
                continue
            sub = getattr(route.app, "routes", None)
            assert sub is not None, (
                f"unlisted mount {prefix + route.path!r} ({route.name!r})"
            )
            found.extend(_walk(sub, prefix + route.path))
            continue
        candidates = getattr(route, "effective_candidates", None)
        if callable(candidates) and not hasattr(route, "path"):
            found.extend(_walk(list(candidates()), prefix))
            continue
        found.append((prefix + route.path, route))
    return found


def _classify(app: FastAPI) -> tuple[list[tuple[str, Any]], list[str]]:
    """Return (api_routes, problems) over the total walk."""
    api: list[tuple[str, Any]] = []
    problems: list[str] = []
    for path, route in _walk(app.routes):
        if isinstance(route, WebSocketRoute):
            problems.append(f"websocket route {path} has no guard model")
            continue
        methods = frozenset(getattr(route, "methods", None) or ())
        if path.startswith("/api/"):
            if not hasattr(route, "dependant"):
                problems.append(
                    f"raw route {','.join(sorted(methods))} {path} cannot carry a guard"
                )
                continue
            api.append((path, route))
            continue
        if (
            isinstance(route, (APIRoute, Route))
            and (path, methods) in _EXEMPT_NON_API_ROUTES
        ):
            continue
        problems.append(f"unlisted non-API route {','.join(sorted(methods))} {path}")
    return api, problems


def _assert_route_guards(app: FastAPI) -> None:
    api, problems = _classify(app)
    assert not problems, "\n".join(problems)

    identities = {(path, frozenset(route.methods)) for path, route in api}
    assert _UNGUARDED_API_ROUTES.keys() <= identities, "an allowlisted route vanished"
    assert identities >= _SENSITIVE_READS, "a sensitive read route vanished"

    for path, route in api:
        identity = (path, frozenset(route.methods))
        if identity in _UNGUARDED_API_ROUTES:
            continue
        dependencies = {dependency.call for dependency in route.dependant.dependencies}
        required_guard = require_write if route.methods & _WRITE_METHODS else read_guard
        assert required_guard in dependencies, (
            f"{','.join(sorted(route.methods))} {path} lacks {required_guard.__name__}"
        )
        if identity in _SENSITIVE_READS:
            assert sensitive_read in dependencies, f"{path} lacks sensitive_read"


def _app(static_dir: Path | None = None) -> FastAPI:
    return create_app(
        lambda: nullcontext(object()), repo_dir=Path("."), static_dir=static_dir
    )


def test_every_route_is_guarded_or_named_exempt() -> None:
    _assert_route_guards(_app())


def test_every_named_exemption_still_matches_a_route() -> None:
    routes = {
        (path, frozenset(getattr(route, "methods", None) or ()))
        for path, route in _walk(_app().routes)
    }
    stale = sorted(path for path, _ in _EXEMPT_NON_API_ROUTES.keys() - routes)
    assert not stale, f"exempt entries match no route: {stale}"


def test_every_route_is_guarded_with_the_bundle_mounted(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html></html>")
    app = _app(static_dir=tmp_path)
    mounts = [r for r in app.routes if isinstance(r, Mount)]
    assert [(m.path, type(m.app).__name__) for m in mounts] == [("", "SPAStaticFiles")]
    _assert_route_guards(app)
    api, _ = _classify(app)
    assert len(api) >= 44, len(api)


def test_a_mount_cannot_hide_behind_the_static_name(tmp_path: Path) -> None:
    app = _app()
    (tmp_path / "x.txt").write_text("x")
    app.mount("/api/files", StaticFiles(directory=str(tmp_path)), name="static")
    try:
        _assert_route_guards(app)
    except AssertionError as exc:
        assert "/api/files" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("a non-root mount named 'static' passed the walk")


def test_a_root_mount_must_be_a_file_server(tmp_path: Path) -> None:
    app = _app()
    sub = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @sub.get("/leak")
    async def _leak() -> dict[str, str]:  # pragma: no cover - never called
        return {"leak": "x"}

    app.mount("/", sub, name="static")
    try:
        _assert_route_guards(app)
    except AssertionError as exc:
        assert "/leak" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("a non-file-server root mount passed the walk")


def test_api_route_count_is_pinned() -> None:
    api, _ = _classify(_app())
    assert len(api) >= 44, len(api)


def test_walk_catches_an_unguarded_mounted_sub_app() -> None:
    app = _app()
    sub = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @sub.get("/leak")
    async def _leak() -> dict[str, str]:  # pragma: no cover - never called
        return {"leak": "x"}

    app.mount("/api/sub", sub)
    try:
        _assert_route_guards(app)
    except AssertionError as exc:
        assert "/api/sub/leak" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("an unguarded mounted route passed the walk")


def test_walk_catches_an_unguarded_app_level_route() -> None:
    app = _app()

    @app.get("/export")
    async def _export() -> dict[str, str]:  # pragma: no cover - never called
        return {"data": "x"}

    try:
        _assert_route_guards(app)
    except AssertionError as exc:
        assert "/export" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("an unguarded app-level route passed the walk")
