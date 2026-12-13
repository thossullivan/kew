"""Boundary tests for crash recovery, stop outbox, key cleanup, and SQLite seams."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kew import (
    credential_issuer,
    dispatch_sandbox,
    fleet,
    process_groups,
    run_credentials,
    sandbox,
    stop_recovery,
    subprocess_utils,
)
from kew.config import DispatchConfig
from kew.credential_issuer import BoundedRunKey
from kew.credential_reconciliation import _KEY_CURSOR, reconcile_run_keys
from kew.run_store import RunRecord, SqliteRunStore
from kew.run_store_liveness import _contained_stop_ready
from kew.service import fleet as fleet_service


def _run_record(
    run_id: str,
    *,
    issue_num: int = 10,
    status: str = "pending",
    run_kind: str = "dispatch",
    error_category: str = "",
    container_name: str | None = None,
    container_id: str | None = None,
    container_runtime: str | None = None,
    owner_pid: int | None = 99991,
    pgid: int | None = 99991,
    attempt_pgid: int | None = 88881,
    owner_boot_id: str | None = None,
    started_at: datetime | None = None,
    item_id: str | None = None,
    run_host: str = "local",
) -> RunRecord:
    now = started_at or datetime.now(UTC)
    return RunRecord(
        run_id=run_id,
        issue_num=issue_num,
        item_id=item_id,
        branch=f"agent/issue-{issue_num}",
        model="claude-sonnet-4-6",
        status=status,
        exit_code=0 if status == "success" else -1,
        run_kind=run_kind,
        error_category=error_category,
        started_at=now,
        finished_at=now if status != "pending" else None,
        owner_pid=owner_pid,
        pgid=pgid,
        attempt_pgid=attempt_pgid,
        owner_boot_id=owner_boot_id,
        container_name=container_name,
        container_id=container_id,
        container_runtime=container_runtime,
        run_host=run_host,
    )


def _record_issuance(store: SqliteRunStore, run_id: str, key: BoundedRunKey) -> None:
    store.append_audit_event(
        timestamp=datetime.now(UTC).isoformat(),
        event="sandbox_resolved",
        actor_type="policy",
        actor_id="credential-issuer",
        run_id=run_id,
        payload={
            "phase": "issuance",
            "credential_issuer": key.identity,
        },
    )


def _earlier_and_other_boot() -> tuple[str, str]:
    current = process_groups.machine_boot()
    assert current is not None
    machine, _, boot = current.rpartition("/")
    earlier_boot = "0" * 32 if boot != "0" * 32 else "1" * 32
    other_machine = (
        f"{process_groups.MACHINE_ID_PREFIX}"
        f"{'f' * 32 if not machine.endswith('f' * 32) else 'e' * 32}"
    )
    return f"{machine}/{earlier_boot}", f"{other_machine}/{boot}"


def _install_fake_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, script: str
) -> Path:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    tool = bin_dir / name
    tool.write_text(script)
    tool.chmod(0o755)
    existing = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{existing}")
    monkeypatch.setitem(subprocess_utils.TOOL_PATHS, name, str(tool))
    return tool


def _install_fake_openrouter_https(
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    revoked_paths: list[str] = []

    class _FakeResponse:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

    class _FakeHTTPSConnection:
        def __init__(self, host: str, timeout: float = 10) -> None:
            self.host = host
            self.timeout = timeout
            self._response = _FakeResponse(200, b'{"data": []}')

        def request(
            self,
            method: str,
            target: str,
            body: bytes | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            if method == "DELETE":
                revoked_paths.append(target)
                self._response = _FakeResponse(200, b'{"deleted": true}')
            else:
                self._response = _FakeResponse(200, b'{"data": []}')

        def getresponse(self) -> _FakeResponse:
            return self._response

        def close(self) -> None:
            return None

    monkeypatch.setattr(credential_issuer, "HTTPSConnection", _FakeHTTPSConnection)
    monkeypatch.setenv("OPENROUTER_PROVISIONING_KEY", "or-prov-" + "p" * 24)
    return revoked_paths


def test_pending_only_preserves_cursor_and_finalize_revokes_sigkilled_issuance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        killed = _run_record("run-killed", status="killed")
        store.save(killed)
        old_key = BoundedRunKey(
            secret="sk-or-v1-" + "a" * 24,
            key_hash="1" * 64,
            limit_usd=5.0,
            expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            name="kew-run-killed",
        )
        _record_issuance(store, killed.run_id, old_key)

        revoked_urls = _install_fake_openrouter_https(monkeypatch)

        reconcile_run_keys(store, limit=1, pending_only=True)
        assert revoked_urls == []
        assert store.get_meta(_KEY_CURSOR) is None

        current_key = BoundedRunKey(
            secret="sk-or-v1-" + "b" * 24,
            key_hash="2" * 64,
            limit_usd=5.0,
            expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            name="kew-run-current",
        )
        run_credentials._finalize_run_key(store, "run-current", current_key)
        assert any(u.endswith(f"/{'2' * 64}") for u in revoked_urls)
        assert any(u.endswith(f"/{'1' * 64}") for u in revoked_urls)
    finally:
        store.close()


def test_stop_fleet_and_stop_run_reconcile_minted_run_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        ended = _run_record("run-detached-killed", status="killed")
        store.save(ended)
        key = BoundedRunKey(
            secret="sk-or-v1-" + "c" * 24,
            key_hash="3" * 64,
            limit_usd=5.0,
            expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            name="kew-run-detached",
        )
        _record_issuance(store, ended.run_id, key)

        revoked_urls = _install_fake_openrouter_https(monkeypatch)

        config = DispatchConfig()
        fleet.stop_fleet(store, config, reason="operator test", grace_seconds=0.0)
        assert any(u.endswith(f"/{'3' * 64}") for u in revoked_urls)

        revoked_urls.clear()
        ended2 = _run_record("run-single-killed", status="killed")
        store.save(ended2)
        key2 = BoundedRunKey(
            secret="sk-or-v1-" + "d" * 24,
            key_hash="4" * 64,
            limit_usd=5.0,
            expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            name="kew-run-single",
        )
        _record_issuance(store, ended2.run_id, key2)
        pending = _run_record(
            "run-stop-target",
            status="pending",
            owner_pid=None,
            pgid=None,
            attempt_pgid=None,
        )
        store.save(pending)
        fleet_service.stop_run(store, pending.run_id, config)
        assert any(u.endswith(f"/{'4' * 64}") for u in revoked_urls)
    finally:
        store.close()


def test_host_and_contained_boot_id_liveness_across_machines_and_reboots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier, other_machine = _earlier_and_other_boot()
    live_pgid = os.getpgrp()
    snapshot = process_groups.owner_snapshot()

    assert (
        process_groups.host_stop_is_dead(
            1234,
            1234,
            live_pgid,
            None,
            owner_boot_id=other_machine,
            snapshot=snapshot,
        )
        is False
    )
    assert (
        process_groups.host_stop_is_dead(
            1234,
            1234,
            live_pgid,
            None,
            owner_boot_id=earlier,
            snapshot=snapshot,
        )
        is True
    )

    now = datetime.now(UTC)
    recent_contained = _run_record(
        "run-rebooted-contained",
        status="pending",
        container_name="kew-issue-10",
        container_id="a" * 64,
        container_runtime="docker",
        owner_pid=1234,
        pgid=1234,
        attempt_pgid=live_pgid,
        owner_boot_id=earlier,
        started_at=now - timedelta(seconds=5),
    )
    assert stop_recovery.contained_client_is_dead(recent_contained) is True
    assert (
        stop_recovery.contained_stop_reason(recent_contained, now, lambda: "stopped")
        != ""
    )

    cid = "a" * 64
    _install_fake_tool(
        tmp_path,
        monkeypatch,
        "docker",
        f"""#!/bin/sh
