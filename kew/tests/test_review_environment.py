"""The host installs the review checkout's locked dependencies before review."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kew import review_environment
from kew.config import DispatchConfig
from kew.review_dispatch import _REVIEW_RUNTIME_GUIDANCE
from kew.review_environment import Transcript
from kew.sandbox import build_run_argv

IMAGE = "kew-agent:test"
SYNC = [
    "sync",
    "--locked",
    "--all-groups",
    "--no-managed-python",
    "--no-python-downloads",
    "--link-mode",
    "copy",
    "--project",
    "/work/kew",
]
CHECK = [
    "run",
    "--offline",
    "--no-sync",
    "--no-python-downloads",
    "--project",
    "/work/kew",
    "python",
    "-I",
    "-S",
    "-c",
    "import sys; print('kew-interpreter ' + sys.executable, flush=True); "
    "import site; site.main(); import pytest, kew",
]
PS = ["docker", "ps", "-a", "--filter", "name=kew-s-env", "--format", "{{.Names}}"]
INTERPRETER = "/work/kew/.venv/bin/python"


def _checkout(tmp_path: Path, *, lock: bool = True) -> Path:
    checkout = tmp_path / "review-checkout"
    (checkout / "kew").mkdir(parents=True)
    (checkout / ".git").mkdir()
    (checkout / ".git" / "HEAD").write_text("ref: refs/heads/x\n")
    (checkout / ".kew-prompt.txt").write_text("trusted prompt\n")
    (checkout / "CLAUDE.md").write_text("masked\n")
    (checkout / "CLAUDE.local.md").write_text("masked\n")
    (checkout / "AGENTS.md").write_text("masked\n")
    (checkout / ".mcp.json").write_text("{}\n")
    (checkout / ".claude").mkdir()
    (checkout / "kew" / "pyproject.toml").write_text("[project]\nname='kew'\n")
    if lock:
        (checkout / "kew" / "uv.lock").write_text("version = 1\n")
    return checkout


def _config() -> DispatchConfig:
    config = DispatchConfig()
    config.sandbox.runtime = "docker"
    return config


def _mount_of(argv: list[str]) -> Path:
    source = next(a for a in argv if a.endswith(":/work"))
    return Path(source[: -len(":/work")])


class _Runs:
    """A fake for _run_bounded: records calls, simulates the install per label."""

    def __init__(
        self,
        *,
        sync_exit: int = 0,
        check_exit: int = 0,
        make_venv: bool = True,
        first: str = INTERPRETER,
        tail: tuple[str, ...] = (INTERPRETER,),
    ):
        self.calls: list[dict[str, Any]] = []
        self.sync_exit = sync_exit
        self.check_exit = check_exit
        self.make_venv = make_venv
        self.first = first
        self.tail = list(tail)

    def __call__(
        self,
        argv,
        mount,
        timeout_seconds,
        *,
        label,
        launch=None,
        proxy_environment="none",
    ):
        self.calls.append(
            {
                "argv": list(argv),
                "mount": Path(mount),
                "timeout": timeout_seconds,
                "label": label,
            }
        )
        if label == "uv sync":
            if self.make_venv:
                (Path(mount) / "kew" / ".venv").mkdir()
                (Path(mount) / "kew" / ".venv" / "pyvenv.cfg").write_text(
                    "home = /usr\n"
                )
            return Transcript(
                self.sync_exit, "Resolved 78 packages", ["Resolved 78 packages"]
            )
        return Transcript(self.check_exit, self.first, self.tail)


def _provision(checkout: Path, slug: str = "sfd-1") -> bool:
    return review_environment.provision_review_environment(
        _config(), image=IMAGE, runner="claude-code", checkout_dir=checkout, slug=slug
    )


def _no_container(*_a, **_k):
    pytest.fail("no container must run")


def test_the_copy_budget_counts_allocated_size_not_length() -> None:
    st = SimpleNamespace(st_size=1, st_blocks=8)
    assert review_environment._allocated_size(st) == 4096
    assert (
        review_environment._allocated_size(SimpleNamespace(st_size=9000, st_blocks=8))
        == 9000
    )
    assert review_environment._allocated_size(SimpleNamespace(st_size=5)) == 5


def test_the_copier_stops_inside_a_file_that_passes_the_quota(tmp_path: Path) -> None:
    """Bytes are charged before they are written: a file that grew past the
    quota is cut off at the quota, not copied and then refused."""
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * (3 * 1024 * 1024))
    dst = tmp_path / "dst.bin"
    copier = review_environment._BoundedCopier(int(1.5 * 1024 * 1024))
    with pytest.raises(review_environment._CopyQuotaExceeded):
        copier(src, dst)
    # The actual budget: the overhead plus whole chunks under the quota.
    assert dst.stat().st_size <= int(1.5 * 1024 * 1024) - 4096
    assert dst.stat().st_size < src.stat().st_size


def test_the_copier_starts_from_what_the_walk_already_charged(tmp_path: Path) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * 80)
    copier = review_environment._BoundedCopier(4096 + 100, charged=60)
    with pytest.raises(review_environment._CopyQuotaExceeded):
        copier(src, tmp_path / "dst.bin")
    assert review_environment._BoundedCopier(4096 + 100, charged=10)(
        src, tmp_path / "dst2.bin"
    ) == str(tmp_path / "dst2.bin")
    assert (tmp_path / "dst2.bin").read_bytes() == b"x" * 80


def test_the_copier_stops_at_the_free_space_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(b"x")
    monkeypatch.setattr(
        review_environment.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=1, used=0, free=0),
    )
    with pytest.raises(review_environment._CopyQuotaExceeded, match="free-space floor"):
        review_environment._BoundedCopier(10**9)(src, tmp_path / "dst.bin")


class _Daemon:
    """A fake subprocess_utils.run for the absence probe and removal."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, cmd, *, check, timeout):
        self.calls.append(list(cmd))
        answer = self.answers.pop(0) if self.answers else (0, "")
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(returncode=answer[0], stdout=answer[1], stderr="")


