"""邮箱验证码登录（无状态 token + 内存验证码）。

流程：
1. POST /api/auth/code  { email }        → 生成 6 位验证码，5 分钟有效，60 秒内不能重发
2. POST /api/auth/verify { email, code } → 校验通过后建/更新用户（users 表）、签发带 role 的 token（7 天）
3. GET  /api/auth/me   Authorization: Bearer <token> → 返回当前登录邮箱与角色

设计取舍：
- 验证码邮件经 `api/mail.py` 的通道发送（CAMPUS_MAIL_PROVIDER=noop/smtp，sso 预留），
  发送失败回滚验证码并由接口返回 503；`dev_code` 只在开发环境（默认）返回，
  生产设置 CAMPUS_AUTH_DEV=0 后不回显，需配置 smtp 通道。
- 发码与登录校验接口在 main.py 做按客户端 IP 的滑动窗口限流（api/ratelimit.py），超限 429。
- token 自包含 `sub` / `role` / `exp`，重启后仍有效；改 CAMPUS_AUTH_SECRET 即全体失效。
- token 里的 role 是签发时的声明；实际权限以 users 表为准（见 main.current_user），
  改角色立即生效、不必等旧 token 过期。T0.4 之前签发的旧 token（无 role 字段）仍可解析。
- 接口层只返回「已发送」还是成功，不暴露邮箱是否注册（这里也不存在注册）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, TypedDict

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

from . import mail
from . import users as users_store

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
CODE_TTL = 300  # 验证码 5 分钟
RESEND_COOLDOWN = 60  # 同一邮箱 60 秒内不能重发
TOKEN_TTL = 7 * 24 * 3600  # 登录态 7 天
MAX_ATTEMPTS = 5  # 单个验证码最多试错 5 次，防暴力枚举

_lock = threading.Lock()
_codes: dict[str, dict[str, float | int | str]] = {}


def normalize_email(email: str) -> str:
    """校验并归一化邮箱；非法抛 ValueError（由接口层转 400）。"""
    clean = (email or "").strip().lower()
    if len(clean) > 254 or not _EMAIL_RE.fullmatch(clean):
        raise ValueError("邮箱格式不正确")
    return clean


def _dev_mode() -> bool:
    return os.environ.get("CAMPUS_AUTH_DEV", "1") not in ("0", "false", "False")


def _secret() -> bytes:
    """签名密钥：优先环境变量；未配置时退化为进程内随机值（重启后旧 token 失效）。"""
    configured = os.environ.get("CAMPUS_AUTH_SECRET", "").strip()
    if configured:
        return configured.encode("utf-8")
    return _fallback_secret


_fallback_secret = secrets.token_bytes(32)


def ensure_secret_persisted(env_path: Any = None) -> bool:
    """确保签名密钥在本地 .env 里有一份持久值，重启后登录态不丢。

    只作用于本地开发：`.env` 已存在且可写、且没显式配置 CAMPUS_AUTH_SECRET 时，
    生成长随机密钥写进去。Docker/生产由部署方注入环境变量，这里不会碰。
    返回是否新写入了密钥；失败不影响启动（退回进程内随机密钥）。
    """
    if os.environ.get("CAMPUS_AUTH_SECRET", "").strip():
        return False
    # 生产环境（设了 CAMPUS_AUTH_DEV=0）不自动落盘，避免在只读镜像里写文件
    if not _dev_mode():
        return False
    if env_path is None:
        env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        return False
    try:
        text = env_path.read_text(encoding="utf-8")
        if "CAMPUS_AUTH_SECRET" in text:
            return False
        generated = secrets.token_hex(32)
        with env_path.open("a", encoding="utf-8") as fh:
            if text and not text.endswith("\n"):
                fh.write("\n")
            fh.write(f"\n# 登录 token 签名密钥（本地生成，重启后登录态不失效；改它会全体退出登录）\nCAMPUS_AUTH_SECRET={generated}\n")
        os.environ["CAMPUS_AUTH_SECRET"] = generated
        # 重建回退密钥，保证当前进程签发与校验用的是同一份
        global _fallback_secret
        _fallback_secret = generated.encode("utf-8")
        return True
    except OSError:
        return False


def _sign(payload: bytes) -> str:
    return base64.urlsafe_b64encode(
        hmac.new(_secret(), payload, hashlib.sha256).digest()
    ).decode("ascii").rstrip("=")


def _issue_token(email: str, role: str) -> tuple[str, int]:
    exp = int(time.time()) + TOKEN_TTL
    payload = json.dumps(
        {"sub": email, "role": role, "exp": exp}, separators=(",", ":")
    ).encode("utf-8")
    body = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{body}.{_sign(payload)}", exp


def token_claims(token: str) -> dict[str, Any] | None:
    """验证 token 签名与过期时间并返回 claims（sub / role? / exp）；失败返回 None。"""
    if not token or token.count(".") != 1:
        return None
    body, sig = token.split(".", 1)
    try:
        payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    expected = _sign(payload.encode("utf-8"))
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    email = data.get("sub")
    exp = data.get("exp")
    if not isinstance(email, str) or not isinstance(exp, (int, float)) or exp < time.time():
        return None
    return data


def _decode_token(token: str) -> str | None:
    """从 token 解析已登录邮箱；无效/过期返回 None。"""
    data = token_claims(token)
    return data["sub"] if data else None


class CodeRequestResult(TypedDict, total=False):
    """request_code 返回值：sent/cooldown 必有，dev_code 仅开发环境回显。"""

    sent: bool
    cooldown: int
    dev_code: str


def request_code(email: str) -> CodeRequestResult:
    """生成验证码并经邮件通道发送；受重发冷却限制。返回 {sent, cooldown, dev_code?}。

    发送失败抛 mail.MailError，并回滚刚生成的验证码（不占用重发冷却）。
    """
    addr = normalize_email(email)
    now = time.time()
    with _lock:
        entry = _codes.get(addr)
        if entry and now - float(entry["issued"]) < RESEND_COOLDOWN:
            raise ValueError(f"验证码发送太频繁，请 {int(RESEND_COOLDOWN - (now - float(entry['issued'])))} 秒后再试")
        code = f"{secrets.randbelow(10**6):06d}"
        _codes[addr] = {"code": code, "exp": now + CODE_TTL, "issued": now, "attempts": 0}
    try:
        mail.send_login_code(addr, code, CODE_TTL)
    except mail.MailError:
        with _lock:
            _codes.pop(addr, None)
        raise
    result: CodeRequestResult = {"sent": True, "cooldown": RESEND_COOLDOWN}
    if _dev_mode():
        result["dev_code"] = code
    return result


def verify_code(email: str, code: str) -> tuple[str, int]:
    """校验验证码并签发 token。返回 (token, expires_at)；失败抛 ValueError。"""
    addr = normalize_email(email)
    now = time.time()
    with _lock:
        entry = _codes.get(addr)
        if not entry or float(entry["exp"]) < now:
            _codes.pop(addr, None)
            raise ValueError("验证码已过期，请重新获取")
        attempts = int(entry["attempts"]) + 1
        if attempts > MAX_ATTEMPTS:
            _codes.pop(addr, None)
            raise ValueError("验证码错误次数过多，请重新获取")
        entry["attempts"] = attempts
        if not hmac.compare_digest(str(entry["code"]), (code or "").strip()):
            raise ValueError("验证码不正确")
        _codes.pop(addr, None)
    role = users_store.record_login(addr)
    return _issue_token(addr, role)


def token_email(token: str) -> str | None:
    """从 token 解析已登录邮箱；无效/过期返回 None。"""
    return _decode_token(token)


def token_role(token: str) -> str | None:
    """token 签发时携带的角色声明；旧 token 没有该字段返回 None。"""
    data = token_claims(token)
    role = data.get("role") if data else None
    return role if isinstance(role, str) and role in users_store.ROLES else None


def clear_codes() -> None:
    """测试辅助：清空验证码缓存。"""
    with _lock:
        _codes.clear()


def dev_mode() -> bool:
    """是否开发模式（回显验证码）。"""
    return _dev_mode()
