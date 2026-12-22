from __future__ import annotations

import json
import os
import time

from typer.testing import CliRunner

from atw.cli.app import app
from atw.storage.repository import Repository
from atw.utils.timeutil import utc_now
from conftest import drive_until_terminal, wait_until


def _terminal(repo: Repository, task_id: str):
    return repo.get_task(task_id)


def test_success_with_log_and_result(atw_home, repo, supervisor, spawn_worker, register_task):
    cfg, paths = atw_home
    proc, run = spawn_worker("success", "supervisor-success")
    _, receipt = register_task(proc, run)
    assert receipt.status == "accepted"
    # The worker is gated; release it and wait for the process to finish.
    (run / "go").write_text("1", encoding="utf-8")
    wait_until(lambda: proc.poll() is not None, timeout=20)
    time.sleep(0.1)
    task = drive_until_terminal(supervisor, repo, "task-1")
    assert task.state == "SUCCESS"
    assert task.finalized_at is not None
    events = [row["event_type"] for row in repo.recent_events("task-1")]
    assert "SUCCESS" in events
    # Only one success notification even after additional ticks.
    supervisor.tick()
    supervisor.tick()
    rows = [r for r in repo.recent_notifications(50) if r["event_type"] == "SUCCESS"]
    assert len(rows) == 1
    archive = paths.archive / "task-1.json"
    assert archive.exists()
    snapshot = json.loads(archive.read_text(encoding="utf-8"))
    assert snapshot["state"] == "SUCCESS"


def test_failure_log(atw_home, repo, supervisor, spawn_worker, register_task):
    cfg, paths = atw_home
    proc, run = spawn_worker("failure", "supervisor-failure")
    _, receipt = register_task(proc, run, failure_log="CUDA out of memory")
    assert receipt.status == "accepted"
    (run / "go").write_text("1", encoding="utf-8")
    wait_until(lambda: proc.poll() is not None, timeout=20)
    task = drive_until_terminal(supervisor, repo, "task-1")
    assert task.state == "FAILED"
    assert "失败规则" in (task.finalize_reason or "")


def test_unknown_when_process_disappears_without_evidence(
    atw_home, repo, supervisor, spawn_worker, register_task
):
    _, paths = atw_home
    proc, run = spawn_worker("unknown", "supervisor-unknown")
    _, receipt = register_task(proc, run)
    assert receipt.status == "accepted"
    (run / "go").write_text("1", encoding="utf-8")
    wait_until(lambda: proc.poll() is not None, timeout=20)
    result = run / "results" / "result.csv"
    result.parent.mkdir(exist_ok=True)
    result.write_text("fresh but missing success marker", encoding="utf-8")
    task = drive_until_terminal(supervisor, repo, "task-1")
    assert task.state == "UNKNOWN"
    runner = CliRunner()
    text = runner.invoke(app, ["--home", str(paths.root), "show", "task-1"])
    assert text.exit_code == 0, text.output
    assert "日志未命中 'Simulation completed'" in text.output
    output = runner.invoke(app, ["--home", str(paths.root), "show", "task-1", "--json"])
    assert output.exit_code == 0, output.output
    diagnostic = json.loads(output.output)["finalize_diagnostics"]
    assert diagnostic["success"]["children"][2]["truth"] == "TRUE"
    assert [row["code"] for row in diagnostic["blockers"]] == ["log_not_matched"]
    notification = next(row for row in repo.recent_notifications() if row["event_type"] == "UNKNOWN")
    message = json.loads(notification["payload_json"])["text"]
    assert "待核对的规则" in message
    assert "日志未命中 'Simulation completed'" in message