def _bounded_argv(tmp_path: Path) -> tuple[list[str], Path]:
    mount = tmp_path / "copy"
    mount.mkdir(exist_ok=True)
    return (
        build_run_argv(
            runtime="docker",
            image=IMAGE,
            checkout_dir=mount,
            slug="s-env",
            network="allowlist",
            runner="claude-code",
            entrypoint="uv",
            command=SYNC,
            credential_environment={},
        ),
        mount,
    )


def _fake_handle(
    monkeypatch: pytest.MonkeyPatch,
    created: dict[str, Any],
    *,
    lines=("Resolved 78 packages\n",),
    raise_in_iter: BaseException | None = None,
    wait_raises: BaseException | None = None,
    wait_returns: int = 0,
    container_id: str | None = "abc123",
    settled: bool = True,
    settle_raises: BaseException | None = None,
    order: list[str] | None = None,
):
    class FakeHandle:
        def __init__(self, proc, name, runtime, **kwargs):
            created.update(name=name, runtime=runtime, **kwargs)
            self.container_id = None

        def __iter__(self):
            if raise_in_iter is not None:
                raise raise_in_iter
            yield from lines

        def wait(self, timeout=None):
            created["wait_timeout"] = timeout
            if wait_raises is not None:
                raise wait_raises
            self.container_id = container_id
            return wait_returns

        def settle_client(self, timeout):
            created["settle_timeout"] = timeout
            if order is not None:
                order.append("settle")
            if settle_raises is not None:
                raise settle_raises
            return settled

    monkeypatch.setattr(review_environment, "ContainerHandle", FakeHandle)

    def popen(argv):
        return object()

    monkeypatch.setattr(review_environment.subprocess_utils, "popen", popen)
    return popen


