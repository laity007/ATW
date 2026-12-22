"""This-run log and result-file evidence.

Design choices:
- ``scope=current_run`` only trusts a log whose mtime is at/after the task's
  declared start (or acceptance time).  Old content is never used for success.
- On hot attach the tail (up to ``max_log_scan_bytes``) is scanned so a task
  already running before registration can still be evaluated.
- Matched literals are sticky for the run, so log rotation/truncation cannot
  erase a completion marker that was genuinely observed.
"""

from __future__ import annotations

import codecs
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from atw.errors import AtwError
from atw.models.task import Condition, RulesSpec
from atw.storage.records import TaskRecord
from atw.utils.pathsafe import validate_read_path
from atw.utils.saferegex import compile_safe_regex

CARRY_CHARS = 8192
MAX_EXIT_DRAIN_BYTES = 32 * 1024 * 1024


@dataclass(slots=True)
class FileEvidence:
    path: str
    exists: bool
    fresh: bool
    size: int | None
    mtime: float | None
    error: str | None = None
    unavailable_code: str | None = None


@dataclass(slots=True)
class LogEvidence:
    path: str | None
    available: bool
    fresh: bool
    size: int | None
    mtime: float | None
    matched: set[str] = field(default_factory=set)
    matched_regex: set[str] = field(default_factory=set)
    error: str | None = None
    rotated: bool = False
    truncated: bool = False
    age_seconds: float | None = None
    unavailable_code: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "available": self.available,
            "fresh": self.fresh,
            "size": self.size,
            "mtime": self.mtime,
            "matched": sorted(self.matched),
            "matched_regex": sorted(self.matched_regex),
            "error": self.error,
            "rotated": self.rotated,
            "truncated": self.truncated,
            "age_seconds": self.age_seconds,
        }


@dataclass(slots=True)
class EvidenceSnapshot:
    log: LogEvidence
    logs: dict[str, LogEvidence] = field(default_factory=dict)
    files: dict[str, FileEvidence] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def file(self, path: str) -> FileEvidence:
        return self.files.get(path) or FileEvidence(
            path=path, exists=False, fresh=False, size=None, mtime=None, error="未评估"
        )

    def _target_logs(self, path: str | None) -> list[LogEvidence]:
        if path is not None:
            if path in self.logs:
                return [self.logs[path]]
            if self.log.path == path:
                return [self.log]
            return [
                LogEvidence(
                    path=path,
                    available=False,
                    fresh=False,
                    size=None,
                    mtime=None,
                    error="指定日志未在 evidence 中配置",
                    unavailable_code="log_not_configured",
                )
            ]
        if self.logs:
            return list(self.logs.values())
        return [self.log]

    def target_log(self, path: str | None = None) -> LogEvidence:
        targets = self._target_logs(path)
        for item in targets:
            if item.error or not item.fresh:
                return item
        return targets[0]

    def log_contains(self, value: str, *, path: str | None = None) -> bool | None:
        targets = self._target_logs(path)
        any_unknown = False
        any_configured = False
        for item in targets:
            if value in item.matched:
                return True
            if item.path is not None:
                any_configured = True
            if item.error and not item.available:
                any_unknown = True
            elif item.path is not None and not item.fresh:
                any_unknown = True
        if any_unknown:
            return None
        if not any_configured:
            return False
        return False

    def log_matches_regex(self, pattern: str, *, path: str | None = None) -> bool | None:
        targets = self._target_logs(path)
        any_unknown = False
        any_configured = False
        for item in targets:
            if pattern in item.matched_regex:
                return True
            if item.path is not None:
                any_configured = True
            if item.error and not item.available:
                any_unknown = True
            elif item.path is not None and not item.fresh:
                any_unknown = True
        if any_unknown:
            return None
        if not any_configured:
            return False
        return False

    def latest_log_mtime(self) -> float | None:
        targets = list(self.logs.values()) if self.logs else [self.log]
        mtimes = [item.mtime for item in targets if item.available and item.mtime is not None]
        return max(mtimes) if mtimes else None

    def all_matched(self) -> tuple[list[str], list[str]]:
        targets = list(self.logs.values()) if self.logs else [self.log]
        literals: set[str] = set()
        regexes: set[str] = set()
        for item in targets:
            literals.update(item.matched)
            regexes.update(item.matched_regex)
        return sorted(literals), sorted(regexes)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "log": self.log.as_dict(),
            "files": {
                path: {
                    "exists": f.exists,
                    "fresh": f.fresh,
                    "size": f.size,
                    "mtime": f.mtime,
                    "error": f.error,
                }
                for path, f in self.files.items()
            },
            "errors": self.errors,
        }
        if len(self.logs) > 1:
            out["logs"] = {path: item.as_dict() for path, item in self.logs.items()}
        return out


