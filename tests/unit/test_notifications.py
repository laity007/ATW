from __future__ import annotations

import base64
import hashlib
import hmac
import json
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from atw.config import NotificationConfig
from atw.notifications.base import NotificationMessage, SendResult
from atw.notifications.dingtalk import DingTalkNotifier, sign_webhook
from atw.notifications.mock import MockNotifier
from atw.notifications.worker import OutboxWorker


def _expected_sign(secret: str, timestamp_ms: int) -> str:
    digest = hmac.new(
        secret.encode(), f"{timestamp_ms}\n{secret}".encode(), hashlib.sha256
    ).digest()
    return urllib.parse.quote_plus(base64.b64encode(digest).decode())


def test_sign_webhook_matches_spec() -> None:
    webhook = "https://oapi.dingtalk.com/robot/send?access_token=abc"
    secret = "SEC-test-secret"
    timestamp = 1_700_000_000_000
    url = sign_webhook(webhook, secret, timestamp)
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qs(parsed.query)
    assert params["timestamp"] == [str(timestamp)]
    assert params["access_token"] == ["abc"]
    assert params["sign"] == [urllib.parse.unquote_plus(_expected_sign(secret, timestamp))]


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_dingtalk_success_requires_errcode_zero() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    notifier = DingTalkNotifier(
        "https://oapi.dingtalk.com/robot/send?access_token=TOKEN",
        "SECRET",
        client=_client(handler),
        clock=lambda: 1_700_000_000.0,
    )
    result = notifier.send(NotificationMessage("[ATW] 测试", "### [ATW] 测试"))
    assert result.ok
    assert calls
    body = json.loads(calls[0].content)
    assert body["msgtype"] == "markdown"
    assert body["markdown"]["title"] == "[ATW] 测试"
    assert "timestamp=1700000000000" in str(calls[0].url)
    assert "sign=" in str(calls[0].url)
    notifier.close()


def test_dingtalk_http_200_but_errcode_nonzero_is_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errcode": 310000, "errmsg": "keyword not in content"})

    notifier = DingTalkNotifier(
        "https://oapi.dingtalk.com/robot/send?access_token=SECRET-TOKEN",
        "SECRET",
        client=_client(handler),
    )
    result = notifier.send(NotificationMessage("[ATW] x", "x"))
    assert not result.ok
    assert "310000" in (result.error or "")
    assert "SECRET-TOKEN" not in (result.error or "")
    notifier.close()


def test_dingtalk_network_error_does_not_leak_credentials() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout")

    notifier = DingTalkNotifier(
        "https://oapi.dingtalk.com/robot/send?access_token=SECRET-TOKEN",
        "SECRET",
        client=_client(handler),
    )
    result = notifier.send(NotificationMessage("[ATW] x", "x"))
    assert not result.ok
    assert "SECRET" not in (result.error or "")
    assert "access_token" not in (result.error or "")
    notifier.close()


def test_mock_notifier_writes_jsonl(tmp_path: Path) -> None:
    sink = tmp_path / "mock.jsonl"
    notifier = MockNotifier(sink)
    assert notifier.send(NotificationMessage("[ATW] one", "text")).ok
    data = json.loads(sink.read_text(encoding="utf-8").strip())
    assert data["title"] == "[ATW] one"


class FakeNotifier:
    channel = "fake"

    def __init__(self, failures: int = 0):
        self.failures = failures
        self.sent: list[NotificationMessage] = []

    def send(self, message: NotificationMessage) -> SendResult:
        if self.failures > 0:
            self.failures -= 1
            return SendResult(False, "network down")
        self.sent.append(message)
        return SendResult(True)

    def close(self) -> None:
        pass


def _enqueue(repo, count: int, now: datetime, prefix: str = "p") -> None:
    with repo.db.transaction() as conn:
        for index in range(count):
            repo.enqueue_notification(
                conn,
                task_id=None,
                event_type="PROGRESS",
                instance=f"{prefix}:{index}",
                channel="fake",
                title=f"[ATW] {prefix}{index}",
                text="text",
                priority=5,
                now=now,
            )


def test_rate_limit_15_per_minute(atw_home, repo) -> None:
    cfg, paths = atw_home
    now = datetime(2026, 1, 1, tzinfo=UTC)
    clock = {"now": now}
    _enqueue(repo, 20, now)

    def now_fn():
        return clock["now"]

    notifier = FakeNotifier()
    worker = OutboxWorker(
        repo,
        notifier,
        NotificationConfig(rate_limit_per_minute=15, retry_base_seconds=1, retry_max_seconds=10),
        clock=now_fn,
    )
    assert worker.run_once(limit=50) == 15
    assert len(notifier.sent) == 15
    assert repo.outbox_counts().get("pending") == 5
    clock["now"] = now + timedelta(seconds=61)
    assert worker.run_once(limit=50) == 5
    assert len(notifier.sent) == 20
    assert repo.outbox_counts().get("delivered") == 20


