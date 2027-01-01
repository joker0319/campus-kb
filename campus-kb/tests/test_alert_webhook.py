"""告警主动通知测试（T3.4）：状态切换 POST webhook、失败不阻断、关闭与配置校验。"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from api import telemetry


class _Recorder:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (
        "CAMPUS_ALERT_WEBHOOK",
        "CAMPUS_ALERT_WEBHOOK_TIMEOUT",
        "CAMPUS_METRICS_WINDOW_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    telemetry.reset_alert_state()
    yield
    telemetry.reset_alert_state()


@pytest.fixture
def webhook_server() -> Iterator[tuple[str, _Recorder, list[int]]]:
    recorder = _Recorder()
    statuses: list[int] = [200]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - 标准库命名
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8")) if raw else None
            with recorder.lock:
                recorder.requests.append(
                    {
                        "path": self.path,
                        "contentType": self.headers.get("Content-Type", ""),
                        "payload": payload,
                    }
                )
            self.send_response(statuses[0])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 静默访问日志
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    yield f"http://{host}:{port}/hook", recorder, statuses
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _alert(
    name: str = "job_dead_letters",
    *,
    active: bool = True,
    value: float = 9.0,
) -> dict[str, Any]:
    return {
        "name": name,
        "metric": "jobDeadLetters",
        "severity": "warning",
        "active": active,
        "value": value,
        "threshold": 5.0,
        "message": f"任务死信数 {int(value)} 达到阈值 5",
    }


def test_webhook_posts_only_on_state_transitions(
    webhook_server: tuple[str, _Recorder, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, recorder, _statuses = webhook_server
    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK", url)

    # 首次观察到未激活：不算切换，不发通知
    assert telemetry.log_alert_transitions([_alert(active=False, value=0)]) == []
    assert recorder.requests == []

    changed = telemetry.log_alert_transitions([_alert(active=True, value=9.0)])
    assert [a["name"] for a in changed] == ["job_dead_letters"]
    assert len(recorder.requests) == 1
    fired = recorder.requests[0]
    assert fired["path"] == "/hook"
    assert "application/json" in fired["contentType"]
    payload = fired["payload"]
    assert payload["event"] == "alert.fired"
    assert payload["name"] == "job_dead_letters"
    assert payload["metric"] == "jobDeadLetters"
    assert payload["severity"] == "warning"
    assert payload["active"] is True
    assert payload["value"] == 9.0
    assert payload["threshold"] == 5.0
    assert "ts" in payload

    # 同一状态重复评估：不重复通知
    assert telemetry.log_alert_transitions([_alert(active=True, value=10.0)]) == []
    assert len(recorder.requests) == 1

    # 恢复也要通知
    resolved = telemetry.log_alert_transitions([_alert(active=False, value=1.0)])
    assert [a["name"] for a in resolved] == ["job_dead_letters"]
    assert len(recorder.requests) == 2
    back = recorder.requests[1]["payload"]
    assert back["event"] == "alert.resolved"
    assert back["active"] is False
    assert back["value"] == 1.0


def test_webhook_posts_once_per_changed_alert(
    webhook_server: tuple[str, _Recorder, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, recorder, _statuses = webhook_server
    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK", url)

    alerts = [
        _alert("job_dead_letters", active=True, value=9.0),
        {
            "name": "disk_used_percent",
            "metric": "diskUsedPercent",
            "severity": "critical",
            "active": True,
            "value": 95.0,
            "threshold": 90.0,
            "message": "数据盘使用率 95.0% 达到阈值 90.0%",
        },
        _alert("http_p95_latency_ms", active=False, value=10.0),
    ]
    changed = telemetry.log_alert_transitions(alerts)
    assert [a["name"] for a in changed] == ["job_dead_letters", "disk_used_percent"]
    names = [r["payload"]["name"] for r in recorder.requests]
    assert sorted(names) == ["disk_used_percent", "job_dead_letters"]


def test_webhook_failure_is_logged_and_does_not_block(
    webhook_server: tuple[str, _Recorder, list[int]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    url, recorder, statuses = webhook_server
    statuses[0] = 500
    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK", url)

    with caplog.at_level(logging.INFO, logger="api.telemetry"):
        changed = telemetry.log_alert_transitions([_alert()])

    assert [a["name"] for a in changed] == ["job_dead_letters"]
    events = [getattr(r, "event", "") for r in caplog.records]
    assert "alert.fired" in events
    assert "alert.webhook.failed" in events
    failed = [r for r in caplog.records if getattr(r, "event", "") == "alert.webhook.failed"][0]
    assert "500" in failed.message or "500" in str(getattr(failed, "fields", {}))
    # 状态仍记为已激活：重复评估不会因通知失败而刷屏重发
    assert telemetry.log_alert_transitions([_alert()]) == []
    assert len(recorder.requests) == 1


def test_webhook_unreachable_does_not_block(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # 端口 1 通常无服务监听，连接立即被拒绝
    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK", "http://127.0.0.1:1/hook")
    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK_TIMEOUT", "0.5")

    with caplog.at_level(logging.WARNING, logger="api.telemetry"):
        changed = telemetry.log_alert_transitions([_alert(name="disk_used_percent")])

    assert [a["name"] for a in changed] == ["disk_used_percent"]
    assert any(getattr(r, "event", "") == "alert.webhook.failed" for r in caplog.records)


def test_webhook_disabled_when_unset_or_invalid_scheme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    def _fail_urlopen(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        raise AssertionError("未配置/非法 webhook 地址时不应发起网络请求")

    monkeypatch.setattr(telemetry.urllib.request, "urlopen", _fail_urlopen)

    assert telemetry.alert_webhook_url() == ""
    assert telemetry.log_alert_transitions([_alert()]) != []
    assert calls == []

    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK", "ftp://example.com/hook")
    assert telemetry.alert_webhook_url() == ""
    assert telemetry.log_alert_transitions([_alert(name="disk_used_percent")]) != []
    assert calls == []

    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK", "http://")
    assert telemetry.alert_webhook_url() == ""


def test_webhook_url_and_timeout_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK", "  https://hooks.example.com/alert?a=1  ")
    assert telemetry.alert_webhook_url() == "https://hooks.example.com/alert?a=1"

    assert telemetry._webhook_timeout() == 3.0
    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK_TIMEOUT", "1.5")
    assert telemetry._webhook_timeout() == 1.5
    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK_TIMEOUT", "0")
    assert telemetry._webhook_timeout() == 3.0
    monkeypatch.setenv("CAMPUS_ALERT_WEBHOOK_TIMEOUT", "abc")
    assert telemetry._webhook_timeout() == 3.0
