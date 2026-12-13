"""MsbotNext v2.0.1 新架构特性测试 — 扩展注册、标准角色、白/黑名单、托管任务、@command、#命令与定时任务框架。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bot import Bot
from core.commands import FrameworkCommands
from core.config import BotConfig
from core.context import MessageContext, SourceType
from core.plugin import Plugin, PluginInfo, command
from core.protocol import ProtocolAdapter
from core.registry import CommandRegistry
from core.roles import RoleChecker, UserRole
from core.scheduler import CronExpression, TaskScheduler
from protocols.onebot11.adapter import OneBot11Adapter
from protocols.onebot11.extensions import OneBot11ForwardExtension


class _OfficialLikeProtocol(ProtocolAdapter):
    """模拟不支持合并转发的官方 Bot 协议适配器，用于验证多平台通用接口与降级。"""

    PROTOCOL_NAME = "qq_official"

    def __init__(self) -> None:
        self._connected = True
        self._self_id = "bot_official_1"
        self._self_name = "OfficialBot"
        self.sent: list[tuple[str, str, str]] = []
        self.role_map: dict[tuple[str, str], str] = {}

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def recv(self):
        if False:
            yield MessageContext()

    async def send_group_message(self, group_id: str, message: str, **kwargs):
        self.sent.append(("group", group_id, message))

    async def send_private_message(self, user_id: str, message: str, **kwargs):
        self.sent.append(("private", user_id, message))

    async def get_member_role(self, group_id: str, user_id: str) -> str:
        return self.role_map.get((group_id, user_id), "member")


def test_protocol_extension_registry_and_multiplatform_reply_forward():
    """改进 #1: OneBot11 注册 'forward' 扩展；不支持合并转发的平台自动降级纯文本回复。"""
    async def _run():
        # 1) OneBot11 自动注册了 'forward' 扩展
        ob = OneBot11Adapter()
        assert ob.has_extension("forward") is True
        fwd_ext = ob.get_extension("forward")
        assert isinstance(fwd_ext, OneBot11ForwardExtension)

        ob._self_id = "10086"
        ob._self_name = "TestBot"
        node = fwd_ext.make_node("hello world")
        assert node["data"]["user_id"] == "10086"
        assert node["data"]["nickname"] == "TestBot"

        # OneBot11 群上下文调用 ctx.reply_forward -> 走 forward 扩展
        ob.msg.send_group_forward_msg = AsyncMock()
        ctx_ob = MessageContext(
            source_type=SourceType.GROUP, source_id="12345", user_id="999", _protocol=ob
        )
        assert ctx_ob.has_extension("forward") is True
        await ctx_ob.reply_forward(["第一条", "第二条"])
        ob.msg.send_group_forward_msg.assert_awaited_once()

        # 2) 官方 Bot（未注册 'forward' 扩展）调用 ctx.reply_forward -> 自动降级纯文本
        off = _OfficialLikeProtocol()
        assert off.has_extension("forward") is False
        ctx_off = MessageContext(
            source_type=SourceType.GROUP, source_id="g_off", user_id="u1", _protocol=off
        )
        await ctx_off.reply_forward([{"data": {"content": "A"}}, "B"])
        assert len(off.sent) == 1
        assert off.sent[0] == ("group", "g_off", "A\n\n────────────\n\nB")

    asyncio.run(_run())


def test_onebot11_auto_self_id_caching_and_get_member_role():
    """改进 #4 & 裁剪 #4: OneBot11 自动从事件/login_info 缓存 self_id & self_name，并实现 get_member_role。"""
    async def _run():
        ob = OneBot11Adapter()

        class FakeWS:
            def __init__(self):
                self._frames = [
                    json.dumps({"post_type": "meta_event", "meta_event_type": "lifecycle", "sub_type": "connect", "self_id": 777888}),
                    json.dumps({"echo": 1, "status": "ok", "retcode": 0, "data": {"user_id": 777888, "nickname": "MyQQBot"}}),
                ]
                self._idx = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._idx >= len(self._frames):
                    await asyncio.sleep(0.02)
                    raise StopAsyncIteration
                frame = self._frames[self._idx]
                self._idx += 1
                await asyncio.sleep(0.01)
                return frame

            async def send(self, _data):
                pass

            async def close(self):
                pass

        ob._ws = FakeWS()
        ob._connected = True
        _ = [x async for x in ob.recv()]
        assert ob.self_id == "777888"
        assert ob.self_name == "MyQQBot"

        # get_member_role
        ob.group.get_group_member_info = AsyncMock(return_value={"role": "owner"})
        assert await ob.get_member_role("100", "200") == "owner"

    asyncio.run(_run())