case "$1" in
  info) echo "daemon-1 host-1 /var/lib/docker" ;;
  inspect) echo "Error response from daemon: No such container: {cid}" >&2; exit 1 ;;
esac
""",
    )
    daemon_id = "docker:daemon-1 host-1 /var/lib/docker"
    assert (
        stop_recovery.pending_owner_is_dead(
            recent_contained, now, snapshot=snapshot, daemon=daemon_id
        )
        is True
    )

    remote_contained = _run_record(
        "run-remote-contained",
        status="pending",
        container_name="kew-issue-11",
        container_id="b" * 64,
        container_runtime="docker",
        owner_boot_id=earlier,
        started_at=now - timedelta(seconds=5),
        run_host="gcp",
    )
    assert (
        stop_recovery.pending_owner_is_dead(
            remote_contained, now, snapshot=snapshot, daemon=daemon_id
        )
        is False
    )


def test_stale_exited_container_removed_for_terminal_owner_but_kept_for_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqliteRunStore(tmp_path / "runs.db", project_root=tmp_path)
    try:
        terminal_owner = _run_record(
            "run-dead-owner",
            status="killed",
            container_name="kew-issue-42",
            container_id="c" * 64,
            container_runtime="docker",
        )
        store.save(terminal_owner)
        incoming = _run_record(
            "run-new-retry",
            status="pending",
            container_name="kew-issue-42",
            container_runtime="docker",
        )
        store.save(incoming)

        ledger_id = store.read_ledger_id()
        assert ledger_id is not None
        labels = json.dumps(
            {
                stop_recovery.KEW_LEDGER_LABEL: ledger_id,
                stop_recovery.KEW_RUN_LABEL: terminal_owner.run_id,
            }
        )
        removed_log = tmp_path / "removed.log"
        _install_fake_tool(
            tmp_path,
            monkeypatch,
            "docker",
            f"""#!/bin/sh
