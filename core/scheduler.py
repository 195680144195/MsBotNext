"""定时任务框架 — 零外部依赖的纯 asyncio 调度器，支持间隔/每日/Cron/一次性任务并与插件生命周期绑定。"""

from __future__ import annotations

import asyncio
import calendar
import inspect
import logging
import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

logger = logging.getLogger("msbot.scheduler")


# ---------------------------------------------------------------------------
# 标准 5 字段 Cron 表达式解析（分 时 日 月 周，0/7 均表示周日）
# ---------------------------------------------------------------------------


def _parse_cron_field(expr: str, min_val: int, max_val: int, *, is_dow: bool = False) -> set[int]:
    result: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"空 Cron 字段项: {expr!r}")

        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"无效 Cron 步长: {part!r}")
            step = int(step_str)
        else:
            base = part

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            if not (s_str.isdigit() and e_str.isdigit()):
                raise ValueError(f"无效 Cron 范围: {part!r}")
            start, end = int(s_str), int(e_str)
        elif base.isdigit():
            val = int(base)
            start = val
            end = max_val if "/" in part else val
        else:
            raise ValueError(f"无效 Cron 字段: {part!r}")

        upper_bound = 7 if is_dow else max_val
        if start < min_val or end > upper_bound or start > end:
            raise ValueError(f"Cron 数值越界 ({min_val}-{upper_bound}): {part!r}")

        for v in range(start, end + 1, step):
            result.add(0 if (is_dow and v == 7) else v)

    if not result:
        raise ValueError(f"Cron 字段未匹配任何值: {expr!r}")
    return result


class CronExpression:
    """标准 5 字段 Cron 表达式：minute(0-59) hour(0-23) dom(1-31) month(1-12) dow(0-6, 0=周日)。"""

    def __init__(self, expr: str) -> None:
        self.expr = " ".join(expr.strip().split())
        parts = self.expr.split()
        if len(parts) != 5:
            raise ValueError(f"Cron 表达式必须包含 5 个字段 (分 时 日 月 周): {expr!r}")
        self.minutes = _parse_cron_field(parts[0], 0, 59)
        self.hours = _parse_cron_field(parts[1], 0, 23)
        self.days = _parse_cron_field(parts[2], 1, 31)
        self.months = _parse_cron_field(parts[3], 1, 12)
        self.dows = _parse_cron_field(parts[4], 0, 6, is_dow=True)
        self._dom_any = parts[2] == "*"
        self._dow_any = parts[4] == "*"

    def _day_matches(self, dt: datetime) -> bool:
        cron_dow = (dt.weekday() + 1) % 7  # Python Mon=0..Sun=6 -> Cron Sun=0,Mon=1..Sat=6
        dom_ok = dt.day in self.days
        dow_ok = cron_dow in self.dows
        if self._dom_any and self._dow_any:
            return True
        if self._dom_any:
            return dow_ok
        if self._dow_any:
            return dom_ok
        # 标准 Vixie cron 语义：dom 和 dow 同时指定时取并集
        return dom_ok or dow_ok

    def next_run(self, after: datetime) -> datetime:
        """计算严格晚于 after 的下一次触发时间（精确到分钟）。"""
        dt = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit_year = dt.year + 5

        while dt.year <= limit_year:
            if dt.month not in self.months:
                next_month = dt.month + 1
                next_year = dt.year + (1 if next_month > 12 else 0)
                dt = dt.replace(year=next_year, month=(1 if next_month > 12 else next_month), day=1, hour=0, minute=0)
                continue

            if not self._day_matches(dt):
                dt = (dt + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if dt.hour not in self.hours:
                dt = (dt + timedelta(hours=1)).replace(minute=0)
                continue

            if dt.minute not in self.minutes:
                dt = dt + timedelta(minutes=1)
                continue

            return dt

        raise ValueError(f"Cron 表达式在 5 年内无匹配时间: {self.expr!r}")


# ---------------------------------------------------------------------------
# ScheduledJob
# ---------------------------------------------------------------------------


@dataclass
class ScheduledJob:
    """单个定时任务描述与运行状态。"""

    job_id: str
    owner: str
    name: str
    kind: str  # "interval" | "daily" | "cron" | "once"
    spec: str
    callback: Callable[[], Any] = field(repr=False)
    paused: bool = False
    run_count: int = 0
    error_count: int = 0
    max_runs: Optional[int] = None
    last_run: Optional[datetime] = None
    next_run: Optional[datetime] = None
    last_error: str = ""

    # 内部调度参数
    _interval_seconds: float = field(default=0.0, repr=False)
    _jitter: float = field(default=0.0, repr=False)
    _run_immediately: bool = field(default=False, repr=False)
    _daily_hms: tuple[int, int, int] = field(default=(0, 0, 0), repr=False)
    _cron: Optional[CronExpression] = field(default=None, repr=False)
    _once_at: Optional[datetime] = field(default=None, repr=False)
    _task: Optional[asyncio.Task[Any]] = field(default=None, repr=False)


def _parse_daily_time(time_str: str) -> tuple[int, int, int]:
    parts = time_str.strip().split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        raise ValueError(f"每日时间格式必须为 HH:MM 或 HH:MM:SS: {time_str!r}")
    h = int(parts[0])
    m = int(parts[1])
    s = int(parts[2]) if len(parts) == 3 else 0
    if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59):
        raise ValueError(f"每日时间越界: {time_str!r}")
    return h, m, s