def test_run_bounded_uses_the_sandbox_handle_with_the_copy_quota_wall_clock_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv, mount = _bounded_argv(tmp_path)
    created: dict[str, Any] = {}
    popen = _fake_handle(
        monkeypatch,
        created,
        lines=(
            "docker: CPU cap rejected, retrying\n",
            "kew-interpreter /work/kew/.venv/bin/python \n",
            "kew-interpreter /usr/bin/python3\n",
            "Resolved 78 packages\n",
        ),
    )
    daemon = _Daemon([(0, "")])
    monkeypatch.setattr(review_environment.subprocess_utils, "run", daemon)

    # The first TAGGED line binds: a runtime diagnostic before it (a CPU-cap
    # retry's first attempt) and any tagged line the PR prints after it are
    # ignored.
    assert review_environment._run_bounded(
        argv, mount, 123.0, label="uv sync"
    ) == Transcript(
        0,
        "/work/kew/.venv/bin/python",
        [
            "docker: CPU cap rejected, retrying",
            "kew-interpreter /work/kew/.venv/bin/python ",
            "kew-interpreter /usr/bin/python3",
            "Resolved 78 packages",
        ],
    )
    assert created["name"] == "kew-s-env"
    assert created["runtime"] == "docker"
    assert created["checkout_dir"] == mount
    assert created["wall_clock_seconds"] == 123.0
    assert created["cidfile"] is not None and created["launch_argv"] == argv
    assert created["cpu_retry_launcher"] is popen
    assert created["wait_timeout"] == 30.0 and created["settle_timeout"] == 30.0
    assert daemon.calls == [PS]


def test_an_aborted_launch_is_unconfirmed_even_when_nothing_is_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A streaming failure ends the launch before the client saw the container
    end; a creation still in flight can complete after the probe, so the
    client is settled, the daemon is asked, and the run stays unconfirmed."""
    argv, mount = _bounded_argv(tmp_path)
    order: list[str] = []
    _fake_handle(monkeypatch, {}, raise_in_iter=OSError("stream lost"), order=order)

    class Daemon(_Daemon):
        def __call__(self, cmd, *, check, timeout):
            order.append("probe")
            return super().__call__(cmd, check=check, timeout=timeout)

    monkeypatch.setattr(review_environment.subprocess_utils, "run", Daemon([(0, "")]))
    with pytest.raises(
        review_environment.ProvisioningUnconfirmed, match="aborted"
    ) as info:
        review_environment._run_bounded(argv, mount, 5.0, label="uv sync")
    assert order == ["settle", "probe"]
    assert isinstance(info.value.__cause__, OSError)

    # ... and a container still present after the failure is removed first.
    _fake_handle(monkeypatch, {}, raise_in_iter=OSError("stream lost"))
    daemon = _Daemon([(0, "kew-s-env\n"), (0, ""), (0, "kew-s-env\n")])
    monkeypatch.setattr(review_environment.subprocess_utils, "run", daemon)
    with pytest.raises(
        review_environment.ProvisioningUnconfirmed, match="confirmed gone"
    ):
        review_environment._run_bounded(argv, mount, 5.0, label="uv sync")


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"wait_returns": -9}, "by signal"),
        ({"container_id": None}, "without a creation record"),
        ({"wait_returns": 125, "container_id": None}, "without a creation record"),
    ],
    ids=["client-killed", "no-creation-record", "launch-refused-without-record"],
)
def test_a_client_that_did_not_see_the_launch_through_is_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs, reason
) -> None:
    """EOF then a signal exit, or an exit without the container id file the
    client writes on creation, does not prove the daemon finished with the
    request; the reviewer must not launch beside it."""
    argv, mount = _bounded_argv(tmp_path)
    _fake_handle(monkeypatch, {}, lines=(), **kwargs)
    daemon = _Daemon([(0, "")])
    monkeypatch.setattr(review_environment.subprocess_utils, "run", daemon)
    with pytest.raises(review_environment.ProvisioningUnconfirmed, match=reason):
        review_environment._run_bounded(argv, mount, 5.0, label="uv sync")
    assert daemon.calls == [PS], "the client is settled and the daemon asked first"


def test_a_created_container_that_failed_is_an_ordinary_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv, mount = _bounded_argv(tmp_path)
    _fake_handle(monkeypatch, {}, wait_returns=2, container_id="abc123")
    monkeypatch.setattr(review_environment.subprocess_utils, "run", _Daemon([(0, "")]))
    assert (
        review_environment._run_bounded(argv, mount, 5.0, label="uv sync").exit_code
        == 2
    )


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"settled": False}, "still running"),
        ({"wait_raises": subprocess.TimeoutExpired(["docker"], 30)}, "aborted"),
        ({"settle_raises": PermissionError("no kill")}, "could not be settled"),
    ],
    ids=["client-survives-kill", "client-wait-times-out", "settle-raises"],
)
def test_a_runtime_client_that_cannot_be_settled_is_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs, reason
) -> None:
    argv, mount = _bounded_argv(tmp_path)
    _fake_handle(monkeypatch, {}, **kwargs)
    daemon = _Daemon([(0, "")])
    monkeypatch.setattr(review_environment.subprocess_utils, "run", daemon)
    with pytest.raises(review_environment.ProvisioningUnconfirmed, match=reason):
        review_environment._run_bounded(argv, mount, 5.0, label="uv sync")


def test_absence_is_an_exact_name_comparison_on_either_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Docker lists names with a leading slash, Podman without; the filter is
    a substring match on both, so a sibling name is not this container."""
    argv, mount = _bounded_argv(tmp_path)
    for listing in ("kew-s-env-check\n", "/kew-s-env-check\nother\n", ""):
        _fake_handle(monkeypatch, {})
        daemon = _Daemon([(0, listing)])
        monkeypatch.setattr(review_environment.subprocess_utils, "run", daemon)
        assert (
            review_environment._run_bounded(argv, mount, 5.0, label="uv sync").exit_code
            == 0
        )
        assert daemon.calls == [PS]
    for listing in ("kew-s-env\n", "/kew-s-env\n", "other\n/kew-s-env\n"):
        _fake_handle(monkeypatch, {})
        daemon = _Daemon([(0, listing), (0, ""), (0, "")])
        monkeypatch.setattr(review_environment.subprocess_utils, "run", daemon)
        assert (
            review_environment._run_bounded(argv, mount, 5.0, label="uv sync").exit_code
            == 0
        )
        # Removed by the id the launch recorded, never the name.
        assert daemon.calls == [PS, ["docker", "rm", "-f", "abc123"], PS]


