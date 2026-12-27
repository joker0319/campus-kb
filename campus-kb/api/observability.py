"""运行时观测钩子：把「当前任务的模型配置」与「每次模型调用的用量」传到最深一层。

多 Agent 的调用链是 Agent → compose/skills → deepseek.chat。为了不在每一层函数签名上
透传参数，这里用 contextvars 做两个轻量作用域：

- model_scope：AgentRuntime 在任务执行前写入该 Agent 的模型/温度/上限覆盖，
  deepseek.chat 读出来覆盖请求参数；没有写入时保持原有行为。
- usage_scope：AgentRuntime 写入一个回调，deepseek.chat 每次调用后在回调里登记
  model/token 用量；回调会归到发起该调用的任务与 Agent 名下。

contextvars 会随 asyncio.create_task 拷贝一份，所以同轮并发执行的任务互不串数据。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

UsageHook = Callable[[dict[str, Any]], None]

_usage_hook: ContextVar[UsageHook | None] = ContextVar("campus_usage_hook", default=None)
_model_override: ContextVar[dict[str, Any]] = ContextVar("campus_model_override", default={})


@contextmanager
def usage_scope(hook: UsageHook) -> Iterator[None]:
    """在作用域内捕获模型调用的 usage；退出后恢复外层设置。"""
    token = _usage_hook.set(hook)
    try:
        yield
    finally:
        _usage_hook.reset(token)


def report_usage(record: dict[str, Any]) -> None:
    """向当前作用域上报一次模型调用用量；没有作用域或回调异常都不影响主流程。"""
    hook = _usage_hook.get()
    if hook is None:
        return
    try:
        hook(dict(record))
    except Exception:  # 观测失败不能拖垮业务调用
        pass


@contextmanager
def model_scope(override: dict[str, Any]) -> Iterator[None]:
    """在作用域内覆盖模型参数（model / temperature / maxTokens）；空值不覆盖。"""
    clean = {k: v for k, v in (override or {}).items() if v is not None and v != ""}
    token = _model_override.set(clean)
    try:
        yield
    finally:
        _model_override.reset(token)


def current_model_override() -> dict[str, Any]:
    """当前任务生效的模型参数覆盖（没有则为空字典）。"""
    return dict(_model_override.get() or {})
