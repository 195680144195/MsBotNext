"""Bot 生命周期管理 — 核心组装根（集成定时任务框架、角色查询、指数退避重连、并发限流与配置热重载）。"""

from __future__ import annotations

import asyncio
import logging
import random
import signal
import time
from pathlib import Path
from typing import Any, Optional

from core.config import BotConfig
from core.context import MessageContext, SourceType
from core.events import EventBus
from core.plugin import PluginManager
from core.protocol import ProtocolAdapter
from core.registry import CommandRegistry
from core.roles import RoleChecker
from core.router import Router
from core.scheduler import TaskScheduler

logger = logging.getLogger("msbot")

_NAME_FAIL_TTL = 300.0        # 群名/用户名查询失败负缓存 5 分钟
_MAX_RECONNECT_DELAY = 60.0   # 指数退避最大重连间隔（秒）


class BotState:
    """Bot 生命周期状态常量。"""

    CREATED = "created"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"


class Bot:
    """MsbotNext 核心 Bot 类。

    多协议架构由启动时注入 ProtocolAdapter 决定（裁剪无用的运行时热切协议），
    内置 EventBus、Router、RoleChecker、TaskScheduler 与 PluginManager。
    """

    def __init__(
        self,
        *,
        protocol: Optional[ProtocolAdapter] = None,
        plugin_dir: Path = Path("plugins"),
        config: Optional[BotConfig] = None,
        config_dir: Path = Path("config"),
        data_dir: Path = Path("data"),
        reconnect_delay: float = 5.0,
        max_reconnect_attempts: int = 0,
    ) -> None:
        self._config = config or BotConfig()
        self._default_reconnect_delay = reconnect_delay
        self._max_reconnect = max_reconnect_attempts
        self._state = BotState.CREATED

        # 协议（启动前注入）
        self._protocol: Optional[ProtocolAdapter] = protocol
        self._protocol_task: Optional[asyncio.Task[Any]] = None

        # 核心组件
        self._event_bus = EventBus()
        self._router = Router()
        self._roles = RoleChecker(self._config, lambda: self._protocol)
        self._command_registry = CommandRegistry()
        self._scheduler = TaskScheduler()

        # 延迟到 start() 绑定当前事件循环（兼容 Python 3.9）
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._stop_future: Optional[asyncio.Future[None]] = None
        self._msg_semaphore: Optional[asyncio.Semaphore] = None
        self._builtins_registered = False

        # 运行指标
        self._started_at: float = 0.0
        self._stats: dict[str, int] = {
            "events_total": 0,
            "messages_total": 0,
            "errors_total": 0,
        }

        # 缓存（有上限 + 失败负缓存）
        self._group_name_cache: dict[str, str] = {}
        self._group_name_fetching: dict[str, bool] = {}
        self._group_name_fail_until: dict[str, float] = {}
        self._user_name_cache: dict[str, str] = {}
        self._user_name_fetching: dict[str, bool] = {}
        self._user_name_fail_until: dict[str, float] = {}
        self._cache_max_size = 1000

        def _context_factory() -> dict[str, Any]:
            return {
                "protocol": self._protocol,
                "event_bus": self._event_bus,
                "config": self._config,
                "bot": self,
                "roles": self._roles,
                "scheduler": self._scheduler,
                "command_registry": self._command_registry,
                "group_name_cache": self._group_name_cache,
            }

        self._plugin_manager = PluginManager(
            plugin_dir=plugin_dir,
            router=self._router,
            context_factory=_context_factory,
            config_dir=config_dir,
            data_dir=data_dir,
        )

        # 内部状态
        self._running = False
        self._reconnect_count = 0
        self._tasks: set[asyncio.Task[Any]] = set()

        for evt in ("message", "notice", "request"):
            self._event_bus.subscribe(evt, self._log_message)

    # === 属性 ===

    @property
    def state(self) -> str:
        return self._state

    @property
    def event_bus(self) -> EventBus:
        return self._event_bus

    @property
    def router(self) -> Router:
        return self._router

    @property
    def protocol(self) -> Optional[ProtocolAdapter]:
        return self._protocol

    @property
    def plugin_manager(self) -> PluginManager:
        return self._plugin_manager

    @property
    def config(self) -> BotConfig:
        return self._config

    @property
    def roles(self) -> RoleChecker:
        return self._roles

    @property
    def scheduler(self) -> TaskScheduler:
        return self._scheduler

    @property
    def command_registry(self) -> CommandRegistry:
        return self._command_registry

    @property
    def stats(self) -> dict[str, Any]:
        uptime = max(0.0, time.monotonic() - self._started_at) if self._started_at else 0.0
        return {
            **self._stats,
            "uptime_seconds": int(uptime),
            "active_tasks": len(self._tasks),
            "scheduled_jobs": len(self._scheduler.list_jobs()),
            "loaded_plugins": len(self._plugin_manager.instances),
        }

    @property
    def _base_reconnect_delay(self) -> float:
        val = getattr(self._config, "reconnect_delay", 0.0)
        return float(val) if val and val > 0 else self._default_reconnect_delay

    def _compute_backoff_delay(self, attempt: int) -> float:
        """指数退避重连延迟（base * 2^(attempt-1)，上限 60s，带 ±10% 随机抖动）。"""
        base = self._base_reconnect_delay
        raw = min(_MAX_RECONNECT_DELAY, base * (2 ** min(max(0, attempt - 1), 5)))
        jitter = raw * 0.1
        return max(0.2, raw + random.uniform(-jitter, jitter))

    # === 配置热重载 ===

    async def reload_configs(self) -> dict[str, Any]:
        """热重载主配置 bot.json 及全部已加载插件配置。"""
        self._config.reload()
        self._roles.invalidate_cache()
        reloaded_plugins = await self._plugin_manager.reload_all_configs()
        return {
            "bot_config": True,
            "plugins": reloaded_plugins,
        }

    # === 生命周期 ===

    async def start(self) -> None:
        """启动 Bot，按序完成协议连接、插件加载、定时任务调度器启动与消息循环。"""
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._stop_future = None
        self._msg_semaphore = asyncio.Semaphore(max(1, self._config.max_concurrent_messages))
        self._started_at = time.monotonic()
        self._state = BotState.RUNNING
        self._running = True

        logger.info("核心框架加载完成")

        if not self._builtins_registered:
            self._register_builtins()
            self._builtins_registered = True

        if self._protocol:
            await self._connect_protocol()
        else:
            logger.info("未配置协议，跳过")

        logger.info("加载插件...")
        await self._plugin_manager.load_all()

        plugin_count = len(self._plugin_manager.instances)
        if plugin_count == 0:
            logger.warning("未发现任何插件")
        else:
            logger.info("插件加载完成: %d 个", plugin_count)

        # 启动全局定时任务调度器（自动运行插件在 on_load/on_enable 中注册的定时任务）
        await self._scheduler.start()

        await self._event_bus.emit("lifecycle", "started")
        self._setup_signals()
        logger.info("MsbotNext 已就绪，等待消息...")

        try:
            if self._protocol:
                self._protocol_task = asyncio.create_task(
                    self._run_loop(), name="msbot_protocol_loop"
                )
                stop_waiter = asyncio.create_task(
                    self._stop_event.wait(), name="msbot_stop_waiter"
                )
                done, pending = await asyncio.wait(
                    {self._protocol_task, stop_waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    if not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            logger.error("主循环异常退出", exc_info=exc)
            else:
                logger.info("无协议模式，框架保持运行")
                await self._stop_event.wait()
        finally:
            await self.stop()

    async def stop(self) -> None:
        """优雅停止（并发调用协同等待同一关闭流程完成，绝不中途打断卸载）。"""
        if self._state == BotState.STOPPED:
            return
        if self._state == BotState.STOPPING:
            if self._stop_future is not None and not self._stop_future.done():
                await asyncio.shield(self._stop_future)
            return

        loop = asyncio.get_running_loop()
        self._stop_future = loop.create_future()
        logger.info("正在关闭...")
        self._state = BotState.STOPPING
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()

        try:
            # 1. 取消消息循环
            if self._protocol_task and not self._protocol_task.done():
                self._protocol_task.cancel()
                try:
                    await self._protocol_task
                except asyncio.CancelledError:
                    pass
            self._protocol_task = None

            # 2. 停止定时任务调度器
            await self._scheduler.stop()

            # 3. 等待在途消息处理完成，超时则取消并回收
            if self._tasks:
                tasks_snapshot = list(self._tasks)
                logger.info("等待 %d 条消息处理完成...", len(tasks_snapshot))
                _, pending = await asyncio.wait(tasks_snapshot, timeout=5.0)
                if pending:
                    for t in pending:
                        t.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    logger.warning("已取消 %d 条未完成的消息处理", len(pending))

            # 4. 通知停机、卸载全部插件、断开协议
            await self._event_bus.emit("lifecycle", "stopping")
            await self._plugin_manager.unload_all()
            await self._disconnect_protocol()

            self._state = BotState.STOPPED
            await self._event_bus.emit("lifecycle", "stopped")
            logger.info("Bot 已关闭")
        finally:
            if self._stop_future is not None and not self._stop_future.done():
                self._stop_future.set_result(None)

    # === 内置 handler 注册 ===

    def _register_builtins(self) -> None:
        """注册内置 handler 到路由链最前端（群过滤 → # 框架命令）。"""
        from core.commands import FrameworkCommands
        from core.filter import GroupFilter

        self._router.add_handler(GroupFilter(self._config), index=0)
        self._router.add_handler(
            FrameworkCommands(self, self._config, self._roles, self._command_registry),
            index=1,
        )

    # === 协议连接辅助 ===

    async def _connect_protocol(self) -> None:
        if not self._protocol:
            return
        try:
            logger.info("加载协议: %s", self._protocol.display_name)
            await self._protocol.connect()
        except Exception as e:
            logger.error("协议连接失败: %s", e)

    async def _disconnect_protocol(self) -> None:
        if self._protocol:
            try:
                await self._protocol.disconnect()
            except Exception:
                logger.exception("断开协议异常")

    # === 主消息循环 ===

    async def _run_loop(self) -> None:
        """主消息循环 + 指数退避重连 + 并发限流。"""
        while self._running and self._protocol:
            proto = self._protocol

            if proto.connected:
                try:
                    async for ctx in proto.recv():
                        if not self._running:
                            break

                        ctx._protocol = proto
                        ctx._event_bus = self._event_bus

                        task = asyncio.create_task(self._process_message(ctx))
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)

                    if not self._running:
                        break

                    logger.warning("协议连接断开")
                    await self._event_bus.emit("lifecycle", "disconnected")

                except asyncio.CancelledError:
                    logger.info("消息循环已取消")
                    break
                except Exception:
                    logger.exception("消息循环异常")

            if not self._running or not self._protocol:
                break

            # 指数退避自动重连
            self._reconnect_count += 1
            if 0 < self._max_reconnect < self._reconnect_count:
                logger.error("重连次数超过上限 (%d)，停止重连", self._max_reconnect)
                break

            delay = self._compute_backoff_delay(self._reconnect_count)
            logger.info(
                "%.1f 秒后重连 (第 %d 次)...",
                delay,
                self._reconnect_count,
            )
            await self._event_bus.emit("lifecycle", "reconnecting")
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                logger.info("消息循环重连等待被取消")
                break

            if not self._running or not self._protocol:
                break

            try:
                await self._disconnect_protocol()
                if not self._running or not self._protocol:
                    break
                await self._protocol.connect()
                logger.info("重连成功")
                self._reconnect_count = 0
                await self._event_bus.emit("lifecycle", "reconnected")
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("重连失败")

    async def _process_message(self, ctx: MessageContext) -> None:
        """处理单条事件：并发信号量限流 + 按 post_type 触发对应 EventBus 事件 + Router 分发。"""
        self._stats["events_total"] += 1
        if ctx.post_type == "message":
            self._stats["messages_total"] += 1

        event_name = ctx.post_type if ctx.post_type in ("message", "notice", "request") else "message"
        sem = self._msg_semaphore
        try:
            if sem is not None:
                async with sem:
                    await self._event_bus.emit(event_name, ctx)
                    await self._router.process(ctx)
            else:
                await self._event_bus.emit(event_name, ctx)
                await self._router.process(ctx)
        except Exception as exc:
            self._stats["errors_total"] += 1
            logger.exception("消息处理异常")
            await self._event_bus.emit("error", exc, ctx)

    # === 缓存管理 ===

    def _evict_cache(self, cache: dict[str, Any]) -> None:
        while len(cache) > self._cache_max_size:
            cache.pop(next(iter(cache)))

    # === 消息日志 ===

    async def _log_message(self, ctx: MessageContext) -> None:
        if not self._protocol:
            return

        if (
            ctx.source_type == SourceType.GROUP
            and self._config.group_filter_mode != 0
            and not self._config.should_listen(ctx.source_id)
        ):
            return

        if ctx.user_id and ctx.user_name:
            self._user_name_cache[ctx.user_id] = ctx.user_name
            self._evict_cache(self._user_name_cache)

        can_resolve = self._protocol.supports_name_resolution
        now = time.monotonic()

        if ctx.source_type == SourceType.GROUP:
            group_name = self._group_name_cache.get(ctx.source_id, "")
            if group_name:
                source_tag = f"[群:{group_name}({ctx.source_id})]"
            else:
                source_tag = f"[群:{ctx.source_id}]"
                if (
                    can_resolve
                    and ctx.source_id
                    and ctx.source_id not in self._group_name_fetching
                    and now >= self._group_name_fail_until.get(ctx.source_id, 0.0)
                ):
                    task = asyncio.create_task(self._fetch_group_name(ctx.source_id))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
        elif ctx.source_type == SourceType.PRIVATE:
            source_tag = f"[私:{ctx.user_id}]"
        else:
            source_tag = f"[{ctx.source_type.value}]"

        name = ctx.user_name or self._user_name_cache.get(ctx.user_id)
        if (
            not name
            and can_resolve
            and ctx.user_id
            and ctx.user_id not in self._user_name_fetching
            and now >= self._user_name_fail_until.get(ctx.user_id, 0.0)
        ):
            task = asyncio.create_task(self._fetch_user_name(ctx.user_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        name = name or ctx.user_id or "?"

        text = ctx.raw_message or str(ctx.content)
        display_text = self._protocol.format_for_log(
            text, user_names=self._user_name_cache
        )
        logger.info("%s %s: %s", source_tag, name, display_text)

    async def _fetch_group_name(self, group_id: str) -> None:
        proto = self._protocol
        if not proto or not proto.supports_name_resolution:
            return
        self._group_name_fetching[group_id] = True
        try:
            name: Optional[str] = None
            try:
                name = await proto.get_group_name(group_id)
            except NotImplementedError:
                info = await proto.get_group_info(group_id)
                if isinstance(info, dict) and info.get("group_name"):
                    name = str(info["group_name"])

            if name:
                self._group_name_cache[group_id] = name
                self._group_name_fail_until.pop(group_id, None)
                self._evict_cache(self._group_name_cache)
            else:
                self._group_name_fail_until[group_id] = time.monotonic() + _NAME_FAIL_TTL
                self._evict_cache(self._group_name_fail_until)
        except NotImplementedError:
            pass
        except Exception as e:
            self._group_name_fail_until[group_id] = time.monotonic() + _NAME_FAIL_TTL
            self._evict_cache(self._group_name_fail_until)
            logger.debug("获取群名失败 %s: %s", group_id, e)
        finally:
            self._group_name_fetching.pop(group_id, None)

    async def _fetch_user_name(self, user_id: str) -> None:
        proto = self._protocol
        if not proto or not proto.supports_name_resolution:
            return
        self._user_name_fetching[user_id] = True
        try:
            name = await proto.get_user_name(user_id)
            if name:
                self._user_name_cache[user_id] = name
                self._user_name_fail_until.pop(user_id, None)
                self._evict_cache(self._user_name_cache)
            else:
                self._user_name_fail_until[user_id] = time.monotonic() + _NAME_FAIL_TTL
                self._evict_cache(self._user_name_fail_until)
        except NotImplementedError:
            pass
        except Exception as e:
            self._user_name_fail_until[user_id] = time.monotonic() + _NAME_FAIL_TTL
            self._evict_cache(self._user_name_fail_until)
            logger.debug("获取用户名失败 %s: %s", user_id, e)
        finally:
            self._user_name_fetching.pop(user_id, None)

    # === 信号处理 ===

    def _setup_signals(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, self._on_signal)
            logger.debug("信号处理器已注册 (loop)")
        except (NotImplementedError, OSError):
            def _handler(_signum: int, _frame: Any) -> None:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self._on_signal)

            signal.signal(signal.SIGINT, _handler)
            signal.signal(signal.SIGTERM, _handler)
            logger.debug("信号处理器已注册 (signal + call_soon_threadsafe)")

    def _on_signal(self) -> None:
        if self._running and self._stop_event is not None:
            self._stop_event.set()
