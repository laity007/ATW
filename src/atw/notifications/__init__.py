"""Notification channels, routing pool, templates and outbox worker."""

from atw.notifications.base import NotificationMessage, Notifier, SendResult
from atw.notifications.channels import (
    FeishuNotifier,
    SlackNotifier,
    SmtpNotifier,
    WebhookNotifier,
    WeComNotifier,
)
from atw.notifications.dingtalk import DingTalkNotifier
from atw.notifications.factory import (
    NotifierPool,
    build_channel_notifier,
    build_notifier,
    build_notifier_pool,
)
from atw.notifications.mock import MockNotifier

__all__ = [
    "DingTalkNotifier",
    "FeishuNotifier",
    "MockNotifier",
    "NotificationMessage",
    "Notifier",
    "NotifierPool",
    "SendResult",
    "SlackNotifier",
    "SmtpNotifier",
    "WeComNotifier",
    "WebhookNotifier",
    "build_channel_notifier",
    "build_notifier",
    "build_notifier_pool",
]
