"""Shared test fixtures for kew."""

import atexit
import contextlib
import itertools
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support import (
    group_leaks,
    repo_inventory,
    required_tools,
    serial_phase,
    shard,
    tree_scan,
)

import kew.audit as _kew_audit
import kew.cli as _kew_cli
import kew.config as _kew_config
import kew.graph.adapters.github_native as _kew_github_native
import kew.publication as _kew_publication
import kew.repo_host as _kew_repo_host
import kew.sandbox as _kew_sandbox
import kew.selector as _kew_selector
import kew.subprocess_utils as _kew_subprocess_utils
import kew.work_dirs as _kew_work_dirs

_REPO_ROOT = Path(__file__).resolve().parent.parent
_REPO_DISPATCH_DB = _REPO_ROOT / "logs" / "dispatch" / "dispatch.db"
_SESSION_LOG_DIR = tempfile.mkdtemp(prefix="kew-test-logs-")
_SESSION_WORKTREE_DIR = tempfile.mkdtemp(prefix="kew-test-worktrees-")
_SESSION_CODEX_HOME = Path(tempfile.mkdtemp(prefix="kew-test-codex-"))
(_SESSION_CODEX_HOME / "auth.json").write_text(
    '{"tokens": {"access_token": "kew-placeholder-hermetic-codex-0123"}}',
    encoding="utf-8",
)
_SESSION_FAKE_RUNNER = Path(_SESSION_LOG_DIR) / "kew-test-runner"
_SESSION_FAKE_RUNNER.write_text(
    "#!/bin/sh\n"
    'if [ "$1" = "--version" ]; then\n'
    "  printf '%s\\n' 'codex-cli 999.0.0'\n"
    'elif [ "$1" = "auth" ]; then\n'
    "  printf '%s\\n' '{\"loggedIn\": true}'\n"
    "fi\n",
    encoding="utf-8",
)
_SESSION_FAKE_RUNNER.chmod(0o755)
_RUNNER_BINARIES = frozenset(
    binary for binary, _hint in _kew_subprocess_utils.RUNNER_REQUIREMENTS.values()
)
_kew_config._DEFAULT_LOG_DIR_OVERRIDE = _SESSION_LOG_DIR
_kew_config._DEFAULT_WORKTREE_BASE_OVERRIDE = _SESSION_WORKTREE_DIR

atexit.register(shutil.rmtree, _SESSION_LOG_DIR, True)
atexit.register(shutil.rmtree, _SESSION_WORKTREE_DIR, True)
atexit.register(shutil.rmtree, _SESSION_CODEX_HOME, True)

_PROCESS_SPAWN_EVENTS = frozenset(
    {
        "subprocess.Popen",
        "os.fork",
        "os.forkpty",
        "os.posix_spawn",
        "os.posix_spawnp",
        "os.system",
        "os.spawn",
    }
)
_spawn_counter = 0
_worker_group_baseline: dict[int, str] | None = None
_group_leak_guard_unavailable: bool = False
_work_root_seq = itertools.count()


def _count_process_spawns(event: str, _args: tuple[Any, ...]) -> None:
    global _spawn_counter
    if event in _PROCESS_SPAWN_EVENTS:
        _spawn_counter += 1


sys.addaudithook(_count_process_spawns)
with contextlib.suppress(ImportError):
    import _posixsubprocess

    _real_fork_exec = _posixsubprocess.fork_exec

    def _counted_fork_exec(*args: Any, **kwargs: Any) -> Any:
        global _spawn_counter
        _spawn_counter += 1
        return _real_fork_exec(*args, **kwargs)

    _posixsubprocess.fork_exec = _counted_fork_exec


_SECRET_ENV_PREFIXES = ("GH_", "GITHUB_", "LINEAR_", "ANTHROPIC_", "OPENROUTER_")
_SECRET_ENV_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET")
_SECRET_ENV_NAMES = frozenset({"CLAUDE_CODE_OAUTH_TOKEN"})


def is_secret_env_name(name: str) -> bool:
    """Whether an environment variable name is one the suite must never hold."""
    return (
        name in _SECRET_ENV_NAMES
        or name.startswith(_SECRET_ENV_PREFIXES)
        or name.endswith(_SECRET_ENV_SUFFIXES)
    )