def test_role_checker_protocol_fallback_and_plugin_group_filter_helpers():
    """裁剪 #4 & 改进 #2: 标准角色通过 protocol.get_member_role 兜底+缓存；Plugin 基类白/黑名单辅助。"""
    async def _run():
        proto = _OfficialLikeProtocol()
        proto.role_map[("g1", "u_owner")] = "owner"
        proto.role_map[("g1", "u_admin")] = "admin"
        cfg = BotConfig(super_admins=["u_sa"])
        roles = RoleChecker(cfg, lambda: proto)

        ctx_owner = MessageContext(source_type=SourceType.GROUP, source_id="g1", user_id="u_owner", _protocol=proto)
        ctx_admin = MessageContext(source_type=SourceType.GROUP, source_id="g1", user_id="u_admin", _protocol=proto)
        ctx_member = MessageContext(source_type=SourceType.GROUP, source_id="g1", user_id="u_mem", _protocol=proto)

        assert await roles.is_group_owner(ctx_owner) is True
        assert await roles.is_group_admin(ctx_admin) is True
        assert await roles.is_group_admin(ctx_member) is False
        assert await roles.is_group_member(ctx_member) is True

        # Plugin 基类 is_group_allowed 支持新旧两套键名且黑名单优先
        class NewPlugin(Plugin):
            PLUGIN_NAME = "new_p"

        p = NewPlugin()
        await p.on_load({
            "config": cfg,
            "roles": roles,
            "plugin_config": {
                "group_trigger_mode": 2,
                "group_whitelist": ["100", "200"],
                "group_blacklist": ["200"],
            },
        })
        assert p.is_group_allowed("100") is True
        assert p.is_group_allowed("200") is False  # 黑名单优先于白名单
        assert p.is_group_allowed("300") is False  # 不在白名单

    asyncio.run(_run())


def test_declarative_command_decorator_default_slash_and_custom_prefix():
    """改进 #7: @command 默认 '/' 前缀、支持自定义前缀、标准角色校验、与 on_message 共存。"""
    async def _run():
        proto = _OfficialLikeProtocol()
        cfg = BotConfig(super_admins=["999"])
        roles = RoleChecker(cfg, lambda: proto)
        reg = CommandRegistry()

        class DemoPlugin(Plugin):
            PLUGIN_NAME = "demo_cmd"

            def __init__(self):
                super().__init__()
                self.fallback_hits: list[str] = []

            @command("ping", aliases=["pong"], description="测试默认斜杠前缀")
            async def cmd_ping(self, ctx: MessageContext, args: str):
                await ctx.reply(f"pong:{args}")

            @command("订阅", prefix="", description="无前缀指令")
            async def cmd_sub(self, ctx: MessageContext, args: str):
                await ctx.reply(f"sub:{args}")

            @command("secret", role="super_admin", description="超管指令")
            async def cmd_secret(self, ctx: MessageContext, args: str):
                await ctx.reply("top_secret")

            async def on_message(self, ctx: MessageContext) -> bool:
                if "hello" in ctx.raw_message:
                    self.fallback_hits.append(ctx.raw_message)
                    return True
                return False

        p = DemoPlugin()
        await p.on_load({"protocol": proto, "config": cfg, "roles": roles, "command_registry": reg})
        await p.on_enable()

        # 自动注册到 CommandRegistry 且默认带 '/' 前缀
        assert reg.find("/ping") is not None
        assert reg.find("/pong") is not None
        assert reg.find("订阅") is not None
        assert reg.find("/secret") is not None

        # 默认 '/' 命令与别名触发
        assert await p.handle(MessageContext(source_type=SourceType.PRIVATE, user_id="1", raw_message="/ping abc", _protocol=proto)) is True
        assert proto.sent[-1][2] == "pong:abc"

        assert await p.handle(MessageContext(source_type=SourceType.PRIVATE, user_id="1", raw_message="/pong xyz", _protocol=proto)) is True
        assert proto.sent[-1][2] == "pong:xyz"

        # 无前缀自定义命令触发
        assert await p.handle(MessageContext(source_type=SourceType.PRIVATE, user_id="1", raw_message="订阅 123", _protocol=proto)) is True
        assert proto.sent[-1][2] == "sub:123"

        # 角色拦截
        assert await p.handle(MessageContext(source_type=SourceType.PRIVATE, user_id="1", raw_message="/secret", _protocol=proto)) is True
        assert "权限不足" in proto.sent[-1][2]

        assert await p.handle(MessageContext(source_type=SourceType.PRIVATE, user_id="999", raw_message="/secret", _protocol=proto)) is True
        assert proto.sent[-1][2] == "top_secret"

        # 非命令消息平滑落入 on_message
        assert await p.handle(MessageContext(source_type=SourceType.PRIVATE, user_id="1", raw_message="say hello", _protocol=proto)) is True
        assert p.fallback_hits == ["say hello"]

    asyncio.run(_run())