def _walk(cond: Condition | None) -> Iterable[Condition]:
    if cond is None:
        return
    yield cond
    for child in (cond.all or []) + (cond.any or []):
        yield from _walk(child)
    if cond.not_ is not None:
        yield from _walk(cond.not_)


def log_literals(rules: RulesSpec) -> list[str]:
    values: set[str] = set()
    for root in (rules.success, rules.failure, *rules.warnings):
        for node in _walk(root):
            if node.kind == "log_contains" and node.value:
                values.add(node.value)
    return sorted(values)


def log_regexes(rules: RulesSpec) -> list[str]:
    patterns: set[str] = set()
    for root in (rules.success, rules.failure, *rules.warnings):
        for node in _walk(root):
            if node.kind == "log_matches_regex" and node.pattern:
                patterns.add(node.pattern)
    return sorted(patterns)


def log_rule_paths(rules: RulesSpec) -> list[str]:
    paths: set[str] = set()
    for root in (rules.success, rules.failure, *rules.warnings):
        for node in _walk(root):
            if node.kind in {"log_contains", "log_matches_regex"} and node.path:
                paths.add(node.path)
    return sorted(paths)


def evidence_paths(rules: RulesSpec, result_files: list[str]) -> list[str]:
    paths = set(result_files)
    for root in (rules.success, rules.failure, *rules.warnings):
        for node in _walk(root):
            if node.kind in {"file_exists_fresh", "file_size_above"} and node.path:
                paths.add(node.path)
    return sorted(paths)