def test_retry_backoff_and_eventual_delivery(atw_home, repo) -> None:
    cfg, paths = atw_home
    now = datetime(2026, 1, 1, tzinfo=UTC)
    clock = {"now": now}
    _enqueue(repo, 1, now)

    notifier = FakeNotifier(failures=2)
    worker = OutboxWorker(
        repo,
        notifier,
        NotificationConfig(rate_limit_per_minute=15, retry_base_seconds=1, retry_max_seconds=10),
        clock=lambda: clock["now"],
    )
    assert worker.run_once() == 0
    row = repo.recent_notifications(1)[0]
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    clock["now"] = clock["now"] + timedelta(seconds=2)
    assert worker.run_once() == 0
    row = repo.recent_notifications(1)[0]
    assert row["attempts"] == 2
    clock["now"] = clock["now"] + timedelta(seconds=5)
    assert worker.run_once() == 1
    row = repo.recent_notifications(1)[0]
    assert row["status"] == "delivered"


def test_outbox_deduplicates_same_event(atw_home, repo) -> None:
    cfg, paths = atw_home
    now = datetime.now(UTC)
    with repo.db.transaction() as conn:
        first = repo.enqueue_notification(
            conn,
            task_id="t",
            event_type="SUCCESS",
            instance="final:1",
            channel="fake",
            title="a",
            text="b",
            priority=0,
            now=now,
        )
        second = repo.enqueue_notification(
            conn,
            task_id="t",
            event_type="SUCCESS",
            instance="final:1",
            channel="fake",
            title="a",
            text="b",
            priority=0,
            now=now,
        )
    assert first is True
    assert second is False
    assert repo.outbox_counts().get("pending") == 1


def test_custom_keyword_in_templates() -> None:
    from atw.notifications.templates import (
        render_daily_health,
        render_service_recovered,
        render_test_message,
    )

    msg = render_test_message(node_label="n1", provider="mock", keyword="SIMBOT")
    assert msg.title.startswith("[SIMBOT] ")
    assert "### [SIMBOT] " in msg.text
    rec = render_service_recovered(
        node_label="n1", task_count=1, task_ids=["t1"], recovered_at="now", keyword="SIMBOT"
    )
    assert rec.title.startswith("[SIMBOT] ")
    health = render_daily_health(
        node_label="n1",
        date_text="2026-01-01",
        monitoring=0,
        stats={},
        outbox={},
        gpu={"available": False},
        uptime_seconds=10,
        keyword="SIMBOT",
    )
    assert health.title.startswith("[SIMBOT] ")


def test_stdlib_proxy_route_detection(monkeypatch) -> None:
    from atw.notifications.proxy import describe_route

    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)

    assert describe_route("https://oapi.dingtalk.com/robot/send") == "direct"
    assert describe_route("not-a-url") == "invalid_url"

    monkeypatch.setenv("HTTPS_PROXY", "http://user:secret-pass@127.0.0.1:7890")
    assert describe_route("https://oapi.dingtalk.com/robot/send") == "proxy (http, loopback)"

    monkeypatch.setenv("HTTPS_PROXY", "socks5://proxy.corp.local:1080")
    assert describe_route("https://oapi.dingtalk.com/robot/send") == "proxy (socks5, remote)"

    monkeypatch.setenv("NO_PROXY", ".dingtalk.com,127.0.0.1")
    assert describe_route("https://oapi.dingtalk.com/robot/send") == "direct (NO_PROXY)"
    assert describe_route("http://127.0.0.1:8080/hook") == "direct (NO_PROXY)"