def test_cron_expression_and_task_scheduler_plugin_lifecycle():
    """新增功能: 定时任务框架（Cron 解析、间隔/每日/一次性、异常隔离、同步+异步回调、插件停用自动清理）。"""
    # 1) Cron 表达式计算校验（含 */15 与周日 0/7）
    cron = CronExpression("*/15 8-10 * * 0")
    # 2026-12-13 是周日 (weekday=6 -> cron dow=0)
    nxt = cron.next_run(datetime(2026, 12, 13, 8, 10, 0))
    assert nxt == datetime(2026, 12, 13, 8, 15, 0)

    cron_sun7 = CronExpression("0 9 * * 7")
    nxt7 = cron_sun7.next_run(datetime(2026, 12, 12, 10, 0, 0))  # 周六 -> 下一个周日 09:00
    assert nxt7 == datetime(2026, 12, 13, 9, 0, 0)

    with pytest.raises(ValueError):
        CronExpression("invalid cron")

    async def _run():
        sched = TaskScheduler()
        hits: list[str] = []

        async def async_job():
            hits.append("async")

        def sync_job():
            hits.append("sync")

        async def flaky_job():
            raise RuntimeError("job err")

        await sched.start()
        try:
            # 间隔任务 (run_immediately + max_runs=2)
            j1 = sched.add_interval(async_job, 0.03, job_id="j1", owner="p_a", run_immediately=True, max_runs=2)
            # 一次性任务 (同步函数自动走 to_thread)
            sched.add_once(sync_job, delay_seconds=0.02, job_id="j_once", owner="p_a")
            # 异常任务不中断调度器
            j_err = sched.add_interval(flaky_job, 0.03, job_id="j_err", owner="p_b", run_immediately=True, max_runs=1)
            # 每日定时与 Cron 任务可正常注册并算出 next_run
            j_daily = sched.add_daily(async_job, "23:59", job_id="j_daily", owner="p_b")
            j_cron = sched.add_cron(async_job, "0 * * * *", job_id="j_cron", owner="p_b")

            await asyncio.sleep(0.15)
            assert hits.count("async") == 2
            assert hits.count("sync") == 1
            assert j_err.error_count >= 1 and "RuntimeError" in j_err.last_error
            assert j_daily.next_run is not None
            assert j_cron.next_run is not None

            # 暂停 / 恢复 / 手动触发
            assert sched.pause_job("j_daily") is True
            assert sched.get_job("j_daily").paused is True
            assert sched.resume_job("j_daily") is True
            assert await sched.run_now("j_daily") is True

            # 插件停用自动清理名下全部定时任务 + 托管后台任务
            class SchedPlugin(Plugin):
                PLUGIN_NAME = "sched_plug"

            sp = SchedPlugin()
            await sp.on_load({"scheduler": sched})
            await sp.on_enable()
            sp.schedule_interval(async_job, 60.0, job_id="sp_job")
            bg_cancelled = False

            async def bg_loop():
                nonlocal bg_cancelled
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    bg_cancelled = True
                    raise

            sp.create_task(bg_loop(), name="sp_bg")
            await asyncio.sleep(0.01)
            assert len(sp.list_jobs()) == 1

            await sp.on_disable()
            assert sp.list_jobs() == []
            assert bg_cancelled is True
        finally:
            await sched.stop()

    asyncio.run(_run())


