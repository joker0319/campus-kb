"""可观测性基础设施（T2.1）：结构化日志、请求 ID、指标注册表与告警阈值。

模块定位：只依赖标准库，被 `api/main.py`、`api/deepseek.py` 等业务模块引用，
不反向导入任何业务模块，避免循环依赖。

- 结构化日志：`configure_logging()` 给根 logger 挂一个 JSON（或 text）handler；
  `log_event(logger, level, event, **fields)` 把事件名与自定义字段写进日志记录，
  `JsonFormatter` 展开成同一行的 JSON（ts / level / logger / message / requestId /
  event / 自定义字段），敏感键（token / password / secret / api_key / authorization /
  cookie）打码，超长字符串截断。
- 请求 ID：`RequestContextMiddleware`（纯 ASGI，兼容 SSE 流式响应）读取或生成
  `X-Request-ID`（合法字符 `[A-Za-z0-9._-]{1,64}`，否则重新生成），写入 contextvar，
  响应头回写同一个值；`RequestIdFilter` 把它注入每条日志。
- 指标：进程内注册表 `REGISTRY`，支持计数器 / 仪表 / 直方图；HTTP 中间件自动记录
  `http_requests_total{method,route,status}` 与 `http_request_duration_ms`；模型调用
  记 `model_calls_total{model,status}` 与 `model_duration_ms`。`prometheus_text()`
  输出 Prometheus 文本格式，`snapshot()` 输出 JSON 结构。
- 告警：`evaluate_alerts(extra)` 按滚动窗口与阈值评估 5 条规则（HTTP 5xx 比例、
  HTTP P95 延迟、模型调用失败率、任务死信数、数据盘使用率），阈值均可用环境变量
  覆盖；`log_alert_transitions()` 在状态切换时写结构化日志（fired / resolved），
  避免每次抓取都重复刷日志；配置 `CAMPUS_ALERT_WEBHOOK` 后还会向该地址 POST
  JSON 通知，发送失败只记日志、不影响请求（T3.4）。
"""

from __future__ import annotations

import contextvars
import json
import logging
import math
import os
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REQUEST_ID_HEADER = "X-Request-ID"
REQUEST_ID_HEADER_LOWER = b"x-request-id"
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEFAULT_REQUEST_ID = ""
DURATION_BUCKETS_MS: tuple[float, ...] = (50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0, 10000.0)
MODEL_BUCKETS_MS: tuple[float, ...] = (500.0, 1000.0, 2000.0, 5000.0, 10000.0, 30000.0, 60000.0)

_EXCLUDED_HTTP_PATHS = frozenset({"/api/metrics"})
_SENSITIVE_KEY_PARTS = ("token", "password", "secret", "api_key", "apikey", "authorization", "cookie")
_RESERVED_LOG_ATTRS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "message",
        "asctime",
    }
)

_STARTED_AT = time.time()
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 请求 ID


_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "campus_request_id", default=DEFAULT_REQUEST_ID
)


def new_request_id() -> str:
    """生成新的请求 ID（req- + 16 位十六进制）。"""
    return f"req-{secrets.token_hex(8)}"


def sanitize_request_id(value: str | None) -> str:
    """只接受安全字符集的调用方请求 ID；不合法返回空串。"""
    raw = (value or "").strip()
    if raw and REQUEST_ID_RE.fullmatch(raw):
        return raw
    return ""


def get_request_id() -> str:
    return _request_id_var.get()


def set_request_id(value: str | None = None) -> contextvars.Token[str]:
    """设置当前上下文请求 ID；传空或非法值时生成新的。返回 reset 用 token。"""
    clean = sanitize_request_id(value) or new_request_id()
    return _request_id_var.set(clean)


def reset_request_id(token: contextvars.Token[str]) -> None:
    _request_id_var.reset(token)


