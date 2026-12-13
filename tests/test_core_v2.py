"""MsbotNext v2 核心框架修复专项回归测试。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bot import Bot, BotState
from core.commands import FrameworkCommands
from core.config import BotConfig
from core.console import format_banner_lines
from core.context import MessageContext, SourceType
from core.events import EventBus
from core.factory import _generate_default_config, create_protocol, discover_protocols
from core.logger import FileFormatter, LoggerManager, strip_ansi
from core.plugin import Plugin, PluginInfo, PluginManager
from core.protocol import ProtocolAdapter
from core.registry import CommandRegistry
from core.roles import RoleChecker
from core.router import Router
from protocols.onebot11.adapter import OneBot11Adapter
from protocols.onebot11.api import _to_int_id
from protocols.onebot11.formatter import clean_cq
from protocols.onebot11.models import NoticeEvent, parse_segments


class _DummyProtocol(ProtocolAdapter):
    PROTOCOL_NAME = "dummy"

    def __init__(self, *, fail_connect: bool = False) -> None:
        self._connected = False
        self.fail_connect = fail_connect
        self.disconnected_called = False
        self.recv_called = 0
        self.group_info_calls = 0
        self.sent: list[tuple[str, str, str]] = []

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def supports_name_resolution(self) -> bool:
        return True

    async def connect(self) -> None:
        if self.fail_connect:
            raise ConnectionError("cannot connect")
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False
        self.disconnected_called = True

    async def recv(self):
        self.recv_called += 1
        while self._connected:
            await asyncio.sleep(0.05)
            if False:
                yield MessageContext()

    async def send_group_message(self, group_id: str, message: str, **kwargs):
        self.sent.append(("group", group_id, message))

    async def send_private_message(self, user_id: str, message: str, **kwargs):
        self.sent.append(("private", user_id, message))

    async def get_group_name(self, group_id: str):
        self.group_info_calls += 1
        return None

    async def get_group_info(self, group_id: str):
        self.group_info_calls += 1
        return None


def test_bot_signal_graceful_shutdown_unloads_plugins_and_disconnects():
    """BUG-1: 信号触发停机时不得取消正在执行的 stop()，必须完整卸载插件与断开协议。"""
    async def _run():
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir) / "plugins"
            pdir.mkdir()
            cdir = Path(tmpdir) / "config"
            ddir = Path(tmpdir) / "data"
            marker = Path(tmpdir) / "unloaded.flag"
            events: list[str] = []

            (pdir / "tracker_v2.py").write_text(
                "import asyncio\n"
                "from pathlib import Path\n"
                "from core.plugin import Plugin\n"
                "class TrackingPlugin(Plugin):\n"
                "    PLUGIN_NAME = 'tracker_v2'\n"
                "    async def on_unload(self) -> None:\n"
                "        await asyncio.sleep(0.05)\n"
                f"        Path({str(marker)!r}).write_text('ok', encoding='utf-8')\n"
                "    async def on_message(self, ctx) -> bool:\n"
                "        return False\n",
                encoding="utf-8",
            )

            proto = _DummyProtocol()
            bot = Bot(protocol=proto, plugin_dir=pdir, config_dir=cdir, data_dir=ddir)

            async def _record_lifecycle(st: str):
                events.append(f"lifecycle:{st}")

            bot.event_bus.subscribe("lifecycle", _record_lifecycle)

            try:
                start_task = asyncio.create_task(bot.start())
                for _ in range(50):
                    if "lifecycle:started" in events:
                        break
                    await asyncio.sleep(0.02)
                assert "lifecycle:started" in events
                assert "tracker_v2" in bot.plugin_manager.instances

                # 模拟 Ctrl+C 触发 _on_signal，并模拟 main.py finally 并发调用 stop()
                bot._on_signal()
                await asyncio.gather(start_task, bot.stop())

                assert bot.state == BotState.STOPPED
                assert marker.is_file() and marker.read_text(encoding="utf-8") == "ok"
                assert proto.disconnected_called is True
                assert "lifecycle:stopping" in events
                assert "lifecycle:stopped" in events
            finally:
                sys.modules.pop("tracker_v2", None)
                if str(pdir.resolve()) in sys.path:
                    sys.path.remove(str(pdir.resolve()))

    asyncio.run(_run())


def test_bot_runtime_protocol_hotswap_removed():
    """v2.0.1: 多协议架构保留，裁剪无用的运行时协议热切接口 set_protocol / remove_protocol。"""
    bot = Bot(protocol=_DummyProtocol())
    assert not hasattr(bot, "set_protocol")
    assert not hasattr(bot, "remove_protocol")


def test_bot_event_bus_dispatch_and_group_filter_logging(caplog):
    """BUG-9: notice/request 分发到对应 EventBus 事件；被过滤群在 log_filtered=0 时不打印日志。"""
    async def _run():
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = BotConfig(group_filter_mode=1, group_filter_list=["111"], log_filtered=0)
            proto = _DummyProtocol()
            bot = Bot(
                protocol=proto,
                plugin_dir=Path(tmpdir) / "p",
                config=cfg,
                config_dir=Path(tmpdir) / "c",
                data_dir=Path(tmpdir) / "d",
            )
            bot._register_builtins()

            seen: list[tuple[str, str]] = []

            async def on_msg(ctx):
                seen.append(("message", ctx.raw_message))

            async def on_notice(ctx):
                seen.append(("notice", ctx.raw_message))

            async def on_req(ctx):
                seen.append(("request", ctx.raw_message))

            bot.event_bus.subscribe("message", on_msg)
            bot.event_bus.subscribe("notice", on_notice)
            bot.event_bus.subscribe("request", on_req)

            with caplog.at_level(logging.INFO, logger="msbot"):
                # 被过滤的群 222，log_filtered=0 时不应出现在日志里
                await bot._process_message(MessageContext(
                    source_type=SourceType.GROUP, source_id="222", user_id="u1",
                    raw_message="secret_filtered_text", post_type="message",
                ))
                await bot._process_message(MessageContext(
                    source_type=SourceType.GROUP, source_id="111", user_id="u1",
                    raw_message="notice_evt", post_type="notice",
                ))
                await bot._process_message(MessageContext(
                    source_type=SourceType.PRIVATE, source_id="u1", user_id="u1",
                    raw_message="req_evt", post_type="request",
                ))

            assert ("notice", "notice_evt") in seen
            assert ("request", "req_evt") in seen
            assert not any("secret_filtered_text" in r.getMessage() for r in caplog.records)

    asyncio.run(_run())


def test_bot_initial_connect_failure_and_name_negative_cache():
    """BUG-20: 启动连接失败不调 recv() 刷屏；群名查询失败触发负缓存且不重复调用 get_group_info。"""
    async def _run():
        with tempfile.TemporaryDirectory() as tmpdir:
            proto = _DummyProtocol(fail_connect=True)
            bot = Bot(
                protocol=proto,
                plugin_dir=Path(tmpdir) / "p",
                config_dir=Path(tmpdir) / "c",
                data_dir=Path(tmpdir) / "d",
                reconnect_delay=0.05,
                max_reconnect_attempts=1,
            )
            bot._config.reconnect_delay = 0.05
            bot._running = True
            await bot._run_loop()
            # 首次未连接成功时绝不进入 recv()
            assert proto.recv_called == 0

            # 群名解析只调用 1 次 get_group_name，失败后设置负缓存避免短时间重试
            await bot._fetch_group_name("999")
            assert proto.group_info_calls == 1
            assert "999" in bot._group_name_fail_until

    asyncio.run(_run())


def test_event_bus_bound_method_unsubscribe_and_callable_error():
    """BUG-8 & BUG-23: 绑定方法可正确退订；无 __qualname__ 的可调用对象抛异常不中断后续处理。"""
    async def _run():
        bus = EventBus()

        class Listener:
            async def on_msg(self, x):
                pass

        listener = Listener()
        bus.subscribe("message", listener.on_msg)
        assert bus.handler_count("message") == 1
        bus.unsubscribe("message", listener.on_msg)
        assert bus.handler_count("message") == 0

        called: list[str] = []

        class CallableObj:
            async def __call__(self, x):
                raise RuntimeError("boom")

        async def good(x):
            called.append(x)

        bus.subscribe("message", CallableObj())
        bus.subscribe("message", good)
        await bus.emit("message", "ok")
        assert called == ["ok"]

    asyncio.run(_run())


def test_plugin_manager_package_reload_priority_rollback_deps_and_perms():
    """BUG-5/6/12/17/19: 包子模块真热重载、优先级保持、SyntaxError容错、失败回滚、反向依赖、权限与浅拷贝。"""
    async def _run():
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir) / "plugins"
            cdir = Path(tmpdir) / "config"
            ddir = Path(tmpdir) / "data"
            pdir.mkdir()

            # 1) 坏包插件（SyntaxError）不应炸掉 scan()
            bad_pkg = pdir / "bad_pkg_v2"
            bad_pkg.mkdir()
            (bad_pkg / "__init__.py").write_text("def broken(:\n", encoding="utf-8")

            # 2) 包插件（带子模块 helper.py + 嵌套默认配置 + 高优先级 5）
            pkg = pdir / "demo_pkg_v2"
            pkg.mkdir()
            (pkg / "helper.py").write_text('VAL = "v1"\n', encoding="utf-8")
            (pkg / "__init__.py").write_text(
                "from core.plugin import Plugin\n"
                "from .helper import VAL\n"
                "class DemoPkgPlugin(Plugin):\n"
                "    PLUGIN_NAME = 'demo_pkg_v2'\n"
                "    PLUGIN_PRIORITY = 5\n"
                "    PLUGIN_DEFAULTS = {'nested': {'a': 1, 'b': 2}}\n"
                "    def get_val(self):\n"
                "        return VAL\n"
                "    async def on_message(self, ctx):\n"
                "        return ctx.content.get('trigger') == 'demo'\n",
                encoding="utf-8",
            )

            # 3) 低优先级插件 (90)
            (pdir / "late_v2.py").write_text(
                "from core.plugin import Plugin\n"
                "class LatePlugin(Plugin):\n"
                "    PLUGIN_NAME = 'late_v2'\n"
                "    PLUGIN_PRIORITY = 90\n"
                "    PLUGIN_DEPENDS = ('demo_pkg_v2',)\n"
                "    async def on_message(self, ctx):\n"
                "        return False\n",
                encoding="utf-8",
            )

            # 预设仅含部分字段的配置，验证与 PLUGIN_DEFAULTS 深合并
            cdir.mkdir(parents=True)
            (cdir / "demo_pkg_v2.json").write_text(
                json.dumps({"nested": {"a": 99}}), encoding="utf-8"
            )

            router = Router()
            reg = CommandRegistry()
            cfg = BotConfig()
            roles = RoleChecker(cfg)
            pm = PluginManager(
                plugin_dir=pdir,
                router=router,
                context_factory=lambda: {
                    "command_registry": reg,
                    "config": cfg,
                    "roles": roles,
                },
                config_dir=cdir,
                data_dir=ddir,
            )

            try:
                await pm.load_all()
                assert "demo_pkg_v2" in pm.instances
                assert "late_v2" in pm.instances
                assert "bad_pkg_v2" not in pm.instances

                # 深合并保留 nested.b 默认值
                assert pm.instances["demo_pkg_v2"].plugin_config == {"nested": {"a": 99, "b": 2}}
                assert pm.instances["demo_pkg_v2"].get_val() == "v1"

                # 反向依赖阻止直接卸载被依赖的插件
                assert await pm.unload_single("demo_pkg_v2") is False

                # 修改子模块 helper.py 并热重载包插件
                (pkg / "helper.py").write_text('VAL = "v2"\n', encoding="utf-8")
                assert await pm.reload_plugin("demo_pkg_v2") is True
                assert pm.instances["demo_pkg_v2"].get_val() == "v2"

                # 重载后依然排在 priority=90 的 late_v2 之前！
                router_names = [h.name for h in router.handlers if isinstance(h, Plugin)]
                assert router_names.index("demo_pkg_v2") < router_names.index("late_v2")

                # 浅拷贝 ctx.content：含不可深拷贝的 threading.Lock 也不会崩
                ctx_lock = MessageContext(
                    raw_message="hi", content={"trigger": "demo", "lock": threading.Lock()}
                )
                assert await pm.instances["demo_pkg_v2"].handle(ctx_lock) is True

                # on_enable 失败自动回滚命令注册与调用 on_unload
                rollback_called = False

                class BrokenEnablePlugin(Plugin):
                    PLUGIN_NAME = "broken_enable"

                    async def on_load(self, context):
                        await super().on_load(context)
                        self.register_command("/orphan", "should rollback")

                    async def on_enable(self):
                        raise RuntimeError("enable boom")

                    async def on_unload(self):
                        nonlocal rollback_called
                        rollback_called = True

                    async def on_message(self, ctx):
                        return False

                b_info = PluginInfo(
                    name="broken_enable", module_path=pdir / "b.py", plugin_class=BrokenEnablePlugin
                )
                assert await pm.load_single(b_info) is False
                assert rollback_called is True
                assert reg.find("/orphan") is None
            finally:
                await pm.unload_all()
                for mod in list(sys.modules):
                    if mod in ("demo_pkg_v2", "late_v2", "bad_pkg_v2") or mod.startswith("demo_pkg_v2."):
                        sys.modules.pop(mod, None)
                if str(pdir.resolve()) in sys.path:
                    sys.path.remove(str(pdir.resolve()))

    asyncio.run(_run())


def test_command_registry_conflict_ownership_and_case_insensitive():
    """BUG-15: 同名命令被覆盖后卸载旧插件不误删新插件命令；查找不区分大小写。"""
    reg = CommandRegistry()
    reg.register("plug_a", "/Help", "A help", aliases=["/H"])
    reg.register("plug_b", "/help", "B help", aliases=["/h"])

    reg.unregister_plugin("plug_a")
    cmd = reg.find("/HELP")
    assert cmd is not None
    assert cmd.plugin_name == "plug_b"
    assert reg.find("/H") is not None
    assert reg.find("/H").plugin_name == "plug_b"


def test_bot_config_normalization_corrupt_json_and_reload_extra():
    """BUG-13: super_admins 字符串不拆单字符；非 dict JSON 不崩；reload 清理已删除 _extra 键。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        p = Path(tmpdir) / "bot.json"
        p.write_text(json.dumps({
            "super_admins": "123456",
            "permissions": None,
            "extra_key": "old",
        }), encoding="utf-8")

        cfg = BotConfig.load(p)
        assert cfg.super_admins == ["123456"]
        assert cfg._extra == {"permissions": None, "extra_key": "old"}

        # 文件中移除 extra_key 后重载应清除
        p.write_text(json.dumps({"super_admins": ["123456"]}), encoding="utf-8")
        cfg.reload()
        assert "extra_key" not in cfg._extra

        # 非对象 JSON 不崩溃
        p.write_text("[1, 2, 3]", encoding="utf-8")
        cfg2 = BotConfig.load(p)
        assert cfg2.super_admins == []