def test_bot_backoff_reload_configs_and_hash_commands():
    """改进 #5/#6/#7: 指数退避、并发限流、#status / #jobs / #reloadconfig 全 '#' 前缀框架命令。"""
    async def _run():
        with tempfile.TemporaryDirectory() as tmpdir:
            cdir = Path(tmpdir) / "config"
            ddir = Path(tmpdir) / "data"
            pdir = Path(tmpdir) / "plugins"
            pdir.mkdir()

            cfg_path = cdir / "bot.json"
            cfg = BotConfig.load(cfg_path)
            cfg.super_admins = ["999"]
            cfg.reconnect_delay = 5.0
            cfg.save()

            proto = _OfficialLikeProtocol()
            bot = Bot(protocol=proto, plugin_dir=pdir, config=cfg, config_dir=cdir, data_dir=ddir)

            # 1) 指数退避逐次翻倍并在 60s 封顶
            d1 = bot._compute_backoff_delay(1)
            d2 = bot._compute_backoff_delay(2)
            d6 = bot._compute_backoff_delay(6)
            assert 4.0 <= d1 <= 6.0
            assert 8.5 <= d2 <= 11.5
            assert 53.0 <= d6 <= 67.0

            # 2) 配置热重载通知插件 on_config_reload
            reloaded_vals: list[dict] = []

            class ReloadablePlugin(Plugin):
                PLUGIN_NAME = "rel_p"
                PLUGIN_DEFAULTS = {"val": 1}

                async def on_config_reload(self, new_config):
                    await super().on_config_reload(new_config)
                    reloaded_vals.append(dict(new_config))

            info = PluginInfo(name="rel_p", module_path=pdir / "rel_p.py", plugin_class=ReloadablePlugin)
            assert await bot.plugin_manager.load_single(info) is True
            (cdir / "rel_p.json").write_text(json.dumps({"val": 42}), encoding="utf-8")

            # 3) #status / #jobs / #reloadconfig 严格 '#' 前缀 + 超管鉴权
            bot._register_builtins()
            bot.scheduler.add_daily(lambda: None, "08:00", job_id="morning", owner="rel_p")

            fw = FrameworkCommands(bot, cfg, bot.roles, bot.command_registry)

            # 非超管调用 #reloadconfig 被拒绝
            ctx_user = MessageContext(source_type=SourceType.PRIVATE, user_id="1", raw_message="#reloadconfig", _protocol=proto)
            assert await fw.handle(ctx_user) is True
            assert "权限不足" in proto.sent[-1][2]

            # 超管调用 #reloadconfig / #status / #jobs 成功
            ctx_sa_reload = MessageContext(source_type=SourceType.PRIVATE, user_id="999", raw_message="#重载配置", _protocol=proto)
            assert await fw.handle(ctx_sa_reload) is True
            assert "热重载完成" in proto.sent[-1][2]
            assert reloaded_vals[-1]["val"] == 42

            ctx_sa_status = MessageContext(source_type=SourceType.PRIVATE, user_id="999", raw_message="#status", _protocol=proto)
            assert await fw.handle(ctx_sa_status) is True
            assert "OfficialBot" in proto.sent[-1][2]

            ctx_sa_jobs = MessageContext(source_type=SourceType.PRIVATE, user_id="999", raw_message="#定时任务", _protocol=proto)
            assert await fw.handle(ctx_sa_jobs) is True
            assert "morning" in proto.sent[-1][2]

            await bot.plugin_manager.unload_all()

    asyncio.run(_run())