# ---------------------------------------------------------------------------
# TaskScheduler
# ---------------------------------------------------------------------------


class TaskScheduler:
    """框架级异步定时任务调度器（支持按插件 owner 自动清理，防重入，异常隔离）。"""

    def __init__(self) -> None:
        self._jobs: dict[str, ScheduledJob] = {}
        self._running = False
        self._executing: set[str] = set()  # 正在执行回调的 job_id（防重入）

    @property
    def running(self) -> bool:
        return self._running

    async def start(self) -> None:
        """启动调度器并为所有已注册任务创建调度协程。"""
        if self._running:
            return
        self._running = True
        for job in list(self._jobs.values()):
            self._spawn_job_task(job)
        logger.info("定时任务调度器已启动 (%d 个任务)", len(self._jobs))

    async def stop(self) -> None:
        """停止调度器并安全回收所有调度协程。"""
        self._running = False
        tasks: list[asyncio.Task[Any]] = []
        for job in self._jobs.values():
            if job._task is not None and not job._task.done():
                job._task.cancel()
                tasks.append(job._task)
            job._task = None
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._executing.clear()
        logger.info("定时任务调度器已停止")

    # === 注册任务 ===

    def _register_job(self, job: ScheduledJob) -> ScheduledJob:
        if job.job_id in self._jobs:
            self.remove_job(job.job_id)
        self._jobs[job.job_id] = job
        if self._running:
            self._spawn_job_task(job)
        logger.debug("注册定时任务: %s (%s, %s, owner=%s)", job.job_id, job.kind, job.spec, job.owner)
        return job

    def add_interval(
        self,
        callback: Callable[[], Any],
        seconds: float,
        *,
        job_id: Optional[str] = None,
        owner: str = "core",
        name: str = "",
        run_immediately: bool = False,
        jitter: float = 0.0,
        max_runs: Optional[int] = None,
    ) -> ScheduledJob:
        """添加固定间隔任务（支持首次立即执行、随机抖动防风控与最大次数）。"""
        sec = float(seconds)
        if sec <= 0:
            raise ValueError("interval seconds 必须大于 0")
        jid = job_id or f"{owner}:interval:{uuid.uuid4().hex[:8]}"
        job = ScheduledJob(
            job_id=jid,
            owner=owner,
            name=name or getattr(callback, "__name__", jid),
            kind="interval",
            spec=f"every {sec:g}s" + (f" (±{jitter:g}s)" if jitter > 0 else ""),
            callback=callback,
            max_runs=max_runs,
            _interval_seconds=sec,
            _jitter=max(0.0, float(jitter)),
            _run_immediately=run_immediately,
        )
        return self._register_job(job)

    def add_daily(
        self,
        callback: Callable[[], Any],
        time_str: str,
        *,
        job_id: Optional[str] = None,
        owner: str = "core",
        name: str = "",
    ) -> ScheduledJob:
        """添加每日定时任务（本地时间 HH:MM 或 HH:MM:SS）。"""
        hms = _parse_daily_time(time_str)
        jid = job_id or f"{owner}:daily:{uuid.uuid4().hex[:8]}"
        spec = f"daily {hms[0]:02d}:{hms[1]:02d}:{hms[2]:02d}"
        job = ScheduledJob(
            job_id=jid,
            owner=owner,
            name=name or getattr(callback, "__name__", jid),
            kind="daily",
            spec=spec,
            callback=callback,
            _daily_hms=hms,
        )
        return self._register_job(job)

    def add_cron(
        self,
        callback: Callable[[], Any],
        expr: str,
        *,
        job_id: Optional[str] = None,
        owner: str = "core",
        name: str = "",
    ) -> ScheduledJob:
        """添加标准 5 字段 Cron 定时任务（分 时 日 月 周）。"""
        cron = CronExpression(expr)
        jid = job_id or f"{owner}:cron:{uuid.uuid4().hex[:8]}"
        job = ScheduledJob(
            job_id=jid,
            owner=owner,
            name=name or getattr(callback, "__name__", jid),
            kind="cron",
            spec=f"cron({cron.expr})",
            callback=callback,
            _cron=cron,
        )
        return self._register_job(job)

    def add_once(
        self,
        callback: Callable[[], Any],
        *,
        delay_seconds: Optional[float] = None,
        run_at: Optional[datetime] = None,
        job_id: Optional[str] = None,
        owner: str = "core",
        name: str = "",
    ) -> ScheduledJob:
        """添加一次性定时任务（指定延迟秒数或目标 datetime）。"""
        if delay_seconds is None and run_at is None:
            raise ValueError("add_once 必须指定 delay_seconds 或 run_at")
        target = run_at if run_at is not None else datetime.now() + timedelta(seconds=max(0.0, float(delay_seconds or 0.0)))
        jid = job_id or f"{owner}:once:{uuid.uuid4().hex[:8]}"
        job = ScheduledJob(
            job_id=jid,
            owner=owner,
            name=name or getattr(callback, "__name__", jid),
            kind="once",
            spec=f"once @{target.strftime('%Y-%m-%d %H:%M:%S')}",
            callback=callback,
            max_runs=1,
            _once_at=target,
        )
        return self._register_job(job)

    # === 管理与查询 ===

    def remove_job(self, job_id: str) -> bool:
        job = self._jobs.pop(job_id, None)
        if job is None:
            return False
        if job._task is not None and not job._task.done():
            job._task.cancel()
        job._task = None
        return True

    def remove_by_owner(self, owner: str) -> int:
        """移除指定插件/模块的全部定时任务。"""
        ids = [jid for jid, job in self._jobs.items() if job.owner == owner]
        for jid in ids:
            self.remove_job(jid)
        if ids:
            logger.info("已清理 %s 的 %d 个定时任务", owner, len(ids))
        return len(ids)

    def pause_job(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        job.paused = True
        return True

    def resume_job(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        job.paused = False
        return True

    def get_job(self, job_id: str) -> Optional[ScheduledJob]:
        return self._jobs.get(job_id)

    def list_jobs(self, owner: Optional[str] = None) -> list[ScheduledJob]:
        jobs = list(self._jobs.values())
        if owner is not None:
            return [j for j in jobs if j.owner == owner]
        return jobs

    async def run_now(self, job_id: str) -> bool:
        """立即手动触发一次指定任务。"""
        job = self._jobs.get(job_id)
        if job is None:
            return False
        await self._execute_job(job)
        return True

    # === 内部调度执行 ===

    def _spawn_job_task(self, job: ScheduledJob) -> None:
        if job._task is not None and not job._task.done():
            return
        job._task = asyncio.create_task(
            self._job_loop(job), name=f"sched:{job.job_id}"
        )

    def _compute_next_delay(self, job: ScheduledJob, *, first: bool) -> Optional[float]:
        now = datetime.now()
        if job.kind == "interval":
            if first and job._run_immediately:
                job.next_run = now
                return 0.0
            delay = job._interval_seconds
            if job._jitter > 0:
                delay = max(0.05, delay + random.uniform(-job._jitter, job._jitter))
            job.next_run = now + timedelta(seconds=delay)
            return delay

        if job.kind == "daily":
            h, m, s = job._daily_hms
            target = now.replace(hour=h, minute=m, second=s, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            job.next_run = target
            return max(0.0, (target - now).total_seconds())

        if job.kind == "cron" and job._cron is not None:
            target = job._cron.next_run(now)
            job.next_run = target
            return max(0.0, (target - now).total_seconds())

        if job.kind == "once":
            if not first or job._once_at is None:
                job.next_run = None
                return None
            job.next_run = job._once_at
            return max(0.0, (job._once_at - now).total_seconds())

        return None

    async def _job_loop(self, job: ScheduledJob) -> None:
        first = True
        try:
            while self._running and job.job_id in self._jobs:
                delay = self._compute_next_delay(job, first=first)
                first = False
                if delay is None:
                    break
                if delay > 0:
                    await asyncio.sleep(delay)

                if not self._running or job.job_id not in self._jobs:
                    break

                if not job.paused:
                    await self._execute_job(job)

                if job.max_runs is not None and job.run_count >= job.max_runs:
                    self._jobs.pop(job.job_id, None)
                    break
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("定时任务调度循环异常: %s", job.job_id)

    async def _execute_job(self, job: ScheduledJob) -> None:
        if job.job_id in self._executing:
            logger.warning("定时任务 %s 上一轮尚未完成，跳过本次重叠触发", job.job_id)
            return

        self._executing.add(job.job_id)
        try:
            job.last_run = datetime.now()
            if inspect.iscoroutinefunction(job.callback):
                await job.callback()
            else:
                res = await asyncio.to_thread(job.callback)
                if inspect.isawaitable(res):
                    await res
            job.run_count += 1
            job.last_error = ""
        except asyncio.CancelledError:
            raise
        except Exception as e:
            job.error_count += 1
            job.last_error = f"{type(e).__name__}: {e}"
            logger.exception("定时任务执行异常: %s (%s)", job.job_id, job.owner)
        finally:
            self._executing.discard(job.job_id)
