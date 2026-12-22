from __future__ import annotations

from types import SimpleNamespace

from atw.monitoring.gpu import GpuMonitor


class _FakeNvmlError(Exception):
    def __init__(self, name: str):
        super().__init__(name)
        self._name = name

    def nvmlErrorString(self) -> str:
        return self._name


class _FakeNvml:
    NVMLError = _FakeNvmlError
    NVML_VALUE_NOT_AVAILABLE = 0xFFFFFFFF

    def __init__(self, *, util_supported: bool = True):
        self.mem_calls = 0
        self.compute_v3_calls = 0
        self.compute_legacy_calls = 0
        self.graphics_v3_calls = 0
        self.graphics_legacy_calls = 0
        self.util_calls: list[int] = []
        self.util_supported = util_supported
        self.util_samples: list[object] = []
        self.util_raise_not_found = False

    def nvmlInit(self) -> None:
        pass

    def nvmlDeviceGetCount(self) -> int:
        return 1

    def nvmlDeviceGetHandleByIndex(self, index: int) -> str:
        return f"handle-{index}"

    def nvmlDeviceGetUUID(self, handle: str) -> bytes:
        return b"GPU-FAKE-0001"

    def nvmlDeviceGetName(self, handle: str) -> bytes:
        return b"Fake RTX 4090"

    def nvmlDeviceGetMemoryInfo(self, handle: str) -> object:
        self.mem_calls += 1
        return SimpleNamespace(total=24 * 1024**3, used=4 * 1024**3)

    def nvmlDeviceGetUtilizationRates(self, handle: str) -> object:
        return SimpleNamespace(gpu=50)

    def nvmlDeviceGetComputeRunningProcesses_v3(self, handle: str) -> list[object]:
        self.compute_v3_calls += 1
        return [SimpleNamespace(pid=1234, usedGpuMemory=2 * 1024**3)]

    def nvmlDeviceGetComputeRunningProcesses(self, handle: str) -> list[object]:
        self.compute_legacy_calls += 1
        return []

    def nvmlDeviceGetGraphicsRunningProcesses_v3(self, handle: str) -> list[object]:
        self.graphics_v3_calls += 1
        return []

    def nvmlDeviceGetGraphicsRunningProcesses(self, handle: str) -> list[object]:
        self.graphics_legacy_calls += 1
        return []

    def nvmlDeviceGetProcessUtilization(self, handle: str, last_ts: int) -> list[object]:
        self.util_calls.append(last_ts)
        if not self.util_supported:
            raise _FakeNvmlError("NVMLError_NotSupported")
        if self.util_raise_not_found:
            raise _FakeNvmlError("NVMLError_NotFound")
        return list(self.util_samples)


def _monitor_with(nvml: _FakeNvml) -> GpuMonitor:
    monitor = GpuMonitor()
    monitor._initialized = True
    monitor._nvml = nvml
    return monitor


def test_nvml_deduplicates_memory_and_short_circuits_v3() -> None:
    nvml = _FakeNvml(util_supported=True)
    nvml.util_samples = [
        SimpleNamespace(pid=1234, timeStamp=1_000_000, smUtil=77),
    ]
    monitor = _monitor_with(nvml)

    snap = monitor.sample({1234})
    assert snap.available is True
    assert snap.per_process_utilization_available is True
    assert nvml.mem_calls == 1
    assert nvml.compute_v3_calls == 1
    assert nvml.compute_legacy_calls == 0
    assert nvml.graphics_v3_calls == 1
    assert nvml.graphics_legacy_calls == 0
    metrics = snap.task_metrics({1234})
    assert metrics["memory_mb"] == 2048.0
    assert metrics["utilization_percent"] == 77.0

    # Second sample advances cursor; if process becomes idle (NotFound), util reports 0.0%.
    nvml.util_raise_not_found = True
    snap2 = monitor.sample({1234})
    assert nvml.util_calls == [0, 1_000_000]
    assert snap2.per_process_utilization_available is True
    assert snap2.task_metrics({1234})["utilization_percent"] == 0.0


def test_nvml_process_utilization_graceful_unknown_when_unsupported() -> None:
    nvml = _FakeNvml(util_supported=False)
    monitor = _monitor_with(nvml)

    cap = monitor.capability()
    assert cap["available"] is True
    assert cap["per_process_utilization_available"] is False

    snap = monitor.sample({1234})
    assert snap.available is True
    assert snap.per_process_utilization_available is False
    metrics = snap.task_metrics({1234})
    assert metrics["memory_mb"] == 2048.0
    assert metrics["utilization_percent"] is None
