"""MsbotNext 核心框架集成测试。"""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest
from core.config import BotConfig
from core.context import MessageContext, SourceType
from core.events import EventBus
from core.filter import GroupFilter
from core.plugin import Plugin, PluginManager
from core.protocol import ProtocolAdapter
from core.registry import CommandRegistry
from core.roles import RoleChecker, UserRole
from core.router import Router, MessageHandler


# ---------------------------------------------------------------------------
# Mock Protocol
# ---------------------------------------------------------------------------


class MockProtocol(ProtocolAdapter):
    """用于测试的 Mock 协议适配器。"""

    def __init__(self) -> None:
        self._connected = False
        self.sent_messages: list[tuple[str, str, str]] = []  # (type, id, message)

    @property
    def name(self) -> str:
        return "mock"

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def recv(self):
        """永不 yield，保持连接。"""
        while self._connected:
            await asyncio.sleep(1)

    async def send_group_message(self, group_id, message, **kwargs):
        self.sent_messages.append(("group", group_id, message))

    async def send_private_message(self, user_id, message, **kwargs):
        self.sent_messages.append(("private", user_id, message))


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
# MessageContext
# ---------------------------------------------------------------------------

def test_message_context_group():
    ctx = MessageContext(
        source_type=SourceType.GROUP,
        source_id="123456",
        user_id="789",
        raw_message="hello",
    )
    assert ctx.is_group
    assert not ctx.is_private
    assert ctx.get("source_id") == "123456"
    assert ctx.get("nonexistent", "default") == "default"


def test_message_context_private():
    ctx = MessageContext(
        source_type=SourceType.PRIVATE,
        source_id="789",
        user_id="789",
        raw_message="hello",
    )
    assert not ctx.is_group
    assert ctx.is_private


# --- EventBus ---

@pytest.mark.asyncio
async def test_event_bus_on_decorator():
    bus = EventBus()
    results = []

    @bus.on("message")
    async def handler(ctx):
        results.append(ctx)

    assert bus.handler_count("message") == 1

    await bus.emit("message", "test_ctx")
    assert results == ["test_ctx"]


@pytest.mark.asyncio
async def test_event_bus_subscribe_unsubscribe():
    bus = EventBus()

    async def handler(ctx):
        pass

    bus.subscribe("message", handler)
    assert bus.handler_count("message") == 1

    bus.unsubscribe("message", handler)
    assert bus.handler_count("message") == 0


@pytest.mark.asyncio
async def test_event_bus_exception_isolation():
    bus = EventBus()
    results = []

    @bus.on("message")
    async def bad_handler(ctx):
        raise ValueError("boom")

    @bus.on("message")
    async def good_handler(ctx):
        results.append(ctx)

    await bus.emit("message", "test")
    # good_handler 仍应被调用
    assert results == ["test"]


@pytest.mark.asyncio
async def test_event_bus_unknown_event():
    bus = EventBus()
    # 不应抛异常
    await bus.emit("nonexistent", "data")


# --- Router ---

@pytest.mark.asyncio
async def test_router_chain():
    router = Router()
    calls = []

    class HandlerA(MessageHandler):
        async def handle(self, ctx):
            calls.append("A")
            return False  # 继续传播

    class HandlerB(MessageHandler):
        async def handle(self, ctx):
            calls.append("B")
            return True  # 消费消息

    class HandlerC(MessageHandler):
        async def handle(self, ctx):
            calls.append("C")
            return False

    router.add_handler(HandlerA())
    router.add_handler(HandlerB())
    router.add_handler(HandlerC())

    ctx = MessageContext(raw_message="test")
    result = await router.process(ctx)

    assert result is True  # 消息被消费
    assert calls == ["A", "B"]  # C 不应被调用


@pytest.mark.asyncio
async def test_router_no_handler_consumes():
    router = Router()

    class PassHandler(MessageHandler):
        async def handle(self, ctx):
            return False

    router.add_handler(PassHandler())
    router.add_handler(PassHandler())

    ctx = MessageContext(raw_message="test")
    result = await router.process(ctx)
    assert result is False


@pytest.mark.asyncio
async def test_router_exception_continues():
    router = Router()
    calls = []

    class BadHandler(MessageHandler):
        async def handle(self, ctx):
            raise ValueError("boom")

    class GoodHandler(MessageHandler):
        async def handle(self, ctx):
            calls.append("good")
            return True

    router.add_handler(BadHandler())
    router.add_handler(GoodHandler())

    ctx = MessageContext(raw_message="test")
    result = await router.process(ctx)
    assert result is True
    assert calls == ["good"]