def test_feishu_wecom_slack_webhook_smtp_notifiers() -> None:
    from atw.notifications.channels import (
        FeishuNotifier,
        SlackNotifier,
        SmtpNotifier,
        WebhookNotifier,
        WeComNotifier,
        sign_feishu,
    )

    # Feishu with signing
    feishu_reqs: list[httpx.Request] = []

    def feishu_handler(request: httpx.Request) -> httpx.Response:
        feishu_reqs.append(request)
        return httpx.Response(200, json={"code": 0, "msg": "ok"})

    feishu = FeishuNotifier(
        "https://open.feishu.cn/open-apis/bot/v2/hook/tok",
        "fs-sec",
        client=_client(feishu_handler),
        clock=lambda: 1_700_000_000.0,
    )
    res = feishu.send(NotificationMessage("[ATW] hi", "body"))
    assert res.ok
    body = json.loads(feishu_reqs[0].content)
    assert body["msg_type"] == "interactive"
    assert body["sign"] == sign_feishu("fs-sec", 1_700_000_000)

    # WeCom
    wecom = WeComNotifier(
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k",
        client=_client(lambda req: httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})),
    )
    assert wecom.send(NotificationMessage("[ATW] hi", "body")).ok
    wecom_fail = WeComNotifier(
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k",
        client=_client(lambda req: httpx.Response(200, json={"errcode": 93000})),
    )
    assert not wecom_fail.send(NotificationMessage("[ATW] hi", "body")).ok

    # Slack
    slack = SlackNotifier(
        "https://hooks.slack.com/services/T/B/X",
        client=_client(lambda req: httpx.Response(200, text="ok")),
    )
    assert slack.send(NotificationMessage("[ATW] hi", "body")).ok

    # Generic Webhook with HMAC header
    wh_reqs: list[httpx.Request] = []

    def wh_handler(request: httpx.Request) -> httpx.Response:
        wh_reqs.append(request)
        return httpx.Response(204)

    wh = WebhookNotifier(
        "https://hooks.example.com/atw",
        "wh-secret",
        client=_client(wh_handler),
        clock=lambda: 1_700_000_000.0,
    )
    assert wh.send(NotificationMessage("[ATW] hi", "body", event_type="SUCCESS", task_id="t1")).ok
    assert wh_reqs[0].headers["X-ATW-Timestamp"] == "1700000000"
    assert wh_reqs[0].headers["X-ATW-Signature"].startswith("sha256=")

    # SMTP with fake transport
    sent_emails: list[object] = []

    class FakeSmtp:
        def __init__(self, host, port, timeout=10):
            self.started_tls = False
            self.logged_in = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def starttls(self):
            self.started_tls = True

        def login(self, user, password):
            self.logged_in = (user, password)

        def send_message(self, msg):
            sent_emails.append(msg)

    smtp = SmtpNotifier(
        host="smtp.example.com",
        port=587,
        sender="atw@example.com",
        recipients=["ops@example.com"],
        username="atw",
        password="pw",
        smtp_factory=FakeSmtp,
    )
    assert smtp.send(NotificationMessage("[ATW] alert", "failed")).ok
    assert len(sent_emails) == 1


def test_multichannel_pool_independent_rate_limits_and_routing(atw_home, repo) -> None:
    from atw.config import Config
    from atw.notifications.factory import build_notifier_pool

    _, paths = atw_home
    cfg = Config.model_validate(
        {
            "notification": {
                "provider": "mock",
                "channels": {
                    "quiet": {"provider": "mock", "rate_limit_per_minute": 1, "keyword": "QUIET"},
                    "oncall": {"provider": "mock", "rate_limit_per_minute": 10, "keyword": "ONCALL"},
                },
                "default_channels": ["quiet", "oncall"],
            }
        }
    )
    pool = build_notifier_pool(cfg, paths.mock_notifications_file)
    assert set(pool.notifiers) == {"quiet", "oncall"}
    assert pool.rate_limits == {"quiet": 1, "oncall": 10}

    now = datetime(2026, 1, 1, tzinfo=UTC)
    with repo.db.transaction() as conn:
        # Same event routed to two channels must NOT collide on dedupe_key.
        assert repo.enqueue_notification(
            conn,
            task_id="t1",
            event_type="SUCCESS",
            instance="final:1",
            channel="quiet",
            title="[QUIET] ok",
            text="ok",
            priority=0,
            now=now,
        )
        assert repo.enqueue_notification(
            conn,
            task_id="t1",
            event_type="SUCCESS",
            instance="final:1",
            channel="oncall",
            title="[ONCALL] ok",
            text="ok",
            priority=0,
            now=now,
        )
        # Second message on quiet should be throttled, while second on oncall still delivers.
        assert repo.enqueue_notification(
            conn,
            task_id="t2",
            event_type="PROGRESS",
            instance="p:1",
            channel="quiet",
            title="[QUIET] p",
            text="p",
            priority=5,
            now=now,
        )
        assert repo.enqueue_notification(
            conn,
            task_id="t2",
            event_type="FAILED",
            instance="final:2",
            channel="oncall",
            title="[ONCALL] fail",
            text="fail",
            priority=0,
            now=now,
        )

    worker = OutboxWorker(
        repo,
        pool.notifiers,
        cfg.notification,
        rate_limits=pool.rate_limits,
        clock=lambda: now,
    )
    # 1 delivered on quiet + 2 delivered on oncall = 3; 1 stays pending on quiet.
    assert worker.run_once(limit=20) == 3
    assert repo.outbox_counts().get("delivered") == 3
    assert repo.outbox_counts().get("pending") == 1
    worker.close()
