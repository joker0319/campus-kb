#!/usr/bin/env python3
"""接口压测基线（T2.4）。

在 campus-kb/ 下运行（先启动后端，例如 `uv run uvicorn api.main:app --port 8000`）：

  uv run python tools/loadtest.py --base-url http://127.0.0.1:8000 \\
      --scenario mixed --duration 10 --concurrency 8 --warmup 1 \\
      --max-p95-ms 1500 --max-error-rate 0.01 --min-rps 10 \\
      --output loadtest-report.json

场景（每个并发 worker 按轮询顺序发请求，连接复用 keep-alive）：
  health  GET /api/health
  rules   GET /api/rules
  search  GET /api/search?q=奖学金&limit=5&mode=keyword（BM25，不依赖 embedding 模型）
  mixed   health / rules / search / search（默认，模拟读接口混合流量）

退出码：0 所有阈值达标；1 有指标超出阈值；2 参数错误。
`--json` 只输出 JSON 报告到 stdout（CI 可重定向为产物）；`--output` 另存一份 JSON。
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import statistics
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SERVICE = "campus-loadtest/1.0"


@dataclass(frozen=True)
class RequestSpec:
    """单个被测请求：方法与带查询串的路径。"""

    method: str
    path: str


@dataclass(frozen=True)
class Sample:
    """一次请求的结果：HTTP 状态码（连接失败为 0）、耗时毫秒、错误描述。"""

    status: int
    latency_ms: float
    error: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and not self.error


SEARCH_SPEC = RequestSpec("GET", "/api/search?q=%E5%A5%96%E5%AD%A6%E9%87%91&limit=5&mode=keyword")
SCENARIOS: dict[str, tuple[RequestSpec, ...]] = {
    "health": (RequestSpec("GET", "/api/health"),),
    "rules": (RequestSpec("GET", "/api/rules"),),
    "search": (SEARCH_SPEC,),
    "mixed": (
        RequestSpec("GET", "/api/health"),
        RequestSpec("GET", "/api/rules"),
        SEARCH_SPEC,
        SEARCH_SPEC,
    ),
}


def percentile(sorted_values: list[float], pct: float) -> float:
    """最近秩百分位：`sorted_values` 必须升序且非空。"""
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil(pct / 100.0 * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def _round(value: float, digits: int = 2) -> float:
    return round(float(value), digits)


def summarize(samples: list[Sample], elapsed_seconds: float) -> dict[str, Any]:
    """把原始采样汇总为计数、吞吐、延迟分位与错误分布。"""
    total = len(samples)
    ok = sum(1 for s in samples if s.ok)
    errors = total - ok
    statuses: Counter[str] = Counter()
    error_counter: Counter[str] = Counter()
    latencies: list[float] = []
    for sample in samples:
        statuses[str(sample.status)] += 1
        if sample.error:
            error_counter[sample.error] += 1
        latencies.append(sample.latency_ms)
    latencies.sort()
    elapsed = elapsed_seconds if elapsed_seconds > 0 else 1e-9
    latency_summary: dict[str, float] = {
        "min": 0.0,
        "mean": 0.0,
        "p50": 0.0,
        "p90": 0.0,
        "p95": 0.0,
        "p99": 0.0,
        "max": 0.0,
    }
    if latencies:
        latency_summary = {
            "min": _round(latencies[0]),
            "mean": _round(statistics.fmean(latencies)),
            "p50": _round(percentile(latencies, 50)),
            "p90": _round(percentile(latencies, 90)),
            "p95": _round(percentile(latencies, 95)),
            "p99": _round(percentile(latencies, 99)),
            "max": _round(latencies[-1]),
        }
    return {
        "requests": total,
        "ok": ok,
        "errors": errors,
        "errorRate": _round(errors / total, 4) if total else 0.0,
        "rps": _round(total / elapsed, 2),
        "latencyMs": latency_summary,
        "statuses": dict(sorted(statuses.items())),
        "errorSamples": [
            {"error": message, "count": count}
            for message, count in error_counter.most_common(5)
        ],
    }


def check_thresholds(
    report: dict[str, Any],
    *,
    max_error_rate: float,
    max_p95_ms: float,
    min_rps: float,
) -> list[str]:
    """检查阈值，返回未达标描述列表（空列表表示通过）。"""
    violations: list[str] = []
    error_rate = float(report.get("errorRate") or 0.0)
    if error_rate > max_error_rate:
        violations.append(
            f"错误率 {error_rate:.2%} 超过上限 {max_error_rate:.2%}（{report.get('errors')} 次失败）"
        )
    latency = report.get("latencyMs")
    p95 = float(latency.get("p95") or 0.0) if isinstance(latency, dict) else 0.0
    if p95 > max_p95_ms:
        violations.append(f"P95 延迟 {p95:.1f}ms 超过上限 {max_p95_ms:.0f}ms")
    rps = float(report.get("rps") or 0.0)
    if rps < min_rps:
        violations.append(f"吞吐 {rps:.2f} rps 低于下限 {min_rps:.2f} rps")
    return violations


def _connect(base: dict[str, Any], timeout: float) -> http.client.HTTPConnection:
    conn_cls = (
        http.client.HTTPSConnection if base["scheme"] == "https" else http.client.HTTPConnection
    )
    return conn_cls(base["host"], base["port"], timeout=timeout)


def _parse_base(base_url: str) -> dict[str, Any]:
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"非法的 base URL：{base_url}")
    return {
        "scheme": parsed.scheme,
        "host": parsed.hostname,
        "port": parsed.port or (443 if parsed.scheme == "https" else 80),
        "prefix": parsed.path.rstrip("/"),
    }


def _request(
    conn: http.client.HTTPConnection, base: dict[str, Any], spec: RequestSpec
) -> tuple[Sample, http.client.HTTPConnection]:
    """发一个请求并返回采样；连接出错后重建连接，便于后续请求继续。"""
    started = time.perf_counter()
    status = 0
    error = ""
    try:
        conn.request(
            spec.method,
            f"{base['prefix']}{spec.path}",
            headers={"User-Agent": SERVICE, "Connection": "keep-alive"},
        )
        response = conn.getresponse()
        status = response.status
        response.read()
        if response.getheader("connection", "").lower() == "close":
            conn.close()
            conn = _connect(base, float(conn.timeout or 10.0))
    except (OSError, http.client.HTTPException) as exc:
        error = f"{type(exc).__name__}: {exc}"[:200]
        try:
            conn.close()
        except OSError:
            pass
        conn = _connect(base, float(conn.timeout or 10.0))
    latency_ms = (time.perf_counter() - started) * 1000.0
    return Sample(status=status, latency_ms=latency_ms, error=error), conn


def _worker(
    base: dict[str, Any],
    specs: tuple[RequestSpec, ...],
    deadline: float,
    timeout: float,
    out: list[Sample],
    start_index: int,
) -> None:
    conn = _connect(base, timeout)
    index = start_index
    try:
        while time.perf_counter() < deadline:
            sample, conn = _request(conn, base, specs[index % len(specs)])
            index += 1
            out.append(sample)
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _warmup(base: dict[str, Any], specs: tuple[RequestSpec, ...], seconds: float) -> None:
    """预热阶段：顺序跑一轮混合请求，让规则/语料缓存先热起来，结果不计入报告。"""
    deadline = time.perf_counter() + max(0.0, seconds)
    conn = _connect(base, 10.0)
    index = 0
    try:
        while time.perf_counter() < deadline:
            _sample, conn = _request(conn, base, specs[index % len(specs)])
            index += 1
    finally:
        try:
            conn.close()
        except OSError:
            pass


def run_load(
    base_url: str,
    *,
    scenario: str = "mixed",
    duration: float = 10.0,
    concurrency: int = 8,
    timeout: float = 10.0,
    warmup: float = 0.0,
) -> dict[str, Any]:
    """按固定并发对 `base_url` 压测 `duration` 秒，返回可直接落盘的报告。"""
    if scenario not in SCENARIOS:
        raise ValueError(f"未知场景 {scenario}，可选：{', '.join(sorted(SCENARIOS))}")
    if duration <= 0:
        raise ValueError("duration 必须大于 0")
    if concurrency < 1:
        raise ValueError("concurrency 至少为 1")
    base = _parse_base(base_url)
    specs = SCENARIOS[scenario]
    if warmup > 0:
        _warmup(base, specs, warmup)

    started_at = datetime.now(timezone.utc)
    buckets: list[list[Sample]] = [[] for _ in range(concurrency)]
    started = time.perf_counter()
    deadline = started + duration
    threads = [
        threading.Thread(
            target=_worker,
            args=(base, specs, deadline, timeout, buckets[i], i),
            name=f"loadtest-{i}",
            daemon=True,
        )
        for i in range(concurrency)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.perf_counter() - started
    samples = [sample for bucket in buckets for sample in bucket]

    report: dict[str, Any] = {
        "baseUrl": base_url,
        "scenario": scenario,
        "concurrency": concurrency,
        "requestedDurationSeconds": duration,
        "elapsedSeconds": _round(elapsed, 3),
        "startedAt": started_at.isoformat().replace("+00:00", "Z"),
        **summarize(samples, elapsed),
    }
    return report


def _print_human(report: dict[str, Any]) -> None:
    latency = report.get("latencyMs")
    latency = latency if isinstance(latency, dict) else {}
    thresholds = report.get("thresholds") if isinstance(report.get("thresholds"), dict) else {}
    print(
        f"压测完成：场景 {report.get('scenario')}，并发 {report.get('concurrency')}，"
        f"实际耗时 {report.get('elapsedSeconds')}s"
    )
    print(
        f"  请求 {report.get('requests')}，成功 {report.get('ok')}，失败 {report.get('errors')}，"
        f"错误率 {float(report.get('errorRate') or 0.0):.2%}，吞吐 {report.get('rps')} rps"
    )
    print(
        f"  延迟(ms)：p50 {latency.get('p50')} / p90 {latency.get('p90')} / "
        f"p95 {latency.get('p95')} / p99 {latency.get('p99')} / max {latency.get('max')}"
    )
    print(f"  状态码分布：{report.get('statuses')}")
    if thresholds:
        print(f"  阈值：{thresholds}")
    violations = report.get("violations")
    if isinstance(violations, list) and violations:
        print("  ✗ 未达标：")
        for item in violations:
            print(f"    - {item}")
    else:
        print("  ✓ 全部阈值达标")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="campus-kb 接口压测基线（只发 GET，不写数据）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="后端地址")
    parser.add_argument(
        "--scenario", default="mixed", choices=sorted(SCENARIOS), help="压测场景"
    )
    parser.add_argument("--duration", type=float, default=10.0, help="压测时长（秒）")
    parser.add_argument("--concurrency", type=int, default=8, help="并发 worker 数")
    parser.add_argument("--timeout", type=float, default=10.0, help="单请求超时（秒）")
    parser.add_argument("--warmup", type=float, default=0.0, help="预热时长（秒，结果不计入）")
    parser.add_argument(
        "--max-error-rate", type=float, default=0.01, help="允许的最大错误率（0~1）"
    )
    parser.add_argument("--max-p95-ms", type=float, default=1500.0, help="P95 延迟上限（毫秒）")
    parser.add_argument("--min-rps", type=float, default=0.0, help="吞吐下限（rps），0 表示不检查")
    parser.add_argument("--output", default="", help="把 JSON 报告另存到文件")
    parser.add_argument("--json", action="store_true", help="只输出 JSON 报告到 stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not (0.0 <= args.max_error_rate <= 1.0):
        parser.error("--max-error-rate 必须在 0~1 之间")
    if args.max_p95_ms <= 0:
        parser.error("--max-p95-ms 必须大于 0")
    if args.min_rps < 0:
        parser.error("--min-rps 不能为负")
    try:
        report = run_load(
            args.base_url,
            scenario=args.scenario,
            duration=args.duration,
            concurrency=args.concurrency,
            timeout=args.timeout,
            warmup=args.warmup,
        )
    except ValueError as exc:
        parser.error(str(exc))
    thresholds = {
        "maxErrorRate": args.max_error_rate,
        "maxP95Ms": args.max_p95_ms,
        "minRps": args.min_rps,
    }
    violations = check_thresholds(
        report,
        max_error_rate=args.max_error_rate,
        max_p95_ms=args.max_p95_ms,
        min_rps=args.min_rps,
    )
    report["thresholds"] = thresholds
    report["violations"] = violations
    report["passed"] = not violations

    if args.output:
        target = Path(args.output).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