@pytest.mark.asyncio
async def test_router_remove_handler():
    router = Router()

    class H(MessageHandler):
        async def handle(self, ctx):
            return True

    h = H()
    router.add_handler(h)
    assert len(router.handlers) == 1

    router.remove_handler(h)
    assert len(router.handlers) == 0


@pytest.mark.asyncio
async def test_router_insert_at_index():
    router = Router()

    class H1(MessageHandler):
        async def handle(self, ctx):
            return False

    class H2(MessageHandler):
        async def handle(self, ctx):
            return False

    router.add_handler(H1())
    router.add_handler(H2(), index=0)  # 插入到最前面

    assert isinstance(router.handlers[0], H2)


# --- Plugin ---

@pytest.mark.asyncio
async def test_plugin_lifecycle():
    class TestPlugin(Plugin):
        PLUGIN_NAME = "test_plugin"
        PLUGIN_PRIORITY = 10

        def __init__(self):
            super().__init__()
            self.events = []

        async def on_load(self, context):
            await super().on_load(context)
            self.events.append("load")

        async def on_enable(self):
            await super().on_enable()
            self.events.append("enable")

        async def on_disable(self):
            await super().on_disable()
            self.events.append("disable")

        async def on_unload(self):
            self.events.append("unload")

        async def on_message(self, ctx):
            self.events.append("message")
            return False

    plugin = TestPlugin()
    assert plugin.name == "test_plugin"
    assert plugin.priority == 10
    assert not plugin.enabled

    await plugin.on_load({"protocol": None})
    assert plugin.events == ["load"]

    await plugin.on_enable()
    assert plugin.enabled
    assert plugin.events == ["load", "enable"]

    # handle 应该调用 on_message
    ctx = MessageContext(raw_message="test")
    result = await plugin.handle(ctx)
    assert result is False
    assert plugin.events == ["load", "enable", "message"]

    # disabled 时不处理消息
    await plugin.on_disable()
    assert not plugin.enabled
    result = await plugin.handle(ctx)
    assert result is False  # False = 未消费

    await plugin.on_unload()
    assert plugin.events == ["load", "enable", "message", "disable", "unload"]


@pytest.mark.asyncio
async def test_plugin_context_properties():
    class TestPlugin(Plugin):
        PLUGIN_NAME = "test"

        async def on_message(self, ctx):
            return False

    mock_protocol = MockProtocol()
    plugin = TestPlugin()
    await plugin.on_load({
        "protocol": mock_protocol,
        "event_bus": EventBus(),
        "config": {"key": "value"},
    })

    assert plugin.protocol is mock_protocol
    assert isinstance(plugin.event_bus, EventBus)
    assert plugin.config == {"key": "value"}


# --- PluginManager ---

@pytest.mark.asyncio
async def test_plugin_manager_topological_sort():
    """测试拓扑排序：C 依赖 B，B 依赖 A。"""
    router = Router()

    class PluginA(Plugin):
        PLUGIN_NAME = "A"
        PLUGIN_PRIORITY = 50

        async def on_message(self, ctx):
            return False

    class PluginB(Plugin):
        PLUGIN_NAME = "B"
        PLUGIN_PRIORITY = 50
        PLUGIN_DEPENDS = ("A",)

        async def on_message(self, ctx):
            return False

    class PluginC(Plugin):
        PLUGIN_NAME = "C"
        PLUGIN_PRIORITY = 10
        PLUGIN_DEPENDS = ("B",)

        async def on_message(self, ctx):
            return False

    # 使用临时目录测试
    import tempfile
    import os

    with tempfile.TemporaryDirectory() as tmpdir:
        # 写入插件文件
        for cls, fname in [(PluginA, "a.py"), (PluginB, "b.py"), (PluginC, "c.py")]:
            path = os.path.join(tmpdir, fname)
            with open(path, "w") as f:
                f.write(f"class {cls.__name__}(Plugin):\n")
                f.write(f'    PLUGIN_NAME = "{cls.__name__[0]}"\n')
                f.write(f"    PLUGIN_PRIORITY = {cls.PLUGIN_PRIORITY}\n")
                depends = cls.PLUGIN_DEPENDS
                f.write(f"    PLUGIN_DEPENDS = {depends}\n")
                f.write(f"    async def on_message(self, ctx):\n")
                f.write(f"        return False\n")
                # Import Plugin at top
                content = open(path).read()
                with open(path, "w") as f:
                    f.write("from core.plugin import Plugin\n\n" + content)

        pm = PluginManager(
            plugin_dir=type("Path", (), {"exists": lambda self: True, "__fspath__": lambda self: tmpdir})(),
            router=router,
            context_factory=lambda: {},
        )

        # 手动测试排序逻辑
        from core.plugin import PluginInfo
        from pathlib import Path

        pm._plugins = {
            "A": PluginInfo(name="A", module_path=Path("a.py"), plugin_class=PluginA, priority=50),
            "B": PluginInfo(name="B", module_path=Path("b.py"), plugin_class=PluginB, priority=50, depends_on=["A"]),
            "C": PluginInfo(name="C", module_path=Path("c.py"), plugin_class=PluginC, priority=10, depends_on=["B"]),
        }

        sorted_plugins = pm._topological_sort()
        names = [p.name for p in sorted_plugins]

        # A 必须在 B 前，B 必须在 C 前
        assert names.index("A") < names.index("B")
        assert names.index("B") < names.index("C")