_LIVE_ROUND_OPT_IN = "KEW_LIVE_OPENSHELL"
_LIVE_ROUND_FIXTURE = "live_round_credentials"
_held_for_live_round: dict[str, str] = {}


def _live_round_swept_names() -> frozenset[str]:
    """The variables the round sweeps its sandbox for: claude-code's own."""
    from kew.sandbox import runner_credential_env_vars

    return frozenset(runner_credential_env_vars("claude-code"))


def _scrub_secret_env() -> list[str]:
    """Remove every secret-looking variable from ``os.environ``; name them."""
    removed = [name for name in os.environ if is_secret_env_name(name)]
    held = (
        _live_round_swept_names()
        if os.environ.get(_LIVE_ROUND_OPT_IN) == "1"
        else frozenset()
    )
    for name in removed:
        if name in held:
            _held_for_live_round[name] = os.environ[name]
        del os.environ[name]
    return removed


def _release_live_round_credentials() -> dict[str, str]:
    """Move the held values out of this module, leaving nothing behind."""
    taken = dict(_held_for_live_round)
    _held_for_live_round.clear()
    return taken


@pytest.fixture
def live_round_credentials() -> Generator[dict[str, str]]:
    """The operator credentials removed from a live-round run's environment.

    Empty unless this run opted in to the live OpenShell round, which is the
    only requester. The first request takes the values;
    any later one gets an empty mapping, which the round refuses rather than
    sweeping for nothing.
    """
    taken = _release_live_round_credentials()
    try:
        yield taken
    finally:
        taken.clear()


def pytest_collection_finish(session: pytest.Session) -> None:
    """Drop the live-round hold when nothing collected will ever take it."""
    if not any(
        _LIVE_ROUND_FIXTURE in getattr(item, "fixturenames", ())
        for item in session.items
    ):
        _release_live_round_credentials().clear()


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Whatever the round did not take is not kept past the session either."""
    _release_live_round_credentials().clear()


_scrub_secret_env()


@pytest.fixture(scope="session", autouse=True)
def _worker_owns_its_group() -> None:
    """Give each xdist worker a process group of its own and record its baseline.

    Admission does this anyway (``exclusive_owner_pid``), but only on the
    worker an admission test lands on, and only from then on. Until then the
    worker shares its group with the controller and every sibling, so the
    guard below would read their children as this test's. Doing it up front
    makes the guard's group this worker's alone, whatever order the tests run
    in. Only workers: a plain run may own the terminal, and leaving the
    foreground group would stop it at its first read.
    """
    global _worker_group_baseline, _group_leak_guard_unavailable
    if os.environ.get("PYTEST_XDIST_WORKER") and os.getpgrp() != os.getpid():
        os.setpgid(0, 0)
    try:
        _worker_group_baseline = group_leaks.group_members()
        _group_leak_guard_unavailable = False
    except PermissionError:
        _worker_group_baseline = None
        _group_leak_guard_unavailable = True


@pytest.fixture(autouse=True)
def _no_child_left_in_the_group(_worker_owns_its_group: None) -> Generator[None]:
    """Fail the test that leaves a live process in this worker's group.

    Tracks process creation via a CPython audit hook so pure in-process tests
    skip ``/proc`` and ``ps`` scans completely, while any test that spawns a
    child process is verified against the worker's group baseline on teardown.
    """
    spawns_before = _spawn_counter
    yield
    if _group_leak_guard_unavailable or _spawn_counter == spawns_before:
        return
    baseline = (
        _worker_group_baseline
        if _worker_group_baseline is not None
        else group_leaks.group_members()
    )
    leaked = group_leaks.left_behind(baseline)
    if leaked:
        group_leaks.reap(leaked)
        pytest.fail(
            "left a live process in the worker's process group, which every "
            "later admission on this worker refuses as a foreign peer: "
            f"{group_leaks.describe(leaked)}. Start it in its own session, and "
            "kill and wait for it in teardown.",
            pytrace=False,
        )


@pytest.fixture(scope="session", autouse=True)
def _no_operator_secrets_in_env() -> None:
    """Keep known secret variables out of ``os.environ`` for the whole run."""
    _scrub_secret_env()


_real_which = shutil.which
_SESSION_GH = _real_which("gh")
_OPERATOR_GH = os.path.realpath(_SESSION_GH) if _SESSION_GH else None


def _launch_target(args: Any, executable: Any, env: Any) -> str | None:
    """The executable a ``Popen`` is about to start, as a real path."""
    target = ""
    if executable is not None:
        target = os.fsdecode(executable)
    elif isinstance(args, str | bytes | os.PathLike):
        with contextlib.suppress(ValueError, IndexError):
            target = shlex.split(os.fsdecode(args))[0]
    elif argv := list(args):
        target = os.fsdecode(argv[0])
    if not target:
        return None
    if os.sep not in target:
        search = env.get("PATH", env.get(b"PATH")) if env else None
        found = _real_which(target, path=os.fsdecode(search) if search else None)
        if found is None:
            return None
        target = found
    return os.path.realpath(target)


@pytest.fixture(autouse=True)
def _no_operator_gh(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Generator[None]:
    """Refuse, and fail the test for, any launch of the session's real ``gh``."""
    if _OPERATOR_GH is None:
        yield
        return
    refused: list[str] = []
    launch = subprocess.Popen._execute_child  # type: ignore[attr-defined]

    def _guarded(self: Any, args: Any, executable: Any, *rest: Any) -> Any:
        if _launch_target(args, executable, rest[4]) == _OPERATOR_GH:
            argv = [args] if isinstance(args, str | bytes) else list(args)
            refused.append(" ".join(["gh", *map(os.fsdecode, argv[1:5])]))
            raise PermissionError(
                f"{request.node.nodeid} launched the operator's gh "
                f"({_OPERATOR_GH}): {args!r}. Fake the forge: replace the "
                "run/Popen it calls, or put a stub gh on PATH."
            )
        return launch(self, args, executable, *rest)

    monkeypatch.setattr(subprocess.Popen, "_execute_child", _guarded)
    yield
    if refused:
        pytest.fail(
            f"{request.node.nodeid} launched the operator's gh "
            f"({_OPERATOR_GH}) {len(refused)} time(s), refused: "
            f"{'; '.join(refused)}. Tests reach GitHub only through a fake: "
            "replace the run/Popen the code calls, or put a stub gh on PATH.",
            pytrace=False,
        )


