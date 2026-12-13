# MsbotNext 插件开发文档 (v2.0.1)

## 快速开始

插件放在 `plugins/` 下，支持单文件（`plugins/my_plugin.py`）和包目录（`plugins/my_plugin/__init__.py`）。

### 方式一：使用 `@command` 声明式命令（推荐）

- 未特别声明 `prefix` 时，默认自动补齐 `/` 前缀（例如 `@command("ping")` 对应 `/ping`）。
- 框架自身命令统一使用 `#` 前缀（`#help` / `#commands` / `#plugins` / `#status` / `#jobs` / `#reloadconfig`），与插件命令彻底隔离。
- 插件也可通过 `prefix=""` 或 `prefix="!"` 自定义前缀，或同时重写 `on_message(ctx)` 自由监听任意消息。

```python
from core.context import MessageContext
from core.plugin import Plugin, command


class MyPlugin(Plugin):
    PLUGIN_NAME = "my_plugin"
    PLUGIN_PRIORITY = 50
    PLUGIN_DEFAULTS = {
        "group_trigger_mode": 1,   # 1=跟随主程序, 2=仅白名单群, 3=全部群聊
        "group_whitelist": [],
        "group_blacklist": [],
    }

    @command("ping", aliases=["pong"], description="测试连通性")
    async def cmd_ping(self, ctx: MessageContext, args: str) -> None:
        if ctx.is_group and not self.is_group_allowed(ctx.source_id):
            return
        await ctx.reply(f"pong {args}".strip())

    @command("admin_only", role="admin", group_only=True, description="仅群管理/群主/超管可用")
    async def cmd_admin(self, ctx: MessageContext, args: str) -> None:
        await ctx.reply("群管理指令执行成功")

    @command("订阅", prefix="", description="无前缀自定义指令")
    async def cmd_sub(self, ctx: MessageContext, args: str) -> None:
        await ctx.reply(f"已处理: {args}")
```

### 方式二：完全自定义 `on_message(ctx)` 监听

```python
class CustomListenerPlugin(Plugin):
    PLUGIN_NAME = "custom_listener"

    async def on_message(self, ctx: MessageContext) -> bool:
        if ctx.post_type != "message":
            return False
        if "keyword" in ctx.raw_message:
            await ctx.reply("命中关键词")
            return True
        return False
```

---

## 插件基类内置能力

### 1. 标准身份角色查询接口（多平台统一）

`core/roles.py` 仅提供 4 种标准角色：`SUPER_ADMIN`（超级管理员）、`GROUP_OWNER`（群主）、`GROUP_ADMIN`（群管理员）、`GROUP_MEMBER`（群成员）：

- `self.is_super_admin(ctx.user_id) -> bool`
- `await self.get_group_role(ctx) -> UserRole`
- `await self.get_user_role(ctx) -> UserRole`
- `await self.is_group_owner(ctx, include_super_admin=False) -> bool`
- `await self.is_group_admin(ctx, include_super_admin=True) -> bool`
- `await self.is_group_member(ctx) -> bool`

### 2. 群白名单 / 黑名单辅助

插件可按需调用 `self.is_group_allowed(ctx.source_id)`，同时兼容新规范键名（`group_trigger_mode` / `group_whitelist` / `group_blacklist`）和历史驼峰键名（`groupTriggerMode` / `groupList` / `groupBlacklist`），黑名单优先生效。

### 3. 定时任务框架（`core/scheduler.py`）

插件无需自写 `while True: asyncio.sleep(...)`，直接通过基类方法注册定时任务，且**在插件 `on_disable()` / `on_unload()` / `/reload` 时自动清理**，绝不泄露后台协程：

```python
async def on_enable(self) -> None:
    await super().on_enable()
    # 1. 固定间隔（支持首次立即执行、随机抖动防风控、最大次数）
    self.schedule_interval(self.poll_once, seconds=60, jitter=5.0, job_id="my_poll")
    # 2. 每日固定时间（本地时间 HH:MM 或 HH:MM:SS）
    self.schedule_daily(self.daily_report, "23:55", job_id="daily_report")
    # 3. 标准 5 字段 Cron 表达式（分 时 日 月 周，0/7 均表示周日）
    self.schedule_cron(self.weekly_job, "0 9 * * 1", job_id="monday_9am")
    # 4. 一次性延迟任务（支持同步或异步回调）
    self.schedule_once(self.remind, delay_seconds=300)
```

超管可通过框架命令 `#jobs`（`#定时任务`）查看所有运行中的定时任务状态。

### 4. 托管后台任务与配置热重载

- `self.create_task(coro, name=...)`：创建受框架托管的后台协程，停用/卸载时自动 `cancel` 并 `await` 回收。
- `async def on_config_reload(self, new_config: dict)`：响应超管的 `#reloadconfig`（`#重载配置`）命令，热更新内存配置而无需重启 Bot。

### 5. 多平台协议扩展调用

- 通用发消息：`await ctx.reply("文本")`、`await ctx.reply_group(gid, "文本")`、`await ctx.reply_private(uid, "文本")`
- 获取机器人自身账号：`ctx.self_id`、`self.protocol.self_id`、`self.protocol.self_name`
- 调用协议特有扩展（如 OneBot11 的 `"forward"` 合并转发）：
  - 直接使用多平台安全入口：`await ctx.reply_forward(["节点1", "节点2"])`（OneBot11 走合并转发，不支持合并转发的平台自动降级纯文本回复）
  - 或显式检测：`if ctx.has_extension("forward"): fwd = ctx.get_extension("forward")`