def test_factory_namespace_unknown_keys_disabled_and_varargs():
    """BUG-16: 协议工厂隔离模块名、忽略未知字段、支持 enabled=false、跳过 *args/**kwargs。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        pdir = Path(tmpdir) / "protocols"
        cdir = Path(tmpdir) / "config"
        pdir.mkdir()
        (pdir / "json.py").write_text(
            "from core.protocol import ProtocolAdapter\n"
            "class FakeProto(ProtocolAdapter):\n"
            "    PROTOCOL_NAME = 'fake_v2'\n"
            "    def __init__(self, host='127.0.0.1', *args, **kwargs):\n"
            "        self.host = host\n"
            "    @property\n"
            "    def connected(self): return False\n"
            "    async def connect(self): pass\n"
            "    async def disconnect(self): pass\n"
            "    async def recv(self):\n"
            "        if False: yield None\n"
            "    async def send_group_message(self, g, m, **k): pass\n"
            "    async def send_private_message(self, u, m, **k): pass\n",
            encoding="utf-8",
        )
        try:
            adapters = discover_protocols(pdir)
            assert "fake_v2" in adapters
            # 绝不覆盖标准库 json 模块！
            assert sys.modules["json"] is json

            # 生成默认配置跳过 *args/**kwargs
            cfg_file = cdir / "fake_v2.json"
            _generate_default_config(adapters["fake_v2"], cfg_file)
            gen = json.loads(cfg_file.read_text(encoding="utf-8"))
            assert gen == {"host": "127.0.0.1"}

            # enabled=false 跳过创建
            cfg_file.write_text(json.dumps({"host": "localhost", "enabled": False, "extra": 1}), encoding="utf-8")
            assert create_protocol(config_dir=cdir, protocol_dir=pdir) is None

            # enabled=true 且含未知字段时忽略未知字段正常创建
            cfg_file.write_text(json.dumps({"host": "localhost", "enabled": True, "extra": 1}), encoding="utf-8")
            adapter = create_protocol(config_dir=cdir, protocol_dir=pdir)
            assert adapter is not None
            assert adapter.host == "localhost"
        finally:
            sys.modules.pop("msbot_protocol_json", None)


def test_logger_rotation_ansi_strip_cleanup_and_banner_alignment():
    """BUG-11 & BUG-25: 按天轮转、文件日志去 ANSI、清理不删活跃 bot.log、Banner 边框对齐。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = LoggerManager()
        mgr.setup(log_dir=tmpdir, level="INFO", retention_days=7)
        root = logging.getLogger()
        rotating = [h for h in root.handlers if isinstance(h, TimedRotatingFileHandler)]
        assert len(rotating) == 1

        # FileFormatter 剥离 ANSI 颜色码
        ff = FileFormatter()
        rec = logging.LogRecord("msbot", logging.INFO, "", 0, "\033[32m[CQ:图片]\033[0m hello", (), None)
        formatted = ff.format(rec)
        assert "\033[" not in formatted
        assert "[CQ:图片] hello" in formatted

        # 创建过期轮转文件与活跃 bot.log，验证仅删过期文件
        old_file = Path(tmpdir) / "bot.log.2020-01-01"
        old_file.write_text("old", encoding="utf-8")
        old_ts = time.time() - 30 * 86400
        os.utime(old_file, (old_ts, old_ts))
        mgr._cleanup_old_logs()
        assert not old_file.exists()
        assert (Path(tmpdir) / "bot.log").exists()

        # 清理 handler 避免影响其他测试与锁文件
        for h in root.handlers[:]:
            if isinstance(h.formatter, (FileFormatter,)) or h in rotating:
                root.removeHandler(h)
                h.close()

    # Banner 去 ANSI 后所有行宽度一致
    lines = [strip_ansi(line) for line in format_banner_lines("2.0.0")]
    assert len({len(line) for line in lines}) == 1

    # Console 颜色检测：Windows VT 模式开启时启用颜色，NO_COLOR 可显式关闭
    from unittest.mock import patch
    from core import console as console_mod
    from core.logger import ColorFormatter

    with patch.dict(os.environ, {}, clear=True), \
         patch.object(console_mod, "_enable_windows_vt_mode", return_value=True):
        c_on = console_mod.Console()
        assert c_on.enabled is True
        cf = ColorFormatter(use_color=c_on.enabled)
        rec = logging.LogRecord("msbot", logging.INFO, "", 0, "hello", (), None)
        assert "\033[" in cf.format(rec)

    with patch.dict(os.environ, {"NO_COLOR": "1"}, clear=False):
        c_off = console_mod.Console()
        assert c_off.enabled is False