# --- MessageContext.reply ---

@pytest.mark.asyncio
async def test_message_context_reply():
    protocol = MockProtocol()

    # 群消息回复
    ctx = MessageContext(
        source_type=SourceType.GROUP,
        source_id="123456",
        user_id="789",
        raw_message="hello",
    )
    ctx._protocol = protocol
    await ctx.reply("world")
    assert protocol.sent_messages == [("group", "123456", "world")]

    # 私聊回复
    protocol.sent_messages.clear()
    ctx2 = MessageContext(
        source_type=SourceType.PRIVATE,
        source_id="789",
        user_id="789",
        raw_message="hello",
    )
    ctx2._protocol = protocol
    await ctx2.reply("world")
    assert protocol.sent_messages == [("private", "789", "world")]


# ===========================================================================
# BotConfig
# ===========================================================================


def test_bot_config_load_creates_default():
    """配置文件不存在时创建默认配置。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "config" / "bot.json"
        cfg = BotConfig.load(path)
        assert path.exists()
        assert cfg.super_admins == []
        assert cfg.group_filter_mode == 0
        assert cfg.reconnect_delay == 5.0


def test_bot_config_load_existing():
    """加载已有配置文件。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "bot.json"
        path.write_text(json.dumps({
            "super_admins": ["111", "222"],
            "group_filter_mode": 1,
            "group_filter_list": ["123", "456"],
        }), encoding="utf-8")

        cfg = BotConfig.load(path)
        assert cfg.super_admins == ["111", "222"]
        assert cfg.group_filter_mode == 1
        assert cfg.group_filter_list == ["123", "456"]
        # 默认值填充
        assert cfg.reconnect_delay == 5.0


def test_bot_config_save_and_reload():
    """保存后重载能恢复。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "bot.json"
        cfg = BotConfig.load(path)
        cfg.super_admins = ["999"]
        cfg.group_filter_mode = 2
        cfg.save()

        cfg2 = BotConfig.load(path)
        assert cfg2.super_admins == ["999"]
        assert cfg2.group_filter_mode == 2


def test_bot_config_is_super_admin():
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = BotConfig.load(Path(tmpdir) / "bot.json")
        cfg.super_admins = ["111", "222"]
        assert cfg.is_super_admin("111")
        assert cfg.is_super_admin("222")
        assert not cfg.is_super_admin("333")


def test_bot_config_should_listen():
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = BotConfig.load(Path(tmpdir) / "bot.json")

        # mode=0: 全部监听
        cfg.group_filter_mode = 0
        assert cfg.should_listen("123")
        assert cfg.should_listen("456")

        # mode=1: 白名单
        cfg.group_filter_mode = 1
        cfg.group_filter_list = ["123"]
        assert cfg.should_listen("123")
        assert not cfg.should_listen("456")

        # mode=2: 黑名单
        cfg.group_filter_mode = 2
        cfg.group_filter_list = ["123"]
        assert not cfg.should_listen("123")
        assert cfg.should_listen("456")


def test_bot_config_add_remove_filter_group():
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = BotConfig.load(Path(tmpdir) / "bot.json")
        assert cfg.add_filter_group("123")
        assert "123" in cfg.group_filter_list
        assert not cfg.add_filter_group("123")  # 已存在
        assert cfg.remove_filter_group("123")
        assert "123" not in cfg.group_filter_list
        assert not cfg.remove_filter_group("123")  # 不存在


# ===========================================================================
# GroupFilter
# ===========================================================================


@pytest.mark.asyncio
async def test_group_filter_passes_when_mode_off():
    """mode=0 时不过滤。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = BotConfig.load(Path(tmpdir) / "bot.json")
        cfg.group_filter_mode = 0
        f = GroupFilter(cfg)

        ctx = MessageContext(source_type=SourceType.GROUP, source_id="123")
        assert await f.handle(ctx) is False