# ---------------------------------------------------------------- 日志格式化与配置


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def _redact(value: Any) -> Any:
    """递归脱敏：敏感键替换为 ***，长字符串截断，其余原样。"""
    if isinstance(value, Mapping):
        return {
            str(k): "***" if _is_sensitive_key(str(k)) else _redact(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "…"
    return value


def _utc_timestamp(created: float, msecs: float) -> str:
    base = datetime.fromtimestamp(created, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{base}.{int(msecs) % 1000:03d}Z"


class RequestIdFilter(logging.Filter):
    """把当前上下文的 requestId 挂到 LogRecord，供 text/json 格式化器使用。"""

    def filter(self, record: logging.LogRecord) -> bool:
        current = getattr(record, "request_id", "")
        if not current:
            record.request_id = get_request_id()
        return True


class JsonFormatter(logging.Formatter):
    """单行 JSON 日志：固定字段 + event/自定义字段，敏感键打码。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _utc_timestamp(record.created, record.msecs),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        rid = str(getattr(record, "request_id", "") or get_request_id())
        if rid:
            payload["requestId"] = rid
        event = getattr(record, "event", "")
        if event:
            payload["event"] = str(event)
        fields = getattr(record, "fields", None)
        if isinstance(fields, Mapping):
            for key, value in fields.items():
                text_key = str(key)
                if text_key in payload:
                    continue
                payload[text_key] = "***" if _is_sensitive_key(text_key) else _redact(value)
        for key, value in record.__dict__.items():
            if key in _RESERVED_LOG_ATTRS or key.startswith("_") or key in ("request_id", "event", "fields"):
                continue
            if key in payload:
                continue
            payload[key] = "***" if _is_sensitive_key(key) else _redact(value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """开发/本地可读格式：时间 级别 [requestId] logger: 消息 + 字段。"""

    def format(self, record: logging.LogRecord) -> str:
        rid = str(getattr(record, "request_id", "") or get_request_id())
        head = f"{_utc_timestamp(record.created, record.msecs)} {record.levelname} "
        head += f"[{rid}] " if rid else ""
        line = f"{head}{record.name}: {record.getMessage()}"
        event = getattr(record, "event", "")
        if event:
            line += f" event={event}"
        fields = getattr(record, "fields", None)
        if isinstance(fields, Mapping) and fields:
            rendered = json.dumps(_redact(dict(fields)), ensure_ascii=False, default=str)
            line += f" {rendered}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


DEFAULT_LOG_MAX_BYTES = 10_000_000
DEFAULT_LOG_BACKUPS = 5


def _env_pos_int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def configure_logging(
    *, level: str | int | None = None, fmt: str | None = None
) -> logging.Logger:
    """配置根 logger 的结构化日志 handler；重复调用幂等（更新级别/格式不重复挂载）。

    环境变量：`CAMPUS_LOG_LEVEL`（默认 INFO）、`CAMPUS_LOG_FORMAT`（json 默认 / text）。
    设置 `CAMPUS_LOG_FILE` 时另挂一个按大小轮转的文件 handler（`CAMPUS_LOG_MAX_BYTES`
    默认 10 MB、`CAMPUS_LOG_BACKUPS` 默认 5 份）；清空该变量后再次调用会移除文件 handler。
    """
    resolved_level: int | str = level if level is not None else os.environ.get("CAMPUS_LOG_LEVEL", "INFO")
    if isinstance(resolved_level, str):
        resolved_level = resolved_level.strip().upper() or "INFO"
    resolved_fmt = (fmt if fmt is not None else os.environ.get("CAMPUS_LOG_FORMAT", "json")).strip().lower()
    if resolved_fmt not in ("json", "text"):
        resolved_fmt = "json"
    formatter: logging.Formatter = JsonFormatter() if resolved_fmt == "json" else TextFormatter()

    root = logging.getLogger()
    try:
        root.setLevel(resolved_level)
    except (TypeError, ValueError):
        root.setLevel(logging.INFO)

    existing: logging.Handler | None = None
    for handler in list(root.handlers):
        if getattr(handler, "_campus_structured", False):
            existing = handler
            break
    if existing is None:
        existing = logging.StreamHandler(sys.stdout)
        setattr(existing, "_campus_structured", True)
        existing.addFilter(RequestIdFilter())
        root.addHandler(existing)
    existing.setFormatter(formatter)
    existing.setLevel(logging.NOTSET)

    # 文件日志：仅在设置 CAMPUS_LOG_FILE 时启用；按大小轮转避免无限增长
    log_file = os.environ.get("CAMPUS_LOG_FILE", "").strip()
    file_handler: logging.Handler | None = None
    for handler in list(root.handlers):
        if getattr(handler, "_campus_structured_file", False):
            file_handler = handler
            break
    if not log_file:
        if file_handler is not None:
            root.removeHandler(file_handler)
            file_handler.close()
        return root
    max_bytes = _env_pos_int("CAMPUS_LOG_MAX_BYTES", DEFAULT_LOG_MAX_BYTES, 1024)
    backups = _env_pos_int("CAMPUS_LOG_BACKUPS", DEFAULT_LOG_BACKUPS, 0)
    target = os.path.abspath(os.path.expanduser(log_file))
    needs_new = (
        file_handler is None
        or not isinstance(file_handler, RotatingFileHandler)
        or getattr(file_handler, "_campus_log_path", "") != target
        or file_handler.maxBytes != max_bytes
        or file_handler.backupCount != backups
    )
    if needs_new:
        if file_handler is not None:
            root.removeHandler(file_handler)
            file_handler.close()
        try:
            Path(target).parent.mkdir(parents=True, exist_ok=True)
            new_handler = RotatingFileHandler(
                target, maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
            )
        except OSError:
            logger.warning("无法打开日志文件 %s，仅输出到标准输出", target, exc_info=True)
            return root
        setattr(new_handler, "_campus_structured_file", True)
        setattr(new_handler, "_campus_log_path", target)
        new_handler.addFilter(RequestIdFilter())
        root.addHandler(new_handler)
        file_handler = new_handler
    if file_handler is not None:
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.NOTSET)
    return root


def log_event(log: logging.Logger, level: int, event: str, **fields: Any) -> None:
    """写一条结构化事件日志（event + 自定义字段；字段在 JSON 输出中平铺）。"""
    log.log(level, event, extra={"event": event, "fields": fields, "request_id": get_request_id()})


# ---------------------------------------------------------------- 指标注册表


def _label_key(labels: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((str(k), str(v)) for k, v in labels.items()))


def _format_number(value: float) -> str:
    if math.isfinite(value) and float(value).is_integer():
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _render_labels(labels: Sequence[tuple[str, str]] | Mapping[str, str]) -> str:
    items = list(labels.items()) if isinstance(labels, Mapping) else list(labels)
    if not items:
        return ""
    body = ",".join(f'{_escape_label(str(k))}="{_escape_label(str(v))}"' for k, v in items)
    return "{" + body + "}"


@dataclass
class _Histogram:
    buckets_ms: tuple[float, ...]
    counts: list[int] = field(default_factory=list)
    total: float = 0.0
    count: int = 0

    def __post_init__(self) -> None:
        if not self.counts:
            self.counts = [0] * len(self.buckets_ms)

    def observe(self, value: float) -> None:
        self.count += 1
        self.total += value
        for index, bound in enumerate(self.buckets_ms):
            if value <= bound:
                self.counts[index] += 1


@dataclass
class _WindowSample:
    at: float
    status: int
    duration_ms: float


@dataclass
class _ModelWindowSample:
    at: float
    ok: bool
    duration_ms: float


class MetricsRegistry:
    """线程安全的进程内指标注册表（计数器 / 仪表 / 直方图 + 滚动窗口）。"""

    def __init__(self, *, max_window_samples: int = 10000) -> None:
        self._lock = threading.RLock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._histograms: dict[
            tuple[str, tuple[tuple[str, str], ...]], _Histogram
        ] = {}
        self._http_window: deque[_WindowSample] = deque(maxlen=max_window_samples)
        self._model_window: deque[_ModelWindowSample] = deque(maxlen=max_window_samples)
        self._started_at = time.time()

    # ---- 写入 ----

    def inc(self, name: str, value: float = 1.0, **labels: Any) -> None:
        key = (name, _label_key(labels))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + value

    def set_gauge(self, name: str, value: float, **labels: Any) -> None:
        key = (name, _label_key(labels))
        with self._lock:
            self._gauges[key] = float(value)

    def observe(
        self,
        name: str,
        value: float,
        *,
        buckets: Sequence[float] = DURATION_BUCKETS_MS,
        **labels: Any,
    ) -> None:
        key = (name, _label_key(labels))
        bounds = tuple(float(b) for b in buckets)
        with self._lock:
            hist = self._histograms.get(key)
            if hist is None or hist.buckets_ms != bounds:
                hist = _Histogram(buckets_ms=bounds)
                self._histograms[key] = hist
            hist.observe(float(value))

    def record_http(self, method: str, route: str, status: int, duration_ms: float) -> None:
        self.inc("http_requests_total", 1.0, method=method, route=route, status=str(status))
        self.observe(
            "http_request_duration_ms",
            duration_ms,
            method=method,
            route=route,
        )
        with self._lock:
            self._http_window.append(
                _WindowSample(at=time.monotonic(), status=int(status), duration_ms=float(duration_ms))
            )

    def record_model_call(self, model: str, ok: bool, duration_ms: float) -> None:
        status = "ok" if ok else "error"
        self.inc("model_calls_total", 1.0, model=model, status=status)
        self.observe("model_duration_ms", duration_ms, buckets=MODEL_BUCKETS_MS, model=model)
        with self._lock:
            self._model_window.append(
                _ModelWindowSample(at=time.monotonic(), ok=bool(ok), duration_ms=float(duration_ms))
            )

    # ---- 查询 ----

    def counter_value(self, name: str, **labels: Any) -> float:
        with self._lock:
            return self._counters.get((name, _label_key(labels)), 0.0)

    def gauge_value(self, name: str, **labels: Any) -> float | None:
        with self._lock:
            return self._gauges.get((name, _label_key(labels)))

    def histogram_count(self, name: str, **labels: Any) -> int:
        with self._lock:
            hist = self._histograms.get((name, _label_key(labels)))
            return hist.count if hist else 0

    def last_http_durations(self) -> list[float]:
        with self._lock:
            return [sample.duration_ms for sample in self._http_window]

    def window_stats(self, window_seconds: float | None = None) -> dict[str, Any]:
        window = telemetry_window_seconds() if window_seconds is None else float(window_seconds)
        now = time.monotonic()
        with self._lock:
            http_samples = [s for s in self._http_window if now - s.at <= window]
            model_samples = [s for s in self._model_window if now - s.at <= window]
        total = len(http_samples)
        errors = sum(1 for s in http_samples if s.status >= 500)
        durations = sorted(s.duration_ms for s in http_samples)
        model_total = len(model_samples)
        model_errors = sum(1 for s in model_samples if not s.ok)
        return {
            "windowSeconds": window,
            "requests": total,
            "errors": errors,
            "errorRate": round(errors / total, 6) if total else 0.0,
            "p95Ms": round(_p95(durations), 2),
            "modelCalls": model_total,
            "modelErrors": model_errors,
            "modelErrorRate": round(model_errors / model_total, 6) if model_total else 0.0,
        }

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._histograms.clear()
            self._http_window.clear()
            self._model_window.clear()
            self._started_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = [
                {"name": name, "labels": dict(labels), "value": _round(value)}
                for (name, labels), value in sorted(self._counters.items())
            ]
            gauges = [
                {"name": name, "labels": dict(labels), "value": _round(value)}
                for (name, labels), value in sorted(self._gauges.items())
            ]
            histograms = []
            for (name, labels), hist in sorted(self._histograms.items()):
                histograms.append(
                    {
                        "name": name,
                        "labels": dict(labels),
                        "count": hist.count,
                        "sum": _round(hist.total),
                        "buckets": [
                            {"le": bound, "count": count}
                            for bound, count in zip(hist.buckets_ms, hist.counts)
                        ],
                    }
                )
            uptime = time.time() - self._started_at
        return {
            "uptimeSeconds": round(uptime, 2),
            "counters": counters,
            "gauges": gauges,
            "histograms": histograms,
            "window": self.window_stats(),
        }

    def prometheus_text(self, *, alerts: Sequence[Mapping[str, Any]] | None = None) -> str:
        """输出 Prometheus 文本格式（含指标类型注释、直方图桶、可选告警状态）。"""
        snap = self.snapshot()
        lines: list[str] = []

        by_metric: dict[str, list[dict[str, Any]]] = {}
        for item in snap["counters"]:
            by_metric.setdefault(str(item["name"]), []).append(item)
        for name in sorted(by_metric):
            lines.append(f"# TYPE {name} counter")
            for item in by_metric[name]:
                lines.append(f"{name}{_render_labels(item['labels'])} {_format_number(float(item['value']))}")

        gauge_by_name: dict[str, list[dict[str, Any]]] = {}
        for item in snap["gauges"]:
            gauge_by_name.setdefault(str(item["name"]), []).append(item)
        for name in sorted(gauge_by_name):
            lines.append(f"# TYPE {name} gauge")
            for item in gauge_by_name[name]:
                lines.append(f"{name}{_render_labels(item['labels'])} {_format_number(float(item['value']))}")

        hist_by_name: dict[str, list[dict[str, Any]]] = {}
        for item in snap["histograms"]:
            hist_by_name.setdefault(str(item["name"]), []).append(item)
        for name in sorted(hist_by_name):
            lines.append(f"# TYPE {name} histogram")
            for item in hist_by_name[name]:
                base_labels: dict[str, str] = dict(item["labels"])
                for bucket in item["buckets"]:
                    labels = {**base_labels, "le": _format_number(float(bucket["le"]))}
                    lines.append(f"{name}_bucket{_render_labels(labels)} {int(bucket['count'])}")
                inf_labels = {**base_labels, "le": "+Inf"}
                lines.append(f"{name}_bucket{_render_labels(inf_labels)} {int(item['count'])}")
                lines.append(f"{name}_sum{_render_labels(base_labels)} {_format_number(float(item['sum']))}")
                lines.append(f"{name}_count{_render_labels(base_labels)} {int(item['count'])}")

        lines.append("# TYPE campus_uptime_seconds gauge")
        lines.append(f"campus_uptime_seconds {_format_number(float(snap['uptimeSeconds']))}")

        if alerts is not None:
            active_count = sum(1 for alert in alerts if alert.get("active"))
            lines.append("# TYPE campus_alerts_active gauge")
            lines.append(f"campus_alerts_active {active_count}")
            lines.append("# TYPE campus_alert_active gauge")
            for alert in sorted(alerts, key=lambda item: str(item.get("name", ""))):
                name = str(alert.get("name", ""))
                severity = str(alert.get("severity", "warning"))
                active = 1 if alert.get("active") else 0
                lines.append(
                    f'campus_alert_active{{name="{_escape_label(name)}",severity="{_escape_label(severity)}"}} {active}'
                )
                lines.append(
                    f'campus_alert_value{{name="{_escape_label(name)}"}} {_format_number(float(alert.get("value") or 0))}'
                )
                lines.append(
                    f'campus_alert_threshold{{name="{_escape_label(name)}"}} {_format_number(float(alert.get("threshold") or 0))}'
                )
        return "\n".join(lines) + "\n"


def _round(value: float) -> float:
    return round(float(value), 6)


def _p95(sorted_values: Sequence[float]) -> float:
    """最近秩法计算 P95；空列表返回 0。"""
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil(0.95 * len(sorted_values)))
    return float(sorted_values[min(rank, len(sorted_values)) - 1])


REGISTRY = MetricsRegistry()


def reset_metrics() -> None:
    """清空进程内指标（测试与本地调试用）。"""
    REGISTRY.reset()


def inc(name: str, value: float = 1.0, **labels: Any) -> None:
    REGISTRY.inc(name, value, **labels)


def set_gauge(name: str, value: float, **labels: Any) -> None:
    REGISTRY.set_gauge(name, value, **labels)


def record_http(method: str, route: str, status: int, duration_ms: float) -> None:
    REGISTRY.record_http(method, route, status, duration_ms)


def record_model_call(model: str, ok: bool, duration_ms: float) -> None:
    REGISTRY.record_model_call(model, ok, duration_ms)


def snapshot() -> dict[str, Any]:
    return REGISTRY.snapshot()


def window_stats(window_seconds: float | None = None) -> dict[str, Any]:
    return REGISTRY.window_stats(window_seconds)


def prometheus_text(*, alerts: Sequence[Mapping[str, Any]] | None = None) -> str:
    return REGISTRY.prometheus_text(alerts=alerts)


# ---------------------------------------------------------------- 告警阈值


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def telemetry_window_seconds() -> float:
    return _env_float("CAMPUS_METRICS_WINDOW_SECONDS", 300.0)


def thresholds() -> dict[str, float | int]:
    """当前生效的告警阈值与环境窗口（每次读取环境变量，改配置免重启）。"""
    return {
        "httpErrorRate": _env_float("CAMPUS_ALERT_ERROR_RATE", 0.05),
        "httpP95LatencyMs": _env_float("CAMPUS_ALERT_P95_MS", 3000.0),
        "modelErrorRate": _env_float("CAMPUS_ALERT_MODEL_ERROR_RATE", 0.1),
        "jobDeadLetters": _env_float("CAMPUS_ALERT_DEAD_LETTERS", 5.0),
        "diskUsedPercent": _env_float("CAMPUS_ALERT_DISK_PERCENT", 90.0),
        "minRequests": int(_env_float("CAMPUS_ALERT_MIN_REQUESTS", 20.0)),
        "windowSeconds": telemetry_window_seconds(),
    }


def disk_usage_percent(path: str | Path) -> float:
    """数据盘使用率（0-100）；路径不可读返回 0。"""
    try:
        usage = shutil.disk_usage(Path(path))
    except OSError:
        return 0.0
    if usage.total <= 0:
        return 0.0
    return round(usage.used / usage.total * 100.0, 2)


def _make_alert(
    *,
    name: str,
    metric: str,
    severity: str,
    active: bool,
    value: float,
    threshold: float,
    message: str,
) -> dict[str, Any]:
    return {
        "name": name,
        "metric": metric,
        "severity": severity,
        "active": active,
        "value": round(float(value), 6),
        "threshold": threshold,
        "message": message,
    }


def evaluate_alerts(extra: Mapping[str, float] | None = None) -> list[dict[str, Any]]:
    """按当前阈值评估告警规则；`extra` 提供 DB/磁盘类输入（jobDeadLetters / diskUsedPercent）。"""
    cfg = thresholds()
    stats = window_stats(cfg["windowSeconds"])
    extra = extra or {}
    requests = int(stats["requests"])
    min_requests = int(cfg["minRequests"])

    error_rate = float(stats["errorRate"])
    error_threshold = float(cfg["httpErrorRate"])
    error_active = requests >= min_requests and error_rate >= error_threshold

    p95 = float(stats["p95Ms"])
    p95_threshold = float(cfg["httpP95LatencyMs"])
    p95_active = requests >= min_requests and p95 >= p95_threshold

    model_calls = int(stats["modelCalls"])
    model_rate = float(stats["modelErrorRate"])
    model_threshold = float(cfg["modelErrorRate"])
    model_active = model_calls >= min_requests and model_rate >= model_threshold

    dead_letters = float(extra.get("jobDeadLetters", 0.0))
    dead_threshold = float(cfg["jobDeadLetters"])
    dead_active = dead_letters >= dead_threshold and dead_threshold > 0

    disk_percent = float(extra.get("diskUsedPercent", 0.0))
    disk_threshold = float(cfg["diskUsedPercent"])
    disk_active = disk_threshold > 0 and disk_percent >= disk_threshold

    return [
        _make_alert(
            name="http_error_rate",
            metric="httpErrorRate",
            severity="critical",
            active=error_active,
            value=error_rate,
            threshold=error_threshold,
            message=(
                f"HTTP 5xx 比例 {error_rate:.1%} 达到阈值 {error_threshold:.1%}"
                f"（窗口 {requests} 次请求，最少 {min_requests} 次）"
            ),
        ),
        _make_alert(
            name="http_p95_latency_ms",
            metric="httpP95LatencyMs",
            severity="warning",
            active=p95_active,
            value=p95,
            threshold=p95_threshold,
            message=(
                f"HTTP P95 延迟 {p95:.0f}ms 达到阈值 {p95_threshold:.0f}ms"
                f"（窗口 {requests} 次请求，最少 {min_requests} 次）"
            ),
        ),
        _make_alert(
            name="model_error_rate",
            metric="modelErrorRate",
            severity="warning",
            active=model_active,
            value=model_rate,
            threshold=model_threshold,
            message=(
                f"模型调用失败率 {model_rate:.1%} 达到阈值 {model_threshold:.1%}"
                f"（窗口 {model_calls} 次调用，最少 {min_requests} 次）"
            ),
        ),
        _make_alert(
            name="job_dead_letters",
            metric="jobDeadLetters",
            severity="warning",
            active=dead_active,
            value=dead_letters,
            threshold=dead_threshold,
            message=f"任务死信数 {int(dead_letters)} 达到阈值 {dead_threshold:g}",
        ),
        _make_alert(
            name="disk_used_percent",
            metric="diskUsedPercent",
            severity="critical",
            active=disk_active,
            value=disk_percent,
            threshold=disk_threshold,
            message=f"数据盘使用率 {disk_percent:.1f}% 达到阈值 {disk_threshold:.1f}%",
        ),
    ]


_alert_states: dict[str, bool] = {}
_alert_state_lock = threading.Lock()


def alert_webhook_url() -> str:
    """告警通知 webhook 地址；未配置或不是 http(s) 时返回空串（关闭通知）。"""
    raw = os.environ.get("CAMPUS_ALERT_WEBHOOK", "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return raw


def _webhook_timeout() -> float:
    value = _env_float("CAMPUS_ALERT_WEBHOOK_TIMEOUT", 3.0)
    return value if value > 0 else 3.0


def _post_alert_webhook(payload: Mapping[str, Any]) -> bool:
    """把一条告警状态切换 POST 到 `CAMPUS_ALERT_WEBHOOK`；失败只记日志不抛出。"""
    url = alert_webhook_url()
    if not url:
        return False
    name = str(payload.get("name") or "")
    event = str(payload.get("event") or "")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "campus-kb-alerts/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=_webhook_timeout()) as response:
            status = int(getattr(response, "status", 0) or 0)
        if not 200 <= status < 300:
            raise RuntimeError(f"webhook 返回 HTTP {status}")
    except Exception as exc:  # noqa: BLE001 - 通知失败不能影响指标/告警主流程
        log_event(
            logger,
            logging.WARNING,
            "alert.webhook.failed",
            name=name,
            alertEvent=event,
            error=str(exc),
        )
        return False
    log_event(logger, logging.INFO, "alert.webhook.sent", name=name, alertEvent=event)
    return True


def log_alert_transitions(alerts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """记录告警状态切换（首次激活 / 恢复），写结构化日志并推送 webhook；返回发生切换的告警列表。"""
    changed: list[dict[str, Any]] = []
    with _alert_state_lock:
        for raw in alerts:
            name = str(raw.get("name") or "")
            if not name:
                continue
            active = bool(raw.get("active"))
            previous = _alert_states.get(name)
            _alert_states[name] = active
            if previous is None and not active:
                continue
            if previous == active:
                continue
            alert = dict(raw)
            changed.append(alert)
            severity = str(alert.get("severity") or "warning")
            level = logging.ERROR if (active and severity == "critical") else logging.WARNING
            log_event(
                logger,
                level,
                "alert.fired" if active else "alert.resolved",
                name=name,
                metric=str(alert.get("metric") or ""),
                severity=severity,
                value=alert.get("value"),
                threshold=alert.get("threshold"),
                message=str(alert.get("message") or ""),
            )
    # 通知放在锁外：webhook 慢或失败都不会占用状态锁，也不影响已记录的切换
    for alert in changed:
        active = bool(alert.get("active"))
        _post_alert_webhook(
            {
                "event": "alert.fired" if active else "alert.resolved",
                "name": str(alert.get("name") or ""),
                "metric": str(alert.get("metric") or ""),
                "severity": str(alert.get("severity") or "warning"),
                "active": active,
                "value": alert.get("value"),
                "threshold": alert.get("threshold"),
                "message": str(alert.get("message") or ""),
                "ts": datetime.now(timezone.utc).isoformat(),
            }
        )
    return changed


def reset_alert_state() -> None:
    with _alert_state_lock:
        _alert_states.clear()


# ---------------------------------------------------------------- ASGI 中间件


class RequestContextMiddleware:
    """纯 ASGI 中间件：请求 ID 下发 + 访问日志 + HTTP 指标。

    用纯 ASGI（而不是 BaseHTTPMiddleware）避免包装响应体影响 SSE 流式输出；
    `send_wrapper` 只在 `http.response.start` 时补 X-Request-ID 响应头。
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers_raw = scope.get("headers") or []
        incoming = ""
        for key, value in headers_raw:
            if key.lower() == REQUEST_ID_HEADER_LOWER:
                try:
                    incoming = value.decode("latin-1")
                except (AttributeError, UnicodeDecodeError):
                    incoming = ""
                break
        request_id = sanitize_request_id(incoming) or new_request_id()
        token = _request_id_var.set(request_id)
        start = time.perf_counter()
        status_holder = {"status": 500}

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                status_holder["status"] = int(message.get("status") or 200)
                raw_headers = list(message.get("headers") or [])
                raw_headers = [
                    (k, v) for k, v in raw_headers if k.lower() != REQUEST_ID_HEADER_LOWER
                ]
                raw_headers.append((REQUEST_ID_HEADER_LOWER, request_id.encode("latin-1")))
                message = {**message, "headers": raw_headers}
            await send(message)

        method = str(scope.get("method") or "GET")
        raw_path = str(scope.get("path") or "")
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            status_holder["status"] = 500
            raise
        finally:
            duration_ms = (time.perf_counter() - start) * 1000.0
            status = int(status_holder["status"])
            route = scope.get("route")
            route_path = str(getattr(route, "path", "") or "")
            metric_route = route_path or "<unmatched>"
            if raw_path not in _EXCLUDED_HTTP_PATHS:
                record_http(method, metric_route, status, duration_ms)
            level = logging.INFO
            if status >= 500:
                level = logging.ERROR
            elif status >= 400:
                level = logging.WARNING
            log_event(
                logger,
                level,
                "http.request",
                method=method,
                path=raw_path,
                route=metric_route,
                status=status,
                durationMs=round(duration_ms, 2),
            )
            _request_id_var.reset(token)
