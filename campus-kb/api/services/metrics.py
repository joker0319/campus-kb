"""指标与告警服务：采集 DB/磁盘输入、评估告警、渲染 Prometheus 或 JSON 输出。"""

from __future__ import annotations

import json
import logging

from .. import db as db_store, jobs as jobs_store, telemetry

logger = logging.getLogger(__name__)


def alert_inputs() -> dict[str, float]:
    """告警评估需要的 DB / 磁盘输入：死信数、数据盘使用率。"""
    inputs: dict[str, float] = {
        "diskUsedPercent": telemetry.disk_usage_percent(db_store.data_dir()),
    }
    try:
        stats = jobs_store.stats()
        inputs["jobDeadLetters"] = float(stats.get("deadLetters") or 0)
    except Exception:  # 指标接口不能因统计查询失败而不可用
        logger.warning("读取任务统计失败，死信告警按 0 处理", exc_info=True)
    return inputs


def metrics_payload(requested_format: str | None, accept: str) -> tuple[str, str]:
    """返回 (响应正文, media_type)：默认 Prometheus 文本，`json` 或 Accept 为 JSON 时输出 JSON。"""
    alerts = telemetry.evaluate_alerts(alert_inputs())
    telemetry.log_alert_transitions(alerts)
    chosen = requested_format or (
        "json" if "application/json" in accept.lower() else "prometheus"
    )
    if chosen == "json":
        payload = {
            "metrics": telemetry.snapshot(),
            "alerts": alerts,
            "thresholds": telemetry.thresholds(),
            "windowStats": telemetry.window_stats(),
        }
        return json.dumps(payload, ensure_ascii=False), "application/json"
    return telemetry.prometheus_text(alerts=alerts), "text/plain; version=0.0.4; charset=utf-8"
