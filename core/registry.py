"""命令注册 — 插件命令注册与查询（归属隔离、大小写不敏感查找）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

logger = logging.getLogger("msbot.registry")


@dataclass
class CommandInfo:
    """已注册的命令信息。"""

    name: str                     # 命令名（如 "/help"）
    plugin_name: str              # 所属插件名
    description: str = ""         # 描述
    usage: str = ""               # 用法（如 "<参数>"）
    aliases: list[str] = field(default_factory=list)  # 别名


class CommandRegistry:
    """命令注册表（按小写 key 索引，防止同名冲突时卸载误删其他插件命令）。"""

    def __init__(self) -> None:
        self._commands: dict[str, CommandInfo] = {}  # lower_name -> CommandInfo
        self._aliases: dict[str, str] = {}           # lower_alias -> lower_name
        self._by_plugin: dict[str, list[str]] = {}   # plugin_name -> [lower_names]

    def register(
        self,
        plugin_name: str,
        name: str,
        description: str = "",
        usage: str = "",
        aliases: list[str] | None = None,
    ) -> None:
        """注册一个命令。若覆盖其他插件同名命令，会正确清理旧归属避免后续误删。"""
        key = name.strip().lower()
        if not key:
            return

        # 若已存在，清理旧归属及其专属别名
        old = self._commands.get(key)
        if old is not None:
            if old.plugin_name != plugin_name:
                logger.warning(
                    "命令 '%s' 被插件 '%s' 覆盖（原属 '%s'）",
                    name, plugin_name, old.plugin_name,
                )
                old_list = self._by_plugin.get(old.plugin_name)
                if old_list and key in old_list:
                    old_list.remove(key)
            for old_alias in old.aliases:
                ak = old_alias.strip().lower()
                if self._aliases.get(ak) == key:
                    self._aliases.pop(ak, None)

        clean_aliases = [a.strip() for a in (aliases or []) if a and a.strip()]
        info = CommandInfo(
            name=name.strip(),
            plugin_name=plugin_name,
            description=description,
            usage=usage,
            aliases=clean_aliases,
        )
        self._commands[key] = info

        # 注册别名
        for alias in info.aliases:
            ak = alias.lower()
            prev_target = self._aliases.get(ak)
            if prev_target and prev_target != key:
                logger.warning(
                    "命令别名 '%s' 被 '%s' (%s) 覆盖（原指向 '%s'）",
                    alias, name, plugin_name, prev_target,
                )
            self._aliases[ak] = key

        # 按插件索引
        plist = self._by_plugin.setdefault(plugin_name, [])
        if key not in plist:
            plist.append(key)

        logger.debug("Registered command: %s (plugin=%s)", name, plugin_name)

    def unregister_plugin(self, plugin_name: str) -> None:
        """仅移除当前仍归属该插件的命令与别名，绝不误删已被其他插件接管的同名项。"""
        keys = self._by_plugin.pop(plugin_name, [])
        for key in keys:
            info = self._commands.get(key)
            if info is not None and info.plugin_name == plugin_name:
                self._commands.pop(key, None)
                for alias in info.aliases:
                    ak = alias.lower()
                    if self._aliases.get(ak) == key:
                        self._aliases.pop(ak, None)

    def find(self, name: str) -> CommandInfo | None:
        """大小写不敏感查找命令（支持别名）。"""
        key = name.strip().lower()
        canonical = self._aliases.get(key, key)
        return self._commands.get(canonical)

    def get_all(self) -> list[CommandInfo]:
        """获取所有已注册命令。"""
        return list(self._commands.values())

    def get_by_plugin(self, plugin_name: str) -> list[CommandInfo]:
        """获取某插件注册的所有命令。"""
        keys = self._by_plugin.get(plugin_name, [])
        return [
            self._commands[k]
            for k in keys
            if k in self._commands and self._commands[k].plugin_name == plugin_name
        ]