_FORGE_REPO_VIEW = '{"url": "https://github.com/owner/repo"}\n'


@pytest.fixture(autouse=True)
def _repo_host_reads_no_operator_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer :func:`kew.repo_host.repo_host`'s ``gh repo view`` as the forge
    would, where it would otherwise launch the operator's ``gh``.

    ``kew epic status`` and ``kew graph status`` resolve the forge host from
    the checkout's ``origin``, and fall back to ``gh repo view`` when origin
    names no forge, as in the bundle clone a local verify runs in. Which test
    got there first was down to xdist order, because the answer is cached for
    the process. Here the cache starts empty for every test, ``git remote
    get-url`` stays real, and only a launch of the session's own ``gh`` —
    the one :func:`_no_operator_gh` refuses — is answered instead. A stub
    ``gh`` a test puts on PATH, a ``run_fn`` it passes, or a ``run`` it
    patches still decides, so a test of a ``gh`` failure still sees one.
    """
    monkeypatch.setattr(_kew_repo_host, "_REPO_HOST_BY_ROOT", {})
    if _OPERATOR_GH is None:
        return
    launch = _kew_repo_host.run

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "repo", "view"]:
            with contextlib.suppress(ValueError):
                resolved = _kew_subprocess_utils.resolve_cmd(cmd)[0]
                if os.path.realpath(resolved) == _OPERATOR_GH:
                    return subprocess.CompletedProcess(cmd, 0, _FORGE_REPO_VIEW, "")
        return launch(cmd, **kwargs)

    monkeypatch.setattr(_kew_repo_host, "run", _run)


@pytest.fixture(autouse=True)
def _publication_auth_reads_no_operator_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep foreground publication token capture off the operator's ``gh``."""
    _kew_publication.clear_foreground_publication_token()
    if _OPERATOR_GH is None:
        return
    launch = _kew_publication.run

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "auth", "token"]:
            with contextlib.suppress(ValueError):
                resolved = _kew_subprocess_utils.resolve_cmd(cmd)[0]
                if os.path.realpath(resolved) == _OPERATOR_GH:
                    return subprocess.CompletedProcess(cmd, 1, "", "")
        return launch(cmd, **kwargs)

    monkeypatch.setattr(_kew_publication, "run", _run)