@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        (
            [(0, "kew-s-env\n"), (0, ""), (0, "kew-s-env\n")],
            "could not be confirmed gone",
        ),
        ([(1, "")], "the daemon did not answer"),
        ([subprocess.TimeoutExpired(["docker"], 10)], "the daemon did not answer"),
        (
            [(0, "kew-s-env\n"), subprocess.TimeoutExpired(["docker"], 30)],
            "could not be removed",
        ),
    ],
    ids=["still-present", "daemon-error", "probe-timeout", "removal-timeout"],
)
def test_anything_short_of_positive_absence_escalates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers, reason: str
) -> None:
    argv, mount = _bounded_argv(tmp_path)
    _fake_handle(monkeypatch, {})
    daemon = _Daemon(answers)
    monkeypatch.setattr(review_environment.subprocess_utils, "run", daemon)
    with pytest.raises(review_environment.ProvisioningUnconfirmed, match=reason):
        review_environment._run_bounded(argv, mount, 5.0, label="uv sync")


def test_reviewer_guidance_points_at_the_installed_environment() -> None:
    assert "/work/kew/.venv" in _REVIEW_RUNTIME_GUIDANCE
    assert "UV_PROJECT_ENVIRONMENT=/work/kew/.venv" in _REVIEW_RUNTIME_GUIDANCE
    assert (
        "uv run --offline --no-sync\n--no-python-downloads pytest"
        in _REVIEW_RUNTIME_GUIDANCE
    )
    assert "do not install" in _REVIEW_RUNTIME_GUIDANCE


def test_a_source_that_is_not_a_regular_file_is_refused_without_reading_it(
    tmp_path: Path,
) -> None:
    """A FIFO would block the host before any container timeout applies."""
    fifo = tmp_path / "src.fifo"
    os.mkfifo(fifo)
    with pytest.raises(
        review_environment._CopyQuotaExceeded, match="not a regular file"
    ):
        review_environment._BoundedCopier(10**9)(fifo, tmp_path / "dst.bin")
    assert not (tmp_path / "dst.bin").exists()