case "$1" in
  info) echo "daemon-1 host-1 /var/lib/docker" ;;
  inspect) printf '%s\\n' '{"c" * 64} exited 0 {labels}' ;;
  rm) echo "$2" >> "{removed_log}" ;;
esac
""",
        )
        assert sandbox.read_never_started_container("docker", "kew-issue-42") is None
        removable = sandbox.read_removable_container("docker", "kew-issue-42")
        assert removable is not None
        assert removable.state == "exited"

        assert (
            dispatch_sandbox._remove_stale_created_container(
                store, incoming.run_id, "docker", "kew-issue-42"
            )
            is True
        )
        assert removed_log.read_text().splitlines() == ["c" * 64]
        events = store.list_audit_events(
            event=dispatch_sandbox.STALE_REMOVED, run_id=incoming.run_id
        )
        assert events and (events[0].payload or {}).get("state") == "exited"

        pending_owner = _run_record(
            "run-still-pending",
            status="pending",
            container_name="kew-issue-43",
            container_id="d" * 64,
            container_runtime="docker",
        )
        store.save(pending_owner)
        pending_labels = json.dumps(
            {
                stop_recovery.KEW_LEDGER_LABEL: ledger_id,
                stop_recovery.KEW_RUN_LABEL: pending_owner.run_id,
            }
        )
        removed_log.unlink()
        _install_fake_tool(
            tmp_path,
            monkeypatch,
            "docker",
            f"""#!/bin/sh
case "$1" in
  info) echo "daemon-1 host-1 /var/lib/docker" ;;
  inspect) printf '%s\\n' '{"d" * 64} exited 0 {pending_labels}' ;;
  rm) echo "$2" >> "{removed_log}" ;;