def test_old_result_file_does_not_trigger_success(
    atw_home, repo, supervisor, spawn_worker, register_task
):
    cfg, paths = atw_home
    proc, run = spawn_worker("long", "old-result")
    (run / "results").mkdir(exist_ok=True)
    result = run / "results" / "result.csv"
    result.write_text("old", encoding="utf-8")
    old = time.time() - 3600
    os.utime(result, (old, old))
    _, receipt = register_task(proc, run)
    assert receipt.status == "accepted"
    (run / "go").write_text("1", encoding="utf-8")
    time.sleep(0.2)
    with open(run / "run.log", "a", encoding="utf-8") as handle:
        handle.write("Simulation completed\n")
    proc.terminate()
    proc.wait(timeout=10)
    task = drive_until_terminal(supervisor, repo, "task-1")
    assert task.state == "UNKNOWN"
    assert [row["code"] for row in task.runtime["finalize_diagnostics"]["blockers"]] == ["file_stale"]


def test_unknown_evidence_path_becomes_unreadable(
    atw_home, repo, supervisor, spawn_worker, register_task
):
    proc, run = spawn_worker("unknown", "unreadable-result")
    _, receipt = register_task(proc, run)
    assert receipt.status == "accepted"
    (run / "go").write_text("1", encoding="utf-8")
    wait_until(lambda: proc.poll() is not None, timeout=20)
    # A directory at the result path is rejected by the real evidence reader.
    (run / "results" / "result.csv").mkdir(parents=True, exist_ok=True)
    (run / "run.log").write_text("Simulation completed", encoding="utf-8")
    task = drive_until_terminal(supervisor, repo, "task-1")
    blockers = task.runtime["finalize_diagnostics"]["blockers"]
    assert [(row["code"], row["truth"]) for row in blockers] == [("file_unreadable", "UNKNOWN")]


def test_hot_attach_existing_current_run_log(
    atw_home, repo, supervisor, spawn_worker, register_task
):
    cfg, paths = atw_home
    proc, run = spawn_worker("long", "hot")
    (run / "run.log").write_text("task started\nSimulation completed\n", encoding="utf-8")
    (run / "results").mkdir(exist_ok=True)
    (run / "results" / "result.csv").write_text("done", encoding="utf-8")
    _, receipt = register_task(proc, run)
    assert receipt.status == "accepted"
    time.sleep(0.2)
    supervisor.tick()
    assert repo.get_task("task-1").state == "MONITORING"
    proc.terminate()
    proc.wait(timeout=10)
    task = drive_until_terminal(supervisor, repo, "task-1")
    assert task.state == "SUCCESS"


def test_warning_duration_and_single_alert(atw_home, repo, supervisor, spawn_worker, register_task):
    cfg, paths = atw_home
    proc, run = spawn_worker("long", "warning")
    extra = {
        "warnings": [
            {"id": "cpu-idle", "kind": "cpu_below", "percent": 50.0, "duration_seconds": 1}
        ]
    }
    _, receipt = register_task(
        proc,
        run,
        extra_rules=extra,
        notifications={
            "on_accepted": True,
            "on_success": True,
            "on_failure": True,
            "on_unknown": True,
            "on_interrupted": True,
            "on_warning": True,
            "progress_interval_minutes": 0,
            "warning_repeat_minutes": 1,
        },
    )
    assert receipt.status == "accepted"
    (run / "go").write_text("1", encoding="utf-8")
    deadline = time.time() + 8
    warnings = []
    while time.time() < deadline:
        supervisor.tick()
        task = repo.get_task("task-1")
        if task.terminal:
            break
        warnings = [r for r in repo.recent_events("task-1") if r["event_type"] == "WARNING"]
        if warnings:
            break
        time.sleep(1.0)
    assert warnings, "warning was not emitted"
    assert len(warnings) == 1
    task = repo.get_task("task-1")
    assert task.state == "MONITORING"
    # No immediate repeat within the 1-minute dedupe window.
    supervisor.tick()
    warnings2 = [r for r in repo.recent_events("task-1") if r["event_type"] == "WARNING"]
    assert len(warnings2) == 1
    # Simulate the repeat window elapsing; exactly one new warning is emitted.
    runtime = dict(task.runtime)
    runtime["warnings"]["cpu-idle"]["last_sent_epoch"] = time.time() - 120
    with repo.db.transaction() as conn:
        repo.update_runtime(conn, "task-1", runtime, utc_now())
    time.sleep(1.1)
    supervisor.tick()
    warnings3 = [r for r in repo.recent_events("task-1") if r["event_type"] == "WARNING"]
    assert len(warnings3) == 2
    proc.terminate()
    proc.wait(timeout=10)


