"""独立任务 worker 进程（T3.3）。

把异步任务执行从 API 进程剥离：API 侧设置 `CAMPUS_INPROCESS_JOBS=0` 后只负责入队，
worker 轮询 `jobs` 表，用条件 UPDATE 原子认领 pending 任务并执行；启动时接管上次
中断的任务（running/pending 续跑，知识库运维记录标失败）。

启动（在 campus-kb/ 下）：
  uv run python -m api.worker
  uv run python -m api.worker --once          # 恢复后把当前 pending 任务跑完即退出
  uv run python -m api.worker --poll-interval 2
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

# checker.py 与 api/ 同级，保证任意 cwd 启动都能导入
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import checker  # noqa: E402
from . import db as db_store, jobs as jobs_store, telemetry  # noqa: E402

logger = logging.getLogger(__name__)
DEFAULT_POLL_INTERVAL = 1.0


def load_rules() -> list[dict[str, Any]]:
    """加载规范规则集（与 API 的 EngineDep 同源，只取 rules 列表）。"""
    rules, _skipped = checker.load_rules()
    return rules


async def _wait(stop: asyncio.Event | None, seconds: float) -> None:
    """等待轮询间隔；有 stop 事件时提前唤醒。"""
    if stop is None:
        await asyncio.sleep(seconds)
        return
    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def run_worker(
    *,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    once: bool = False,
    rules: list[dict[str, Any]] | None = None,
    settings: Any = None,
    stop: asyncio.Event | None = None,
    max_idle_cycles: int | None = None,
) -> list[str]:
    """worker 主循环：启动先恢复中断任务，再轮询认领 pending 任务。

    返回本次由轮询认领执行的 jobId 列表（启动恢复直接续跑的任务不在其中）。
    `once=True` 在队列清空后退出；`max_idle_cycles` 供测试限制空转轮数。
    """
    rs = rules if rules is not None else load_rules()
    telemetry.configure_logging()
    db_store.init_db()
    telemetry.log_event(
        logger, logging.INFO, "worker.startup", pollInterval=poll_interval, once=once
    )
    # 只接管 running 中断任务（与知识库残留记录）；pending 由下面轮询原子认领
    await jobs_store.recover_unfinished_jobs(rs, settings=settings, include_pending=False)

    executed: list[str] = []
    idle_cycles = 0
    while not (stop is not None and stop.is_set()):
        job_id = await jobs_store.process_next_job(rs, settings=settings)
        if job_id is not None:
            executed.append(job_id)
            idle_cycles = 0
            telemetry.log_event(logger, logging.INFO, "worker.job.done", jobId=job_id)
            continue
        if once:
            break
        idle_cycles += 1
        if max_idle_cycles is not None and idle_cycles >= max_idle_cycles:
            break
        await _wait(stop, poll_interval)

    telemetry.log_event(logger, logging.INFO, "worker.stopped", executed=len(executed))
    return executed


def run_forever(
    *, poll_interval: float = DEFAULT_POLL_INTERVAL, once: bool = False, settings: Any = None
) -> list[str]:
    """同步入口：跑事件循环并处理 Ctrl+C / SIGTERM 优雅退出。"""

    async def _main() -> list[str]:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, stop.set)
        return await run_worker(
            poll_interval=poll_interval, once=once, settings=settings, stop=stop
        )

    return asyncio.run(_main())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="独立任务 worker（轮询 jobs 表执行异步任务）")
    parser.add_argument("--once", action="store_true", help="恢复后把当前 pending 任务跑完即退出")
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL,
        help="空闲轮询间隔秒，默认 1",
    )
    args = parser.parse_args(argv)
    if args.poll_interval <= 0:
        parser.error("--poll-interval 必须大于 0")
    try:
        run_forever(poll_interval=args.poll_interval, once=args.once)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
