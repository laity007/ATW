from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import timedelta

from atw.models.task import Target
from atw.storage.db import MIGRATIONS, Database
from atw.storage.records import TaskRecord
from atw.storage.repository import Repository
from atw.utils.timeutil import dt_to_z, utc_now


def _record(task_id: str = "t1") -> TaskRecord:

    from atw.models.task import Evidence, NotificationSettings, RulesSpec

    return TaskRecord(
        task_id=task_id,
        name="n",
        project=None,
        description=None,
        run_started_at=utc_now(),
        state="MONITORING",
        revision=1,
        target=Target(kind="pid", pid=1, create_time_epoch=1.0),
        evidence=Evidence(run_directory="/tmp"),
        rules=RulesSpec(),
        notifications=NotificationSettings(),
        runtime={},
        created_at=utc_now(),
        updated_at=utc_now(),
        accepted_at=utc_now(),
        session_id="s",
        boot_id="b",
    )


def test_wal_and_migrations(tmp_path) -> None:
    path = tmp_path / "atw.db"
    timestamp = dt_to_z(utc_now())
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(MIGRATIONS[0][1])
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT)")
        conn.execute("INSERT INTO schema_migrations VALUES (1, ?)", (timestamp,))
        conn.execute(
            "INSERT INTO notification_outbox(event_type, event_instance, dedupe_key, channel,"
            " payload_json, next_attempt_at, created_at) VALUES ('SUCCESS','final','old','mock','{}',?,?)",
            (timestamp, timestamp),
        )
        conn.commit()
    db = Database(path)
    db.connect()
    assert db.query_one("PRAGMA journal_mode")[0].lower() == "wal"
    versions = [row["version"] for row in db.query_all("SELECT version FROM schema_migrations")]
    assert versions == [1, 2]
    row = Repository(db).recent_notifications()[0]
    assert (row["dedupe_key"], row["status"], row["failed_at"]) == ("old", "pending", None)
    db.close()
    db2 = Database(tmp_path / "atw.db")
    db2.connect()
    versions2 = [row["version"] for row in db2.query_all("SELECT version FROM schema_migrations")]
    assert versions2 == [1, 2]
    db2.close()


def test_transaction_rollback(tmp_path) -> None:
    db = Database(tmp_path / "atw.db")
    db.connect()
    repo = Repository(db)
    try:
        with db.transaction() as conn:
            repo.insert_task(conn, _record("rolled-back"))
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert repo.get_task("rolled-back") is None
    db.close()


def test_terminal_state_is_immutable(tmp_path) -> None:
    db = Database(tmp_path / "atw.db")
    db.connect()
    repo = Repository(db)
    record = _record()
    with db.transaction() as conn:
        repo.insert_task(conn, record)
    now = utc_now()
    with db.transaction() as conn:
        assert repo.finalize(
            conn, task_id="t1", state="SUCCESS", reason="ok", evidence="e", runtime={}, now=now
        )
    with db.transaction() as conn:
        assert not repo.finalize(
            conn, task_id="t1", state="FAILED", reason="bad", evidence="e", runtime={}, now=now
        )
    assert repo.get_task("t1").state == "SUCCESS"
    db.close()


def test_retention_purges_old_rows(tmp_path) -> None:
    db = Database(tmp_path / "atw.db")
    db.connect()
    repo = Repository(db)
    record = _record()
    with db.transaction() as conn:
        repo.insert_task(conn, record)
        repo.add_observation(
            conn,
            task_id="t1",
            ts=utc_now() - timedelta(days=100),
            cpu_percent=1.0,
            memory_rss=1,
            gpu=None,
            process_alive=True,
            details={},
        )
    removed = repo.purge_retention(30)
    assert removed["observations"] == 1
    db.close()


def test_counts_and_history(tmp_path) -> None:
    db = Database(tmp_path / "atw.db")
    db.connect()
    repo = Repository(db)
    with db.transaction() as conn:
        repo.insert_task(conn, _record("a"))
        repo.insert_task(conn, _record("b"))
    assert repo.counts()["tasks"] == 2
    assert repo.counts()["monitoring"] == 2
    db.close()


def test_read_only_database_blocks_writes_and_skips_checkpoint(tmp_path) -> None:
    import pytest

    path = tmp_path / "atw.db"
    rw = Database(path)
    rw.connect()
    with rw.transaction() as conn:
        Repository(rw).insert_task(conn, _record("ro-1"))
    rw.close()

    ro = Database(path, read_only=True)
    ro.connect()
    assert Repository(ro).get_task("ro-1") is not None
    assert ro.checkpoint("PASSIVE") is None
    with pytest.raises(sqlite3.OperationalError):
        with ro.transaction():
            pass
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM tasks")
    ro.close()


def test_retention_purges_terminal_tasks_and_disk_files(atw_home) -> None:
    import os

    _, paths = atw_home
    db = Database(paths.db_file)
    db.connect()
    repo = Repository(db)
    old = utc_now() - timedelta(days=60)
    recent = utc_now()

    old_task = _record("old-done")
    active_task = _record("still-active")
    with db.transaction() as conn:
        repo.insert_task(conn, old_task)
        repo.insert_revision(
            conn, old_task, request_id="req-old", operation="register", changes_json=None, now=old
        )
        repo.record_process(
            conn,
            task_id="old-done",
            pid=101,
            create_time_epoch=1.0,
            parent_pid=1,
            role="root",
            exe="/bin/py",
            cmdline="py",
            username="u",
            now=old,
        )
        repo.insert_request(
            conn,
            request_id="req-old",
            task_id="old-done",
            operation="register",
            revision=1,
            content_hash="h1",
            status="accepted",
            content_json="{}",
            receipt_json="{}",
            received_at=old,
            processed_at=old,
        )
        repo.finalize(
            conn,
            task_id="old-done",
            state="SUCCESS",
            reason="done",
            evidence="ok",
            runtime={},
            now=old,
        )

        repo.insert_task(conn, active_task)
        repo.insert_request(
            conn,
            request_id="req-active",
            task_id="still-active",
            operation="register",
            revision=1,
            content_hash="h2",
            status="accepted",
            content_json="{}",
            receipt_json="{}",
            received_at=old,
            processed_at=old,
        )

    repo.create_session(
        session_id="sess-old",
        instance_id="n",
        boot_id="b1",
        boot_confidence="high",
        pid=1,
        started_at=old,
        service_version="1.0",
    )
    repo.close_session("sess-old", old, clean=True)
    repo.create_session(
        session_id="sess-new",
        instance_id="n",
        boot_id="b1",
        boot_confidence="high",
        pid=2,
        started_at=recent,
        service_version="1.1",
    )

    # Create old disk files for both tasks.
    old_files = [
        paths.accepted / "req-old.json",
        paths.rejected / "req-bad.json",
        paths.archive / "old-done.json",
        paths.receipts / "req-old.json",
    ]
    protected_files = [
        paths.accepted / "req-active.json",
        paths.receipts / "req-active.json",
    ]
    old_epoch = old.timestamp()
    for p in old_files + protected_files:
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (old_epoch, old_epoch))

    removed = repo.purge_retention(30, paths=paths)
    assert removed["tasks"] == 1
    assert removed["processes"] == 1
    assert removed["task_revisions"] == 1
    assert removed["requests"] == 1
    assert removed["sessions"] == 1
    assert removed["files"] == 4
    assert repo.get_task("old-done") is None
    assert repo.get_task("still-active") is not None
    assert repo.last_session()["session_id"] == "sess-new"
    for p in old_files:
        assert not p.exists()
    for p in protected_files:
        assert p.exists()
    db.close()