@pytest.mark.asyncio
async def test_group_filter_whitelist():
    """白名单模式：不在列表中的群被丢弃。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = BotConfig.load(Path(tmpdir) / "bot.json")
        cfg.group_filter_mode = 1
        cfg.group_filter_list = ["123"]
        f = GroupFilter(cfg)

        # 白名单中的群通过
        ctx1 = MessageContext(source_type=SourceType.GROUP, source_id="123")
        assert await f.handle(ctx1) is False

        # 不在白名单的群被丢弃
        ctx2 = MessageContext(source_type=SourceType.GROUP, source_id="456")
        assert await f.handle(ctx2) is True


@pytest.mark.asyncio
async def test_group_filter_blacklist():
    """黑名单模式：在列表中的群被丢弃。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = BotConfig.load(Path(tmpdir) / "bot.json")
        cfg.group_filter_mode = 2
        cfg.group_filter_list = ["123"]
        f = GroupFilter(cfg)

        # 在黑名单的群被丢弃
        ctx1 = MessageContext(source_type=SourceType.GROUP, source_id="123")
        assert await f.handle(ctx1) is True

        # 不在黑名单的群通过
        ctx2 = MessageContext(source_type=SourceType.GROUP, source_id="456")
        assert await f.handle(ctx2) is False


@pytest.mark.asyncio
async def test_group_filter_private_always_passes():
    """私聊消息永远不过滤。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = BotConfig.load(Path(tmpdir) / "bot.json")
        cfg.group_filter_mode = 1
        cfg.group_filter_list = []
        f = GroupFilter(cfg)

        ctx = MessageContext(source_type=SourceType.PRIVATE, user_id="789")
        assert await f.handle(ctx) is False


# ===========================================================================
# RoleChecker（标准角色查询接口）
# ===========================================================================


@pytest.mark.asyncio
async def test_role_checker_standard_roles():
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = BotConfig.load(Path(tmpdir) / "bot.json")
        cfg.super_admins = ["111"]
        rc = RoleChecker(cfg)

        assert rc.is_super_admin("111") is True
        assert rc.is_super_admin("999") is False

        ctx_sa = MessageContext(source_type=SourceType.GROUP, source_id="g1", user_id="111")
        ctx_owner = MessageContext(
            source_type=SourceType.GROUP, source_id="g1", user_id="222",
            content={"sender": {"role": "owner"}},
        )
        ctx_admin = MessageContext(
            source_type=SourceType.GROUP, source_id="g1", user_id="333",
            content={"sender": {"role": "admin"}},
        )
        ctx_member = MessageContext(
            source_type=SourceType.GROUP, source_id="g1", user_id="444",
            content={"sender": {"role": "member"}},
        )

        assert await rc.get_role(ctx_sa) == UserRole.SUPER_ADMIN
        assert await rc.get_role(ctx_owner) == UserRole.GROUP_OWNER
        assert await rc.get_role(ctx_admin) == UserRole.GROUP_ADMIN
        assert await rc.get_role(ctx_member) == UserRole.GROUP_MEMBER

        assert await rc.is_group_owner(ctx_owner) is True
        assert await rc.is_group_owner(ctx_admin) is False
        assert await rc.is_group_admin(ctx_admin) is True
        assert await rc.is_group_admin(ctx_owner) is True
        assert await rc.is_group_admin(ctx_member) is False
        assert await rc.is_group_member(ctx_member) is True


# ===========================================================================
# CommandRegistry
# ===========================================================================


def test_command_registry_register_and_find():
    reg = CommandRegistry()
    reg.register("hello", "/help", "查看帮助", usage="[插件名]", aliases=["/帮助"])

    # 按名字查找
    cmd = reg.find("/help")
    assert cmd is not None
    assert cmd.plugin_name == "hello"
    assert cmd.description == "查看帮助"

    # 按别名查找
    cmd2 = reg.find("/帮助")
    assert cmd2 is not None
    assert cmd2.name == "/help"


def test_command_registry_get_by_plugin():
    reg = CommandRegistry()
    reg.register("hello", "/help", "帮助")
    reg.register("hello", "/info", "信息")
    reg.register("other", "/run", "运行")

    cmds = reg.get_by_plugin("hello")
    assert len(cmds) == 2
    assert all(c.plugin_name == "hello" for c in cmds)


def test_command_registry_unregister_plugin():
    reg = CommandRegistry()
    reg.register("hello", "/help", "帮助", aliases=["/帮助"])
    reg.register("hello", "/info", "信息")
    reg.register("other", "/run", "运行")

    reg.unregister_plugin("hello")

    assert reg.find("/help") is None
    assert reg.find("/帮助") is None
    assert reg.find("/info") is None
    assert reg.find("/run") is not None
    assert len(reg.get_all()) == 1
