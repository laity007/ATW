"""Choose one or more pluggable notifiers from configuration + environment credentials."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from atw.config import ChannelConfig, Config, dingtalk_credentials
from atw.errors import SERVICE_UNAVAILABLE, AtwError
from atw.notifications.base import Notifier
from atw.notifications.channels import (
    FeishuNotifier,
    SlackNotifier,
    SmtpNotifier,
    WebhookNotifier,
    WeComNotifier,
)
from atw.notifications.dingtalk import DingTalkNotifier
from atw.notifications.mock import MockNotifier


@dataclass(slots=True)
class NotifierPool:
    """Resolved pool of named notification channels and their per-channel rate limits."""

    primary: Notifier
    notifiers: dict[str, Notifier]
    rate_limits: dict[str, int]
    default_channels: list[str]

    @property
    def routes(self) -> dict[str, str]:
        return {
            name: getattr(notifier, "route", "local")
            for name, notifier in self.notifiers.items()
        }

    def close(self) -> None:
        seen: set[int] = set()
        for notifier in [self.primary, *self.notifiers.values()]:
            if id(notifier) in seen:
                continue
            seen.add(id(notifier))
            notifier.close()


def _env(name: str | None) -> str | None:
    if not name:
        return None
    return os.environ.get(name, "").strip() or None


def _build_from_spec(
    *,
    channel_name: str,
    provider: str,
    webhook_env: str | None,
    secret_env: str | None,
    timeout_seconds: float,
    smtp_host: str | None,
    smtp_port: int,
    smtp_use_ssl: bool,
    smtp_starttls: bool,
    smtp_from: str | None,
    smtp_to: list[str],
    smtp_username_env: str | None,
    smtp_password_env: str | None,
    mock_file: Path,
) -> Notifier:
    if provider == "mock":
        return MockNotifier(mock_file, channel=channel_name)
    if provider == "dingtalk":
        webhook = _env(webhook_env)
        secret = _env(secret_env)
        if not webhook or not secret:
            raise AtwError(
                SERVICE_UNAVAILABLE,
                f"通道 {channel_name} (dingtalk) 缺少环境变量 {webhook_env} / {secret_env}",
            )
        return DingTalkNotifier(
            webhook, secret, channel=channel_name, timeout_seconds=timeout_seconds
        )
    if provider == "feishu":
        webhook = _env(webhook_env)
        if not webhook:
            raise AtwError(
                SERVICE_UNAVAILABLE,
                f"通道 {channel_name} (feishu) 缺少环境变量 {webhook_env}",
            )
        return FeishuNotifier(
            webhook,
            _env(secret_env),
            channel=channel_name,
            timeout_seconds=timeout_seconds,
        )
    if provider == "wecom":
        webhook = _env(webhook_env)
        if not webhook:
            raise AtwError(
                SERVICE_UNAVAILABLE,
                f"通道 {channel_name} (wecom) 缺少环境变量 {webhook_env}",
            )
        return WeComNotifier(webhook, channel=channel_name, timeout_seconds=timeout_seconds)
    if provider == "slack":
        webhook = _env(webhook_env)
        if not webhook:
            raise AtwError(
                SERVICE_UNAVAILABLE,
                f"通道 {channel_name} (slack) 缺少环境变量 {webhook_env}",
            )
        return SlackNotifier(webhook, channel=channel_name, timeout_seconds=timeout_seconds)
    if provider == "webhook":
        webhook = _env(webhook_env)
        if not webhook:
            raise AtwError(
                SERVICE_UNAVAILABLE,
                f"通道 {channel_name} (webhook) 缺少环境变量 {webhook_env}",
            )
        return WebhookNotifier(
            webhook,
            _env(secret_env),
            channel=channel_name,
            timeout_seconds=timeout_seconds,
        )
    if provider == "smtp":
        if not smtp_host or not smtp_from or not smtp_to:
            raise AtwError(
                SERVICE_UNAVAILABLE,
                f"通道 {channel_name} (smtp) 缺少 smtp_host / smtp_from / smtp_to 配置",
            )
        return SmtpNotifier(
            host=smtp_host,
            port=smtp_port,
            sender=smtp_from,
            recipients=smtp_to,
            username=_env(smtp_username_env),
            password=_env(smtp_password_env),
            use_ssl=smtp_use_ssl,
            starttls=smtp_starttls,
            channel=channel_name,
            timeout_seconds=timeout_seconds,
        )
    raise AtwError(SERVICE_UNAVAILABLE, f"不支持的通知通道类型: {provider}")


def build_channel_notifier(
    name: str, channel_cfg: ChannelConfig, mock_file: Path
) -> Notifier:
    return _build_from_spec(
        channel_name=name,
        provider=channel_cfg.provider,
        webhook_env=channel_cfg.webhook_env,
        secret_env=channel_cfg.secret_env,
        timeout_seconds=channel_cfg.timeout_seconds,
        smtp_host=channel_cfg.smtp_host,
        smtp_port=channel_cfg.smtp_port,
        smtp_use_ssl=channel_cfg.smtp_use_ssl,
        smtp_starttls=channel_cfg.smtp_starttls,
        smtp_from=channel_cfg.smtp_from,
        smtp_to=channel_cfg.smtp_to,
        smtp_username_env=channel_cfg.smtp_username_env,
        smtp_password_env=channel_cfg.smtp_password_env,
        mock_file=mock_file,
    )


def build_notifier(
    cfg: Config, mock_file: Path, *, channel_name: str | None = None
) -> Notifier:
    if channel_name is not None:
        if channel_name not in cfg.notification.channels:
            raise AtwError(SERVICE_UNAVAILABLE, f"未配置的通知通道: {channel_name}")
        return build_channel_notifier(
            channel_name, cfg.notification.channels[channel_name], mock_file
        )
    nc = cfg.notification
    provider = nc.provider
    if provider == "auto":
        webhook, secret = dingtalk_credentials(cfg)
        if webhook and secret:
            return DingTalkNotifier(webhook, secret, timeout_seconds=nc.timeout_seconds)
        return MockNotifier(mock_file)
    return _build_from_spec(
        channel_name=provider,
        provider=provider,
        webhook_env=nc.webhook_env,
        secret_env=nc.secret_env,
        timeout_seconds=nc.timeout_seconds,
        smtp_host=nc.smtp_host,
        smtp_port=nc.smtp_port,
        smtp_use_ssl=nc.smtp_use_ssl,
        smtp_starttls=nc.smtp_starttls,
        smtp_from=nc.smtp_from,
        smtp_to=nc.smtp_to,
        smtp_username_env=nc.smtp_username_env,
        smtp_password_env=nc.smtp_password_env,
        mock_file=mock_file,
    )


def build_notifier_pool(cfg: Config, mock_file: Path) -> NotifierPool:
    """Build primary notifier plus any configured named channels with independent rate limits."""
    notifiers: dict[str, Notifier] = {}
    rate_limits: dict[str, int] = {}
    nc = cfg.notification

    for name, ch_cfg in nc.channels.items():
        notifiers[name] = build_channel_notifier(name, ch_cfg, mock_file)
        rate_limits[name] = ch_cfg.rate_limit_per_minute

    if nc.default_channels:
        primary = notifiers[nc.default_channels[0]]
        default_channels = list(nc.default_channels)
    else:
        primary = build_notifier(cfg, mock_file)
        notifiers.setdefault(primary.channel, primary)
        rate_limits.setdefault(primary.channel, nc.rate_limit_per_minute)
        default_channels = [primary.channel]

    return NotifierPool(
        primary=primary,
        notifiers=notifiers,
        rate_limits=rate_limits,
        default_channels=default_channels,
    )


def provider_name(notifier: Notifier) -> str:
    return getattr(notifier, "channel", "unknown")