def _noop_sleep(_seconds: float) -> None:
    return None


def _const_daemon_cpu_count(_runtime: Any) -> int:
    return 4


def _const_no_runtime(_config: Any) -> None:
    return None


@pytest.fixture(autouse=True)
def _hermetic_test_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[None]:
    """Isolate env vars, default paths, temp root, CWD, and global caches per test."""
    work_root = str(tmp_path.parent / f"kew-work-root-{next(_work_root_seq)}")
    temp_root = tmp_path / "tmp"
    temp_root.mkdir(exist_ok=True)
    monkeypatch.setenv("KEW_READINESS_HMAC_KEY_PATH", str(tmp_path / "readiness.key"))
    monkeypatch.setenv("KEW_HOST_LOCK_DIR", str(tmp_path / "host-locks"))
    monkeypatch.setenv("KEW_WORK_ROOT", work_root)
    monkeypatch.setenv("CODEX_HOME", str(_SESSION_CODEX_HOME))
    monkeypatch.setenv("KEW_NO_UPDATE_CHECK", "1")
    monkeypatch.delenv(required_tools.ENV, raising=False)
    monkeypatch.setattr(_kew_work_dirs, "_configured", work_root)
    monkeypatch.setattr(_kew_work_dirs, "_ledger", None)
    monkeypatch.setattr(
        _kew_config, "_DEFAULT_LOG_DIR_OVERRIDE", str(tmp_path / "kew-logs")
    )
    monkeypatch.setattr(
        _kew_config,
        "_DEFAULT_WORKTREE_BASE_OVERRIDE",
        str(tmp_path / "kew-worktrees"),
    )
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    monkeypatch.setattr(_kew_cli, "project_root", lambda: tmp_path)
    monkeypatch.setattr(_kew_selector.time, "sleep", _noop_sleep)

    original_project = os.environ.get("KEW_PROJECT")
    cwd = os.getcwd()
    saved_tools = dict(_kew_subprocess_utils.TOOL_PATHS)
    preexisting_db = _REPO_DISPATCH_DB.exists()
    magic_mock_path = Path("MagicMock")
    preexisting_mock_path = magic_mock_path.exists()
    _kew_github_native.reset_linkage_probe_cache()
    _kew_audit.set_audit_context(repo=None)
    _kew_publication.clear_foreground_publication_token()

    yield

    _kew_publication.clear_foreground_publication_token()
    _kew_audit.set_audit_context(repo=None)
    _kew_github_native.reset_linkage_probe_cache()
    _kew_subprocess_utils.TOOL_PATHS.clear()
    _kew_subprocess_utils.TOOL_PATHS.update(saved_tools)
    shutil.rmtree(work_root, ignore_errors=True)
    with contextlib.suppress(OSError):
        os.chdir(cwd)
    if original_project is None:
        os.environ.pop("KEW_PROJECT", None)
    else:
        os.environ["KEW_PROJECT"] = original_project
    if _REPO_DISPATCH_DB.exists() and not preexisting_db:
        _REPO_DISPATCH_DB.unlink(missing_ok=True)
        pytest.fail(
            "A test opened the repo-local logs/dispatch/dispatch.db instead of "
            "an isolated tmp dir. Point the CLI at KEW_LOG_DIR / a tmp_path log "
            f"dir (see conftest._hermetic_log_dir). Removed: {_REPO_DISPATCH_DB}"
        )
    if magic_mock_path.exists() and not preexisting_mock_path:
        shutil.rmtree(magic_mock_path, ignore_errors=True)
        pytest.fail(
            "A mock reached path-building code and wrote to the working tree: "
            f"{magic_mock_path.resolve()}. A MagicMock passed where a real path was "
            "expected does not raise — os.fspath() returns 'MagicMock/<name>/<id>' "
            "and the write lands under the CWD. Give the mock a real tmp_path value."
        )


@pytest.fixture
def real_ci_approval_revoke() -> None:
    """Opt out of the suite's stubbed CI-approval revoke."""