esac
""",
        )
        assert (
            dispatch_sandbox._remove_stale_created_container(
                store, incoming.run_id, "docker", "kew-issue-43"
            )
            is False
        )
        assert not removed_log.exists()
    finally:
        store.close()


def test_sqlite_busy_in_compare_set_meta_and_release_lease_does_not_wedge_store(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "runs.db"
    store = SqliteRunStore(db_path)
    blocker = sqlite3.connect(str(db_path), timeout=0.05, isolation_level=None)
    try:
        store._conn.execute("PRAGMA busy_timeout = 10")
        store.busy_sleep = lambda _: None
        blocker.execute("BEGIN IMMEDIATE")

        with pytest.raises(sqlite3.OperationalError):
            store.compare_set_meta("k1", None, "v1")
        assert store._conn.in_transaction is False

        with pytest.raises(sqlite3.OperationalError):
            store._release_label_lease("req-1", "tok-1")
        assert store._conn.in_transaction is False

        with pytest.raises(sqlite3.OperationalError):
            store.append_audit_event_with_metas(
                [("k2", None, "v2")],
                timestamp=datetime.now(UTC).isoformat(),
                event="test_event",
            )
        assert store._conn.in_transaction is False

        blocker.execute("ROLLBACK")
        assert store.compare_set_meta("k1", None, "v1") is True
        assert (
            store.append_audit_event_with_metas(
                [("k2", None, "v2")],
                timestamp=datetime.now(UTC).isoformat(),
                event="test_event",
            )
            is True
        )
        assert store.get_meta("k2") == "v2"
    finally:
        blocker.close()
        store.close()


def test_stop_label_outbox_skips_non_issue_and_pr_runs_and_settles_legacy_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        config = DispatchConfig()
        config.project.repo = "owner/repo"
        config.tracker.type = "github"

        ext_review = _run_record(
            "run-ext-pr",
            issue_num=0,
            item_id="external-pr-412",
            run_kind="adversarial_review",
            status="pending",
            owner_pid=None,
            pgid=None,
            attempt_pgid=None,
        )
        pr_ci_fix = _run_record(
            "run-ci-fix",
            issue_num=412,
            run_kind="ci_fix",
            status="pending",
            owner_pid=None,
            pgid=None,
            attempt_pgid=None,
        )
        issue_dispatch = _run_record(
            "run-issue-10",
            issue_num=10,
            run_kind="dispatch",
            status="pending",
            owner_pid=None,
            pgid=None,
            attempt_pgid=None,
        )
        assert fleet._stop_label_reset_payload(ext_review, config) is None
        assert fleet._stop_label_reset_payload(pr_ci_fix, config) is None
        assert fleet._stop_label_reset_payload(issue_dispatch, config) is not None

        gh_log = tmp_path / "gh.log"
        _install_fake_tool(
            tmp_path,
            monkeypatch,
            "gh",
            f'#!/bin/sh\necho "$*" >> "{gh_log}"\n',
        )
        store.save(ext_review)
        store.save(pr_ci_fix)
        fleet.stop_fleet(store, config, reason="test", grace_seconds=0.0)
        rows = store._conn.execute(
            "SELECT request_id, completed FROM stop_label_outbox"
        ).fetchall()
        assert rows == []
        assert not gh_log.exists()

        stop_recovery.reset_labels(
            0,
            {"tracker": "github", "repo": "owner/repo", "ready": "ready"},
        )
        stop_recovery.reset_labels(
            10,
            {"tracker": "github", "repo": "", "ready": "ready"},
        )
        assert not gh_log.exists()

        earlier, _ = _earlier_and_other_boot()
        cid = "e" * 64
        _install_fake_tool(
            tmp_path,
            monkeypatch,
            "docker",
            "#!/bin/sh\n"
            f'echo "Error response from daemon: No such container: {cid}" >&2\n'
            "exit 1\n",
        )
        contained_ext = _run_record(
            "run-contained-ext",
            issue_num=0,
            item_id="external-pr-412",
            run_kind="adversarial_review",
            status="pending",
            error_category="killed",
            container_name="kew-ext-412",
            container_id=cid,
            container_runtime="docker",
            owner_boot_id=earlier,
        )
        assert _contained_stop_ready(store, contained_ext) is True
    finally:
        store.close()


def test_foreign_contained_runs_are_never_killed_or_revoked_by_local_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqliteRunStore(tmp_path / "runs.db")
    try:
        _, other_machine = _earlier_and_other_boot()
        cid = "f" * 64
        docker_log = tmp_path / "docker.log"
        _install_fake_tool(
            tmp_path,
            monkeypatch,
            "docker",
            f'#!/bin/sh\necho "$*" >> "{docker_log}"\n'
            f'echo "Error response from daemon: No such container: {cid}" >&2\n'
            "exit 1\n",
        )
        revoked_urls = _install_fake_openrouter_https(monkeypatch)
        remote = _run_record(
            "run-remote-live",
            status="pending",
            container_name="kew-remote-1",
            container_id=cid,
            container_runtime="docker",
            attempt_pgid=999999,
            run_host="gcp",
        )
        other_box = _run_record(
            "run-other-box",
            status="pending",
            container_name="kew-other-2",
            container_id=cid,
            container_runtime="docker",
            attempt_pgid=999998,
            owner_boot_id=other_machine,
        )
        store.save(remote)
        store.save(other_box)
        key = BoundedRunKey(
            secret="sk-or-v1-" + "e" * 24,
            key_hash="5" * 64,
            limit_usd=5.0,
            expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            name="kew-run-remote",
        )
        _record_issuance(store, remote.run_id, key)

        config = DispatchConfig()
        report = fleet.stop_fleet(store, config, reason="test", grace_seconds=0.0)
        assert report.killed == []
        assert len(report.retained) == 2
        assert store.get(remote.run_id).status == "pending"
        assert store.get(other_box.run_id).status == "pending"
        assert not docker_log.exists()
        assert revoked_urls == []

        single = fleet_service.stop_run(store, remote.run_id, config)
        assert single.outcome == "unverifiable"
        assert store.get(remote.run_id).status == "pending"
        assert not docker_log.exists()
        assert revoked_urls == []
    finally:
        store.close()


def test_resume_fleet_reconciles_label_free_contained_stops_and_revokes_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqliteRunStore(tmp_path / "runs.db", project_root=tmp_path)
    try:
        earlier, _ = _earlier_and_other_boot()
        cid = "9" * 64
        _install_fake_tool(
            tmp_path,
            monkeypatch,
            "docker",
            "#!/bin/sh\n"
            f'echo "Error response from daemon: No such container: {cid}" >&2\n'
            "exit 1\n",
        )
        revoked_urls = _install_fake_openrouter_https(monkeypatch)
        contained = _run_record(
            "run-linear-contained",
            issue_num=0,
            item_id="SFD-19",
            run_kind="dispatch",
            status="pending",
            error_category="killed",
            container_name="kew-sfd-19",
            container_id=cid,
            container_runtime="docker",
            owner_boot_id=earlier,
        )
        store.save(contained)
        key = BoundedRunKey(
            secret="sk-or-v1-" + "f" * 24,
            key_hash="6" * 64,
            limit_usd=5.0,
            expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            name="kew-run-linear",
        )
        _record_issuance(store, contained.run_id, key)
        store.set_fleet_stopped("maintenance")

        assert fleet.resume_fleet(store, DispatchConfig()) is True
        updated = store.get(contained.run_id)
        assert updated is not None and updated.status == "killed"
        assert any(u.endswith(f"/{'6' * 64}") for u in revoked_urls)
    finally:
        store.close()
