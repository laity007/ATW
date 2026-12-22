"""Pluggable multi-channel notifiers: Feishu/Lark, WeCom, Slack, generic Webhook, SMTP."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import smtplib
import time
from collections.abc import Callable
from email.message import EmailMessage
from typing import Any

import httpx

from atw.notifications.base import NotificationMessage, SendResult
from atw.notifications.proxy import describe_route


def _classify_http_error(exc: httpx.RequestError, label: str, route: str) -> SendResult:
    if isinstance(exc, httpx.TimeoutException):
        return SendResult(False, f"{label} 请求超时", error_code="timeout", route=route)
    if isinstance(exc, httpx.ProxyError) or (
        isinstance(exc, httpx.ConnectError) and route.startswith("proxy ")
    ):
        return SendResult(False, "经代理建立连接失败", error_code="proxy_connect_error", route=route)
    return SendResult(False, f"{label} 网络请求失败", error_code="network_error", route=route)


class _HttpWebhookBase:
    """Shared secret-free HTTPX transport and route diagnostic helpers."""

    def __init__(
        self,
        webhook: str,
        *,
        channel: str,
        label: str,
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.channel = channel
        self.webhook = webhook
        self._label = label
        self.timeout = timeout_seconds
        self._client = client or httpx.Client(timeout=timeout_seconds, follow_redirects=True)
        self._owns_client = client is None
        self._clock = clock

    def _route(self, url: str | httpx.URL) -> str:
        if not self._owns_client:
            return "custom"
        return describe_route(str(url))

    @property
    def route(self) -> str:
        return self._route(self.webhook)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


def sign_feishu(secret: str, timestamp_s: int) -> str:
    """Compute Feishu/Lark custom bot HMAC-SHA256 signature."""
    string_to_sign = f"{timestamp_s}\n{secret}".encode()
    digest = hmac.new(string_to_sign, b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


class FeishuNotifier(_HttpWebhookBase):
    """Feishu / Lark custom bot interactive card notifier."""

    def __init__(
        self,
        webhook: str,
        secret: str | None = None,
        *,
        channel: str = "feishu",
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ):
        super().__init__(
            webhook,
            channel=channel,
            label="Feishu",
            timeout_seconds=timeout_seconds,
            client=client,
            clock=clock,
        )
        self.secret = secret

    def send(self, message: NotificationMessage) -> SendResult:
        payload: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": message.title}},
                "elements": [{"tag": "markdown", "content": message.text}],
            },
        }
        if self.secret:
            ts = int(self._clock())
            payload["timestamp"] = str(ts)
            payload["sign"] = sign_feishu(self.secret, ts)
        route = self.route
        try:
            response = self._client.post(self.webhook, json=payload)
        except httpx.RequestError as exc:
            if request := getattr(exc, "request", None):
                route = self._route(request.url)
            return _classify_http_error(exc, self._label, route)
        except Exception:
            return SendResult(False, "Feishu 发送异常", error_code="send_error", route=route)
        route = self._route(response.request.url)
        if not 200 <= response.status_code < 300:
            return SendResult(
                False, f"HTTP {response.status_code}", error_code="http_error", route=route
            )
        try:
            body = response.json()
        except ValueError:
            return SendResult(
                False, "Feishu 响应不是有效 JSON", error_code="invalid_response", route=route
            )
        if not isinstance(body, dict):
            return SendResult(
                False, "Feishu 响应格式无效", error_code="invalid_response", route=route
            )
        code = body.get("code") if "code" in body else body.get("StatusCode")
        if type(code) is not int:
            return SendResult(
                False, "Feishu 响应缺少状态码", error_code="invalid_response", route=route
            )
        if code != 0:
            return SendResult(
                False,
                f"Feishu 拒绝投递 (code={code})",
                error_code="feishu_rejected",
                route=route,
            )
        return SendResult(ok=True, detail="delivered", route=route)


class WeComNotifier(_HttpWebhookBase):
    """Enterprise WeChat (WeCom) group bot Markdown notifier."""

    def __init__(
        self,
        webhook: str,
        *,
        channel: str = "wecom",
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ):
        super().__init__(
            webhook,
            channel=channel,
            label="WeCom",
            timeout_seconds=timeout_seconds,
            client=client,
            clock=clock,
        )

    def send(self, message: NotificationMessage) -> SendResult:
        payload = {"msgtype": "markdown", "markdown": {"content": message.text}}
        route = self.route
        try:
            response = self._client.post(self.webhook, json=payload)
        except httpx.RequestError as exc:
            if request := getattr(exc, "request", None):
                route = self._route(request.url)
            return _classify_http_error(exc, self._label, route)
        except Exception:
            return SendResult(False, "WeCom 发送异常", error_code="send_error", route=route)
        route = self._route(response.request.url)
        if not 200 <= response.status_code < 300:
            return SendResult(
                False, f"HTTP {response.status_code}", error_code="http_error", route=route
            )
        try:
            body = response.json()
        except ValueError:
            return SendResult(
                False, "WeCom 响应不是有效 JSON", error_code="invalid_response", route=route
            )
        errcode = body.get("errcode") if isinstance(body, dict) else None
        if type(errcode) is not int:
            return SendResult(
                False, "WeCom 响应缺少有效业务码", error_code="invalid_response", route=route
            )
        if errcode != 0:
            return SendResult(
                False,
                f"WeCom 拒绝投递 (errcode={errcode})",
                error_code="wecom_rejected",
                route=route,
            )
        return SendResult(ok=True, detail="delivered", route=route)


class SlackNotifier(_HttpWebhookBase):
    """Slack Incoming Webhook notifier."""

    def __init__(
        self,
        webhook: str,
        *,
        channel: str = "slack",
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ):
        super().__init__(
            webhook,
            channel=channel,
            label="Slack",
            timeout_seconds=timeout_seconds,
            client=client,
            clock=clock,
        )

    def send(self, message: NotificationMessage) -> SendResult:
        payload = {"text": f"*{message.title}*\n{message.text}"}
        route = self.route
        try:
            response = self._client.post(self.webhook, json=payload)
        except httpx.RequestError as exc:
            if request := getattr(exc, "request", None):
                route = self._route(request.url)
            return _classify_http_error(exc, self._label, route)
        except Exception:
            return SendResult(False, "Slack 发送异常", error_code="send_error", route=route)
        route = self._route(response.request.url)
        if not 200 <= response.status_code < 300:
            return SendResult(
                False, f"HTTP {response.status_code}", error_code="http_error", route=route
            )
        text = response.text.strip().lower()
        if text == "ok":
            return SendResult(ok=True, detail="delivered", route=route)
        try:
            body = response.json()
        except ValueError:
            return SendResult(
                False, "Slack 响应无效", error_code="invalid_response", route=route
            )
        if isinstance(body, dict) and body.get("ok") is True:
            return SendResult(ok=True, detail="delivered", route=route)
        return SendResult(False, "Slack 拒绝投递", error_code="slack_rejected", route=route)


class WebhookNotifier(_HttpWebhookBase):
    """Generic JSON HTTP Webhook notifier with optional HMAC-SHA256 signature."""

    def __init__(
        self,
        webhook: str,
        secret: str | None = None,
        *,
        channel: str = "webhook",
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ):
        super().__init__(
            webhook,
            channel=channel,
            label="Webhook",
            timeout_seconds=timeout_seconds,
            client=client,
            clock=clock,
        )
        self.secret = secret

    def send(self, message: NotificationMessage) -> SendResult:
        payload = {
            "title": message.title,
            "text": message.text,
            "event_type": message.event_type,
            "task_id": message.task_id,
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if self.secret:
            ts = str(int(self._clock()))
            sig = hmac.new(
                self.secret.encode("utf-8"),
                f"{ts}.".encode() + raw,
                hashlib.sha256,
            ).hexdigest()
            headers["X-ATW-Timestamp"] = ts
            headers["X-ATW-Signature"] = f"sha256={sig}"
        route = self.route
        try:
            response = self._client.post(self.webhook, content=raw, headers=headers)
        except httpx.RequestError as exc:
            if request := getattr(exc, "request", None):
                route = self._route(request.url)
            return _classify_http_error(exc, self._label, route)
        except Exception:
            return SendResult(False, "Webhook 发送异常", error_code="send_error", route=route)
        route = self._route(response.request.url)
        if not 200 <= response.status_code < 300:
            return SendResult(
                False, f"HTTP {response.status_code}", error_code="http_error", route=route
            )
        return SendResult(ok=True, detail="delivered", route=route)


class SmtpNotifier:
    """Standard-library SMTP email notifier (credentials via env vars only)."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 587,
        sender: str,
        recipients: list[str],
        username: str | None = None,
        password: str | None = None,
        use_ssl: bool = False,
        starttls: bool = True,
        channel: str = "smtp",
        timeout_seconds: float = 10.0,
        smtp_factory: Callable[..., Any] | None = None,
    ):
        self.channel = channel
        self.host = host
        self.port = port
        self.sender = sender
        self.recipients = list(recipients)
        self.username = username
        self.password = password
        self.use_ssl = use_ssl
        self.starttls = starttls
        self.timeout = timeout_seconds
        self._smtp_factory = smtp_factory

    @property
    def route(self) -> str:
        proto = "smtps" if self.use_ssl else ("smtp+starttls" if self.starttls else "smtp")
        return f"{proto} ({self.host}:{self.port})"

    def send(self, message: NotificationMessage) -> SendResult:
        email = EmailMessage()
        email["Subject"] = message.title
        email["From"] = self.sender
        email["To"] = ", ".join(self.recipients)
        email.set_content(message.text)
        route = self.route
        try:
            if self._smtp_factory is not None:
                client = self._smtp_factory(self.host, self.port, timeout=self.timeout)
            elif self.use_ssl:
                client = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout)
            else:
                client = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            with client as server:
                if not self.use_ssl and self.starttls:
                    server.starttls()
                if self.username and self.password:
                    server.login(self.username, self.password)
                server.send_message(email)
        except TimeoutError:
            return SendResult(False, "SMTP 请求超时", error_code="timeout", route=route)
        except smtplib.SMTPAuthenticationError:
            return SendResult(False, "SMTP 认证失败", error_code="smtp_auth_error", route=route)
        except (smtplib.SMTPException, OSError):
            return SendResult(False, "SMTP 发送失败", error_code="smtp_error", route=route)
        except Exception:
            return SendResult(False, "SMTP 发送异常", error_code="send_error", route=route)
        return SendResult(ok=True, detail="delivered", route=route)

    def close(self) -> None:
        pass