def test_the_copier_checks_the_floor_before_every_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * (3 * 1024 * 1024))
    dst = tmp_path / "dst.bin"
    answers = iter([10**12, 10**12, 0])
    monkeypatch.setattr(
        review_environment.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=1, used=0, free=next(answers, 0)),
    )
    with pytest.raises(review_environment._CopyQuotaExceeded, match="free-space floor"):
        review_environment._BoundedCopier(10**9)(src, dst)
    assert dst.stat().st_size < src.stat().st_size, "the copy stopped mid-file"


def test_a_destination_that_cannot_open_raises_its_own_error_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source descriptor is owned by its file object before the
    destination opens, so the failure surfaces as itself, not as a double
    close (EBADF) of an unrelated descriptor."""
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * 10)
    closed: list[int] = []
    real_close = os.close

    def counting_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(review_environment.os, "close", counting_close)
    with pytest.raises(FileNotFoundError):
        review_environment._BoundedCopier(10**9)(
            src, tmp_path / "missing-dir" / "dst.bin"
        )
    assert closed == [], "the file object, not os.close, released the descriptor"


def test_an_empty_first_tag_is_not_repaired_by_a_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv, mount = _bounded_argv(tmp_path)
    _fake_handle(
        monkeypatch,
        {},
        lines=("kew-interpreter \n", "kew-interpreter /work/kew/.venv/bin/python\n"),
    )
    monkeypatch.setattr(review_environment.subprocess_utils, "run", _Daemon([(0, "")]))
    assert (
        review_environment._run_bounded(argv, mount, 5.0, label="check").interpreter
        == ""
    )


def test_a_confirmation_failure_during_a_cancellation_stays_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation lands after the launch; the probe times out and the
    diagnostic write itself raises. Neither may turn into an ordinary failure
    that would let the provisioner remove the copy."""
    argv, mount = _bounded_argv(tmp_path)
    _fake_handle(monkeypatch, {}, raise_in_iter=KeyboardInterrupt())
    monkeypatch.setattr(
        review_environment.subprocess_utils,
        "run",
        _Daemon([subprocess.TimeoutExpired(["docker"], 10)]),
    )

    def sink_full(_message):
        raise OSError("diagnostic sink full")

    monkeypatch.setattr(review_environment, "_warn", sink_full)
    with pytest.raises(
        review_environment.ProvisioningUnconfirmed, match="confirmation itself failed"
    ):
        review_environment._run_bounded(argv, mount, 5.0, label="uv sync")


def test_a_handle_that_cannot_be_built_settles_the_started_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv, mount = _bounded_argv(tmp_path)
    events: list[str] = []

    class Proc:
        def poll(self):
            return None

        def kill(self):
            events.append("kill")

        def wait(self, timeout=None):
            events.append(f"wait:{timeout}")
            return -9

    monkeypatch.setattr(review_environment.subprocess_utils, "popen", lambda _a: Proc())

    def broken(*_a, **_k):
        raise RuntimeError("handle init failed")

    monkeypatch.setattr(review_environment, "ContainerHandle", broken)
    daemon = _Daemon([(0, "")])
    monkeypatch.setattr(review_environment.subprocess_utils, "run", daemon)
    with pytest.raises(review_environment.ProvisioningUnconfirmed, match="aborted"):
        review_environment._run_bounded(argv, mount, 5.0, label="uv sync")
    assert events == ["kill", "wait:30.0"]
    assert daemon.calls == [PS]


def test_a_failed_fdopen_closes_the_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(b"x")
    closed: list[int] = []
    real_close = os.close
    opened: list[int] = []
    real_open = os.open

    def recording_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def recording_close(fd):
        closed.append(fd)
        real_close(fd)

    def refusing_fdopen(fd, *args, **kwargs):
        raise PermissionError("audit hook rejected the open")

    monkeypatch.setattr(review_environment.os, "open", recording_open)
    monkeypatch.setattr(review_environment.os, "close", recording_close)
    monkeypatch.setattr(review_environment.io, "FileIO", refusing_fdopen)
    with pytest.raises(PermissionError):
        review_environment._BoundedCopier(10**9)(src, tmp_path / "dst.bin")
    assert closed == opened and len(opened) == 1


