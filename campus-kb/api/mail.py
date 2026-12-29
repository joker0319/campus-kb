"""登录验证码邮件通道（provider 可切换）。

环境变量 `CAMPUS_MAIL_PROVIDER`：
- noop（默认）：不真正发信，开发模式下由 /api/auth/code 回显 dev_code；
- smtp：经 SMTP 服务器发送验证码邮件：
    CAMPUS_SMTP_HOST       SMTP 主机（必填）
    CAMPUS_SMTP_PORT       端口，默认 587；465 自动按 SSL 直连
    CAMPUS_SMTP_USER / CAMPUS_SMTP_PASSWORD  认证账号（可选，配置后 AUTH LOGIN）
    CAMPUS_SMTP_FROM       发件人，默认取 USER，缺省 no-reply@campus.local
    CAMPUS_SMTP_SSL        1/0，默认按端口 465 自动
    CAMPUS_SMTP_STARTTLS   1/0，默认非 SSL 时开启
    CAMPUS_SMTP_TIMEOUT    秒，默认 10
- sso：预留单点登录通道，尚未接入（调用直接报错提示）。

发送失败统一抛 MailError，由接口层转 503，并回滚本次验证码以便立即重试。
"""

from __future__ import annotations

import logging
import os
import smtplib
from email.message import EmailMessage
from typing import Protocol

logger = logging.getLogger(__name__)

DEFAULT_FROM = "no-reply@campus.local"
DEFAULT_TIMEOUT = 10.0


class MailError(RuntimeError):
    """验证码邮件发送失败（配置缺失、通道未接入或 SMTP 异常）。"""


class MailProvider(Protocol):
    name: str

    def send_login_code(self, email: str, code: str, ttl_seconds: int) -> None: ...


class NoopProvider:
    """开发/测试默认：不发信，验证码由接口在开发模式回显。"""

    name = "noop"

    def send_login_code(self, email: str, code: str, ttl_seconds: int) -> None:
        logger.debug("noop 邮件通道：跳过发送验证码邮件（%s）", email)


class SsoProvider:
    """预留 SSO 统一登录通道；接入前显式报错，不静默吞掉验证码。"""

    name = "sso"

    def send_login_code(self, email: str, code: str, ttl_seconds: int) -> None:
        raise MailError("SSO 邮件通道尚未接入，请使用 smtp 或 noop")


def build_login_message(sender: str, recipient: str, code: str, ttl_seconds: int) -> EmailMessage:
    minutes = max(1, ttl_seconds // 60)
    msg = EmailMessage()
    msg["Subject"] = "【内容助手】登录验证码"
    msg["From"] = sender
    msg["To"] = recipient
    msg.set_content(
        f"你的登录验证码是 {code}，{minutes} 分钟内有效。\n\n若非本人操作，请忽略此邮件。\n"
    )
    return msg


class SmtpProvider:
    name = "smtp"

    def __init__(
        self,
        host: str,
        port: int = 587,
        *,
        user: str = "",
        password: str = "",
        sender: str = "",
        use_ssl: bool = False,
        starttls: bool = True,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.sender = sender or user or DEFAULT_FROM
        self.use_ssl = use_ssl
        self.starttls = starttls
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "SmtpProvider":
        host = os.environ.get("CAMPUS_SMTP_HOST", "").strip()
        if not host:
            raise MailError("SMTP 通道缺少 CAMPUS_SMTP_HOST")
        port_raw = os.environ.get("CAMPUS_SMTP_PORT", "587").strip() or "587"
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise MailError(f"CAMPUS_SMTP_PORT 配置不正确：{port_raw}") from exc
        if not 1 <= port <= 65535:
            raise MailError(f"CAMPUS_SMTP_PORT 超出范围：{port}")

        def _flag(name: str, default: bool) -> bool:
            raw = os.environ.get(name, "").strip().lower()
            if not raw:
                return default
            return raw not in ("0", "false", "no", "off")

        use_ssl = _flag("CAMPUS_SMTP_SSL", port == 465)
        starttls = _flag("CAMPUS_SMTP_STARTTLS", not use_ssl)
        try:
            timeout = float(os.environ.get("CAMPUS_SMTP_TIMEOUT", str(DEFAULT_TIMEOUT)))
        except ValueError:
            timeout = DEFAULT_TIMEOUT
        user = os.environ.get("CAMPUS_SMTP_USER", "").strip()
        return cls(
            host,
            port,
            user=user,
            password=os.environ.get("CAMPUS_SMTP_PASSWORD", ""),
            sender=os.environ.get("CAMPUS_SMTP_FROM", "").strip() or user,
            use_ssl=use_ssl,
            starttls=starttls,
            timeout=max(1.0, timeout),
        )

    def send_login_code(self, email: str, code: str, ttl_seconds: int) -> None:
        msg = build_login_message(self.sender, email, code, ttl_seconds)
        self._deliver(msg)

    def _deliver(self, msg: EmailMessage) -> None:
        try:
            if self.use_ssl:
                client: smtplib.SMTP = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout)
            else:
                client = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            with client:
                if not self.use_ssl and self.starttls:
                    client.starttls()
                    client.ehlo()
                if self.user:
                    client.login(self.user, self.password)
                client.send_message(msg)
        except (OSError, smtplib.SMTPException) as exc:
            raise MailError(f"验证码邮件发送失败：{exc}") from exc


def provider_name() -> str:
    return (os.environ.get("CAMPUS_MAIL_PROVIDER", "noop").strip().lower() or "noop")


def get_provider() -> MailProvider:
    name = provider_name()
    if name == "noop":
        return NoopProvider()
    if name == "smtp":
        return SmtpProvider.from_env()
    if name == "sso":
        return SsoProvider()
    raise MailError(f"不支持的邮件通道：{name}（可选 noop / smtp / sso）")


def send_login_code(email: str, code: str, ttl_seconds: int) -> None:
    """按当前配置的通道发送登录验证码；失败抛 MailError。"""
    get_provider().send_login_code(email, code, ttl_seconds)
