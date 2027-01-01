"""可观测性测试（T2.1）：结构化日志、请求 ID、HTTP/模型指标、指标端点与告警阈值。"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import auth, db, deepseek, telemetry
from api.main import app


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(data))
    monkeypatch.setenv("CAMPUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'telemetry.db').as_posix()}")
    monkeypatch.setenv("CAMPUS_EMBEDDING", "off")
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-telemetry")
    for name in (
        "CAMPUS_ADMIN_EMAILS",
        "CAMPUS_METRICS_TOKEN",
        "CAMPUS_METRICS_WINDOW_SECONDS",
        "CAMPUS_ALERT_ERROR_RATE",
        "CAMPUS_ALERT_P95_MS",
        "CAMPUS_ALERT_MODEL_ERROR_RATE",
        "CAMPUS_ALERT_DEAD_LETTERS",
        "CAMPUS_ALERT_DISK_PERCENT",
        "CAMPUS_ALERT_MIN_REQUESTS",
    ):
        monkeypatch.delenv(name, raising=False)
    auth.clear_codes()
    db.init_db()
    telemetry.reset_metrics()
    telemetry.reset_alert_state()
    yield
    telemetry.reset_metrics()
    telemetry.reset_alert_state()
    auth.clear_codes()


def _login(client: TestClient, email: str) -> str:
    auth.clear_codes()
    code = client.post("/api/auth/code", json={"email": email}).json()["dev_code"]
    resp = client.post("/api/auth/verify", json={"email": email, "code": code})
    assert resp.status_code == 200
    return str(resp.json()["token"])


def _fields(record: logging.LogRecord) -> dict[str, Any]:
    raw = getattr(record, "fields", {})
    return raw if isinstance(raw, dict) else {}


# ---------------------------------------------------------------- 请求 ID


def test_request_id_generated_echoed_and_replaced() -> None:
    client = TestClient(app)
    resp = client.get("/api/health")
    rid = resp.headers["x-request-id"]
    assert rid.startswith("req-") and len(rid) == 20

    echoed = client.get("/api/health", headers={"X-Request-ID": "trace-abc.123"})
    assert echoed.headers["x-request-id"] == "trace-abc.123"

    bad = client.get("/api/health", headers={"X-Request-ID": "bad id <script>"})
    assert bad.headers["x-request-id"].startswith("req-")
    assert bad.headers["x-request-id"] != "bad id <script>"


def test_request_id_is_isolated_across_tasks() -> None:
    async def worker(sentinel: str) -> str:
        token = telemetry.set_request_id(sentinel)
        await asyncio.sleep(0)
        value = telemetry.get_request_id()
        telemetry.reset_request_id(token)
        return value

    async def run() -> list[str]:
        return await asyncio.gather(worker("req-a"), worker("req-b"))

    assert asyncio.run(run()) == ["req-a", "req-b"]
    assert telemetry.get_request_id() == ""


# ---------------------------------------------------------------- 结构化日志


def test_json_formatter_emits_structured_fields_and_redacts() -> None:
    log = logging.getLogger("test.telemetry.json")
    log.setLevel(logging.DEBUG)
    log.propagate = False
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(telemetry.JsonFormatter())
    handler.addFilter(telemetry.RequestIdFilter())
    log.addHandler(handler)
    token = telemetry.set_request_id("req-format")
    try:
        telemetry.log_event(
            log,
            logging.WARNING,
            "demo.event",
            count=3,
            apiKey="raw-secret",
            nested={"password": "p", "safe": "ok"},
            blob="x" * 600,
        )
    finally:
        telemetry.reset_request_id(token)
        log.removeHandler(handler)

    record = json.loads(stream.getvalue().strip())
    assert record["level"] == "WARNING"
    assert record["logger"] == "test.telemetry.json"
    assert record["event"] == "demo.event"
    assert record["requestId"] == "req-format"
    assert record["count"] == 3
    assert record["apiKey"] == "***"
    assert record["nested"] == {"password": "***", "safe": "ok"}
    assert record["blob"].endswith("…") and len(record["blob"]) <= 501
    assert isinstance(record["ts"], str) and record["ts"].endswith("Z")


def test_plain_module_log_carries_request_id() -> None:
    log = logging.getLogger("test.telemetry.plain")
    log.setLevel(logging.INFO)
    log.propagate = False
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(telemetry.JsonFormatter())
    handler.addFilter(telemetry.RequestIdFilter())
    log.addHandler(handler)
    token = telemetry.set_request_id("req-plain")
    try:
        log.info("普通日志 %s", "带参数")
    finally:
        telemetry.reset_request_id(token)
        log.removeHandler(handler)
    record = json.loads(stream.getvalue().strip())
    assert record["message"] == "普通日志 带参数"
    assert record["requestId"] == "req-plain"


def test_configure_logging_is_idempotent_and_switches_format(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    try:
        root.handlers = [h for h in root.handlers if not getattr(h, "_campus_structured", False)]
        monkeypatch.setenv("CAMPUS_LOG_FORMAT", "json")
        monkeypatch.setenv("CAMPUS_LOG_LEVEL", "debug")
        telemetry.configure_logging()
        handlers = [h for h in root.handlers if getattr(h, "_campus_structured", False)]
        assert len(handlers) == 1
        assert isinstance(handlers[0].formatter, telemetry.JsonFormatter)
        assert root.level == logging.DEBUG

        telemetry.configure_logging(fmt="text", level="WARNING")
        handlers = [h for h in root.handlers if getattr(h, "_campus_structured", False)]
        assert len(handlers) == 1
        assert isinstance(handlers[0].formatter, telemetry.TextFormatter)
        assert root.level == logging.WARNING

        # 非法环境变量值回落到安全默认
        root.handlers = [h for h in root.handlers if not getattr(h, "_campus_structured", False)]
        monkeypatch.setenv("CAMPUS_LOG_FORMAT", "unknown")
        monkeypatch.setenv("CAMPUS_LOG_LEVEL", "NOT_A_LEVEL")
        telemetry.configure_logging()
        handlers = [h for h in root.handlers if getattr(h, "_campus_structured", False)]
        assert len(handlers) == 1 and isinstance(handlers[0].formatter, telemetry.JsonFormatter)
        assert root.level == logging.INFO
    finally:
        root.handlers = original_handlers
        root.setLevel(original_level)


# ---------------------------------------------------------------- HTTP 指标中间件


def test_middleware_records_http_metrics_and_access_log(caplog: pytest.LogCaptureFixture) -> None:
    client = TestClient(app)
    with caplog.at_level(logging.INFO, logger="api.telemetry"):
        resp = client.get("/api/health", headers={"X-Request-ID": "req-metrics"})
    assert resp.status_code == 200
    assert (
        telemetry.REGISTRY.counter_value(
            "http_requests_total", method="GET", route="/api/health", status="200"
        )
        == 1
    )
    assert (
        telemetry.REGISTRY.histogram_count("http_request_duration_ms", method="GET", route="/api/health")
        == 1
    )
    stats = telemetry.window_stats()
    assert stats["requests"] == 1 and stats["errors"] == 0

    records = [r for r in caplog.records if getattr(r, "event", "") == "http.request"]
    assert records
    assert _fields(records[-1])["route"] == "/api/health"
    assert _fields(records[-1])["status"] == 200
    assert getattr(records[-1], "request_id", "") == "req-metrics"


def test_middleware_uses_route_template_and_handles_errors() -> None:
    small = FastAPI()
    small.add_middleware(telemetry.RequestContextMiddleware)

    @small.get("/items/{item_id}")
    def item(item_id: str) -> dict[str, str]:
        return {"id": item_id}

    @small.get("/boom")
    def boom() -> dict[str, str]:
        raise RuntimeError("boom")

    client = TestClient(small, raise_server_exceptions=False)
    assert client.get("/items/42").status_code == 200
    assert (
        telemetry.REGISTRY.counter_value(
            "http_requests_total", method="GET", route="/items/{item_id}", status="200"
        )
        == 1
    )
    assert client.get("/boom").status_code == 500
    assert (
        telemetry.REGISTRY.counter_value("http_requests_total", method="GET", route="/boom", status="500")
        == 1
    )
    unmatched = client.get("/no-such-route")
    assert unmatched.status_code == 404
    assert unmatched.headers["x-request-id"].startswith("req-")
    assert (
        telemetry.REGISTRY.counter_value(
            "http_requests_total", method="GET", route="<unmatched>", status="404"
        )
        == 1
    )


def test_metrics_endpoint_path_is_excluded_from_http_metrics() -> None:
    small = FastAPI()
    small.add_middleware(telemetry.RequestContextMiddleware)

    @small.get("/api/metrics")
    def metrics() -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(small)
    assert client.get("/api/metrics").status_code == 200
    assert (
        telemetry.REGISTRY.counter_value(
            "http_requests_total", method="GET", route="/api/metrics", status="200"
        )
        == 0
    )
    assert telemetry.window_stats()["requests"] == 0


# ---------------------------------------------------------------- 指标端点与鉴权


def test_metrics_endpoint_requires_admin_or_token(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(app)
    assert client.get("/api/metrics").status_code == 401

    editor_token = _login(client, "editor@example.com")
    denied = client.get("/api/metrics", headers={"Authorization": f"Bearer {editor_token}"})
    assert denied.status_code == 403

    monkeypatch.setenv("CAMPUS_ADMIN_EMAILS", "admin@example.com")
    admin_token = _login(client, "admin@example.com")
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    ok = client.get("/api/metrics", headers=admin_headers)
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("text/plain")
    assert ok.headers["cache-control"] == "no-store"
    assert "http_requests_total" in ok.text
    assert "campus_alert_active" in ok.text

    as_json = client.get("/api/metrics?format=json", headers=admin_headers)
    assert as_json.status_code == 200
    payload = as_json.json()
    assert {"metrics", "alerts", "thresholds", "windowStats"} <= set(payload)
    assert any(alert["name"] == "http_error_rate" for alert in payload["alerts"])
    assert payload["thresholds"]["httpErrorRate"] == 0.05
    assert payload["metrics"]["uptimeSeconds"] >= 0

    accept_json = client.get("/api/metrics", headers={**admin_headers, "Accept": "application/json"})
    assert accept_json.headers["content-type"].startswith("application/json")

    monkeypatch.setenv("CAMPUS_METRICS_TOKEN", "metrics-secret")
    assert client.get("/api/metrics").status_code == 401
    assert client.get("/api/metrics", headers={"X-Metrics-Token": "wrong"}).status_code == 401
    token_ok = client.get("/api/metrics", headers={"X-Metrics-Token": "metrics-secret"})
    assert token_ok.status_code == 200 and "http_requests_total" in token_ok.text
    assert client.get("/api/metrics", headers={"Authorization": "Bearer metrics-secret"}).status_code == 200
    # 配置令牌后不再接受管理员登录凭据
    assert client.get("/api/metrics", headers=admin_headers).status_code == 401


# ---------------------------------------------------------------- 告警阈值


def test_http_error_rate_alert_threshold_and_transition_logs(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAMPUS_ALERT_MIN_REQUESTS", "2")
    monkeypatch.setenv("CAMPUS_ALERT_ERROR_RATE", "0.5")

    telemetry.record_http("GET", "/api/x", 500, 10.0)
    alerts = {a["name"]: a for a in telemetry.evaluate_alerts()}
    assert alerts["http_error_rate"]["active"] is False  # 1 次请求 < 最少 2 次

    telemetry.record_http("GET", "/api/x", 500, 10.0)
    alerts = {a["name"]: a for a in telemetry.evaluate_alerts()}
    assert alerts["http_error_rate"]["active"] is True
    assert alerts["http_error_rate"]["value"] == 1.0

    with caplog.at_level(logging.WARNING, logger="api.telemetry"):
        changed = telemetry.log_alert_transitions(list(alerts.values()))
        duplicate = telemetry.log_alert_transitions(list(alerts.values()))
    assert [a["name"] for a in changed] == ["http_error_rate"]
    assert duplicate == []
    fired = [r for r in caplog.records if getattr(r, "event", "") == "alert.fired"]
    assert len(fired) == 1
    assert _fields(fired[0])["name"] == "http_error_rate"
    assert _fields(fired[0])["threshold"] == 0.5
    assert fired[0].levelno == logging.ERROR  # critical 级别告警

    telemetry.reset_metrics()
    cleared = telemetry.evaluate_alerts()
    with caplog.at_level(logging.WARNING, logger="api.telemetry"):
        resolved = telemetry.log_alert_transitions(cleared)
    assert [a["name"] for a in resolved] == ["http_error_rate"]
    assert any(getattr(r, "event", "") == "alert.resolved" for r in caplog.records)


def test_p95_latency_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_ALERT_MIN_REQUESTS", "2")
    monkeypatch.setenv("CAMPUS_ALERT_P95_MS", "100")

    telemetry.record_http("GET", "/a", 200, 50.0)
    telemetry.record_http("GET", "/a", 200, 500.0)
    alerts = {a["name"]: a for a in telemetry.evaluate_alerts()}
    assert alerts["http_p95_latency_ms"]["active"] is True
    assert alerts["http_p95_latency_ms"]["value"] == 500.0
    assert alerts["http_p95_latency_ms"]["severity"] == "warning"

    telemetry.reset_metrics()
    telemetry.record_http("GET", "/a", 200, 10.0)
    telemetry.record_http("GET", "/a", 200, 20.0)
    alerts = {a["name"]: a for a in telemetry.evaluate_alerts()}
    assert alerts["http_p95_latency_ms"]["active"] is False
    assert alerts["http_error_rate"]["active"] is False


def test_model_call_metrics_and_error_rate_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_ALERT_MIN_REQUESTS", "2")
    monkeypatch.setenv("CAMPUS_ALERT_MODEL_ERROR_RATE", "0.5")

    telemetry.record_model_call("deepseek-chat", True, 120.0)
    telemetry.record_model_call("deepseek-chat", False, 80.0)
    assert telemetry.REGISTRY.counter_value(
        "model_calls_total", model="deepseek-chat", status="ok"
    ) == 1
    assert telemetry.REGISTRY.counter_value(
        "model_calls_total", model="deepseek-chat", status="error"
    ) == 1
    assert telemetry.REGISTRY.histogram_count("model_duration_ms", model="deepseek-chat") == 2

    alerts = {a["name"]: a for a in telemetry.evaluate_alerts()}
    assert alerts["model_error_rate"]["active"] is True
    assert alerts["model_error_rate"]["value"] == 0.5
    assert alerts["http_error_rate"]["active"] is False


def test_job_and_disk_alerts_from_extra(tmp_path: Path) -> None:
    active = {
        a["name"]: a
        for a in telemetry.evaluate_alerts({"jobDeadLetters": 6, "diskUsedPercent": 95})
    }
    assert active["job_dead_letters"]["active"] is True
    assert active["disk_used_percent"]["active"] is True
    assert active["disk_used_percent"]["severity"] == "critical"

    calm = {
        a["name"]: a
        for a in telemetry.evaluate_alerts({"jobDeadLetters": 1, "diskUsedPercent": 40})
    }
    assert calm["job_dead_letters"]["active"] is False
    assert calm["disk_used_percent"]["active"] is False

    percent = telemetry.disk_usage_percent(tmp_path)
    assert 0.0 <= percent <= 100.0
    assert telemetry.disk_usage_percent(tmp_path / "missing") == 0.0
    assert telemetry.thresholds()["jobDeadLetters"] == 5.0


def test_prometheus_text_escapes_labels_and_includes_alert_gauges() -> None:
    telemetry.inc("custom_total", 2.0, route='a"b\\c\nd', kind="x")
    telemetry.set_gauge("queue_depth", 3, queue="kb")
    alerts = telemetry.evaluate_alerts({"jobDeadLetters": 9, "diskUsedPercent": 10})
    text = telemetry.prometheus_text(alerts=alerts)

    assert "# TYPE custom_total counter" in text
    assert 'custom_total{kind="x",route="a\\"b\\\\c\\nd"} 2' in text
    assert "# TYPE queue_depth gauge" in text
    assert 'queue_depth{queue="kb"} 3' in text
    assert "campus_uptime_seconds " in text
    assert 'campus_alert_active{name="job_dead_letters",severity="warning"} 1' in text
    assert 'campus_alert_threshold{name="job_dead_letters"} 5' in text
    assert "campus_alerts_active " in text


def test_deepseek_mock_calls_are_counted_in_telemetry() -> None:
    cfg = deepseek.Settings(ai_provider="mock")
    result = asyncio.run(deepseek.chat(cfg, [{"role": "user", "content": "你好"}]))
    assert result["model"] == "mock"
    assert telemetry.REGISTRY.counter_value("model_calls_total", model="mock", status="ok") == 1
    assert telemetry.REGISTRY.histogram_count("model_duration_ms", model="mock") == 1

    async def consume() -> list[dict[str, Any]]:
        chunks: list[dict[str, Any]] = []
        async for delta in deepseek.stream_chat(cfg, [{"role": "user", "content": "你好"}]):
            chunks.append(delta)
        return chunks

    assert asyncio.run(consume())
    assert telemetry.REGISTRY.counter_value("model_calls_total", model="mock", status="ok") == 2
