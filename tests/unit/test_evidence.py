from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from atw.models.task import (
    Evidence,
    LogSpec,
    NotificationSettings,
    RulesSpec,
    Target,
)
from atw.monitoring.evidence import EvidenceMonitor
from atw.storage.records import TaskRecord


def make_record(
    run_dir: Path, *, started_ago: float = 10.0, rules: dict | None = None
) -> TaskRecord:
    target = Target(kind="pid", pid=1234, create_time_epoch=1.0)
    return TaskRecord(
        task_id="t1",
        name="test",
        project=None,
        description=None,
        run_started_at=datetime.now(UTC) - timedelta(seconds=started_ago),
        state="MONITORING",
        revision=1,
        target=target,
        evidence=Evidence(
            run_directory=str(run_dir),
            log=LogSpec(path=str(run_dir / "run.log")),
            result_files=[str(run_dir / "results" / "result.csv")],
        ),
        rules=RulesSpec.model_validate(
            rules
            or {
                "success": {
                    "all": [
                        {"kind": "log_contains", "value": "Simulation completed"},
                        {
                            "kind": "file_exists_fresh",
                            "path": str(run_dir / "results" / "result.csv"),
                        },
                    ]
                }
            }
        ),
        notifications=NotificationSettings(),
        runtime={},
        accepted_at=datetime.now(UTC) - timedelta(seconds=started_ago),
    )


def test_hot_attach_reads_existing_current_run_log(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "run.log").write_text("start\nSimulation completed\n", encoding="utf-8")
    monitor = EvidenceMonitor(roots=[tmp_path])
    record = make_record(run)
    snap, runtime = monitor.refresh(record, record.runtime)
    assert snap.log.available and snap.log.fresh
    assert "Simulation completed" in snap.log.matched
    assert snap.log_contains("Simulation completed") is True
    assert runtime["evidence"]["log"]["matched"] == ["Simulation completed"]