def test_onebot11_string_segments_null_ids_clean_close_pending_and_cq_all():
    """BUG-2/3/4/10/18/27: 字符串消息解析、null ID 防变 'None'、正常断连清理、pending 不泄漏与 @全体成员。"""
    # 1) 字符串 CQ 码解析
    segs = parse_segments("[CQ:at,qq=all] hi [CQ:image,url=https://a.com/1.png]")
    assert len(segs) == 3
    assert segs[0].is_at and segs[0].qq == "all"
    assert segs[1].is_text and segs[1].text == " hi "
    assert segs[2].is_image and segs[2].url == "https://a.com/1.png"

    # 2) @全体成员日志格式化且关闭颜色时无 ANSI
    assert clean_cq("[CQ:at,qq=all] hi", colored=False) == "[CQ:@全体成员] hi"

    # 3) NoticeEvent group_id=null 不再误判为群消息
    adapter = OneBot11Adapter()
    ctx_notice = adapter._notice_to_context({
        "post_type": "notice",
        "notice_type": "friend_add",
        "group_id": None,
        "user_id": 12345,
        "time": None,
    })
    assert ctx_notice is not None
    assert ctx_notice.source_type == SourceType.PRIVATE
    assert ctx_notice.source_id == "12345"

    # 4) 字符串 message + sender=null + self_id 暴露
    ctx_msg = adapter._message_to_context({
        "post_type": "message",
        "message_type": "group",
        "group_id": 100,
        "user_id": 200,
        "self_id": 999,
        "sender": None,
        "message": "hello [CQ:face,id=1]",
        "time": None,
    })
    assert ctx_msg.content["self_id"] == "999"
    assert len(ctx_msg.content["segments"]) == 2

    # 5) _to_int_id 拒绝非法 ID
    with pytest.raises(ValueError):
        _to_int_id("", "group_id")
    with pytest.raises(ValueError):
        _to_int_id("None", "user_id")

    async def _run():
        # 6) 正常关闭 WS 后 _connected=False 且 pending 立即收到 ConnectionError
        class CleanCloseWS:
            def __init__(self):
                self.closed = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

            async def send(self, _data):
                raise RuntimeError("send boom")

            async def close(self):
                self.closed = True

        adapter._ws = CleanCloseWS()
        adapter._connected = True
        fut = asyncio.get_running_loop().create_future()
        adapter._pending[1] = fut

        items = [x async for x in adapter.recv()]
        assert items == []
        assert adapter.connected is False
        assert fut.done() and isinstance(fut.exception(), ConnectionError)

        # 7) send 失败后 _pending 不泄漏
        adapter._connected = True
        adapter._ws = CleanCloseWS()
        with pytest.raises(RuntimeError):
            await adapter._send_action("get_status")
        assert adapter._pending == {}

        # 8) status="async" & retcode=1 视为成功
        fut2 = asyncio.get_running_loop().create_future()
        adapter._pending[42] = fut2
        adapter._handle_api_response(42, {"status": "async", "retcode": 1, "data": {"ok": True}})
        assert fut2.result() == {"ok": True}

        # 9) MessageContext.reply() 在 UNKNOWN 来源不抛异常
        ctx_unk = MessageContext(source_type=SourceType.UNKNOWN, _protocol=adapter)
        assert await ctx_unk.reply("hi") is None

    asyncio.run(_run())


def test_framework_commands_ignores_notice_and_handles_leading_whitespace():
    """BUG-22: FrameworkCommands 过滤 notice 且支持前导空格。"""
    async def _run():
        cfg = BotConfig(super_admins=["100"])
        roles = RoleChecker(cfg)
        reg = CommandRegistry()
        bot = SimpleNamespace(plugin_manager=SimpleNamespace(instances={}))
        fw = FrameworkCommands(bot, cfg, roles, reg)

        proto = _DummyProtocol()
        ctx_notice = MessageContext(
            source_type=SourceType.PRIVATE, user_id="100",
            raw_message="#help", post_type="notice", _protocol=proto,
        )
        assert await fw.handle(ctx_notice) is False

        ctx_spaces = MessageContext(
            source_type=SourceType.PRIVATE, user_id="100",
            raw_message="  #help", post_type="message", _protocol=proto,
        )
        assert await fw.handle(ctx_spaces) is True
        assert len(proto.sent) == 1
        assert "当前身份: 超级管理员" in proto.sent[0][2]

    asyncio.run(_run())
