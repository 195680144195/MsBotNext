"""插件抽象与插件管理器 — 生命周期、声明式 @command、白/黑名单、角色查询、托管任务与定时任务集成。"""

from __future__ import annotations

import asyncio
import copy
import heapq
import importlib
import importlib.util
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Coroutine, Optional

from core.context import MessageContext
from core.roles import RoleChecker, UserRole
from core.router import MessageHandler
from core.scheduler import ScheduledJob, TaskScheduler

logger = logging.getLogger("msbot.plugin")

_CMD_META_ATTR = "__msbot_command_meta__"


def _deep_merge(defaults: dict[str, Any], loaded: dict[str, Any]) -> dict[str, Any]:
    """递归合并默认配置与用户配置，避免共享可变对象引用。"""
    merged = copy.deepcopy(defaults)
    for k, v in loaded.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


# ---------------------------------------------------------------------------
# 声明式 @command 装饰器（插件未显式声明前缀时默认使用 '/'）
# ---------------------------------------------------------------------------


@dataclass
class DeclaredCommand:
    """插件通过 @command 声明的命令元数据。"""

    name: str                      # 归一化后的完整命令名（默认带 '/' 前缀）
    method_name: str               # 对应的插件方法名
    description: str = ""
    usage: str = ""
    aliases: list[str] = field(default_factory=list)
    role: Optional[str | UserRole] = None  # super_admin / owner / admin / member / None
    group_only: bool = False
    private_only: bool = False


def _apply_prefix(raw_name: str, prefix: str) -> str:
    n = raw_name.strip()
    if not n:
        return ""
    if prefix and not n.startswith(prefix):
        return f"{prefix}{n}"
    return n