def test_a_destination_that_cannot_open_closes_the_source_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(b"x")
    handles: list[Any] = []
    real_fileio = review_environment.io.FileIO

    def tracking_fileio(fd, *args, **kwargs):
        handle = real_fileio(fd, *args, **kwargs)
        handles.append(handle)
        return handle

    monkeypatch.setattr(review_environment.io, "FileIO", tracking_fileio)
    with pytest.raises(FileNotFoundError):
        review_environment._BoundedCopier(10**9)(
            src, tmp_path / "missing-dir" / "dst.bin"
        )
    assert len(handles) == 1 and handles[0].closed


def test_an_uncertain_launch_fails_closed_whatever_the_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime client started; an allocation failure before the handle
    exists (or any other ordinary exception) must not become a False that
    lets the reviewer launch, and the copy must be retained."""
    checkout = _checkout(tmp_path)
    warnings: list[str] = []
    monkeypatch.setattr(review_environment, "_warn", warnings.append)
    started: list[str] = []
    monkeypatch.setattr(
        review_environment.subprocess_utils,
        "popen",
        lambda _a: started.append("client") or object(),
    )

    def out_of_memory(*_a, **_k):
        raise MemoryError

    monkeypatch.setattr(review_environment, "deque", out_of_memory)
    with pytest.raises(review_environment.ProvisioningUnconfirmed):
        _provision(checkout, "s")
    assert started == ["client"]
    retained = list(tmp_path.glob("kew-review-env-*"))
    assert len(retained) == 1 and any("retained at" in w for w in warnings)
    review_environment.shutil.rmtree(retained[0])


def test_a_confirmation_error_whose_text_cannot_be_built_is_still_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Unspeakable(OSError):
        def __str__(self):
            raise ValueError("no text")

    argv, mount = _bounded_argv(tmp_path)
    _fake_handle(
        monkeypatch, {}, raise_in_iter=KeyboardInterrupt(), settle_raises=Unspeakable()
    )
    monkeypatch.setattr(review_environment.subprocess_utils, "run", _Daemon([(0, "")]))
    with pytest.raises(review_environment.ProvisioningUnconfirmed, match="Unspeakable"):
        review_environment._run_bounded(argv, mount, 5.0, label="uv sync")


def test_the_launch_state_brackets_the_client_from_start_to_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv, mount = _bounded_argv(tmp_path)
    launch = review_environment._LaunchState()
    seen: list[bool] = []
    _fake_handle(monkeypatch, {})
    real_popen = review_environment.subprocess_utils.popen

    def observing_popen(a):
        seen.append(launch.uncertain)
        return real_popen(a)

    monkeypatch.setattr(review_environment.subprocess_utils, "popen", observing_popen)
    monkeypatch.setattr(review_environment.subprocess_utils, "run", _Daemon([(0, "")]))
    review_environment._run_bounded(argv, mount, 5.0, label="uv sync", launch=launch)
    assert seen == [True] and launch.uncertain is False

    # An aborted launch leaves it set.
    _fake_handle(monkeypatch, {}, raise_in_iter=OSError("stream lost"))
    monkeypatch.setattr(review_environment.subprocess_utils, "run", _Daemon([(0, "")]))
    with pytest.raises(review_environment.ProvisioningUnconfirmed):
        review_environment._run_bounded(
            argv, mount, 5.0, label="uv sync", launch=launch
        )
    assert launch.uncertain is True


def test_a_late_reader_failure_closes_the_descriptor_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The raw file object owns the descriptor before the buffered reader is
    built; a failure building the reader closes it through that object, not
    through a second os.close."""
    src = tmp_path / "src.bin"
    src.write_bytes(b"x")
    closed: list[int] = []
    real_close = os.close
    raws: list[Any] = []
    real_fileio = review_environment.io.FileIO

    def tracking_fileio(fd, *args, **kwargs):
        raw = real_fileio(fd, *args, **kwargs)
        raws.append(raw)
        return raw

    def out_of_memory(_raw):
        raise MemoryError

    monkeypatch.setattr(
        review_environment.os, "close", lambda fd: (closed.append(fd), real_close(fd))
    )
    monkeypatch.setattr(review_environment.io, "FileIO", tracking_fileio)
    monkeypatch.setattr(review_environment.io, "BufferedReader", out_of_memory)
    with pytest.raises(MemoryError):
        review_environment._BoundedCopier(10**9)(src, tmp_path / "dst.bin")
    assert closed == [], "no raw os.close after ownership moved to the file object"
    assert len(raws) == 1 and raws[0].closed