def test_rule_conflict_fails_closed(atw_home, repo, supervisor, spawn_worker, register_task):
    cfg, paths = atw_home
    proc, run = spawn_worker("success", "conflict")
    _, receipt = register_task(proc, run, failure_log="Simulation completed")
    assert receipt.status == "accepted"
    (run / "go").write_text("1", encoding="utf-8")
    wait_until(lambda: proc.poll() is not None, timeout=20)
    task = drive_until_terminal(supervisor, repo, "task-1")
    assert task.state == "FAILED"
    events = [r["event_type"] for r in repo.recent_events("task-1")]
    assert "RULE_CONFLICT" in events


def test_progress_event(atw_home, repo, supervisor, spawn_worker, register_task):
    cfg, paths = atw_home
    proc, run = spawn_worker("long", "progress")
    _, receipt = register_task(
        proc,
        run,
        notifications={
            "on_accepted": True,
            "on_success": True,
            "on_failure": True,
            "on_unknown": True,
            "on_interrupted": True,
            "on_warning": True,
            "progress_interval_minutes": 1,
            "warning_repeat_minutes": 30,
        },
    )
    assert receipt.status == "accepted"
    task = repo.get_task("task-1")
    runtime = dict(task.runtime)
    runtime["progress"] = {"last_epoch": time.time() - 120}
    with repo.db.transaction() as conn:
        repo.update_runtime(conn, "task-1", runtime, utc_now())
    supervisor.tick()
    events = [r for r in repo.recent_events("task-1") if r["event_type"] == "PROGRESS"]
    assert events
    proc.terminate()
    proc.wait(timeout=10)


