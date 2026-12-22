from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from atw.errors import (
    AMBIGUOUS_PROCESS,
    PROCESS_IDENTITY_MISMATCH,
    PROCESS_NOT_FOUND,
    AtwError,
)
from atw.models.task import Target
from atw.monitoring.process import ProcessIdentity, ProcessMonitor

PYTHON = getattr(sys, "_base_executable", sys.executable)


def test_validate_pid_identity_current_process() -> None:
    pid = os.getpid()
    create = psutil.Process(pid).create_time()
    target = Target(kind="pid", pid=pid, create_time_epoch=create)
    info = ProcessMonitor().validate_pid_target(target)
    assert info.identity.pid == pid
    assert abs(info.identity.create_time_epoch - create) < 1e-6


def test_pid_not_found() -> None:
    target = Target(kind="pid", pid=999_999_99, create_time_epoch=1.0)
    with pytest.raises(AtwError) as exc:
        ProcessMonitor().validate_pid_target(target)
    assert exc.value.code == PROCESS_NOT_FOUND


def test_pid_identity_mismatch() -> None:
    pid = os.getpid()
    create = psutil.Process(pid).create_time()
    target = Target(kind="pid", pid=pid, create_time_epoch=create + 100)
    with pytest.raises(AtwError) as exc:
        ProcessMonitor().validate_pid_target(target)
    assert exc.value.code == PROCESS_IDENTITY_MISMATCH


def _spawn_sleep(marker: str) -> subprocess.Popen:
    code = f"import time; time.sleep(30)  # {marker}"
    proc = subprocess.Popen(
        [PYTHON, "-c", code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Give psutil time to expose the cmdline.
    time.sleep(0.2)
    return proc


def test_match_unique() -> None:
    marker = "atw-unique-marker-12345"
    proc = _spawn_sleep(marker)
    try:
        name = psutil.Process(proc.pid).name()
        target = Target(
            kind="match",
            name=name,
            cmdline_contains=[marker],
            match_mode="unique",
        )
        info = ProcessMonitor().match_target(target)
        assert info.identity.pid == proc.pid
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_match_ambiguous() -> None:
    marker = "atw-ambiguous-marker-67890"
    procs = [_spawn_sleep(marker), _spawn_sleep(marker)]
    try:
        name = psutil.Process(procs[0].pid).name()
        target = Target(
            kind="match",
            name=name,
            cmdline_contains=[marker],
            match_mode="unique",
        )
        with pytest.raises(AtwError) as exc:
            ProcessMonitor().match_target(target)
        assert exc.value.code == AMBIGUOUS_PROCESS
    finally:
        for proc in procs:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_pid_reuse_is_treated_as_ended(monkeypatch) -> None:
    monitor = ProcessMonitor(create_time_tolerance=0.05)

    class FakeProc:
        pid = 4242

        def status(self):
            return "running"

        def create_time(self):
            return 100.0

    monkeypatch.setattr(monitor, "_get_process", lambda ident: FakeProc())
    target = Target(kind="pid", pid=4242, create_time_epoch=200.0)
    snap = monitor.snapshot(target, [ProcessIdentity(4242, 200.0)])
    assert not snap.root_alive
    assert not snap.tree_alive
    assert 4242 in snap.pid_reused


def test_parent_exits_child_survives(tmp_path: Path) -> None:
    code = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    parent = subprocess.Popen(
        [PYTHON, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    child_pid = int(parent.stdout.readline().decode().strip())
    try:
        root = ProcessIdentity(parent.pid, psutil.Process(parent.pid).create_time())
        monitor = ProcessMonitor(create_time_tolerance=0.05)
        target = Target(kind="pid", pid=parent.pid, create_time_epoch=root.create_time_epoch)
        first = monitor.snapshot(target, [root])
        identities = [m.identity for m in first.members]
        assert any(ident.pid == child_pid for ident in identities), [
            m.identity.pid for m in first.members
        ]
        parent.kill()
        parent.wait(timeout=5)
        time.sleep(0.2)
        second = monitor.snapshot(target, [root] + identities)
        assert not second.root_alive
        assert second.tree_alive
        assert any(m.identity.pid == child_pid for m in second.members)
    finally:
        try:
            psutil.Process(child_pid).terminate()
        except psutil.Error:
            pass
        if parent.poll() is None:
            parent.kill()
        parent.stdout.close() if parent.stdout else None


def test_multi_task_snapshot_does_not_evict_and_prune_cleans_primed() -> None:
    procs = [
        subprocess.Popen(
            [PYTHON, "-c", "x = 0\nwhile True:\n    x += 1\n"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(2)
    ]
    try:
        time.sleep(0.15)
        monitor = ProcessMonitor(create_time_tolerance=0.05)
        idents = [
            ProcessIdentity(p.pid, psutil.Process(p.pid).create_time()) for p in procs
        ]
        targets = [
            Target(kind="pid", pid=i.pid, create_time_epoch=i.create_time_epoch) for i in idents
        ]
        # Warm-up cycle for both tasks: neither should evict the other.
        s0 = monitor.snapshot(targets[0], [idents[0]], idents[0])
        s1 = monitor.snapshot(targets[1], [idents[1]], idents[1])
        assert not s0.cpu_available and not s1.cpu_available
        assert idents[0] in monitor._procs and idents[1] in monitor._procs
        assert idents[0] in monitor._primed and idents[1] in monitor._primed

        time.sleep(0.35)
        m0 = monitor.snapshot(targets[0], [idents[0]], idents[0])
        m1 = monitor.snapshot(targets[1], [idents[1]], idents[1])
        assert m0.cpu_available and (m0.cpu_percent or 0.0) > 5.0
        assert m1.cpu_available and (m1.cpu_percent or 0.0) > 5.0

        # Prune to only the first task drops the second from both caches.
        monitor.prune({idents[0]})
        assert idents[0] in monitor._procs and idents[0] in monitor._primed
        assert idents[1] not in monitor._procs and idents[1] not in monitor._primed
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