@pytest.mark.parametrize("padding", ["", "a" * 390])
def test_inherited_proxy_is_redacted_from_provisioning_warning(
    tmp_path, monkeypatch, caplog, padding
):
    secret = "http://user:s3cret@proxy.invalid:3128"
    monkeypatch.setenv("HTTP_PROXY", secret)
    config = _config()
    config.sandbox.proxy_environment = "inherit"
    mount = tmp_path / "copy"
    mount.mkdir()
    argv = review_environment._argv(config, IMAGE, "claude-code", mount, "s-env", SYNC)
    assert "HTTP_PROXY" in argv
    _fake_handle(
        monkeypatch, {}, lines=(f"failed {secret}{padding}\n",), wait_returns=2
    )
    monkeypatch.setattr(review_environment.subprocess_utils, "run", _Daemon([(0, "")]))
    transcript = review_environment._run_bounded(argv, mount, 5.0, label="uv sync")
    assert transcript.exit_code == 2
    assert "last output:" in caplog.text
    assert secret not in caplog.text
    assert "proxy.invalid" not in caplog.text
    assert secret not in repr(transcript.tail)


def test_provisioning_exception_description_redacts_inherited_proxy(monkeypatch):
    secret = "http://user:s3cret@proxy.invalid:3128"
    monkeypatch.setenv("HTTP_PROXY", secret)
    description = review_environment._describe(RuntimeError(f"failed {secret}"))
    assert description == "RuntimeError: failed <HTTP_PROXY redacted>"


# --- #1963/#3315: the provisioning container is removed by its recorded id ---

PROVISION = "kew-42-env"


def _launch_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any):
    from support.fake_docker import LaunchDocker

    from kew import subprocess_utils

    fake = LaunchDocker(tmp_path / "runtime", **kwargs)
    monkeypatch.setitem(subprocess_utils.TOOL_PATHS, "docker", str(fake.path))
    return fake


def test_a_left_provisioning_container_is_removed_by_the_id_its_launch_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _launch_docker(tmp_path, monkeypatch)
    ours = fake.add(PROVISION, {}, status="exited")

    review_environment._require_container_gone("docker", PROVISION, ours)

    assert fake.calls("rm") == [["rm", "-f", ours]]
    assert fake.containers() == {}


def test_a_container_under_the_name_that_is_not_the_recorded_one_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _launch_docker(tmp_path, monkeypatch)
    theirs = fake.add(PROVISION, {}, status="running")
    recorded = format(7, "064x")

    with pytest.raises(review_environment.ProvisioningUnconfirmed) as raised:
        review_environment._require_container_gone("docker", PROVISION, recorded)

    assert fake.calls("rm") == [["rm", "-f", recorded]]
    assert list(fake.containers()) == [theirs]
    assert not raised.value.timed_out


def test_a_launch_that_recorded_no_id_frees_its_per_item_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client died before the cidfile: the fixed provisioning name is the
    only handle left, and the next provisioning of the item needs it free."""
    fake = _launch_docker(tmp_path, monkeypatch)
    fake.add(PROVISION, {}, status="exited")

    review_environment._require_container_gone("docker", PROVISION, None)

    assert fake.calls("rm") == [["rm", "-f", PROVISION]]
    assert fake.containers() == {}


def test_an_absence_probe_the_daemon_never_answers_is_a_runtime_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loaded daemon that does not answer ``ps`` is retried later, not held
    on the first try."""
    fake = _launch_docker(tmp_path, monkeypatch, ps_hangs=True)
    monkeypatch.setattr(review_environment, "_CONTAINER_PROBE_TIMEOUT_SECONDS", 0.5)

    with pytest.raises(review_environment.ProvisioningUnconfirmed) as raised:
        review_environment._require_container_gone("docker", PROVISION, None)

    assert raised.value.timed_out
    assert "did not answer" in str(raised.value)
    assert fake.calls("rm") == []