def test_concurrent_high_cpu_tasks_and_cleanup(
    atw_home, repo, supervisor, tmp_path, register_task
):
    import subprocess

    from conftest import PYTHON

    busy_code = "x = 0\nwhile True:\n    x = (x + 1) & 0xFFFF\n"
    procs = [
        subprocess.Popen(
            [PYTHON, "-c", busy_code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        for _ in range(2)
    ]
    try:
        time.sleep(0.15)
        for idx, proc in enumerate(procs, start=1):
            run = tmp_path / "runs" / f"busy-{idx}"
            run.mkdir(parents=True, exist_ok=True)
            _, receipt = register_task(
                proc,
                run,
                request_id=f"req-busy-{idx}",
                task_id=f"busy-{idx}",
                extra_rules={
                    "warnings": [
                        {"id": "low-cpu", "kind": "cpu_below", "percent": 5.0, "duration_seconds": 0}
                    ]
                },
            )
            assert receipt.status == "accepted"

        # Tick 1 primes both tasks; Tick 2 measures real CPU concurrently.
        supervisor.tick()
        time.sleep(0.4)
        supervisor.tick()

        for idx in (1, 2):
            task = repo.get_task(f"busy-{idx}")
            last = task.runtime.get("last_sample") or {}
            assert (last.get("cpu_percent") or 0.0) > 5.0, f"busy-{idx} cpu={last}"
            warnings = [
                r for r in repo.recent_events(f"busy-{idx}") if r["event_type"] == "WARNING"
            ]
            assert not warnings, f"false cpu_below warning on busy-{idx}"

        # Terminate both and verify finalize prunes process cache and engine timers.
        for proc in procs:
            proc.terminate()
            proc.wait(timeout=10)
        supervisor.tick()
        supervisor.tick()
        assert not supervisor.processes._procs
        assert not supervisor.processes._primed
        assert not any(k[0] in {"busy-1", "busy-2"} for k in supervisor.engine._timers)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()


def test_observation_compaction_reduces_payload_writes(
    atw_home, repo, supervisor, spawn_worker, register_task
):
    cfg, _ = atw_home
    cfg.observation_full_interval_ticks = 6
    proc, run = spawn_worker("long", "obs-compact")
    try:
        _, receipt = register_task(proc, run)
        assert receipt.status == "accepted"
        for _ in range(12):
            supervisor.tick()
        rows = repo.observations("task-1", limit=20)
        assert len(rows) == 12
        full_rows = [r for r in rows if r["details_json"] is not None]
        slim_rows = [r for r in rows if r["details_json"] is None]
        # Tick 1 (initial), tick 2 (CPU becomes available after warm-up), and
        # periodic ticks -> majority of steady-state ticks are slimmed.
        assert len(slim_rows) >= 8
        assert len(full_rows) <= 4
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_per_event_channel_routing_and_unknown_channel_rejection(
    atw_home, repo, spawn_worker, tmp_path
):
    from atw.config import ChannelConfig, resolve_allowed_roots
    from atw.monitoring.evidence import EvidenceMonitor
    from atw.monitoring.process import ProcessMonitor
    from atw.monitoring.supervisor import Supervisor
    from atw.rules.engine import RuleEngine
    from atw.tasks.service import TaskService
    from conftest import UnavailableGpu, atomic_submit, make_register

    cfg, paths = atw_home
    cfg.notification.channels = {
        "quiet": ChannelConfig(provider="mock", keyword="QUIET"),
        "oncall": ChannelConfig(provider="mock", keyword="ONCALL"),
    }
    cfg.notification.default_channels = ["quiet"]
    ts = TaskService(
        cfg,
        paths,
        repo,
        ProcessMonitor(create_time_tolerance=0.05),
        session_id="s",
        boot_id="b",
        channel="quiet",
        default_channels=["quiet"],
        available_channels={"quiet", "oncall"},
    )
    sup = Supervisor(
        cfg,
        paths,
        repo,
        RuleEngine(),
        ProcessMonitor(create_time_tolerance=0.05),
        EvidenceMonitor(roots=resolve_allowed_roots(cfg)),
        UnavailableGpu(),  # type: ignore[arg-type]
        channel="quiet",
        default_channels=["quiet"],
    )

    proc, run = spawn_worker("failure", "route-test")
    try:
        # Unknown channel is rejected at intake.
        bad = make_register(
            tmp_path=tmp_path,
            proc=proc,
            request_id="req-bad-ch",
            task_id="task-bad-ch",
            run_dir=run,
            notifications={"channels": ["nonexistent"]},
        )
        bad_receipt = ts.process_file(atomic_submit(paths, bad))
        assert bad_receipt.status == "rejected"
        assert bad_receipt.error.code == "SCHEMA_VALIDATION_FAILED"

        # Valid per-event routing: MONITOR_ACCEPTED -> quiet, FAILED -> [quiet, oncall].
        good = make_register(
            tmp_path=tmp_path,
            proc=proc,
            request_id="req-route-1",
            task_id="task-route-1",
            run_dir=run,
            failure_log="CUDA out of memory",
            notifications={
                "on_accepted": True,
                "on_failure": True,
                "progress_interval_minutes": 0,
                "channels": ["quiet"],
                "event_channels": {"FAILED": ["quiet", "oncall"]},
            },
        )
        receipt = ts.process_file(atomic_submit(paths, good))
        assert receipt.status == "accepted"
        (run / "go").write_text("1", encoding="utf-8")
        wait_until(lambda: proc.poll() is not None, timeout=20)
        task = drive_until_terminal(sup, repo, "task-route-1")
        assert task.state == "FAILED"

        rows = repo.recent_notifications(50)
        accepted_ch = [r["channel"] for r in rows if r["event_type"] == "MONITOR_ACCEPTED"]
        failed_ch = sorted(r["channel"] for r in rows if r["event_type"] == "FAILED")
        assert accepted_ch == ["quiet"]
        assert failed_ch == ["oncall", "quiet"]
        # Verify per-channel keywords rendered distinctly.
        failed_titles = {
            r["channel"]: json.loads(r["payload_json"])["title"]
            for r in rows
            if r["event_type"] == "FAILED"
        }
        assert failed_titles["quiet"].startswith("[QUIET] ")
        assert failed_titles["oncall"].startswith("[ONCALL] ")
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