class EvidenceMonitor:
    def __init__(
        self,
        *,
        roots: list[Path],
        max_scan_bytes: int = 8 * 1024 * 1024,
        chunk_bytes: int = 1024 * 1024,
        freshness_tolerance_seconds: float = 2.0,
    ):
        self.roots = roots
        self.max_scan_bytes = max(1024, max_scan_bytes)
        self.chunk_bytes = max(1024, chunk_bytes)
        self.freshness_tolerance = freshness_tolerance_seconds

    def _start_epoch(self, record: TaskRecord) -> float:
        reference = record.run_started_at or record.accepted_at
        if reference is None:
            return 0.0
        return reference.timestamp()

    def refresh(
        self,
        record: TaskRecord,
        runtime: dict[str, Any],
        *,
        now: datetime | None = None,
        tree_exited: bool = False,
    ) -> tuple[EvidenceSnapshot, dict[str, Any]]:
        state: dict[str, Any] = runtime.setdefault("evidence", {})
        started = self._start_epoch(record)
        now_epoch = now.timestamp() if now is not None else time.time()
        snapshot = EvidenceSnapshot(
            log=LogEvidence(path=None, available=False, fresh=False, size=None, mtime=None)
        )
        log_specs = record.evidence.all_logs() if record.evidence else []
        literals = log_literals(record.rules)
        regexes = log_regexes(record.rules)

        if log_specs:
            prev_logs = dict(state.get("logs") or {})
            legacy_log = state.get("log")
            if (
                isinstance(legacy_log, dict)
                and legacy_log.get("path")
                and legacy_log["path"] not in prev_logs
            ):
                prev_logs[legacy_log["path"]] = legacy_log
            next_logs: dict[str, Any] = {}
            for index, spec in enumerate(log_specs):
                log_ev, log_state = self._refresh_log(
                    spec.path,
                    spec.encoding,
                    literals,
                    regexes,
                    prev_logs.get(spec.path, {}),
                    started,
                    now_epoch=now_epoch,
                    tree_exited=tree_exited,
                )
                snapshot.logs[spec.path] = log_ev
                next_logs[spec.path] = log_state
                if index == 0:
                    snapshot.log = log_ev
                    state["log"] = log_state
            state["logs"] = next_logs
        else:
            state["log"] = {}
            state.pop("logs", None)

        result_files = record.evidence.result_files if record.evidence else []
        for path in evidence_paths(record.rules, result_files):
            file_ev = self._check_file(path, started)
            snapshot.files[path] = file_ev
            if file_ev.error:
                snapshot.errors.append(file_ev.error)

        runtime["evidence"] = state
        return snapshot, runtime

    def _safe(self, path: str, *, require_exists: bool = False) -> Path:
        return validate_read_path(path, self.roots, require_exists=require_exists)

    def _check_file(self, path: str, started: float) -> FileEvidence:
        try:
            resolved = self._safe(path)
            st = os.stat(resolved)
        except FileNotFoundError:
            return FileEvidence(path, False, False, None, None, "文件不存在", "file_missing")
        except AtwError as exc:
            return FileEvidence(path, False, False, None, None, exc.message, "file_unreadable")
        except OSError as exc:
            return FileEvidence(path, False, False, None, None, f"文件不可读: {exc}", "file_unreadable")
        fresh = st.st_mtime >= (started - self.freshness_tolerance)
        return FileEvidence(
            path=str(resolved),
            exists=True,
            fresh=fresh,
            size=int(st.st_size),
            mtime=float(st.st_mtime),
            error=None if fresh else "文件早于本次运行，不视为本次结果",
        )

    def _make_decoder(
        self, encoding: str, state: dict[str, Any], *, reset: bool
    ) -> codecs.IncrementalDecoder:
        decoder = codecs.getincrementaldecoder(encoding)("replace")
        if reset:
            state.pop("decoder_state", None)
            return decoder
        saved = state.get("decoder_state")
        if (
            isinstance(saved, list)
            and len(saved) == 2
            and isinstance(saved[0], str)
            and isinstance(saved[1], int)
        ):
            try:
                decoder.setstate((bytes.fromhex(saved[0]), saved[1]))
            except (ValueError, TypeError):
                state.pop("decoder_state", None)
        return decoder

    @staticmethod
    def _save_decoder(decoder: codecs.IncrementalDecoder, state: dict[str, Any]) -> None:
        buf, flag = decoder.getstate()
        if buf or flag:
            state["decoder_state"] = [buf.hex(), int(flag)]
        else:
            state.pop("decoder_state", None)

    def _refresh_log(
        self,
        path: str,
        encoding: str,
        literals: list[str],
        regexes: list[str],
        prev: dict[str, Any],
        started: float,
        *,
        now_epoch: float,
        tree_exited: bool = False,
    ) -> tuple[LogEvidence, dict[str, Any]]:
        matched = set(prev.get("matched") or [])
        matched_regex = set(prev.get("matched_regex") or [])
        if prev.get("path") not in (None, path):
            # Evidence target changed via an update: stale matches do not apply.
            matched = set()
            matched_regex = set()
            prev = {}
        state = dict(prev)
        state["path"] = path
        state["encoding"] = encoding
        state["matched"] = sorted(matched)
        state["matched_regex"] = sorted(matched_regex)
        state["literals"] = list(literals)
        state["regexes"] = list(regexes)
        try:
            resolved = self._safe(path)
            st = os.stat(resolved)
        except FileNotFoundError:
            state.update({"offset": 0, "size": 0, "identity": None, "fresh": False})
            state.pop("decoder_state", None)
            return (
                LogEvidence(
                    path=path,
                    available=False,
                    fresh=False,
                    size=None,
                    mtime=None,
                    matched=matched,
                    matched_regex=matched_regex,
                    error="日志文件尚不存在",
                    unavailable_code="log_missing",
                    age_seconds=None,
                ),
                state,
            )
        except AtwError as exc:
            state["fresh"] = False
            return (
                LogEvidence(
                    path=path,
                    available=False,
                    fresh=False,
                    size=None,
                    mtime=None,
                    matched=matched,
                    matched_regex=matched_regex,
                    error=exc.message,
                ),
                state,
            )
        except OSError as exc:
            state["fresh"] = False
            return (
                LogEvidence(
                    path=path,
                    available=False,
                    fresh=False,
                    size=None,
                    mtime=None,
                    matched=matched,
                    matched_regex=matched_regex,
                    error=f"日志不可读: {exc}",
                ),
                state,
            )

        identity = f"{st.st_dev}:{st.st_ino}"
        size = int(st.st_size)
        mtime = float(st.st_mtime)
        age_seconds = max(0.0, now_epoch - mtime)
        fresh = mtime >= (started - self.freshness_tolerance)
        rotated = bool(state.get("identity")) and state.get("identity") != identity
        truncated = size < int(state.get("offset") or 0)
        if not fresh:
            state.update({"identity": identity, "size": size, "mtime": mtime, "fresh": False})
            # Never read stale/old-run content.  Once the file becomes fresh we
            # rescan from the tail and begin accumulating matches for this run.
            state["offset"] = 0
            state["stale_identity"] = identity
            state.pop("decoder_state", None)
            return (
                LogEvidence(
                    path=path,
                    available=True,
                    fresh=False,
                    size=size,
                    mtime=mtime,
                    matched=matched,
                    matched_regex=matched_regex,
                    error="日志早于本次运行，暂不采用其内容",
                    age_seconds=age_seconds,
                ),
                state,
            )

        needs_tail_scan = (
            rotated
            or truncated
            or not state.get("identity")
            or bool(state.get("stale_identity"))
            or state.get("_scanned_encoding") not in (None, encoding)
            or set(state.get("literals") or []) != set(state.get("_scanned_literals") or [])
            or set(state.get("regexes") or []) != set(state.get("_scanned_regexes") or [])
        )
        compiled_regexes = [(pat, compile_safe_regex(pat)) for pat in regexes]
        try:
            carry = "" if needs_tail_scan else str(state.get("carry") or "")
            for chunk_text in self._read_increment(
                resolved,
                size,
                state,
                encoding=encoding,
                needs_tail_scan=needs_tail_scan,
                tree_exited=tree_exited,
            ):
                if not chunk_text:
                    continue
                combined = carry + chunk_text
                for literal in literals:
                    if literal in combined:
                        matched.add(literal)
                for pat, compiled in compiled_regexes:
                    if pat not in matched_regex and compiled.search(combined) is not None:
                        matched_regex.add(pat)
                carry = combined[-CARRY_CHARS:]
            state["carry"] = carry
        except OSError as exc:
            state["fresh"] = fresh
            return (
                LogEvidence(
                    path=path,
                    available=False,
                    fresh=fresh,
                    size=size,
                    mtime=mtime,
                    matched=matched,
                    matched_regex=matched_regex,
                    error=f"读取日志失败: {exc}",
                    age_seconds=age_seconds,
                ),
                state,
            )

        state.update(
            {
                "identity": identity,
                "size": size,
                "mtime": mtime,
                "fresh": True,
                "matched": sorted(matched),
                "matched_regex": sorted(matched_regex),
                "literals": list(literals),
                "regexes": list(regexes),
            }
        )
        return (
            LogEvidence(
                path=path,
                available=True,
                fresh=True,
                size=size,
                mtime=mtime,
                matched=matched,
                matched_regex=matched_regex,
                error=None,
                rotated=rotated,
                truncated=truncated,
                age_seconds=age_seconds,
            ),
            state,
        )

    def _read_increment(
        self,
        resolved: Path,
        size: int,
        state: dict[str, Any],
        *,
        encoding: str = "utf-8",
        needs_tail_scan: bool,
        tree_exited: bool = False,
    ) -> Iterable[str]:
        offset = int(state.get("offset") or 0)

        with open(resolved, "rb") as handle:
            if needs_tail_scan:
                start = max(0, size - self.max_scan_bytes)
                handle.seek(start)
                decoder = self._make_decoder(encoding, state, reset=True)
                state["carry"] = ""
                remaining = self.max_scan_bytes
                pos = start
                while remaining > 0:
                    data = handle.read(min(self.chunk_bytes, remaining))
                    if not data:
                        break
                    pos += len(data)
                    remaining -= len(data)
                    yield decoder.decode(data, final=False)
                if tree_exited:
                    tail = decoder.decode(b"", final=True)
                    if tail:
                        yield tail
                    state.pop("decoder_state", None)
                else:
                    self._save_decoder(decoder, state)
                state["offset"] = max(pos, size)
                state["_scanned_literals"] = list(state.get("literals") or [])
                state["_scanned_regexes"] = list(state.get("regexes") or [])
                state["_scanned_encoding"] = encoding
                state.pop("stale_identity", None)
                return

            if size <= offset:
                state["offset"] = size
                if tree_exited and state.get("decoder_state"):
                    decoder = self._make_decoder(encoding, state, reset=False)
                    tail = decoder.decode(b"", final=True)
                    state.pop("decoder_state", None)
                    if tail:
                        yield tail
                return

            decoder = self._make_decoder(encoding, state, reset=False)
            handle.seek(offset)
            # Loop chunks up to the per-tick budget so high-throughput logs don't
            # lag behind; when the process tree has exited, allow a larger drain
            # budget to catch late completion markers before grace expiry.
            budget = (
                max(self.max_scan_bytes * 4, MAX_EXIT_DRAIN_BYTES)
                if tree_exited
                else self.max_scan_bytes
            )
            read_total = 0
            pos = offset
            while pos < size and read_total < budget:
                to_read = min(self.chunk_bytes, size - pos, budget - read_total)
                data = handle.read(to_read)
                if not data:
                    break
                pos += len(data)
                read_total += len(data)
                yield decoder.decode(data, final=False)
            state["offset"] = pos
            if tree_exited and pos >= size:
                tail = decoder.decode(b"", final=True)
                state.pop("decoder_state", None)
                if tail:
                    yield tail
            else:
                self._save_decoder(decoder, state)