_CI_APPROVAL_REVOKE_BINDINGS = (
    "kew.dispatch_core",
    "kew.review",
    "kew.ci_fix",
    "kew.resolve",
    "kew.security_certify",
)
_CI_APPROVAL_REVOKE_MODULES: tuple[Any, ...] | None = None


def _noop_revoke_ci_approval(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
    return ()


@pytest.fixture(autouse=True)
def _hermetic_ci_approval_revoke(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the pre-push CI-approval revoke off GitHub.

    Its own tests opt out with ``real_ci_approval_revoke``.
    """
    global _CI_APPROVAL_REVOKE_MODULES
    if "real_ci_approval_revoke" in request.fixturenames:
        return
    if _CI_APPROVAL_REVOKE_MODULES is None:
        import importlib

        _CI_APPROVAL_REVOKE_MODULES = tuple(
            importlib.import_module(name) for name in _CI_APPROVAL_REVOKE_BINDINGS
        )
    for module in _CI_APPROVAL_REVOKE_MODULES:
        monkeypatch.setattr(module, "revoke_ci_approval", _noop_revoke_ci_approval)


@pytest.fixture
def real_daemon_cpu_probe() -> None:
    """Opt out of the suite's stubbed container CPU-cap probe."""


@pytest.fixture(autouse=True)
def _hermetic_daemon_cpu_probe(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the container CPU-cap probe off the host daemon.

    ``resource_limit_args`` asks the runtime for its CPU count once per launch.
    A test that scripts ``subprocess_utils.run`` with an ordered
    sequence must not see that extra call, and no test may depend on the
    host's daemon. Four is the ceiling. The clamp's own tests opt out with
    ``real_daemon_cpu_probe``.
    """
    if "real_daemon_cpu_probe" in request.fixturenames:
        return

    monkeypatch.setattr(_kew_sandbox, "_daemon_cpu_count", _const_daemon_cpu_count)


@pytest.fixture
def real_runner_preflight() -> None:
    """Opt out of the suite's installed-runner baseline."""


@pytest.fixture(autouse=True)
def _hermetic_runner_binaries(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Make preflight discovery independent from tools installed on the host."""
    if "real_runner_preflight" in request.fixturenames:
        return

    real_which = _kew_subprocess_utils.shutil.which
    fake_runner_str = str(_SESSION_FAKE_RUNNER)

    def _which(command: str, mode: int = os.F_OK | os.X_OK, path: str | None = None):
        if command in _RUNNER_BINARIES:
            return fake_runner_str
        found = real_which(command, mode=mode, path=path)
        if command == "gh" and found is None:
            return fake_runner_str
        return found

    monkeypatch.setattr(_kew_subprocess_utils.shutil, "which", _which)


@pytest.fixture(autouse=True)
def _default_no_sandbox_runtime(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default the sandbox runtime probe to 'not found' across the suite."""
    if request.module.__name__.endswith("test_sandbox"):
        return

    _kew_sandbox.reset_runtime_cache()
    monkeypatch.setattr(_kew_sandbox, "detect_runtime_cached", _const_no_runtime)

    original = _kew_sandbox.resolve_effective_sandbox

    def _uncontained_by_default(
        config: _kew_config.SandboxConfig,
        *,
        runner: str,
        store: object | None = None,
        direct: bool = True,
        **route,
    ):
        if config.enabled != "auto" or config.dangerously_skip_containment:
            return original(config, runner=runner, store=store, direct=direct, **route)
        return original(
            config.model_copy(update={"dangerously_skip_containment": True}),
            runner=runner,
            store=store,
            direct=direct,
            **route,
        )

    monkeypatch.setattr(
        _kew_sandbox, "resolve_effective_sandbox", _uncontained_by_default
    )
    for module_name in ("kew.dispatch_core", "kew.dispatch_sandbox"):
        module = sys.modules.get(module_name)
        if module is not None and hasattr(module, "resolve_effective_sandbox"):
            monkeypatch.setattr(
                module, "resolve_effective_sandbox", _uncontained_by_default
            )


def make_started_event(ts: float = 1711000000.0) -> dict:
    return {
        "ts": ts,
        "type": "started",
        "runner": "claude-code",
        "model": "opus-4",
    }


def make_activity_event(msg: str, ts: float = 1711000010.0) -> dict:
    return {"ts": ts, "type": "activity", "msg": msg}


def make_tool_use_event(
    tool: str = "Read",
    target: str = "src/main.py",
    ts: float = 1711000020.0,
) -> dict:
    return {"ts": ts, "type": "tool_use", "tool": tool, "target": target}


def make_tokens_event(
    inp: int = 1000,
    out: int = 200,
    cost: float = 0.05,
    ts: float = 1711000030.0,
) -> dict:
    return {
        "ts": ts,
        "type": "tokens",
        "input": inp,
        "output": out,
        "cost_usd": cost,
    }


def make_finished_event(
    exit_code: int = 0,
    cost: float = 0.12,
    ts: float = 1711000060.0,
) -> dict:
    return {
        "ts": ts,
        "type": "finished",
        "exit_code": exit_code,
        "cost_usd": cost,
    }


@pytest.fixture
def inbox_client():
    """Factory fixture: inbox_client(app, *, loopback_peer=False, tls=False).

    Sets base_url so the Host header is 127.0.0.1:8765 (accepted by
    HostHeaderMiddleware).  When loopback_peer=True, injects a loopback ASGI
    scope client so _peer_is_loopback() returns True.  The default (False)
    simulates a non-loopback client; pass loopback_peer=True explicitly when
    the test needs the loopback-peer free-read path.

    tls=True makes the client speak https.  Exposed mode sets `Secure` on the
    session cookies, and a cookie jar will not send a Secure cookie back
    over http — so a test that logs in under expose and then expects an
    authenticated read must model the browser's side of the TLS proxy, not
    kew's plaintext hop behind it.
    """

    def factory(app, *, loopback_peer: bool = False, tls: bool = False):
        scheme = "https" if tls else "http"
        kwargs: dict = {"base_url": f"{scheme}://127.0.0.1:8765"}
        if loopback_peer:
            kwargs["client"] = ("127.0.0.1", 50000)
        return TestClient(app, **kwargs)

    return factory


class MockSelector:
    """Fake selector that always reports ready so readline() proceeds immediately."""

    def register(self, fileobj, events, data=None):
        pass

    def unregister(self, fileobj):
        pass

    def select(self, timeout=None):
        return [True]

    def close(self):
        pass


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    for item in items:
        if serial_phase.needs_the_serial_phase(str(item.path)):
            item.add_marker(pytest.mark.serial)
    repo_inventory.record_collection(items)


def pytest_addoption(parser: pytest.Parser) -> None:
    """``--shard=K/N`` — run the K-th of N balanced groups.

    Lives here because pytest only honours ``pytest_addoption`` in the conftest
    at the tests root; the option's whole implementation is
    ``tests/support/shard.py``, registered as a plugin below so its deselection
    can run after pytest's ``-m`` deselection rather than before it.
    """
    parser.getgroup("kew").addoption(
        "--shard",
        dest="shard",
        default=None,
        metavar="K/N",
        help=(
            "run only the K-th of N groups, balanced by the durations recorded "
            "in tests/.test_durations.json; the N runs together are exactly the "
            "unsharded selection (#2344)"
        ),
    )


SHARD_PLUGIN_NAME = "kew-test-shard"

REQUIRED_TOOLS_PLUGIN_NAME = "kew-required-tools"


def pytest_configure(config: pytest.Config) -> None:
    spec = config.getoption("shard", default=None)
    if spec:
        shard.parse_shard(spec)
    if not config.pluginmanager.hasplugin(SHARD_PLUGIN_NAME):
        config.pluginmanager.register(shard, SHARD_PLUGIN_NAME)
    if not config.pluginmanager.hasplugin(REQUIRED_TOOLS_PLUGIN_NAME):
        config.pluginmanager.register(required_tools, REQUIRED_TOOLS_PLUGIN_NAME)


def pytest_report_header(config: pytest.Config) -> list[str] | None:
    lines = []
    scanned = tree_scan.override_header()
    if scanned:
        lines.append(scanned)
    return lines or None


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    scanned = tree_scan.override_header()
    if scanned:
        terminalreporter.write_line(scanned)
