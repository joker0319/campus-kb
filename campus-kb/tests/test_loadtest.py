"""接口压测基线工具（tools/loadtest.py，T2.4）测试。"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tools import loadtest


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[str] = []

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 匹配基类签名
        return

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        type(self).seen.append(self.path)
        parsed = urlsplit(self.path)
        fail_paths = getattr(self.server, "fail_paths", set())
        if parsed.path in fail_paths:
            status = 500
            payload: dict[str, Any] = {"detail": "boom"}
        elif parsed.path == "/api/health":
            status = 200
            payload = {"status": "ok"}
        elif parsed.path == "/api/rules":
            status = 200
            payload = {"rules": []}
        elif parsed.path == "/api/search":
            status = 200
            payload = {"q": parse_qs(parsed.query).get("q", [""])[0], "results": []}
        else:
            status = 404
            payload = {"detail": "not found"}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def _serve(fail_paths: set[str] | None = None) -> Iterator[tuple[str, Any]]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.fail_paths = set(fail_paths or set())  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_summarize_counts_percentiles_and_errors() -> None:
    samples = [
        loadtest.Sample(200, 10.0),
        loadtest.Sample(200, 20.0),
        loadtest.Sample(500, 30.0),
        loadtest.Sample(0, 40.0, "TimeoutError: timed out"),
    ]
    report = loadtest.summarize(samples, 2.0)

    assert report["requests"] == 4
    assert report["ok"] == 2
    assert report["errors"] == 2
    assert report["errorRate"] == 0.5
    assert report["rps"] == 2.0
    assert report["statuses"] == {"0": 1, "200": 2, "500": 1}
    latency = report["latencyMs"]
    assert latency["min"] == 10.0
    assert latency["mean"] == 25.0
    assert latency["p50"] == 20.0
    assert latency["p90"] == 40.0
    assert latency["p95"] == 40.0
    assert latency["p99"] == 40.0
    assert latency["max"] == 40.0
    assert {"error": "TimeoutError: timed out", "count": 1} in report["errorSamples"]

    empty = loadtest.summarize([], 0.0)
    assert empty["requests"] == 0
    assert empty["errorRate"] == 0.0
    assert empty["latencyMs"]["p95"] == 0.0


def test_percentile_nearest_rank_and_bounds() -> None:
    values = [float(n) for n in range(1, 101)]
    assert loadtest.percentile(values, 50) == 50.0
    assert loadtest.percentile(values, 95) == 95.0
    assert loadtest.percentile(values, 99) == 99.0
    assert loadtest.percentile(values, 100) == 100.0
    assert loadtest.percentile([7.0], 95) == 7.0
    assert loadtest.percentile([], 95) == 0.0


def test_run_load_mixed_hits_all_endpoints_without_errors() -> None:
    _Handler.seen = []
    with _serve() as (base, server):
        report = loadtest.run_load(
            base,
            scenario="mixed",
            duration=0.4,
            concurrency=3,
            timeout=2.0,
            warmup=0.05,
        )

    assert report["scenario"] == "mixed"
    assert report["concurrency"] == 3
    assert report["requests"] > 0
    assert report["errors"] == 0
    assert report["ok"] == report["requests"]
    assert report["statuses"] == {"200": report["requests"]}
    assert report["rps"] > 0
    assert 0.3 <= report["elapsedSeconds"] < 5.0
    assert report["startedAt"].endswith("Z")

    seen_paths = {urlsplit(path).path for path in _Handler.seen}
    assert {"/api/health", "/api/rules", "/api/search"} <= seen_paths
    search_queries = [
        parse_qs(urlsplit(path).query).get("q", [""])[0]
        for path in _Handler.seen
        if urlsplit(path).path == "/api/search"
    ]
    assert "奖学金" in search_queries


def test_thresholds_pass_and_violations() -> None:
    good: dict[str, Any] = {
        "errorRate": 0.0,
        "errors": 0,
        "latencyMs": {"p95": 120.0},
        "rps": 50.0,
    }
    assert (
        loadtest.check_thresholds(good, max_error_rate=0.01, max_p95_ms=1500, min_rps=10) == []
    )

    bad: dict[str, Any] = {
        "errorRate": 0.2,
        "errors": 4,
        "latencyMs": {"p95": 2000.0},
        "rps": 5.0,
    }
    violations = loadtest.check_thresholds(
        bad, max_error_rate=0.01, max_p95_ms=1500, min_rps=10
    )
    assert len(violations) == 3
    assert any("错误率" in item for item in violations)
    assert any("P95" in item for item in violations)
    assert any("吞吐" in item for item in violations)


def test_server_errors_counted_and_fail_thresholds() -> None:
    with _serve(fail_paths={"/api/search"}) as (base, _server):
        report = loadtest.run_load(
            base, scenario="search", duration=0.25, concurrency=2, timeout=2.0
        )
        violations = loadtest.check_thresholds(
            report, max_error_rate=0.01, max_p95_ms=1500, min_rps=0.0
        )

    assert report["requests"] > 0
    assert report["ok"] == 0
    assert report["errors"] == report["requests"]
    assert report["errorRate"] == 1.0
    assert report["statuses"] == {"500": report["requests"]}
    assert any("错误率" in item for item in violations)


def test_cli_json_output_and_exit_codes(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    with _serve() as (base, _server):
        output = tmp_path / "reports" / "loadtest.json"
        code = loadtest.main(
            [
                "--base-url",
                base,
                "--scenario",
                "health",
                "--duration",
                "0.2",
                "--concurrency",
                "1",
                "--max-p95-ms",
                "5000",
                "--max-error-rate",
                "0",
                "--min-rps",
                "0",
                "--output",
                str(output),
                "--json",
            ]
        )
        assert code == 0
        stdout = capsys.readouterr().out
        report = json.loads(stdout)
        assert report["passed"] is True
        assert report["violations"] == []
        assert report["thresholds"]["maxP95Ms"] == 5000.0
        assert report["requests"] > 0
        saved = json.loads(output.read_text(encoding="utf-8"))
        assert saved["requests"] == report["requests"]

        failed_code = loadtest.main(
            [
                "--base-url",
                base,
                "--scenario",
                "health",
                "--duration",
                "0.2",
                "--concurrency",
                "1",
                "--min-rps",
                "1000000000",
            ]
        )
        assert failed_code == 1
        assert "未达标" in capsys.readouterr().out


def test_cli_rejects_invalid_arguments(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        loadtest.main(["--duration", "-1"])
    assert exc.value.code == 2
    assert "duration" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc2:
        loadtest.main(["--max-error-rate", "2"])
    assert exc2.value.code == 2


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"scenario": "nope"}, "未知场景"),
        ({"duration": 0}, "duration"),
        ({"concurrency": 0}, "concurrency"),
        ({"base_url": "ftp://example.com"}, "非法的 base URL"),
    ],
)
def test_run_load_rejects_bad_options(kwargs: dict[str, Any], message: str) -> None:
    options: dict[str, Any] = {
        "scenario": "health",
        "duration": 0.2,
        "concurrency": 1,
    }
    options.update(kwargs)
    base_url = options.pop("base_url", "http://127.0.0.1:9")
    with pytest.raises(ValueError, match=message):
        loadtest.run_load(str(base_url), **options)