def command(
    name: str,
    *,
    aliases: Optional[list[str]] = None,
    description: str = "",
    usage: str = "",
    prefix: str = "/",
    role: Optional[str | UserRole] = None,
    group_only: bool = False,
    private_only: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """声明式插件命令装饰器。

    - 未特别指定 `prefix` 时，默认自动补齐 `/` 前缀（例如 `@command("ping")` 等价于 `/ping`）。
    - 可传入 `prefix=""` 表示无前缀命令，或 `prefix="!"` 等自定义前缀。
    - 可配合 `role="super_admin" | "owner" | "admin" | "member"` 自动完成标准角色校验。
    - 插件也可不使用此装饰器，直接重写 `on_message(ctx)` 自由监听任意消息。
    """
    full_name = _apply_prefix(name, prefix)
    if not full_name:
        raise ValueError("命令名不能为空")
    full_aliases = [_apply_prefix(a, prefix) for a in (aliases or []) if a and a.strip()]

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        meta_list: list[DeclaredCommand] = list(getattr(func, _CMD_META_ATTR, []))
        meta_list.append(
            DeclaredCommand(
                name=full_name,
                method_name=func.__name__,
                description=description,
                usage=usage,
                aliases=full_aliases,
                role=role,
                group_only=group_only,
                private_only=private_only,
            )
        )
        setattr(func, _CMD_META_ATTR, meta_list)
        return func

    return decorator


# ---------------------------------------------------------------------------
# Plugin 基类
# ---------------------------------------------------------------------------


class Plugin(MessageHandler):
    """插件基类。

    生命周期::

        on_load(context) → on_enable() → [运行中] → on_disable() → on_unload()

    子类可任选两种方式监听消息（也可混用）：
    1. 使用 `@command(...)` 声明式指令（默认 `/` 前缀，自动注册、路由与角色校验）
    2. 重写 `on_message(ctx)` 自定义任意消息监听逻辑
    """

    PLUGIN_NAME: str = ""
    PLUGIN_PRIORITY: int = 50
    PLUGIN_DEPENDS: tuple[str, ...] = ()
    PLUGIN_DEFAULTS: dict[str, Any] | None = None

    def __init__(self) -> None:
        self._context: dict[str, Any] = {}
        self._enabled: bool = False
        self._managed_tasks: set[asyncio.Task[Any]] = set()
        self._declared_commands: dict[str, DeclaredCommand] = {}

    # === 属性 ===

    @property
    def name(self) -> str:
        return self.PLUGIN_NAME

    @property
    def display_name(self) -> str:
        return self.name

    @property
    def logger(self) -> logging.Logger:
        return logging.getLogger(self.display_name)

    def register_command(
        self, name: str, description: str = "", usage: str = "", aliases: list[str] | None = None
    ) -> None:
        """手动注册一个命令到全局命令注册表。"""
        registry = self._context.get("command_registry")
        if registry:
            registry.register(self.name, name, description, usage, aliases)

    @property
    def priority(self) -> int:
        return self.PLUGIN_PRIORITY

    @property
    def depends_on(self) -> list[str]:
        return list(self.PLUGIN_DEPENDS)

    @property
    def enabled(self) -> bool:
        return self._enabled

    # === 生命周期 ===

    def _collect_declared_commands(self) -> None:
        """扫描自身 @command 装饰方法并自动注册到 CommandRegistry。"""
        self._declared_commands.clear()
        for cls in reversed(self.__class__.__mro__):
            for attr_val in cls.__dict__.values():
                metas: list[DeclaredCommand] = getattr(attr_val, _CMD_META_ATTR, [])
                for meta in metas:
                    self.register_command(
                        meta.name,
                        description=meta.description,
                        usage=meta.usage,
                        aliases=meta.aliases,
                    )
                    self._declared_commands[meta.name.lower()] = meta
                    for alias in meta.aliases:
                        self._declared_commands[alias.lower()] = meta

    async def on_load(self, context: dict[str, Any]) -> None:
        self._context = context
        self._collect_declared_commands()

    async def on_enable(self) -> None:
        self._enabled = True

    async def on_disable(self) -> None:
        self._enabled = False
        await self.cancel_managed_tasks()
        if self.scheduler is not None:
            self.scheduler.remove_by_owner(self.name)

    async def on_unload(self) -> None:
        await self.cancel_managed_tasks()
        if self.scheduler is not None:
            self.scheduler.remove_by_owner(self.name)

    async def on_config_reload(self, new_config: dict[str, Any]) -> None:
        """配置热重载钩子（由 #reloadconfig 触发）。子类可按需重写以刷新内部状态。"""
        self._context["plugin_config"] = new_config

    # === 托管后台任务 ===

    def create_task(
        self, coro: Coroutine[Any, Any, Any], *, name: Optional[str] = None
    ) -> asyncio.Task[Any]:
        """创建受框架托管的后台任务；插件停用/卸载时自动取消并等待回收。"""
        task = asyncio.create_task(coro, name=name or f"{self.name}_task")
        self._managed_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._managed_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    self.logger.error("插件托管后台任务异常 (%s)", t.get_name(), exc_info=exc)

        task.add_done_callback(_done)
        return task

    async def cancel_managed_tasks(self) -> None:
        """取消并等待回收本插件创建的全部托管后台任务。"""
        tasks = [t for t in list(self._managed_tasks) if not t.done()]
        self._managed_tasks.clear()
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # === 定时任务便捷封装（自动绑定 owner=self.name，停用/卸载时自动清理）===

    def schedule_interval(
        self,
        callback: Callable[[], Any],
        seconds: float,
        *,
        job_id: Optional[str] = None,
        name: str = "",
        run_immediately: bool = False,
        jitter: float = 0.0,
        max_runs: Optional[int] = None,
    ) -> ScheduledJob:
        sched = self.scheduler
        if sched is None:
            raise RuntimeError("TaskScheduler 不可用")
        return sched.add_interval(
            callback,
            seconds,
            job_id=job_id,
            owner=self.name,
            name=name,
            run_immediately=run_immediately,
            jitter=jitter,
            max_runs=max_runs,
        )

    def schedule_daily(
        self,
        callback: Callable[[], Any],
        time_str: str,
        *,
        job_id: Optional[str] = None,
        name: str = "",
    ) -> ScheduledJob:
        sched = self.scheduler
        if sched is None:
            raise RuntimeError("TaskScheduler 不可用")
        return sched.add_daily(
            callback, time_str, job_id=job_id, owner=self.name, name=name
        )

    def schedule_cron(
        self,
        callback: Callable[[], Any],
        expr: str,
        *,
        job_id: Optional[str] = None,
        name: str = "",
    ) -> ScheduledJob:
        sched = self.scheduler
        if sched is None:
            raise RuntimeError("TaskScheduler 不可用")
        return sched.add_cron(
            callback, expr, job_id=job_id, owner=self.name, name=name
        )

    def schedule_once(
        self,
        callback: Callable[[], Any],
        *,
        delay_seconds: Optional[float] = None,
        run_at: Optional[datetime] = None,
        job_id: Optional[str] = None,
        name: str = "",
    ) -> ScheduledJob:
        sched = self.scheduler
        if sched is None:
            raise RuntimeError("TaskScheduler 不可用")
        return sched.add_once(
            callback,
            delay_seconds=delay_seconds,
            run_at=run_at,
            job_id=job_id,
            owner=self.name,
            name=name,
        )

    def remove_job(self, job_id: str) -> bool:
        return self.scheduler.remove_job(job_id) if self.scheduler is not None else False

    def list_jobs(self) -> list[ScheduledJob]:
        return self.scheduler.list_jobs(owner=self.name) if self.scheduler is not None else []

    # === 统一群白名单 / 黑名单辅助（供新插件按需调用，不影响现有插件）===

    def is_group_allowed(self, group_id: str) -> bool:
        """按插件配置检查群白名单/黑名单（同时兼容新字段名与历史驼峰字段名）。

        配置键优先级：
        - 黑名单：`group_blacklist` / `groupBlacklist`（命中即拒绝）
        - 触发模式：`group_trigger_mode` / `groupTriggerMode`（1=跟随主程序, 2=仅白名单群, 3=全部群聊）
        - 白名单：`group_whitelist` / `groupList`
        """
        gid = str(group_id)
        cfg = self.plugin_config

        raw_bl = cfg.get("group_blacklist")
        if raw_bl is None:
            raw_bl = cfg.get("groupBlacklist", [])
        blacklist = [str(g) for g in (raw_bl or [])]
        if blacklist and gid in blacklist:
            return False

        mode = cfg.get("group_trigger_mode")
        if mode is None:
            mode = cfg.get("groupTriggerMode", 1)
        if mode == 2:
            raw_wl = cfg.get("group_whitelist")
            if raw_wl is None:
                raw_wl = cfg.get("groupList", [])
            whitelist = [str(g) for g in (raw_wl or [])]
            if whitelist and gid not in whitelist:
                return False
        return True

    # === 标准身份角色查询接口（超级管理员 / 群主 / 群管理员 / 群成员）===

    def _get_role_checker(self) -> Optional[RoleChecker]:
        checker = self._context.get("roles")
        if isinstance(checker, RoleChecker):
            return checker
        if self.config is not None:
            return RoleChecker(self.config, lambda: self.protocol)
        return None

    def is_super_admin(self, user_id: str) -> bool:
        checker = self._get_role_checker()
        if checker is not None:
            return checker.is_super_admin(user_id)
        if self.config is not None and hasattr(self.config, "is_super_admin"):
            return bool(self.config.is_super_admin(str(user_id)))
        return False

    async def get_group_role(self, ctx: MessageContext) -> UserRole:
        checker = self._get_role_checker()
        if checker is not None:
            return await checker.get_group_role(ctx)
        return UserRole.GROUP_MEMBER

    async def get_user_role(self, ctx: MessageContext) -> UserRole:
        checker = self._get_role_checker()
        if checker is not None:
            return await checker.get_role(ctx)
        return UserRole.GROUP_MEMBER

    async def is_group_owner(
        self, ctx: MessageContext, *, include_super_admin: bool = False
    ) -> bool:
        checker = self._get_role_checker()
        if checker is not None:
            return await checker.is_group_owner(ctx, include_super_admin=include_super_admin)
        return False

    async def is_group_admin(
        self, ctx: MessageContext, *, include_super_admin: bool = True
    ) -> bool:
        checker = self._get_role_checker()
        if checker is not None:
            return await checker.is_group_admin(ctx, include_super_admin=include_super_admin)
        return False

    async def is_group_member(self, ctx: MessageContext) -> bool:
        checker = self._get_role_checker()
        if checker is not None:
            return await checker.is_group_member(ctx)
        return bool(ctx.is_group and ctx.user_id)

    # === MessageHandler ===

    async def _dispatch_declared_command(self, ctx: MessageContext) -> bool:
        if not self._declared_commands or ctx.post_type != "message":
            return False
        raw = (ctx.raw_message or "").strip()
        if not raw:
            return False

        parts = raw.split(maxsplit=1)
        cmd_key = parts[0].lower()
        args = parts[1].strip() if len(parts) > 1 else ""

        meta = self._declared_commands.get(cmd_key)
        if meta is None:
            return False

        if meta.group_only and not ctx.is_group:
            await ctx.reply("⚠ 此命令仅限群聊使用")
            return True
        if meta.private_only and not ctx.is_private:
            await ctx.reply("⚠ 此命令仅限私聊使用")
            return True

        if meta.role is not None:
            checker = self._get_role_checker()
            allowed = await checker.has_role(ctx, meta.role) if checker else False
            if not allowed:
                await ctx.reply("❌ 权限不足")
                return True

        method = getattr(self, meta.method_name, None)
        if method is None:
            return False

        try:
            result = await method(ctx, args)
            return True if result is None else bool(result)
        except Exception as e:
            self.logger.exception("执行声明式命令失败: %s", meta.name)
            await ctx.reply(f"❌ 命令执行失败: {type(e).__name__}: {e}")
            return True

    async def handle(self, ctx: MessageContext) -> bool:
        if not self._enabled:
            return False

        ctx_copy = copy.copy(ctx)
        ctx_copy.content = dict(ctx.content)
        ctx_copy._sender = self.display_name

        if await self._dispatch_declared_command(ctx_copy):
            return True
        return await self.on_message(ctx_copy)

    async def on_message(self, ctx: MessageContext) -> bool:
        """默认不消费消息；插件可按需重写自定义监听逻辑或改用 @command 装饰器。"""
        return False

    # === 便捷属性 ===

    @property
    def protocol(self) -> Any:
        bot = self._context.get("bot")
        if bot is not None and hasattr(bot, "protocol"):
            return bot.protocol
        return self._context.get("protocol")

    @property
    def event_bus(self) -> Any:
        return self._context.get("event_bus")

    @property
    def config(self) -> Any:
        return self._context.get("config")

    @property
    def plugin_config(self) -> dict[str, Any]:
        return self._context.get("plugin_config", {})

    @property
    def data_dir(self) -> Path:
        return self._context.get("data_dir", Path("data") / self.name)

    @property
    def bot(self) -> Any:
        return self._context.get("bot")

    @property
    def roles(self) -> Optional[RoleChecker]:
        return self._get_role_checker()

    @property
    def scheduler(self) -> Optional[TaskScheduler]:
        sched = self._context.get("scheduler")
        return sched if isinstance(sched, TaskScheduler) else None


# ---------------------------------------------------------------------------
# PluginInfo
# ---------------------------------------------------------------------------


@dataclass
class PluginInfo:
    """插件元信息（扫描阶段产出）。"""

    name: str
    module_path: Path
    plugin_class: type[Plugin]
    priority: int = 50
    depends_on: list[str] = field(default_factory=list)
    module: Any = None


# ---------------------------------------------------------------------------
# PluginManager
# ---------------------------------------------------------------------------


class PluginManager:
    """插件管理器：扫描、拓扑/优先级排序、加载/卸载/热重载、配置热重载。"""

    def __init__(
        self,
        plugin_dir: Path,
        router: Any,
        context_factory: Callable[[], dict[str, Any]],
        config_dir: Path = Path("config"),
        data_dir: Path = Path("data"),
    ) -> None:
        self._plugin_dir = plugin_dir
        self._router = router
        self._context_factory = context_factory
        self._config_dir = config_dir
        self._data_dir = data_dir
        self._plugins: dict[str, PluginInfo] = {}
        self._instances: dict[str, Plugin] = {}

    @property
    def plugins(self) -> dict[str, PluginInfo]:
        return dict(self._plugins)

    @property
    def instances(self) -> dict[str, Plugin]:
        return dict(self._instances)

    # === 插件配置 ===

    def _load_plugin_config(self, instance: Plugin) -> dict[str, Any]:
        """加载插件专属配置；不存在则原子生成默认配置；存在则与 PLUGIN_DEFAULTS 深合并。"""
        config_path = self._config_dir / f"{instance.name}.json"
        defaults = getattr(instance.__class__, "PLUGIN_DEFAULTS", None)
        base_defaults: dict[str, Any] = copy.deepcopy(defaults) if isinstance(defaults, dict) else {}

        if not config_path.exists():
            if base_defaults:
                self._config_dir.mkdir(parents=True, exist_ok=True)
                tmp = config_path.with_suffix(".json.tmp")
                tmp.write_text(
                    json.dumps(base_defaults, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                os.replace(tmp, config_path)
                logger.info("已生成插件默认配置: %s", config_path)
                return copy.deepcopy(base_defaults)
            return {}

        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                logger.error("插件配置不是 JSON 对象 (%s)，回退默认值", config_path)
                return base_defaults
            return _deep_merge(base_defaults, loaded) if base_defaults else loaded
        except Exception:
            logger.exception("读取插件配置失败: %s，回退默认值", config_path)
            return base_defaults

    async def reload_all_configs(self) -> list[str]:
        """热重载所有已加载插件的配置文件，并回调各自 on_config_reload。"""
        reloaded: list[str] = []
        for name, instance in list(self._instances.items()):
            try:
                new_cfg = self._load_plugin_config(instance)
                await instance.on_config_reload(new_cfg)
                reloaded.append(name)
            except Exception:
                logger.exception("热重载插件配置失败: %s", name)
        return reloaded

    # === 扫描 ===

    def scan(self) -> list[PluginInfo]:
        if not self._plugin_dir.exists():
            logger.warning("Plugin directory not found: %s", self._plugin_dir)
            return list(self._plugins.values())

        dir_str = str(self._plugin_dir.resolve())
        if dir_str not in sys.path:
            sys.path.insert(0, dir_str)

        current_names: set[str] = set()

        for item in sorted(self._plugin_dir.iterdir(), key=lambda p: p.name):
            if item.name.startswith("_") or item.name.startswith("."):
                continue

            info = self._discover_plugin(item)
            if info is not None:
                current_names.add(info.name)
                if info.name not in self._plugins:
                    self._plugins[info.name] = info

        removed = set(self._plugins.keys()) - current_names
        for name in removed:
            if name not in self._instances:
                del self._plugins[name]

        logger.info("Discovered %d plugins", len(self._plugins))
        return list(self._plugins.values())

    @staticmethod
    def _module_belongs_to_path(module: Any, target_dir: Path) -> bool:
        mod_file = getattr(module, "__file__", None)
        if not mod_file:
            return False
        try:
            Path(mod_file).resolve().relative_to(target_dir.resolve())
            return True
        except ValueError:
            return False

    def _discover_plugin(self, path: Path) -> Optional[PluginInfo]:
        module: Any = None

        if path.is_file() and path.suffix == ".py":
            module_name = path.stem
            spec = importlib.util.spec_from_file_location(module_name, str(path))
            if spec is None or spec.loader is None:
                return None
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(module_name, None)
                logger.exception("Failed to import plugin file: %s", path)
                return None

        elif path.is_dir() and (path / "__init__.py").exists():
            module_name = path.name
            existing = sys.modules.get(module_name)
            if existing is not None:
                if self._module_belongs_to_path(existing, path):
                    module = existing
                else:
                    logger.error(
                        "插件包名 '%s' 与已加载模块冲突 (%s)，跳过加载 %s",
                        module_name, getattr(existing, "__file__", "builtin"), path,
                    )
                    return None
            else:
                try:
                    module = importlib.import_module(module_name)
                except Exception:
                    sys.modules.pop(module_name, None)
                    logger.exception("Failed to import plugin package: %s", module_name)
                    return None
        else:
            return None

        plugin_class = self._find_plugin_class(module)
        if plugin_class is None:
            return None

        try:
            plugin_name = getattr(plugin_class, "PLUGIN_NAME", "")
            if not plugin_name:
                logger.warning("Plugin class in %s has no PLUGIN_NAME, skipping", path)
                return None

            return PluginInfo(
                name=plugin_name,
                module_path=path,
                plugin_class=plugin_class,
                priority=getattr(plugin_class, "PLUGIN_PRIORITY", 50),
                depends_on=list(getattr(plugin_class, "PLUGIN_DEPENDS", [])),
                module=module,
            )
        except Exception:
            logger.exception("Failed to inspect plugin class in %s", path)
            return None

    def _find_plugin_class(self, module: Any) -> Optional[type[Plugin]]:
        for attr_name in dir(module):
            attr = getattr(module, attr_name, None)
            if (
                attr is not None
                and isinstance(attr, type)
                and issubclass(attr, Plugin)
                and attr is not Plugin
            ):
                return attr
        return None

    # === 路由优先级插入 ===

    def _insert_into_router(self, instance: Plugin) -> None:
        handlers = self._router.handlers
        deps = set(instance.depends_on)

        min_idx = 0
        for i, h in enumerate(handlers):
            if not isinstance(h, Plugin):
                min_idx = max(min_idx, i + 1)
            elif h.name in deps:
                min_idx = max(min_idx, i + 1)

        insert_idx = len(handlers)
        for i in range(min_idx, len(handlers)):
            h = handlers[i]
            if isinstance(h, Plugin) and h.priority > instance.priority:
                insert_idx = i
                break

        self._router.add_handler(instance, index=insert_idx)

    # === 加载 ===

    async def load_all(self) -> None:
        self.scan()
        sorted_plugins = self._topological_sort()
        base_ctx = self._context_factory()
        cfg = base_ctx.get("config")

        for info in sorted_plugins:
            if cfg is not None and hasattr(cfg, "is_plugin_disabled") and cfg.is_plugin_disabled(info.name):
                logger.info("插件 '%s' 在 bot.json disabled_plugins 中已禁用，跳过加载", info.name)
                continue
            await self.load_single(info)

        logger.info("Loaded %d plugins", len(self._instances))

    async def load_single(self, info: PluginInfo) -> bool:
        if info.name in self._instances:
            logger.warning("Plugin already loaded: %s", info.name)
            return False

        for dep in info.depends_on:
            if dep not in self._instances:
                logger.error(
                    "Plugin '%s' depends on '%s' which is not loaded",
                    info.name, dep,
                )
                return False

        instance: Optional[Plugin] = None
        context: dict[str, Any] = {}
        loaded = False
        try:
            instance = info.plugin_class()
            plugin_config = self._load_plugin_config(instance)

            plugin_data_dir = self._data_dir / instance.name
            plugin_data_dir.mkdir(parents=True, exist_ok=True)

            context = self._context_factory()
            context["plugin_config"] = plugin_config
            context["data_dir"] = plugin_data_dir

            await instance.on_load(context)
            loaded = True
            await instance.on_enable()

            self._instances[info.name] = instance
            self._insert_into_router(instance)

            logger.info(
                "Loaded plugin: %s (priority=%d, depends=%s)",
                info.name, info.priority, info.depends_on,
            )
            return True
        except Exception:
            logger.exception("Failed to load plugin: %s", info.name)
            registry = context.get("command_registry")
            if registry:
                registry.unregister_plugin(info.name)
            sched = context.get("scheduler")
            if isinstance(sched, TaskScheduler):
                sched.remove_by_owner(info.name)
            if loaded and instance is not None:
                try:
                    await instance.on_unload()
                except Exception:
                    logger.exception("Rollback on_unload failed for plugin: %s", info.name)
            return False

    # === 卸载 ===

    async def unload_all(self) -> None:
        for name in reversed(list(self._instances.keys())):
            await self.unload_single(name, force=True)

    async def unload_single(self, name: str, *, force: bool = False) -> bool:
        instance = self._instances.get(name)
        if instance is None:
            return False

        if not force:
            dependents = [
                other_name
                for other_name, other in self._instances.items()
                if other_name != name and name in other.depends_on
            ]
            if dependents:
                logger.error(
                    "Cannot unload plugin '%s': depended on by %s",
                    name, ", ".join(dependents),
                )
                return False

        self._router.remove_handler(instance)
        del self._instances[name]

        try:
            await instance.on_disable()
            await instance.on_unload()
        except Exception:
            logger.exception("Error during plugin unload: %s", name)

        context = self._context_factory()
        registry = context.get("command_registry")
        if registry:
            registry.unregister_plugin(name)
        sched = context.get("scheduler")
        if isinstance(sched, TaskScheduler):
            sched.remove_by_owner(name)

        logger.info("Unloaded plugin: %s", name)
        return True

    # === 热重载 ===

    async def reload_plugin(self, name: str) -> bool:
        info = self._plugins.get(name)
        if info is None:
            logger.warning("Plugin not found for reload: %s", name)
            return False

        if name in self._instances:
            await self.unload_single(name, force=True)

        try:
            self._reload_module(info)
        except Exception:
            logger.exception("Failed to reload module: %s", name)
            return False

        return await self.load_single(info)

    @staticmethod
    def _purge_bytecode_cache(path: Path) -> None:
        targets = [path] if path.is_file() else list(path.rglob("*.py"))
        for src in targets:
            try:
                pyc = Path(importlib.util.cache_from_source(str(src)))
                if pyc.is_file():
                    pyc.unlink()
            except Exception:
                pass

    def _reload_module(self, info: PluginInfo) -> None:
        self._purge_bytecode_cache(info.module_path)
        importlib.invalidate_caches()

        if info.module_path.is_file():
            mod_name = info.module_path.stem
            spec = importlib.util.spec_from_file_location(
                mod_name, str(info.module_path)
            )
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                prev = sys.modules.get(mod_name)
                sys.modules[mod_name] = module
                try:
                    spec.loader.exec_module(module)
                except Exception:
                    if prev is not None:
                        sys.modules[mod_name] = prev
                    else:
                        sys.modules.pop(mod_name, None)
                    raise
                info.module = module
        elif info.module_path.is_dir():
            pkg_name = info.module.__name__ if info.module is not None else info.module_path.name
            prefix = f"{pkg_name}."
            saved: dict[str, Any] = {
                k: sys.modules.pop(k)
                for k in list(sys.modules.keys())
                if k == pkg_name or k.startswith(prefix)
            }
            try:
                info.module = importlib.import_module(pkg_name)
            except Exception:
                for k in list(sys.modules.keys()):
                    if k == pkg_name or k.startswith(prefix):
                        sys.modules.pop(k, None)
                sys.modules.update(saved)
                raise

        new_class = self._find_plugin_class(info.module)
        if new_class is not None:
            info.plugin_class = new_class
            info.priority = getattr(new_class, "PLUGIN_PRIORITY", 50)
            info.depends_on = list(getattr(new_class, "PLUGIN_DEPENDS", []))

    # === 拓扑排序（Kahn 算法 + heapq）===

    def _topological_sort(self) -> list[PluginInfo]:
        name_to_info = {info.name: info for info in self._plugins.values()}
        in_degree: dict[str, int] = {name: 0 for name in name_to_info}
        graph: dict[str, list[str]] = {name: [] for name in name_to_info}

        for name, info in name_to_info.items():
            for dep in info.depends_on:
                if dep in graph:
                    graph[dep].append(name)
                    in_degree[name] += 1
                else:
                    logger.warning(
                        "Plugin '%s' depends on unknown plugin '%s'", name, dep
                    )

        heap = [
            (name_to_info[n].priority, n)
            for n, d in in_degree.items() if d == 0
        ]
        heapq.heapify(heap)

        result: list[PluginInfo] = []
        while heap:
            _, current = heapq.heappop(heap)
            result.append(name_to_info[current])

            for neighbor in graph[current]:
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    heapq.heappush(heap, (name_to_info[neighbor].priority, neighbor))

        if len(result) != len(name_to_info):
            loaded = {info.name for info in result}
            circular = set(name_to_info.keys()) - loaded
            logger.error("Circular dependency detected among: %s", circular)

        return result