def test_old_log_content_is_not_used(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    log = run / "run.log"
    log.write_text("Simulation completed\n", encoding="utf-8")
    old = time.time() - 3600
    os.utime(log, (old, old))
    record = make_record(run)
    monitor = EvidenceMonitor(roots=[tmp_path])
    snap, _ = monitor.refresh(record, record.runtime)
    assert not snap.log.fresh
    assert snap.log.matched == set()
    assert snap.log_contains("Simulation completed") is None


def test_log_append_and_multibyte(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    log = run / "run.log"
    log.write_text("启动\n", encoding="utf-8")
    monitor = EvidenceMonitor(roots=[tmp_path])
    record = make_record(run)
    snap1, runtime = monitor.refresh(record, record.runtime)
    assert not snap1.log.matched
    with open(log, "a", encoding="utf-8") as handle:
        handle.write("Simulation completed ✓\n")
    snap2, _ = monitor.refresh(record, runtime)
    assert "Simulation completed" in snap2.log.matched


def test_log_truncation_keeps_matches(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    log = run / "run.log"
    log.write_text("Simulation completed\n", encoding="utf-8")
    monitor = EvidenceMonitor(roots=[tmp_path])
    record = make_record(run)
    _, runtime = monitor.refresh(record, record.runtime)
    log.write_text("new content\n", encoding="utf-8")
    snap, _ = monitor.refresh(record, runtime)
    assert "Simulation completed" in snap.log.matched
    assert snap.log.truncated is True or snap.log.rotated is True


def test_log_rotation_keeps_matches(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    log = run / "run.log"
    log.write_text("Simulation completed\n", encoding="utf-8")
    monitor = EvidenceMonitor(roots=[tmp_path])
    record = make_record(run)
    _, runtime = monitor.refresh(record, record.runtime)
    rotated = run / "run.log.1"
    os.replace(log, rotated)
    log.write_text("rotated fresh content\n", encoding="utf-8")
    snap, _ = monitor.refresh(record, runtime)
    assert "Simulation completed" in snap.log.matched


def test_result_file_freshness(tmp_path: Path) -> None:
    run = tmp_path / "run"
    (run / "results").mkdir(parents=True)
    result = run / "results" / "result.csv"
    result.write_text("ok", encoding="utf-8")
    monitor = EvidenceMonitor(roots=[tmp_path])
    record = make_record(run)
    snap, _ = monitor.refresh(record, record.runtime)
    assert snap.file(str(result)).exists
    assert snap.file(str(result)).fresh
    old = time.time() - 3600
    os.utime(result, (old, old))
    snap2, _ = monitor.refresh(record, record.runtime)
    assert not snap2.file(str(result)).fresh
    assert snap2.file(str(result)).exists


def test_log_age_and_not_updated(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    log = run / "run.log"
    log.write_text("x\n", encoding="utf-8")
    age = 120
    old = time.time() - age
    os.utime(log, (old, old))
    monitor = EvidenceMonitor(roots=[tmp_path])
    record = make_record(run, started_ago=600)
    snap, _ = monitor.refresh(record, record.runtime)
    assert snap.log.fresh
    assert snap.log.mtime is not None
    assert time.time() - snap.log.mtime >= age - 5
    assert snap.log.age_seconds is not None
    assert snap.log.age_seconds >= age - 5


def test_log_custom_encoding_and_multibyte_chunk_boundary(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    log = run / "gbk.log"
    # Build a GBK log whose Chinese marker crosses a 1024-byte chunk boundary.
    prefix = ("A" * 1023).encode("gbk")
    marker_text = "仿真完成成功"
    payload = prefix + marker_text.encode("gbk") + b"\n"
    log.write_bytes(payload[:1024])  # splits the first 2-byte GBK char right at 1024

    record = make_record(
        run,
        rules={"success": {"all": [{"kind": "log_contains", "value": marker_text}]}},
    )
    record.evidence = Evidence(
        run_directory=str(run),
        log=LogSpec(path=str(log), encoding="gbk"),
        result_files=[],
    )
    monitor = EvidenceMonitor(roots=[tmp_path], max_scan_bytes=4096, chunk_bytes=1024)
    snap1, runtime = monitor.refresh(record, record.runtime)
    assert snap1.log.fresh
    assert marker_text not in snap1.log.matched

    # Append remaining bytes (second half of split GBK char + rest of marker).
    with open(log, "ab") as fh:
        fh.write(payload[1024:])
    snap2, _ = monitor.refresh(record, runtime)
    assert marker_text in snap2.log.matched


def test_high_throughput_log_catchup_in_single_tick_and_on_exit(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    log = run / "burst.log"
    log.write_text("init\n", encoding="utf-8")
    record = make_record(run)
    record.evidence = Evidence(
        run_directory=str(run),
        log=LogSpec(path=str(log), encoding="utf-8"),
        result_files=[],
    )
    # chunk_bytes=1024, max_scan_bytes=4096 -> normal tick drains up to 4096B (4 chunks).
    monitor = EvidenceMonitor(roots=[tmp_path], max_scan_bytes=4096, chunk_bytes=1024)
    _, runtime = monitor.refresh(record, record.runtime)

    # Append 3000B (> 1 chunk, <= max_scan_bytes): caught in a single tick.
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("x" * 2900 + "\nSimulation completed\n")
    snap, runtime = monitor.refresh(record, runtime)
    assert "Simulation completed" in snap.log.matched

    # Now append 12 KiB (> max_scan_bytes=4096) with a new marker and test tree_exited drain.
    record2 = make_record(
        run,
        rules={"success": {"all": [{"kind": "log_contains", "value": "FINAL_MARKER"}]}},
    )
    record2.evidence = Evidence(
        run_directory=str(run),
        log=LogSpec(path=str(log), encoding="utf-8"),
        result_files=[],
    )
    _, runtime2 = monitor.refresh(record2, {})
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("y" * 12000 + "\nFINAL_MARKER\n")
    snap_exit, _ = monitor.refresh(record2, runtime2, tree_exited=True)
    assert "FINAL_MARKER" in snap_exit.log.matched


def test_multi_log_and_controlled_regex_matching(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    stdout_log = run / "stdout.log"
    stderr_log = run / "stderr.log"
    stdout_log.write_text("epoch 1 loss=0.42\n", encoding="utf-8")
    stderr_log.write_text("init ok\n", encoding="utf-8")

    record = make_record(
        run,
        rules={
            "success": {
                "all": [
                    {"kind": "log_matches_regex", "pattern": r"epoch\s+10\s+done"},
                ]
            },
            "failure": {
                "any": [
                    {
                        "kind": "log_matches_regex",
                        "pattern": r"loss=(nan|inf)",
                        "path": str(stderr_log),
                    },
                    {"kind": "log_contains", "value": "FATAL", "path": str(stderr_log)},
                ]
            },
        },
    )
    record.evidence = Evidence(
        run_directory=str(run),
        log=LogSpec(path=str(stdout_log)),
        logs=[LogSpec(path=str(stderr_log))],
        result_files=[],
    )
    monitor = EvidenceMonitor(roots=[tmp_path])
    snap1, runtime = monitor.refresh(record, {})
    assert snap1.log_matches_regex(r"epoch\s+10\s+done") is False
    assert snap1.log_matches_regex(r"loss=(nan|inf)", path=str(stderr_log)) is False
    assert snap1.latest_log_mtime() is not None

    with open(stderr_log, "a", encoding="utf-8") as fh:
        fh.write("step=20 loss=nan\n")
    with open(stdout_log, "a", encoding="utf-8") as fh:
        fh.write("epoch 10 done\n")
    snap2, runtime = monitor.refresh(record, runtime)
    assert snap2.log_matches_regex(r"epoch\s+10\s+done") is True
    assert snap2.log_matches_regex(r"loss=(nan|inf)", path=str(stderr_log)) is True
    # Targeted path rule should not match stdout if only written to stderr.
    assert snap2.log_matches_regex(r"loss=(nan|inf)", path=str(stdout_log)) is False
