# Changelog

All notable changes to Agent Task Watcher (ATW) are documented here.
Format follows Keep a Changelog; versioning follows Semantic Versioning.

## [Unreleased]

### Fixed
- Fixed multi-task CPU sampling mutual cache eviction by replacing per-task eviction in `ProcessMonitor.snapshot()` with a tick-level `ProcessMonitor.prune()` and cleaning up `RuleEngine` timers on task finalization.
- Fixed `EvidenceMonitor` ignoring `LogSpec.encoding` by switching to stateful incremental decoding across chunk boundaries, added multi-chunk catch-up within per-tick/exit budgets, and computed real `LogEvidence.age_seconds`.
- Wired `Config.max_rule_depth`, `HealthSummaryConfig.timezone`, and `NotificationConfig.keyword` into validation, daily health scheduling, and message templates.

### Changed
- Added read-only SQLite URI mode (`read_only=True`) for CLI query commands and `atw doctor` to eliminate WAL checkpoint lock contention with the running daemon.
- Compacted steady-state `observations` payloads via change-triggered and periodic full snapshots, extended `purge_retention()` to clean expired terminal tasks, related tables, and disk artifacts (`accepted`/`rejected`/`archive`/`receipts`), and added passive WAL checkpoints.
- Persisted `RuleEngine` sustained-condition timers in `tasks.runtime_json["rule_timers"]` across same-boot service restarts.
- Deduplicated NVML memory info calls and short-circuited `_v3` running-process queries in `GpuMonitor`.
- Removed private `httpx._utils` dependency in favor of a stdlib-only proxy route inspector (`atw.notifications.proxy`).

### Added
- Multi-log evidence monitoring (`Evidence.logs`) and controlled ReDoS-safe regex rules (`log_matches_regex`, preferring `google-re2` when installed).
- Per-process GPU SM utilization sampling via `nvmlDeviceGetProcessUtilization` with per-device cursor tracking and graceful `UNKNOWN` fallback.
- Pluggable multi-channel notification adapters (Feishu/Lark, WeCom, Slack, generic HMAC Webhook, SMTP) with named channel pools, independent per-channel rate limits, per-task/per-event routing (`notifications.channels` / `notifications.event_channels`), and `atw notify test --channel`.

## [1.1.0]

- Added one-command task handoff, prepared-request submission and recovery by request ID.
- Added versioned CSV and weighted queue progress with attempt-aware reports.
- Added compact DingTalk progress updates and live service protocol discovery.
- Fixed conflicting requests overwriting canonical receipts and handoff time replacing run start.

## [1.0.0] — 2026-11-10

### Added
- AFHP/1 JSON file handoff protocol with atomic inbox intake, accepted/rejected
  receipts, request idempotency and optimistic revision updates.
- SQLite persistence (WAL) with versioned migrations, task state machine,
  observations, events and a durable notification outbox.
- psutil process identity binding (PID + create time), recursive process tree
  tracking, CPU/RSS sampling and PID-reuse detection.
- Tri-state (TRUE/FALSE/UNKNOWN) rule engine with AND/OR/NOT, sustained
  conditions, warnings, progress and terminal detection.
- This-run log reading (hot attach, append, truncation, rotation) and result
  file freshness checks.
- NVIDIA NVML integration with graceful `unavailable` degradation; device
  metrics are never substituted for per-task metrics.
- DingTalk custom-robot Markdown notifier with HMAC-SHA256 signing, rate
  limiting, deduplication and persistent retry.
- Service restart recovery, host reboot detection (INTERRUPTED), terminal-state
  immutability and single-instance locking.
- CLI: `status`, `list`, `show`, `history`, `validate`, `receipt`, `doctor`,
  `notify test`, `notifications`, `service run`.
- `atw-task-handoff` Skill for AI agents (path question, JSON generation, atomic
  SSH delivery, receipt and process verification).
- Linux systemd and Windows Task Scheduler deployment scripts; PyInstaller
  build configuration; GitHub Actions release workflow.
