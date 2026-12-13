"""框架内置命令 — 统一使用 '#' 前缀 (#help / #commands / #plugins / #status / #jobs / #reloadconfig)。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from core.context import MessageContext
from core.roles import RoleChecker, UserRole
from core.router import MessageHandler

if TYPE_CHECKING:
    from core.bot import Bot
    from core.config import BotConfig
    from core.registry import CommandRegistry

logger = logging.getLogger("msbot.commands")

FRAMEWORK_COMMANDS: dict[str, tuple[str, str]] = {
    "#help":         ("", "查看框架帮助"),
    "#commands":     ("", "查看所有已注册插件命令"),
    "#plugins":      ("", "查看已加载插件"),
    "#status":       ("", "查看框架运行状态（仅超管）"),
    "#jobs":         ("", "查看定时任务列表（仅超管）"),
    "#reloadconfig": ("", "热重载主配置与插件配置（仅超管）"),
}

FRAMEWORK_ALIASES = {
    "#帮助": "#help",
    "#命令": "#commands",
    "#插件": "#plugins",
    "#状态": "#status",
    "#定时任务": "#jobs",
    "#重载配置": "#reloadconfig",
}

_SUPER_ADMIN_ONLY = frozenset({"#status", "#jobs", "#reloadconfig"})

_ROLE_CN = {
    UserRole.SUPER_ADMIN: "超级管理员",
    UserRole.GROUP_OWNER: "群主",
    UserRole.GROUP_ADMIN: "群管理员",
    UserRole.GROUP_MEMBER: "群成员",
}


def _fmt_uptime(seconds: int) -> str:
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts: list[str] = []
    if d:
        parts.append(f"{d}天")
    if h:
        parts.append(f"{h}小时")
    if m:
        parts.append(f"{m}分")
    parts.append(f"{s}秒")
    return "".join(parts)


class FrameworkCommands(MessageHandler):
    """框架自身命令处理器（严格使用 '#' 前缀，与插件命令清晰隔离）。"""

    def __init__(
        self,
        bot: Bot,
        config: BotConfig,
        roles: RoleChecker,
        registry: CommandRegistry,
    ) -> None:
        self._bot = bot
        self._config = config
        self._roles = roles
        self._registry = registry

    async def handle(self, ctx: MessageContext) -> bool:
        if ctx.post_type != "message":
            return False

        raw = (ctx.raw_message or "").strip()
        if not raw.startswith("#"):
            return False

        parts = raw.split()
        if not parts:
            return False
        cmd = FRAMEWORK_ALIASES.get(parts[0].lower(), parts[0].lower())

        if cmd not in FRAMEWORK_COMMANDS:
            return False

        is_sa = self._roles.is_super_admin(ctx.user_id)
        if cmd in _SUPER_ADMIN_ONLY:
            if not is_sa:
                await ctx.reply("❌ 权限不足（仅超级管理员可用）")
                return True
        else:
            # #help / #commands / #plugins 允许超管与群管理/群主调用
            if not is_sa and not await self._roles.is_group_admin(ctx, include_super_admin=False):
                return False

        if cmd == "#commands":
            await self._cmd_commands(ctx)
        elif cmd == "#plugins":
            await self._cmd_plugins(ctx)
        elif cmd == "#help":
            await self._cmd_help(ctx)
        elif cmd == "#status":
            await self._cmd_status(ctx)
        elif cmd == "#jobs":
            await self._cmd_jobs(ctx)
        elif cmd == "#reloadconfig":
            await self._cmd_reload_config(ctx)

        return True

    async def _cmd_commands(self, ctx: MessageContext) -> None:
        commands = self._registry.get_all()
        if not commands:
            await ctx.reply("📋 当前无已注册插件命令")
            return

        lines = [f"📋 已注册插件命令 ({len(commands)}):"]
        for cmd in commands:
            line = f"  {cmd.name}"
            if cmd.usage:
                line += f" {cmd.usage}"
            if cmd.aliases:
                line += f" ({', '.join(cmd.aliases)})"
            if cmd.description:
                line += f" — {cmd.description}"
            lines.append(line)

        await ctx.reply("\n".join(lines))

    async def _cmd_plugins(self, ctx: MessageContext) -> None:
        instances = self._bot.plugin_manager.instances
        if not instances:
            await ctx.reply("📂 当前无已加载插件")
            return

        lines = ["📂 已加载插件:"]
        for name, plugin in instances.items():
            status = "✅" if plugin.enabled else "❌"
            cmd_count = len(self._registry.get_by_plugin(name))
            job_count = len(self._bot.scheduler.list_jobs(owner=name)) if hasattr(self._bot, "scheduler") else 0
            extras: list[str] = []
            if cmd_count:
                extras.append(f"{cmd_count}命令")
            if job_count:
                extras.append(f"{job_count}定时")
            extra_str = f" ({', '.join(extras)})" if extras else ""
            lines.append(f"  {status} {name}{extra_str}")

        await ctx.reply("\n".join(lines))

    async def _cmd_status(self, ctx: MessageContext) -> None:
        stats = self._bot.stats
        proto = self._bot.protocol
        if proto is not None:
            proto_str = f"{proto.display_name} ({'✅已连接' if proto.connected else '❌未连接'})"
            bot_account = f"{proto.self_name or '?'} ({proto.self_id or '未获取'})"
            exts = ", ".join(proto.extensions.keys()) or "无"
        else:
            proto_str = "无协议模式"
            bot_account = "无"
            exts = "无"

        lines = [
            "📊 MsbotNext 运行状态",
            "────────────────",
            f"协议: {proto_str}",
            f"账号: {bot_account}",
            f"扩展: {exts}",
            f"运行时间: {_fmt_uptime(stats['uptime_seconds'])}",
            f"已加载插件: {stats['loaded_plugins']} | 定时任务: {stats['scheduled_jobs']}",
            f"总事件: {stats['events_total']} | 消息: {stats['messages_total']} | 异常: {stats['errors_total']}",
            f"当前并发任务: {stats['active_tasks']} (上限 {self._config.max_concurrent_messages})",
        ]
        await ctx.reply("\n".join(lines))

    async def _cmd_jobs(self, ctx: MessageContext) -> None:
        jobs = self._bot.scheduler.list_jobs()
        if not jobs:
            await ctx.reply("⏰ 当前无运行中的定时任务")
            return

        lines = [f"⏰ 定时任务列表 ({len(jobs)}):"]
        for j in jobs:
            state = "⏸暂停" if j.paused else "▶运行"
            nxt = j.next_run.strftime("%m-%d %H:%M:%S") if j.next_run else "-"
            lines.append(
                f"  [{state}] {j.job_id} ({j.owner})\n"
                f"    规则: {j.spec} | 下次: {nxt} | 成功:{j.run_count} 错:{j.error_count}"
            )
        await ctx.reply("\n".join(lines))

    async def _cmd_reload_config(self, ctx: MessageContext) -> None:
        res = await self._bot.reload_configs()
        plugins = res.get("plugins", [])
        await ctx.reply(
            f"✅ 配置热重载完成\n"
            f"主配置: bot.json 已刷新\n"
            f"插件配置 ({len(plugins)}): {', '.join(plugins) or '无'}"
        )

    async def _cmd_help(self, ctx: MessageContext) -> None:
        role = await self._roles.get_role(ctx)
        role_cn = _ROLE_CN.get(role, "群成员")

        lines = [
            "📖 MsbotNext 框架帮助",
            "────────────────",
            f"当前身份: {role_cn}",
            "",
            "【框架命令（统一 # 前缀）】",
            "#help (#帮助) — 查看此帮助",
            "#commands (#命令) — 查看全部插件命令",
            "#plugins (#插件) — 查看已加载插件",
        ]

        if role == UserRole.SUPER_ADMIN:
            lines.extend([
                "#status (#状态) — 查看运行状态",
                "#jobs (#定时任务) — 查看定时任务列表",
                "#reloadconfig (#重载配置) — 热重载配置",
            ])

        lines.extend([
            "",
            "【插件命令】默认使用 / 前缀（具体以插件说明为准），使用 #commands 查看",
        ])

        await ctx.reply("\n".join(lines))
